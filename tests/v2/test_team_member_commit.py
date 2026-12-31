"""Team commits on a member agent's paused call (#279), through the routes on real agno.

The route builds a coordinate team (respond_directly) whose member holds an approval tool. The
models are scripted Claude clients, so nothing leaves the process.
"""

import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from agno.agent import Agent
from agno.exceptions import ModelProviderError
from agno.db.in_memory import InMemoryDb
from agno.team import Team
from agno.team.mode import TeamMode
from agno.tools import tool as agno_tool
from anthropic.types import (
    ContentBlockDeltaEvent,
    ContentBlockStopEvent,
    Message,
    MessageStopEvent,
    TextBlock,
    ToolUseBlock,
    Usage,
)
from fastapi.testclient import TestClient

from agents.claude_refusal import RefusalAwareClaude
from db.db_models import TeamAgentDB, TeamInfoDB
from tests.test_utils import create_test_client

DELEGATE = ToolUseBlock(
    type="tool_use", id="toolu_delegate", name="delegate_task_to_member", input={"member_id": "worker", "task": "go"}
)
DELETE_7 = ToolUseBlock(type="tool_use", id="toolu_delete_7", name="delete_budget", input={"budget_id": 7})
DELETE_8 = ToolUseBlock(type="tool_use", id="toolu_delete_8", name="delete_budget", input={"budget_id": 8})
LEADER_DELETE = ToolUseBlock(type="tool_use", id="toolu_leader_delete", name="delete_budget", input={"budget_id": 9})


class _Script:
    """One model's replies, in order: a tool call, or text once the list runs out."""

    def __init__(self, *tool_calls):
        self.tool_calls = list(tool_calls)
        self.requests = []

    def reply(self, **kwargs):
        self.requests.append(kwargs)
        if self.tool_calls:
            content, stop = [self.tool_calls.pop(0)], "tool_use"
        else:
            content, stop = [TextBlock(type="text", text="done")], "end_turn"
        return Message(
            id=f"m{len(self.requests)}",
            type="message",
            role="assistant",
            model="claude-sonnet-5-5",
            content=content,
            stop_reason=stop,
            stop_sequence=None,
            usage=Usage(input_tokens=5, output_tokens=5),
        )

    def model(self):
        async def create(**kwargs):
            return self.reply(**kwargs)

        @asynccontextmanager
        async def stream(**kwargs):
            message = self.reply(**kwargs)

            async def events():
                for index, block in enumerate(message.content):
                    if block.type == "tool_use":
                        yield ContentBlockStopEvent(type="content_block_stop", index=index, content_block=block)
                    else:
                        delta = {"type": "text_delta", "text": block.text}
                        yield ContentBlockDeltaEvent(type="content_block_delta", index=index, delta=delta)
                yield MessageStopEvent(type="message_stop", message=message)

            yield events()

        model = RefusalAwareClaude(id="claude-sonnet-5-5", api_key="offline-test")
        model.get_async_client = lambda: SimpleNamespace(messages=SimpleNamespace(create=create, stream=stream))
        return model


class _FailingScript(_Script):
    """A _Script whose model call number `fail_at` (from 1) fails with a provider error."""

    def __init__(self, *tool_calls, fail_at):
        super().__init__(*tool_calls)
        self.fail_at = fail_at

    def reply(self, **kwargs):
        if len(self.requests) + 1 == self.fail_at:
            self.requests.append(kwargs)
            raise ModelProviderError("provider down", status_code=503)
        return super().reply(**kwargs)


class TeamMemberCommitTest(unittest.TestCase):
    def setUp(self):
        from api.routes.v2_router import get_v2_router

        _, app = create_test_client()
        app.include_router(get_v2_router())
        self.client = TestClient(app)
        self.deleted = []
        self.db = InMemoryDb()

        @agno_tool(requires_confirmation=True)
        def delete_budget(budget_id: int) -> str:
            """Delete a budget."""
            self.deleted.append(budget_id)
            return "deleted"

        self.delete_budget = delete_budget
        self.leader_tools = []
        patches = [
            patch("api.routes.v2.teams.get_team_info", return_value=TeamInfoDB(id="t1", name="Team")),
            patch(
                "api.routes.v2.teams.get_team_agents",
                return_value=[TeamAgentDB(team_id="t1", agent_id="worker", order_index=0)],
            ),
            patch("api.routes.v2.teams.get_agent", side_effect=self._member),
            patch("api.routes.v2.teams.create_team", side_effect=self._team),
            patch("api.routes.v2.teams.get_db_url", return_value="postgresql://test"),
            patch("api.routes.v2.teams.record_usage", new_callable=AsyncMock, return_value=None),
            patch.dict("api.routes.v2.teams._team_run_cache", {}, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def script(self, leader, worker):
        self.leader, self.worker = leader, worker

    def _member(self, **kwargs):
        return Agent(
            id="worker",
            name="Worker",
            model=self.worker.model(),
            tools=[self.delete_budget],
            db=self.db,
            telemetry=False,
        )

    def _team(self, team_id, user_id, session_id, members, **kwargs):
        # The settings of create_team that shape a pause and its continue.
        return Team(
            id=team_id,
            name="Team",
            user_id=user_id,
            session_id=session_id,
            members=members,
            mode=TeamMode.coordinate,
            model=self.leader.model(),
            tools=self.leader_tools,
            respond_directly=True,
            store_history_messages=True,
            db=self.db,
            telemetry=False,
        )

    def chat(self, stream=False):
        response = self.client.post("/v2/teams/t1/runs", json={"message": "delete budget 7", "stream": stream})
        self.assertEqual(response.status_code, 200, response.text)
        if not stream:
            return response.json()["run_id"]
        events = [json.loads(frame.split("data: ", 1)[1]) for frame in response.text.strip().split("\n\n")]
        return next(event["run_id"] for event in events if event.get("event") == "TeamRunPaused")

    def commit(self, run_id, *decisions):
        return self.client.post(
            "/v2/teams/t1/runs/commit", json={"run_id": run_id, "updated_tools": list(decisions), "stream": False}
        )

    def test_a_json_pause_lists_the_members_call(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))

        response = self.client.post("/v2/teams/t1/runs", json={"message": "delete budget 7", "stream": False})

        data = response.json()
        self.assertEqual(data["status"], "PAUSED")
        member_call = [tool for tool in data["tools"] if tool["tool_call_id"] == "toolu_delete_7"]
        self.assertEqual(
            [{"tool_name": "delete_budget", "requires_confirmation": True, "tool_args": {"budget_id": 7}}],
            [{key: tool[key] for key in ("tool_name", "requires_confirmation", "tool_args")} for tool in member_call],
        )

    def test_an_approved_member_call_runs(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7])

    def test_an_approved_member_call_from_a_streamed_pause_runs(self):
        # The issue's repro: the pause streamed, the commit posted with the team run's id.
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat(stream=True)

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7])

    def test_a_declined_member_call_is_reported_to_the_member_without_running(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": False})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.deleted, [])
        results = [
            block
            for message in self.worker.requests[-1]["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]
        self.assertEqual(["toolu_delete_7"], [block["tool_use_id"] for block in results])
        self.assertIn("rejected", str(results[0]["content"]).lower())

    def test_a_decision_on_a_call_the_run_isnt_waiting_on_is_refused_before_anything_runs(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        from api.routes.v2.teams import _team_run_cache

        cached = _team_run_cache[run_id]

        response = self.commit(
            run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True}, {"tool_call_id": "nope", "confirmed": True}
        )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("nope", response.json()["detail"])
        self.assertEqual(self.deleted, [])
        self.assertIs(_team_run_cache[run_id], cached)
        self.assertEqual(len(self.worker.requests), 1)

    def test_a_decision_without_a_call_id_is_refused(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"confirmed": True})

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.deleted, [])

    def test_a_commit_shaped_like_the_team_clis_runs_the_approved_member_call(self):
        # cli/team_cli.py sends back the pause's whole `tools` list, the team's delegation call
        # included, with `confirmed` set only on the calls the user decided.
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        pause = self.client.post("/v2/teams/t1/runs", json={"message": "delete budget 7", "stream": False}).json()
        tools = [dict(tool) for tool in pause["tools"]]
        self.assertIn("toolu_delegate", [tool["tool_call_id"] for tool in tools])
        member_call = next(tool for tool in tools if tool["tool_call_id"] == "toolu_delete_7")
        member_call["confirmed"] = True
        member_call["confirmation_note"] = "delete-budget"

        response = self.commit(pause["run_id"], *tools)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7])

    def test_an_undecided_entry_for_a_call_the_run_isnt_waiting_on_is_ignored(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(
            run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True}, {"tool_call_id": "nope", "tool_args": {}}
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.deleted, [7])

    def test_an_unknown_call_declined_alongside_undecided_entries_is_refused(self):
        # Only entries without `confirmed` are skipped: a decline (`confirmed: false`) still counts.
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delegate"}, {"tool_call_id": "nope", "confirmed": False})

        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("nope", response.json()["detail"])
        self.assertNotIn("toolu_delegate", response.json()["detail"])
        self.assertEqual(len(self.worker.requests), 1)

    def test_an_approved_member_tool_that_returns_nothing_completes(self):
        @agno_tool(requires_confirmation=True)
        def delete_budget(budget_id: int) -> None:
            """Delete a budget."""
            self.deleted.append(budget_id)

        self.delete_budget = delete_budget
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7])

    def test_a_member_continue_that_raises_fails_the_commit(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        error = RuntimeError("member store down")
        with (
            patch.object(Agent, "acontinue_run", side_effect=error),
            patch.object(Agent, "continue_run", side_effect=error),
        ):
            response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["status"], "error")
        self.assertEqual(response.json()["error_code"], "member_continue_error")
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "failed"}],
            response.json()["tools"],
        )
        self.assertEqual(self.deleted, [])

    def test_a_member_call_returned_without_its_decision_still_lists_the_failed_approval(self):
        from agno.models.response import ToolExecution

        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        call = ToolExecution(tool_call_id="toolu_delete_7", tool_name="delete_budget")
        member = SimpleNamespace(tools=[call])
        run = SimpleNamespace(status="completed", tools=[], member_responses=[member], content="")
        with patch.object(Team, "acontinue_run", new_callable=AsyncMock, return_value=run):
            response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "failed"}],
            response.json()["tools"],
        )

    def test_member_model_failure_after_approval(self):
        self._check_member_model_failure(stream=False)

    def test_member_model_failure_after_approval_from_a_streamed_pause(self):
        self._check_member_model_failure(stream=True)

    def _check_member_model_failure(self, stream):
        self.script(_Script(DELEGATE), _FailingScript(DELETE_7, fail_at=2))
        run_id = self.chat(stream=stream)
        approval = {"tool_call_id": "toolu_delete_7", "confirmed": True}

        response = self.commit(run_id, approval)

        self.assertEqual(self.deleted, [7])
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["error_code"], "model_provider_error")
        self.assertNotIn("provider down", response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "ran"}],
            response.json()["tools"],
        )
        self.assertEqual(self.commit(run_id, approval).status_code, 410)
        self.assertEqual(self.deleted, [7])

    def test_an_error_from_an_unrelated_member_does_not_fail_the_commit(self):
        from agno.models.response import ToolExecution

        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        approved = ToolExecution(tool_call_id="toolu_delete_7", result="deleted")
        other = ToolExecution(tool_call_id="other", result="done")
        members = [
            SimpleNamespace(status="error", tools=[other]),
            SimpleNamespace(status="completed", tools=[approved]),
        ]
        run = SimpleNamespace(status="completed", tools=[], member_responses=members, content="done")
        with patch.object(Team, "acontinue_run", new_callable=AsyncMock, return_value=run):
            response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")

    def test_a_failed_commit_lists_an_approved_member_call_that_ran(self):
        # The leader's model fails after the member's approved call ran (#282).
        self.script(_FailingScript(DELEGATE, fail_at=2), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "ran"}],
            response.json()["tools"],
        )
        self.assertEqual(self.deleted, [7])

    def test_a_failed_commit_lists_a_declined_member_call(self):
        self.script(_FailingScript(DELEGATE, fail_at=2), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": False})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "declined"}],
            response.json()["tools"],
        )

    def test_a_failed_commit_lists_a_member_call_whose_tool_raised(self):
        def broken(budget_id: int) -> str:
            raise RuntimeError("store down")

        self.delete_budget.entrypoint = broken
        self.script(_FailingScript(DELEGATE, fail_at=2), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_delete_7", "tool_name": "delete_budget", "outcome": "failed"}],
            response.json()["tools"],
        )

    def test_failure_before_an_approved_tool_runs_reports_unknown(self):
        self.leader_tools = [self.delete_budget]
        self.script(_Script(LEADER_DELETE), _Script())
        run_id = self.chat()

        with patch("agno.team._run._aget_continue_run_messages", side_effect=RuntimeError("offline")):
            response = self.commit(run_id, {"tool_call_id": "toolu_leader_delete", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(self.deleted, [])
        self.assertEqual(
            [{"tool_call_id": "toolu_leader_delete", "tool_name": "delete_budget", "outcome": "unknown"}],
            response.json()["tools"],
        )

    def test_a_failed_commit_lists_an_approved_call_of_the_leaders_own_once(self):
        # The team's own call is in both the run's tools and its requirements.
        self.leader_tools = [self.delete_budget]
        self.script(_FailingScript(LEADER_DELETE, fail_at=2), _Script())
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_leader_delete", "confirmed": True})

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            [{"tool_call_id": "toolu_leader_delete", "tool_name": "delete_budget", "outcome": "ran"}],
            response.json()["tools"],
        )
        self.assertEqual(self.deleted, [9])

    def test_a_member_pausing_again_is_answered_paused_with_its_new_call(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7, DELETE_8))
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data["status"], "PAUSED")
        self.assertEqual(data["run_id"], run_id)
        self.assertIn("toolu_delete_8", [tool["tool_call_id"] for tool in data["tools"]])
        self.assertEqual(self.deleted, [7])

    def test_the_second_pause_can_be_committed(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7, DELETE_8))
        run_id = self.chat()
        self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_8", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7, 8])

    def test_a_commit_that_decides_nothing_is_answered_paused(self):
        # Before #279 this answered `completed` with the call still waiting.
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()

        response = self.commit(run_id)

        self.assertEqual(response.json()["status"], "PAUSED")
        self.assertEqual(self.deleted, [])

    def test_an_approved_call_of_the_leaders_own_runs(self):
        # The team's own approval tools are decided as before.
        self.leader_tools = [self.delete_budget]
        self.script(_Script(LEADER_DELETE), _Script())
        run_id = self.chat()

        response = self.commit(run_id, {"tool_call_id": "toolu_leader_delete", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [9])

    def test_a_decline_after_a_commit_failed_before_continuing_is_applied(self):
        # The failed commit's approval must not stick to the cached run.
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        with patch("api.routes.v2.teams.get_team_agents", return_value=[]):
            failed = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})
        self.assertEqual(failed.status_code, 400, failed.text)

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": False})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [])

    def test_a_commit_that_decides_nothing_after_a_failed_approval_doesnt_run_the_call(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        with patch("api.routes.v2.teams.get_team_agents", return_value=[]):
            self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        response = self.commit(run_id)

        self.assertEqual(response.json()["status"], "PAUSED")
        self.assertEqual(self.deleted, [])

    def test_a_commit_that_decides_nothing_after_a_failed_approval_of_the_leaders_own_call_doesnt_run_it(self):
        # The team's own call is in both its tools and its requirements; neither may keep the approval.
        self.leader_tools = [self.delete_budget]
        self.script(_Script(LEADER_DELETE), _Script())
        run_id = self.chat()
        with patch("api.routes.v2.teams.get_team_agents", return_value=[]):
            self.commit(run_id, {"tool_call_id": "toolu_leader_delete", "confirmed": True})

        response = self.commit(run_id)

        self.assertEqual(response.json()["status"], "PAUSED")
        self.assertEqual(self.deleted, [])

    def test_an_approval_retried_after_the_continue_raised_runs(self):
        self.script(_Script(DELEGATE), _Script(DELETE_7))
        run_id = self.chat()
        with patch.object(Team, "acontinue_run", side_effect=RuntimeError("store down")):
            failed = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})
        self.assertEqual(failed.status_code, 500, failed.text)

        response = self.commit(run_id, {"tool_call_id": "toolu_delete_7", "confirmed": True})

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "completed")
        self.assertEqual(self.deleted, [7])


if __name__ == "__main__":
    unittest.main()
