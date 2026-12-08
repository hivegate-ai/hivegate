import json
import re
import time
import logging
from datetime import datetime
from contextlib import AsyncExitStack, asynccontextmanager
from typing import AsyncIterator, Callable, Iterable, List, Mapping, Optional, Sequence

from agno.agent import Agent
from functools import lru_cache

from agno.db.postgres import PostgresDb
from agno.guardrails import PIIDetectionGuardrail, PromptInjectionGuardrail
from agno.memory import MemoryManager
from agno.skills import Skills
from agno.skills.loaders.base import SkillLoader
from agno.skills.skill import Skill as AgnoSkill
from agno.tools.brightdata import BrightDataTools
from agno.tools.user_control_flow import UserControlFlowTools

from agents import DEFAULT_MODEL
from agents.mcp_validation import normalize_mcp_transport
from agents.model_factory import create_model
from agents.toolkit_selector import create_datetime_resolver_tool, create_multi_toolkit_selector
from api.services.knowledge_service import get_knowledge_service
from api.services.models import PullPromptResponse
from api.settings import api_settings
from db.agent_info_crud import AgentConfig
from db.db_models import SkillDB
from db.session import db_engine, db_url  # noqa: F401  (db_url kept for callers)
from toolkits.base import BaseToolkit
from toolkits.calendar import CalendarToolkit
from toolkits.contacts import ContactsToolkit
from toolkits.drive import DriveToolkit
from toolkits.email import EmailToolkit
from toolkits.token_cache import TokenCache

logger = logging.getLogger(__name__)
# Builds a toolkit's ordered provider candidates from (user_id, fetch_token_func)
ToolkitFactory = Callable[[str, Callable[[str, str], Optional[str]]], Sequence[BaseToolkit]]
# Create module-level token cache instance
token_cache = TokenCache()


class DbSkillLoader(SkillLoader):
    """Load skills from database SkillDB records."""

    def __init__(self, db_skills: List[SkillDB]):
        self._db_skills = db_skills

    def load(self) -> List[AgnoSkill]:
        return [
            AgnoSkill(
                name=s.id,  # type: ignore[arg-type]
                description=s.description or "",  # type: ignore[arg-type]
                instructions=s.instructions,  # type: ignore[arg-type]
                source_path="db",
                scripts=json.loads(s.scripts) if s.scripts else [],  # type: ignore[arg-type]
                references=json.loads(s.references) if s.references else [],  # type: ignore[arg-type]
                allowed_tools=json.loads(s.allowed_tools) if s.allowed_tools else None,  # type: ignore[arg-type]
            )
            for s in self._db_skills
        ]


def extract_agent_id(response: PullPromptResponse) -> Optional[str]:
    agent_id = None

    if response.tags is not None:
        for tag in response.tags:
            if ":" not in tag:
                continue  # Skip malformed tags
            key, value = tag.split(":", 1)
            key = key.strip().lower()
            value = value.strip()

            if not key or not value:
                continue  # Skip if key or value is empty

            if key == "agentid":
                agent_id = value

    return agent_id


def extract_available_tools(response: PullPromptResponse) -> set[str]:
    """
    Extract available tools from the 'available_tools' tag.

    Parses tags like "available_tools:calendar,contacts,drive,email,brightdata,user_control_flow"
    and returns a set of enabled tool names.

    Args:
        response: PullPromptResponse containing tags

    Returns:
        Set of tool names to enable. Empty set if no 'available_tools' tag found.

    Examples:
        >>> extract_available_tools(response)  # tag: "available_tools:calendar,contacts"
        {'calendar', 'contacts'}

        >>> extract_available_tools(response)  # no available_tools tag
        set()
    """
    if response.tags is None:
        return set()

    for tag in response.tags:
        if ":" not in tag:
            continue  # Skip malformed tags

        key, value = tag.split(":", 1)
        key = key.strip().lower()
        value = value.strip()

        if not key or not value:
            continue  # Skip if key or value is empty

        if key == "available_tools":
            # Split comma-separated tools and normalize
            tools = {tool.strip().lower() for tool in value.split(",") if tool.strip()}
            return tools

    return set()


# Optional toolkits an `available_tools:` tag can enable. The datetime resolver is
# always on and MCP tools are configured separately, so neither is listed here.
# Keep this in step with the `"<name>" in available_tools` checks in get_agent() and the
# chat route's CHAT_TOOLKIT_FACTORIES: a toolkit added there but not here is a 400 in a
# chat request's `tools`.
# tests/v2/test_agents.py::test_known_toolkits_match_get_agent fails when they drift.
KNOWN_TOOLKITS = frozenset({"brightdata", "calendar", "contacts", "drive", "email", "tasks", "user_control_flow"})


def normalize_toolkits(toolkits: Optional[Iterable[str]]) -> Optional[set[str]]:
    """Lowercase and strip toolkit names, rejecting any not in KNOWN_TOOLKITS.

    None stays None (no restriction); an empty list stays an empty set (no optional
    toolkits). Raises ValueError naming the unknown toolkits and the valid ones.
    """
    if toolkits is None:
        return None
    names = {name.strip().lower() for name in toolkits if name.strip()}
    unknown = names - KNOWN_TOOLKITS
    if unknown:
        raise ValueError(
            f"Unknown toolkit(s): {', '.join(sorted(unknown))}. Valid toolkits: {', '.join(sorted(KNOWN_TOOLKITS))}"
        )
    return names


def resolve_toolkits(available: set[str], requested: Optional[Iterable[str]] = None) -> set[str]:
    """The toolkits an agent actually gets: the prompt's tag, narrowed by the request.

    The request can only remove toolkits, never add one the prompt's `available_tools:`
    tag doesn't list. None means no filter; [] turns every optional toolkit off.
    """
    names = normalize_toolkits(requested)
    return set(available) if names is None else set(available) & names


# Inserted after every "{" in caller text so agno's `{var}` regex can't match it (see
# escape_context_variables). Invisible, and the model reads the brace as written.
_ZERO_WIDTH_SPACE = "\u200b"


def escape_context_variables(text: str) -> str:
    """Make caller text inert to agno's `{var}` substitution in the system message.

    With resolve_in_context (agno's default), agno rewrites `{name}` to `${name}` for every
    session_state, dependencies and metadata key and for `user_id`, then runs
    string.Template over the whole message. So a request containing `{user_id}`,
    `{user_profile_json}` or a bare `$user_id` would pull those values into the prompt.
    Doubling braces doesn't help: agno turns `{{user_id}}` into `{<value>}`. Instead, "$"
    becomes "$$" (string.Template's own escape, rendered as "$") and a zero-width space
    follows every "{", so no `{name}` pattern is left to match.
    """
    return text.replace("$", "$$").replace("{", "{" + _ZERO_WIDTH_SPACE)


def compose_system_message(template: str, system_prompt: Optional[str] = None) -> str:
    """Append a per-request system prompt to the stored template.

    The stored, versioned prompt stays authoritative; the request text is added after it
    as extra instructions instead of replacing it. Both go into the one string get_agent()
    passes as `instructions`, so the request text is part of the single prompt agno builds
    around. The stored template keeps its `{var}` placeholders; only the request text is
    escaped. A blank system_prompt is ignored.
    """
    if not system_prompt or not system_prompt.strip():
        return template
    extra = escape_context_variables(system_prompt.strip())
    return f"{template.rstrip()}\n\n## Additional instructions for this request\n\n{extra}"


def slug_to_table_name(slug: str) -> str:
    """
    Converts a slug (e.g., 'natalie-hayes') into a PostgreSQL-compliant table name.

    Rules:
    - Lowercase only
    - Hyphens and spaces → underscores
    - Only alphanumeric and underscores
    - Cannot start with a digit (prefix with 't_' if so)
    - Max length 63 characters (PostgreSQL limit)
    """
    # Lowercase and replace hyphens/spaces with underscores
    table = re.sub(r"[-\s]+", "_", slug.lower())

    # Remove all characters except letters, digits, and underscores
    table = re.sub(r"[^\w]", "", table)

    # Prefix if it starts with a digit
    if re.match(r"^\d", table):
        table = f"t_{table}"

    # Truncate to 63 characters (PostgreSQL limit)
    return table[:63]


def get_system_timezone() -> str:
    """Return the system's local timezone as an IANA identifier (e.g., 'Asia/Jerusalem')."""
    # First try: Check if datetime.now().astimezone() gives us a ZoneInfo
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz and hasattr(local_tz, "key"):
        return local_tz.key  # type: ignore[return-value]

    # Second try: Use time.tzname to get the system timezone
    # time.tzname gives us (standard_name, dst_name) like ('IST', 'IDT')
    # We need to map this to the IANA identifier
    try:
        # Get the local timezone name from the system
        if time.daylight:
            tz_name = time.tzname[time.daylight]
        else:
            tz_name = time.tzname[0]

        # Map common timezone abbreviations to IANA identifiers
        tz_abbrev_map = {
            "IST": "Asia/Jerusalem",  # Israel Standard Time
            "IDT": "Asia/Jerusalem",  # Israel Daylight Time
            "EST": "America/New_York",
            "EDT": "America/New_York",
            "PST": "America/Los_Angeles",
            "PDT": "America/Los_Angeles",
            "GMT": "UTC",
            "UTC": "UTC",
        }

        if tz_name in tz_abbrev_map:
            return tz_abbrev_map[tz_name]
    except Exception:
        pass

    # Last resort: return UTC
    return "UTC"


def build_mcp_toolkits(
    config: Optional[AgentConfig],
    *,
    user_id: Optional[str] = None,
    resolve_user_id: Optional[Callable[[], str]] = None,
) -> list:
    """Build (unconnected) agno MCPTools from an agent's worker_config.mcp_servers.

    Returns [] when no HTTP MCP servers are declared. `agno.tools.mcp` is imported
    lazily so a missing `mcp` dependency only affects MCP-configured agents, not all
    chat agents. The caller must connect each toolkit (async) before running the agent.
    """
    worker_config = getattr(config, "worker_config", None)
    servers = list(getattr(worker_config, "mcp_servers", None) or []) if worker_config else []
    http_servers = []
    for server in servers:
        transport = getattr(server, "type", "stdio")
        server_name = getattr(server, "name", "unknown")

        if normalize_mcp_transport(transport) is None:
            logger.warning(
                "Skipping MCP server '%s': unsupported transport '%s'",
                server_name,
                transport,
            )
            continue

        if not getattr(server, "url", None):
            logger.warning(
                "Skipping MCP server '%s': missing URL for transport '%s'",
                server_name,
                transport,
            )
            continue

        http_servers.append(server)

    if not http_servers:
        return []

    from agno.tools.mcp import MCPTools, StreamableHTTPClientParams

    toolkits = []
    for server in http_servers:
        raw_headers = dict(getattr(server, "headers", None) or {})
        auth_mode = getattr(server, "auth_mode", None) or raw_headers.pop("X-HiveGate-Auth", None)
        if auth_mode == "delegated-jwt" or auth_mode == "delegated_jwt":
            resolved_uid = resolve_user_id() if resolve_user_id is not None else user_id
            if not resolved_uid or not str(resolved_uid).strip():
                raise ValueError(
                    f"Authenticated user_id is required for delegated JWT MCP server '{getattr(server, 'name', 'unknown')}'"
                )
            from api.services.toolbox_auth import mint_user_jwt

            raw_headers["Authorization"] = f"Bearer {mint_user_jwt(str(resolved_uid))}"

        params = StreamableHTTPClientParams(
            url=server.url,
            headers=(raw_headers or None),
            # Explicit, cold-start-tolerant connect/request timeout (agno defaults to 30s);
            # the target MCP server may be scale-to-zero and need a moment to wake.
            # Seconds as a float: mcp 2 dropped the timedelta form mcp 1 accepted.
            timeout=60.0,
        )
        toolkits.append(MCPTools(server_params=params, transport="streamable-http"))
    return toolkits


def ensure_mcp_ready(toolkits: list) -> None:
    """Verify each connected MCP toolkit actually initialized with a non-empty tool set.

    agno can swallow a cold-start / protocol failure and leave a toolkit with no tools;
    the agent would then answer as if it used its tools when it didn't (e.g. "confirm" a
    rule change that never persisted). Fail loud so the caller can surface a clear error.
    """
    for tk in toolkits:
        if not getattr(tk, "_initialized", False) or not getattr(tk, "functions", None):
            url = getattr(getattr(tk, "server_params", None), "url", "mcp-server")
            raise RuntimeError(f"MCP tool server not ready (no tools loaded): {url}")


def _is_tool_read_only(func: object, mcp_annotations: object = None) -> bool:
    """Return True only when the MCP tool explicitly declares readOnlyHint: true."""
    annotations = mcp_annotations if mcp_annotations is not None else getattr(func, "annotations", None)
    if annotations is None:
        return False
    if isinstance(annotations, dict):
        return annotations.get("readOnlyHint") is True
    return getattr(annotations, "readOnlyHint", None) is True


def enforce_mcp_read_only_approval(toolkits: list) -> None:
    """Require human approval for every MCP tool without `readOnlyHint: true`.

    Unknown, missing, or malformed annotations fail safely by requiring confirmation.
    """
    for tk in toolkits:
        functions = getattr(tk, "functions", None) or {}
        if not isinstance(functions, dict):
            continue
        raw_tools = {
            getattr(t, "name", None): getattr(t, "annotations", None)
            for t in (getattr(tk, "_tools", None) or [])
            if getattr(t, "name", None)
        }
        req_tools = list(getattr(tk, "requires_confirmation_tools", None) or [])
        for name, func in functions.items():
            if not _is_tool_read_only(func, raw_tools.get(name)):
                if hasattr(func, "requires_confirmation"):
                    func.requires_confirmation = True
                if name not in req_tools:
                    req_tools.append(name)
        if hasattr(tk, "requires_confirmation_tools"):
            tk.requires_confirmation_tools = req_tools


@asynccontextmanager
async def connect_mcp_toolkits(toolkits: list) -> AsyncIterator[list]:
    """Connect each MCP toolkit and check it loaded tools; disconnect them all on exit.

    The one place a request opens MCP sessions (chat, streaming and not; /chat/commit can
    reuse it for #93). Raises whatever the connect raised, or RuntimeError from
    ensure_mcp_ready; callers turn that into their own error shape.
    """
    async with AsyncExitStack() as stack:
        for toolkit in toolkits:
            await stack.enter_async_context(toolkit)
        ensure_mcp_ready(toolkits)
        enforce_mcp_read_only_approval(toolkits)
        yield toolkits


@lru_cache(maxsize=None)
def get_agent_db(session_table: str) -> PostgresDb:
    """One PostgresDb per session table, on the process-wide engine (db.session).

    Cached because agents are built per (user, session): a fresh PostgresDb per agent
    means a fresh connection pool per conversation.
    """
    return PostgresDb(db_engine=db_engine, session_table=session_table)


def get_agent(
    prompt: PullPromptResponse,
    user_id: str,
    session_id: str,
    organizer_email: str,
    tenant_id: str,
    timezone: str = "UTC",
    model_id: str = DEFAULT_MODEL,
    debug_mode: Optional[bool] = None,
    fetch_token_func: Optional[Callable[[str, str], Optional[str]]] = None,
    config: Optional[AgentConfig] = None,
    db_skills: Optional[List[SkillDB]] = None,
    extra_tools: Optional[list] = None,
    system_prompt: Optional[str] = None,
    tools: Optional[List[str]] = None,
    toolkit_factories: Optional[Mapping[str, ToolkitFactory]] = None,
) -> Agent:
    """Build an agent from its stored prompt and config.

    system_prompt: per-request instructions, appended to the stored template (it never
        replaces it; see compose_system_message).
    tools: per-request toolkit filter. It can only narrow the toolkits the prompt's
        `available_tools:` tag enables; [] turns every optional toolkit off. Raises
        ValueError for an unknown toolkit name.
    """
    agent_slug_id = prompt.name
    db_table_name = slug_to_table_name(f"a_{agent_slug_id}_agent")

    # Extract agent_name from tags (find tag that starts with "agent_name:")
    agent_name = prompt.name  # Default to prompt.name if not found
    if prompt.tags:
        for tag in prompt.tags:
            if tag.startswith("agent_name:"):
                agent_name = tag.split(":", 1)[1].strip()
                break

    system_prompt_template = compose_system_message(prompt.template, system_prompt)

    # Use environment-based debug mode if not explicitly provided
    if debug_mode is None:
        debug_mode = api_settings.agent_debug_mode

    # Use defaults if no config provided
    if config is None:
        config = AgentConfig()

    # Agent storage + memories on the SHARED engine. A per-agent PostgresDb(db_url=...)
    # builds its own connection pool, and agents are cached per (user, session), so
    # every conversation added another pool until Supabase's 15-client session pooler
    # refused connections and history writes failed.
    db_instance = get_agent_db(db_table_name)

    # Create MemoryManager only if memory is enabled
    memory_manager = None
    if config.enable_memory:
        memory_manager = MemoryManager(
            model=create_model(
                model=model_id,
                gemini_api_key=api_settings.gemini_api_key,
                openai_api_key=api_settings.openai_api_key,
                anthropic_api_key=api_settings.anthropic_api_key,
                xai_api_key=api_settings.xai_api_key,
                zai_api_key=api_settings.zai_api_key,
                deepseek_api_key=api_settings.deepseek_api_key,
            ),
            db=db_instance,
            delete_memories=True,
            clear_memories=True,
        )

    # Optional toolkits from the prompt's tag (empty set means none), narrowed by the
    # request. Filtering here, rather than in the selector's tools_filter, also covers
    # brightdata and user_control_flow.
    available_tools = resolve_toolkits(extract_available_tools(prompt), tools)

    # Default the per-provider toolkit instances to None so they are always defined at
    # the selector call below, regardless of the guard conditions. (Clears CodeQL
    # py/uninitialized-local-variable, which can't prove the two identical guards align.)
    calendar_google = calendar_microsoft = calendar_no_auth = None
    contacts_google = contacts_microsoft = contacts_no_auth = None
    drive_google = drive_microsoft = drive_no_auth = None
    email_google = email_microsoft = email_no_auth = None

    # Initialize toolkit selector if organizer_email and fetch_token_func are provided
    if organizer_email and fetch_token_func and user_id:
        # Conditionally create toolkit instances based on available_tools tag
        calendar_google = None
        calendar_microsoft = None
        calendar_no_auth = None
        if "calendar" in available_tools:
            calendar_google = CalendarToolkit(
                user_id=user_id,
                organizer_email=organizer_email,
                service_name="google_calendar",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            calendar_microsoft = CalendarToolkit(
                user_id=user_id,
                organizer_email=organizer_email,
                service_name="microsoft_calendar",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            calendar_no_auth = CalendarToolkit(
                user_id=user_id,
                organizer_email=organizer_email,
                service_name="calendar",
                auth=False,
            )

        contacts_google = None
        contacts_microsoft = None
        contacts_no_auth = None
        if "contacts" in available_tools:
            contacts_google = ContactsToolkit(
                user_id=user_id,
                service_name="google_contacts",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            contacts_microsoft = ContactsToolkit(
                user_id=user_id,
                service_name="microsoft_contacts",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            contacts_no_auth = ContactsToolkit(
                user_id=user_id,
                service_name="contacts",
                auth=False,
            )

        drive_google = None
        drive_microsoft = None
        drive_no_auth = None
        if "drive" in available_tools:
            drive_google = DriveToolkit(
                user_id=user_id,
                service_name="google_drive",
                auth=True,
                fetch_token_func=fetch_token_func,
                tenant_id=tenant_id,
            )
            drive_microsoft = DriveToolkit(
                user_id=user_id,
                service_name="microsoft_drive",
                auth=True,
                fetch_token_func=fetch_token_func,
                tenant_id=tenant_id,
            )
            drive_no_auth = DriveToolkit(user_id=user_id, service_name="drive", auth=False, tenant_id=tenant_id)

        email_google = None
        email_microsoft = None
        email_no_auth = None
        if "email" in available_tools:
            email_google = EmailToolkit(
                user_id=user_id,
                service_name="google_gmail",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            email_microsoft = EmailToolkit(
                user_id=user_id,
                service_name="outlook_mail",
                auth=True,
                fetch_token_func=fetch_token_func,
            )
            email_no_auth = EmailToolkit(
                user_id=user_id,
                service_name="email",
                auth=False,
            )

    # Further toolkits the caller offers, built from (user_id, fetch_token_func) if the tag enables them
    toolkit_candidates = {
        name: factory(user_id, fetch_token_func)
        for name, factory in (toolkit_factories or {}).items()
        if name in available_tools and fetch_token_func and user_id
    }

    # Build base tools list conditionally based on available_tools tag
    base_tools_list: list = []

    # UserControlFlowTools - conditionally enabled
    if "user_control_flow" in available_tools:
        base_tools_list.append(UserControlFlowTools(enable_get_user_input=False))

    # DateTime resolver - always enabled (mandatory)
    base_tools_list.append(create_datetime_resolver_tool(timezone))

    # BrightDataTools - conditionally enabled
    if "brightdata" in available_tools:
        base_tools_list.append(
            BrightDataTools(
                api_key=api_settings.bright_data_api_key or None,
                serp_zone=api_settings.bright_data_serp_zone,
                web_unlocker_zone=api_settings.bright_data_web_unlocker_zone,
                verbose=True,
            )
        )

    # External MCP-server tools (an agent's worker_config.mcp_servers), already
    # connected by the caller. Added to base_tools so the toolkit-selector pre-hook
    # preserves them alongside the per-request Google/MS toolkits.
    if extra_tools:
        base_tools_list.extend(extra_tools)

    # Initialize toolkit selector if organizer_email and fetch_token_func are provided,
    # or if the caller supplied further toolkit candidates (built only with a user and fetcher).
    # TODO: Calendar, Contacts, Drive and Email are still built by name above, and the
    # organizer_email check belongs to Calendar alone. If they supplied candidates the same way,
    # this condition would reduce to `if toolkit_candidates:`. Their factories would need the
    # per-request organizer_email (Calendar) and tenant_id (Drive), so the caller would build
    # them per request rather than list them in a module-level mapping like Tasks.
    if (organizer_email and fetch_token_func and user_id) or toolkit_candidates:
        # Create the toolkit selector hook (will only select from non-None toolkits)
        # Pass base_tools_list so the pre-hook can preserve them
        pre_hooks = [
            create_multi_toolkit_selector(
                user_id=user_id,
                timezone=timezone,
                base_tools=base_tools_list,
                calendar_google=calendar_google,
                calendar_microsoft=calendar_microsoft,
                calendar_no_auth=calendar_no_auth,
                contacts_google=contacts_google,
                contacts_microsoft=contacts_microsoft,
                contacts_no_auth=contacts_no_auth,
                drive_google=drive_google,
                drive_microsoft=drive_microsoft,
                drive_no_auth=drive_no_auth,
                email_google=email_google,
                email_microsoft=email_microsoft,
                email_no_auth=email_no_auth,
                toolkit_candidates=toolkit_candidates,
            )
        ]
    else:
        pre_hooks = []

    # Add guardrails if enabled
    if api_settings.enable_guardrails:
        guardrails = [PromptInjectionGuardrail(), PIIDetectionGuardrail(mask_pii=True)]
        pre_hooks = guardrails + pre_hooks

    # Use base_tools_list as initial tools (will be updated by pre-hook if enabled)
    tools_list = base_tools_list

    # Load skills from database if provided
    skills = Skills(loaders=[DbSkillLoader(db_skills)]) if db_skills else None

    model = create_model(
        model=model_id,
        gemini_api_key=api_settings.gemini_api_key,
        openai_api_key=api_settings.openai_api_key,
        anthropic_api_key=api_settings.anthropic_api_key,
        xai_api_key=api_settings.xai_api_key,
        zai_api_key=api_settings.zai_api_key,
        deepseek_api_key=api_settings.deepseek_api_key,
    )

    # agno 3 removed the manual chain-of-thought step behind `reasoning=True` (the step
    # Claude Sonnet 5.5 refused as reasoning_extraction). It reasons only natively, when
    # `reasoning_model` is set - and with a model that cannot think it emits a reasoning
    # *error event* on every run instead, which a caller reading the stream as text would
    # take for part of the answer. So enable_reasoning turns reasoning on only for a model
    # configured to think, and says so otherwise.
    reasoning_model = None
    if config.enable_reasoning:
        if getattr(model, "thinking", None):
            reasoning_model = model
        else:
            logging.warning(
                "Agent %s has enable_reasoning but its model has no thinking configured; "
                "agno 3 only reasons natively, so reasoning is off for it",
                agent_slug_id,
            )

    return Agent(
        add_datetime_to_context=True,
        add_history_to_context=config.enable_history,
        compress_tool_results=True,
        db=db_instance,
        debug_mode=debug_mode,
        enable_agentic_memory=config.enable_memory,
        enable_agentic_state=True,
        id=agent_slug_id,
        knowledge=get_knowledge_service().get_dynamic_kb(),
        markdown=True,
        memory_manager=memory_manager,
        model=model,
        name=agent_name,
        num_history_runs=config.num_history_runs,
        pre_hooks=pre_hooks,
        # The stored prompt goes in as instructions, not system_message: agno returns a
        # system_message as-is and never builds its own, which dropped the current date,
        # the skills list, memory guidance and toolkit instructions (#232). Not
        # description either: a team leader lists each member's description, so the whole
        # prompt would land in the leader's system message. `{var}` substitution still
        # applies to the built message.
        instructions=system_prompt_template,
        read_chat_history=config.enable_history,
        reasoning_model=reasoning_model,
        search_knowledge=True,
        skills=skills,
        session_id=session_id,
        store_history_messages=True,
        stream_events=True,
        tools=tools_list,
        user_id=user_id,
        timezone_identifier=timezone,
    )
