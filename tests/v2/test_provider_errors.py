import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agno.exceptions import ModelAuthenticationError, ModelProviderError
from agno.models.response import ToolExecution
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from agno.run.team import TeamRunOutput
from fastapi.testclient import TestClient

from tests.test_utils import create_test_client

MODEL = "gemini-2.5-pro"
RAW_ERROR = '{"error":{"message":"API key not valid; secret-provider-token","code":400}}'
BODY = {"message": "Hi", "model": MODEL, "user_id": "u1", "session_id": "s1", "timezone": "UTC", "locale": "en"}
STREAM_ERROR_TYPES = [
    "model_provider_error",
    "model_authentication_error",
    "model_refusal_error",
    pytest.param("future_provider_error", id="unrecognized_type"),
    pytest.param(None, id="missing_type"),
]


class Event:
    def __init__(self, **data):
        self.data = data

    def to_dict(self):
        return dict(self.data)


class MCP:
    def __init__(self):
        self._initialized = False
        self.functions = {}
        self.exited = False

    async def __aenter__(self):
        self._initialized = True
        self.functions = {"lookup": object()}
        return self

    async def __aexit__(self, *exc):
        self.exited = True


class Runner:
    def __init__(self, result=None, events=(), exception=None):
        self.id = "provider-test"
        self.model = SimpleNamespace(id=MODEL, provider="Google")
        self.tools = None  # native chat caches agent.tools with each run
        self.result = result
        self.events = events
        self.exception = exception
        self.closed = False

    def arun(self, *args, stream=False, **kwargs):
        async def complete():
            if self.exception:
                raise self.exception
            return self.result

        async def generate():
            try:
                for event in self.events:
                    yield Event(**event)
                if self.exception:
                    raise self.exception
            finally:
                self.closed = True

        return generate() if stream else complete()


@pytest.fixture(params=["agent", "mcp", "team"])
def route(request, monkeypatch):
    from api.routes.v2 import agents, teams
    from api.routes.v2_router import get_v2_router

    monkeypatch.setenv("AUTH_DISABLED", "true")
    agents._agent_cache.clear()
    agents._run_cache.clear()
    teams._team_run_cache.clear()
    _, app = create_test_client()
    app.include_router(get_v2_router())
    client = TestClient(app)
    toolkit = MCP()
    recorded = []

    async def record(collector):
        recorded.append(collector)

    monkeypatch.setattr(agents, "record_usage", record)
    monkeypatch.setattr(teams, "record_usage", record)
    monkeypatch.setattr(
        agents,
        "get_agent",
        AsyncMock(return_value=(None, SimpleNamespace(name="test", template="Help", description=""), "key", None)),
    )
    monkeypatch.setattr(agents, "build_mcp_toolkits", lambda config: [toolkit] if request.param == "mcp" else [])
    monkeypatch.setattr(teams, "get_team_info", lambda *args: SimpleNamespace(name="Test", mode="coordinate"))
    monkeypatch.setattr(teams, "get_team_agents", lambda *args: [SimpleNamespace(agent_id="member", order_index=1)])
    monkeypatch.setattr(teams, "get_agent", lambda **kwargs: object())
    monkeypatch.setattr(teams, "get_db_url", lambda: "postgresql://unused")

    def post(runner, stream=False, model=MODEL):
        monkeypatch.setattr(agents, "get_agent_impl", lambda **kwargs: runner)
        monkeypatch.setattr(teams, "create_team", lambda **kwargs: runner)
        path = "/v2/teams/test/runs" if request.param == "team" else "/v2/agents/test/chat"
        return client.post(path, json={**BODY, "stream": stream, "model": model})

    yield SimpleNamespace(
        kind=request.param,
        post=post,
        recorded=recorded,
        toolkit=toolkit,
        output=TeamRunOutput if request.param == "team" else RunOutput,
        prefix="Team" if request.param == "team" else "",
        cache=teams._team_run_cache if request.param == "team" else agents._run_cache,
    )
    client.close()
    agents._agent_cache.clear()
    agents._run_cache.clear()
    teams._team_run_cache.clear()


def assert_safe_error(response):
    assert response.status_code == 502, response.text
    body = response.json()
    assert body["status"] == "error"
    assert MODEL in body["detail"]
    assert "key" in body["detail"].lower()
    assert "secret-provider-token" not in response.text
    assert RAW_ERROR not in response.text


def assert_stream_error(response):
    assert response.status_code == 200, response.text
    frames = response.text.strip().split("\n\n")
    assert frames[-1].startswith("event: error\n")
    error = json.loads(frames[-1].split("data: ", 1)[1])
    assert error["status"] == "error"
    assert error["error"]
    assert MODEL in error["detail"]
    assert "key" in error["detail"].lower()
    assert error.get("content") != RAW_ERROR
    assert "secret-provider-token" not in response.text
    return error


def error_event(route, error_type="model_provider_error"):
    event = {
        "event": route.prefix + "RunError",
        "run_id": "r1",
        "content": RAW_ERROR,
    }
    if error_type is not None:
        event["error_type"] = error_type
    return event


def test_failed_run_output_returns_non_2xx_and_still_records_usage(route):
    result = route.output(run_id="failed", status=RunStatus.error, content=RAW_ERROR)
    response = route.post(Runner(result=result))
    assert_safe_error(response)
    assert len(route.recorded) == 1
    assert route.recorded[0].status == "error"
    assert "failed" not in route.cache
    if route.kind == "mcp":
        assert route.toolkit.exited


@pytest.mark.parametrize(
    ("error_class", "status_code"),
    [(ModelProviderError, code) for code in (400, 401, 429, 503)] + [(ModelAuthenticationError, 401)],
)
def test_thrown_provider_error_returns_safe_gateway_error(route, error_class, status_code):
    response = route.post(Runner(exception=error_class(RAW_ERROR, status_code=status_code)))
    assert_safe_error(response)
    assert len(route.recorded) == 1
    assert "secret-provider-token" in route.recorded[0].error  # details stay server-side


@pytest.mark.parametrize("with_prelude", [False, True])
@pytest.mark.parametrize("error_type", STREAM_ERROR_TYPES)
def test_stream_failure_before_output_sends_terminal_error_event(route, with_prelude, error_type):
    events = []
    if with_prelude:
        events = [
            {"event": route.prefix + "RunStarted", "run_id": "r1"},
            {"event": route.prefix + "ModelRequestStarted", "run_id": "r1"},
        ]
    runner = Runner(events=[*events, error_event(route, error_type)])
    response = route.post(runner, stream=True)
    assert_stream_error(response)
    assert len(route.recorded) == 1
    assert route.recorded[0].status == "error"
    assert runner.closed
    if route.kind == "mcp":
        assert route.toolkit.exited


@pytest.mark.parametrize("error_class", [ModelProviderError, ModelAuthenticationError])
def test_thrown_provider_error_before_stream_output_sends_error_event(route, error_class):
    runner = Runner(
        events=[{"event": route.prefix + "RunStarted", "run_id": "r1"}],
        exception=error_class(RAW_ERROR, status_code=401),
    )
    assert_stream_error(route.post(runner, stream=True))
    assert len(route.recorded) == 1
    assert runner.closed


@pytest.mark.parametrize("error_type", STREAM_ERROR_TYPES)
def test_stream_failure_after_content_sends_terminal_error_event(route, error_type):
    runner = Runner(
        events=[
            {"event": route.prefix + "RunStarted", "run_id": "r1"},
            {"event": route.prefix + "RunContent", "run_id": "r1", "content": "Partial answer"},
            error_event(route, error_type),
            {"event": route.prefix + "RunContent", "run_id": "r1", "content": "Must not arrive after failure"},
            {"event": route.prefix + "RunCompleted", "run_id": "r1"},
        ]
    )
    response = route.post(runner, stream=True)
    assert response.status_code == 200
    assert "Partial answer" in response.text
    assert "secret-provider-token" not in response.text
    assert "Must not arrive after failure" not in response.text
    frames = response.text.strip().split("\n\n")
    assert frames[-1].startswith("event: error\n")
    error = json.loads(frames[-1].split("data: ", 1)[1])
    assert error["status"] == "error"
    assert error["error"]
    assert error["detail"]
    assert len(route.recorded) == 1
    assert route.recorded[0].status == "error"
    assert runner.closed


@pytest.mark.parametrize("status", [RunStatus.completed, RunStatus.paused])
def test_successful_and_paused_results_keep_success_response(route, status):
    # A successful answer may legitimately contain provider-like JSON.
    response = route.post(Runner(result=route.output(run_id="ok", status=status, content=RAW_ERROR)))
    assert response.status_code == 200, response.text
    assert response.json()["content"] == RAW_ERROR
    assert response.json()["status"] == status.value
    assert len(route.recorded) == 1


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("message", "code", "hint"),
    [
        ("credit balance is too low; secret-provider-token", "provider_billing", "credits"),
        (
            "Claude declined (stop_reason=refusal, category=cyber); secret-provider-token",
            "model_refusal_error",
            "refusal",
        ),
    ],
)
def test_billing_and_refusal_errors_keep_actionable_safe_messages(route, stream, message, code, hint):
    event = {**error_event(route), "content": message}
    runner = Runner(result=route.output(run_id="r1", status=RunStatus.error, content=message), events=[event])
    response = route.post(runner, stream=stream)
    assert response.status_code == (200 if stream else 502), response.text
    body = json.loads(response.text.strip().split("\n\n")[-1].split("data: ", 1)[1]) if stream else response.json()
    assert body["status"] == "error"
    assert body["error"]
    assert body["error_code"] == code
    assert hint in body["detail"]
    assert "secret-provider-token" not in response.text
    assert len(route.recorded) == 1


@pytest.mark.parametrize("route", ["team"], indirect=True)
@pytest.mark.parametrize("error_type", STREAM_ERROR_TYPES)
def test_team_member_error_does_not_fail_successful_parent(route, error_type):
    runner = Runner(
        events=[
            {"event": "TeamRunStarted", "run_id": "parent"},
            {
                **error_event(route, error_type),
                "event": "RunError",
                "parent_run_id": "parent",
                "run_id": "child",
            },
            {"event": "TeamRunContent", "run_id": "parent", "content": "Recovered answer"},
            {"event": "TeamRunCompleted", "run_id": "parent"},
        ]
    )
    response = route.post(runner, stream=True)
    assert response.status_code == 200
    assert "Recovered answer" in response.text
    assert "secret-provider-token" not in response.text
    assert "event: error\n" not in response.text
    assert len(route.recorded) == 1
    assert route.recorded[0].status == "completed"


def test_streaming_and_non_streaming_failures_have_the_same_detail(route):
    result = route.output(run_id="failed", status=RunStatus.error, content=RAW_ERROR)
    ordinary = route.post(Runner(result=result))
    streamed = route.post(Runner(events=[error_event(route)]), stream=True)
    assert_safe_error(ordinary)
    error = assert_stream_error(streamed)
    assert error["detail"] == ordinary.json()["detail"]
    assert len(route.recorded) == 2


@pytest.mark.parametrize("route", ["team"], indirect=True)
@pytest.mark.parametrize("thrown", [False, True])
def test_team_alias_has_the_same_error_detail_as_the_resolved_stream_model(route, thrown):
    resolved_model = "gemini-3.8-flash"
    result = route.output(run_id="failed", status=RunStatus.error, content=RAW_ERROR)
    failure = ModelProviderError(RAW_ERROR, status_code=400) if thrown else None
    ordinary_runner = Runner(result=result, exception=failure)
    streamed_runner = Runner(events=[] if thrown else [error_event(route)], exception=failure)
    ordinary_runner.model.id = streamed_runner.model.id = resolved_model
    ordinary = route.post(ordinary_runner, model="google:flash-latest")
    streamed = route.post(streamed_runner, stream=True, model="google:flash-latest")
    assert ordinary.status_code == 502
    assert streamed.status_code == 200
    error_frame = streamed.text.strip().split("\n\n")[-1]
    assert error_frame.startswith("event: error\n")
    error = json.loads(error_frame.split("data: ", 1)[1])
    assert ordinary.json()["detail"] == error["detail"]
    assert resolved_model in error["detail"]
    assert "secret-provider-token" not in ordinary.text + streamed.text


def test_stream_passes_through_unfamiliar_and_successful_events(route):
    events = [
        {"event": "FutureAgnoEvent", "run_id": "r1", "metadata": {"new_field": [1, 2]}},
        {"event": route.prefix + "RunContent", "run_id": "r1", "content": RAW_ERROR},
        {"event": route.prefix + "RunCompleted", "run_id": "r1"},
    ]
    response = route.post(Runner(events=events), stream=True)
    assert response.status_code == 200
    frames = response.text.strip().split("\n\n")
    assert all(frame.startswith("event: message\n") for frame in frames)
    assert [json.loads(frame.split("data: ", 1)[1]) for frame in frames] == events
    assert len(route.recorded) == 1
    assert route.recorded[0].status == "completed"


class Resumer(Runner):
    """A paused run's agent or team: `acontinue_run` fails like `arun` does in Runner."""

    def acontinue_run(self, *args, stream=False, **kwargs):
        return self.arun(stream=stream)


@pytest.fixture(params=["agent", "team"])
def commit(request, monkeypatch):
    from api.routes.v2 import agents, teams
    from api.routes.v2_router import get_v2_router

    from agents.hitl import CachedRun, ChatContext

    monkeypatch.setenv("AUTH_DISABLED", "true")
    agents._run_cache.clear()
    teams._team_run_cache.clear()
    _, app = create_test_client()
    app.include_router(get_v2_router())
    client = TestClient(app)
    recorded = []

    async def record(collector):
        recorded.append(collector)

    monkeypatch.setattr(agents, "record_usage", record)
    monkeypatch.setattr(teams, "record_usage", record)
    monkeypatch.setattr(teams, "get_team_info", lambda *args: SimpleNamespace(name="Test", mode="coordinate"))
    monkeypatch.setattr(teams, "get_team_agents", lambda *args: [SimpleNamespace(agent_id="member", order_index=1)])
    monkeypatch.setattr(teams, "get_agent", lambda **kwargs: object())
    monkeypatch.setattr(teams, "get_db_url", lambda: "postgresql://unused")
    team = request.param == "team"
    cache = teams._team_run_cache if team else agents._run_cache

    def post(runner, stream=False, tools=()):
        monkeypatch.setattr(agents, "get_agent", AsyncMock(return_value=(runner, None, "key", None)))
        monkeypatch.setattr(teams, "create_team", lambda **kwargs: runner)
        paused = SimpleNamespace(tools=list(tools), requirements=None)
        cache["paused"] = CachedRun(paused, ChatContext(None, "u1", "s1", "test"))
        path = "/v2/teams/test/runs/commit" if team else "/v2/agents/test/chat/commit"
        body = {"run_id": "paused", "updated_tools": [], "model": MODEL, "user_id": "u1", "session_id": "s1"}
        return client.post(path, json={**body, "stream": stream})

    yield SimpleNamespace(
        kind=request.param,
        post=post,
        recorded=recorded,
        output=TeamRunOutput if team else RunOutput,
        prefix="Team" if team else "",
        cache=cache,
    )
    client.close()
    agents._run_cache.clear()
    teams._team_run_cache.clear()


def test_failed_commit_returns_non_2xx_and_drops_the_run(commit):
    result = commit.output(run_id="paused", status=RunStatus.error, content=RAW_ERROR)
    response = commit.post(Resumer(result=result))
    assert_safe_error(response)
    assert response.json()["error_code"] == "model_provider_error"
    assert "paused" not in commit.cache
    assert len(commit.recorded) == 1
    assert commit.recorded[0].status == "error"


def test_completed_commit_keeps_its_success_response(commit):
    result = commit.output(run_id="paused", status=RunStatus.completed, content=RAW_ERROR)
    response = commit.post(Resumer(result=result))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert response.json()["content"] == RAW_ERROR
    assert "paused" not in commit.cache


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
@pytest.mark.parametrize("error_type", STREAM_ERROR_TYPES)
def test_streamed_commit_failure_sends_terminal_error_event(commit, error_type):
    runner = Resumer(
        events=[
            {"event": "RunContinued", "run_id": "paused"},
            {"event": "RunContent", "run_id": "paused", "content": "Partial answer"},
            {**error_event(commit, error_type), "run_id": "paused"},
            {"event": "RunContent", "run_id": "paused", "content": "Must not arrive after failure"},
        ]
    )
    response = commit.post(runner, stream=True)
    assert_stream_error(response)
    assert "Partial answer" in response.text
    assert "Must not arrive after failure" not in response.text
    assert "paused" not in commit.cache
    assert len(commit.recorded) == 1
    assert commit.recorded[0].status == "error"
    assert runner.closed


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
@pytest.mark.parametrize("error_class", [ModelProviderError, ModelAuthenticationError])
def test_thrown_provider_error_on_streamed_commit_sends_error_event(commit, error_class):
    runner = Resumer(
        events=[{"event": "RunContinued", "run_id": "paused"}], exception=error_class(RAW_ERROR, status_code=401)
    )
    assert_stream_error(commit.post(runner, stream=True))
    assert "paused" not in commit.cache
    assert "secret-provider-token" in commit.recorded[0].error  # details stay server-side


async def _team_commit_stream(runner):
    # Team commits don't stream yet (the route ignores `stream`), so drive the streamer itself.
    from api.routes.v2 import teams

    body = teams.TeamCommitRequest(run_id="paused", updated_tools=[], model=MODEL)
    cached = SimpleNamespace(tools=[], requirements=None)
    return "".join([frame async for frame in teams.commit_team_response_streamer(runner, body, cached)])


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", STREAM_ERROR_TYPES)
async def test_team_commit_stream_failure_sends_terminal_error_event(monkeypatch, error_type):
    from api.routes.v2 import teams

    monkeypatch.setattr(teams, "record_usage", AsyncMock())
    event = {"event": "TeamRunError", "run_id": "paused", "content": RAW_ERROR}
    if error_type is not None:
        event["error_type"] = error_type
    runner = Resumer(
        events=[
            {"event": "TeamRunContinued", "run_id": "paused"},
            event,
            {"event": "TeamRunContent", "run_id": "paused", "content": "Must not arrive after failure"},
        ]
    )
    text = await _team_commit_stream(runner)
    assert_stream_error(SimpleNamespace(status_code=200, text=text))
    assert "Must not arrive after failure" not in text
    assert runner.closed


@pytest.mark.asyncio
async def test_team_commit_stream_member_error_does_not_end_the_stream(monkeypatch):
    from api.routes.v2 import teams

    monkeypatch.setattr(teams, "record_usage", AsyncMock())
    member_error = {"event": "RunError", "run_id": "child", "parent_run_id": "paused", "content": RAW_ERROR}
    runner = Resumer(
        events=[
            member_error,
            {"event": "TeamRunContent", "run_id": "paused", "content": "Recovered answer"},
            {"event": "TeamRunCompleted", "run_id": "paused"},
        ]
    )
    text = await _team_commit_stream(runner)
    assert "Recovered answer" in text
    assert "event: error\n" not in text
    assert "secret-provider-token" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [ModelProviderError, ModelAuthenticationError])
async def test_team_commit_stream_thrown_provider_error_sends_error_event(monkeypatch, error_class):
    from api.routes.v2 import teams

    monkeypatch.setattr(teams, "record_usage", AsyncMock())
    runner = Resumer(events=[{"event": "TeamRunContinued", "run_id": "paused"}], exception=error_class(RAW_ERROR, 401))
    text = await _team_commit_stream(runner)
    assert_stream_error(SimpleNamespace(status_code=200, text=text))


# Team commits don't stream yet (#246).
@pytest.mark.parametrize(
    ("commit", "stream"), [("agent", False), ("agent", True), ("team", False)], indirect=["commit"]
)
def test_billing_error_on_commit_keeps_its_actionable_message(commit, stream):
    message = "credit balance is too low; secret-provider-token"
    event = {"event": commit.prefix + "RunError", "run_id": "paused", "content": message}
    result = commit.output(run_id="paused", status=RunStatus.error, content=message)
    response = commit.post(Resumer(result=result, events=[event]), stream=stream)
    assert response.status_code == (200 if stream else 502), response.text
    body = json.loads(response.text.strip().split("\n\n")[-1].split("data: ", 1)[1]) if stream else response.json()
    assert body["error_code"] == "provider_billing"
    assert "credits" in body["detail"]
    assert "secret-provider-token" not in response.text


def decided_calls():
    """Decisions with and without recorded results when a commit fails."""

    def call(call_id, confirmed, result=None, tool_call_error=None):
        return ToolExecution(
            tool_call_id=call_id,
            tool_name="update_task",
            confirmed=confirmed,
            result=result,
            tool_call_error=tool_call_error,
        )

    return [
        call("ran", True, result="{'id': 'task'}", tool_call_error=False),
        call("missing", True),
        call("no_return", True, result="None"),
        call("empty", True, result=""),
        call("error_only", True, tool_call_error=True),
        call("raised", True, result="boom", tool_call_error=True),
        # Toolkits catch their own errors and return an error card, which agno stores as a string.
        call("card", True, result="{'card': 'error', 'message': 'Could not update the task (HTTP 500).'}"),
        call("declined", False, tool_call_error=True),
        call("undecided", None),
    ]


OUTCOMES = [
    {"tool_call_id": "ran", "tool_name": "update_task", "outcome": "ran"},
    {"tool_call_id": "missing", "tool_name": "update_task", "outcome": "unknown"},
    {"tool_call_id": "no_return", "tool_name": "update_task", "outcome": "ran"},
    {"tool_call_id": "empty", "tool_name": "update_task", "outcome": "ran"},
    {"tool_call_id": "error_only", "tool_name": "update_task", "outcome": "failed"},
    {"tool_call_id": "raised", "tool_name": "update_task", "outcome": "failed"},
    {"tool_call_id": "card", "tool_name": "update_task", "outcome": "failed"},
    {"tool_call_id": "declined", "tool_name": "update_task", "outcome": "declined"},
]


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
def test_failed_commit_reports_what_became_of_each_decided_call(commit):
    result = commit.output(run_id="paused", status=RunStatus.error, content=RAW_ERROR)
    response = commit.post(Resumer(result=result), tools=decided_calls())
    assert response.status_code == 502, response.text
    assert response.json()["tools"] == OUTCOMES


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
def test_streamed_commit_failure_reports_what_became_of_each_decided_call(commit):
    runner = Resumer(events=[{"event": "RunContinued", "run_id": "paused"}, error_event(commit)])
    response = commit.post(runner, stream=True, tools=decided_calls())
    assert assert_stream_error(response)["tools"] == OUTCOMES


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
def test_thrown_provider_error_on_streamed_commit_reports_each_decided_call(commit):
    runner = Resumer(events=[{"event": "RunContinued", "run_id": "paused"}], exception=ModelProviderError(RAW_ERROR))
    response = commit.post(runner, stream=True, tools=decided_calls())
    assert assert_stream_error(response)["tools"] == OUTCOMES


@pytest.mark.parametrize("commit", ["agent"], indirect=True)
@pytest.mark.parametrize("error_class", [ModelProviderError, ModelAuthenticationError])
def test_thrown_provider_error_on_commit_reports_each_decided_call(commit, error_class):
    # A provider error agno raises instead of returning as an ERROR run.
    runner = Resumer(exception=error_class(RAW_ERROR, status_code=401))
    response = commit.post(runner, tools=decided_calls())
    assert_safe_error(response)
    assert response.json()["tools"] == OUTCOMES
    assert "paused" not in commit.cache
    assert commit.recorded[0].status == "error"


@pytest.mark.parametrize("commit", ["team"], indirect=True)
def test_failed_team_commit_reports_what_became_of_the_teams_own_calls(commit):
    # agno runs a team's own calls on the continued run's copies, so the outcomes are read from there.
    result = commit.output(run_id="paused", status=RunStatus.error, content=RAW_ERROR, tools=decided_calls())
    # The cached calls carry the decisions only; the results are on the continued run.
    cached = [
        ToolExecution(tool_call_id=call.tool_call_id, tool_name="update_task", confirmed=call.confirmed)
        for call in decided_calls()
    ]
    response = commit.post(Resumer(result=result), tools=cached)
    assert response.status_code == 502, response.text
    assert response.json()["tools"] == OUTCOMES


@pytest.mark.parametrize("commit", ["team"], indirect=True)
@pytest.mark.parametrize("error_class", [ModelProviderError, ModelAuthenticationError])
def test_thrown_provider_error_on_team_commit_reports_each_decided_call(commit, error_class):
    # Without a continued run, the team has only the decisions, even for calls that ran.
    runner = Resumer(exception=error_class(RAW_ERROR, status_code=401))
    cached = [
        ToolExecution(tool_call_id=call.tool_call_id, tool_name="update_task", confirmed=call.confirmed)
        for call in decided_calls()
    ]
    response = commit.post(runner, tools=cached)
    assert_safe_error(response)
    assert response.json()["tools"] == [
        {"tool_call_id": "ran", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "missing", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "no_return", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "empty", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "error_only", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "raised", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "card", "tool_name": "update_task", "outcome": "unknown"},
        {"tool_call_id": "declined", "tool_name": "update_task", "outcome": "declined"},
    ]
    assert "paused" not in commit.cache
    assert commit.recorded[0].status == "error"


def test_failed_chat_reports_no_calls(route):
    # Outcomes belong to a commit: a chat's failed run made no decided calls.
    result = route.output(run_id="r1", status=RunStatus.error, content=RAW_ERROR)
    response = route.post(Runner(result=result))
    assert response.status_code == 502, response.text
    assert "tools" not in response.json()
