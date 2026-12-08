import asyncio
import copy
import json
import logging
import os
import re
import time
import uuid
import zlib
from contextlib import AsyncExitStack, aclosing
from threading import Lock
from typing import Annotated, Any, AsyncGenerator, Dict, List, Optional, cast

from agno.agent import Agent
from agno.db.base import SessionType
from agno.exceptions import ModelAuthenticationError, ModelProviderError
from agno.media import Image

# agno.models.metrics.Metrics was only a backward-compat alias of RunMetrics, and
# agno 3 removed it. RunMetrics lives in agno.metrics from 2.6 through 3.x.
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from google import genai
from google.genai.types import File
from pydantic import AfterValidator, BaseModel, Field
from sqlalchemy.orm import Session

from agents import DEFAULT_MODEL, Model
from agents.hitl import CachedRun, ChatContext, approved_targets, requirements_for, unavailable_targets
from agents.mcp_validation import SUPPORTED_MCP_TRANSPORTS, mcp_url_problem, normalize_mcp_transport
from agents.agent import build_mcp_toolkits, connect_mcp_toolkits, get_agent_db
from agents.agent import get_agent as get_agent_impl
from agents.agent import normalize_toolkits, slug_to_table_name
from agents.gemini_api import gemini_http_options
from agents.model_factory import ProviderNotConfiguredError
from agents.model_resolver import resolve_model_id
from agents.v2_selector import _get_prompt_from_local_storage
from api.provider_errors import error_payload, failed_run_response, run_error_event
from api.services import usage as usage_service
from api.services.access_token import fetch_access_token, has_access_tokens_batch  # noqa: F401
from api.services.auth import get_api_key
from api.services.token_security import TokenSecurityError
from api.services.models import PullPromptResponse
from api.services.prompts_client import prompts_client
from api.routes.v2.mcp_servers import ENCRYPTION_NOT_CONFIGURED, SERVER_ID_PATTERN
from api.settings import api_settings
from cache.prompts_cache import is_cache_initialized
from prompts.storage import get_prompt_storage
from db.agent_info_crud import (
    AgentConfig,
    agent_info_exists,
    create_agent_info,
    get_agent_config,
    get_agent_info,
    get_agent_tags,
    get_agents_by_ids,
    get_all_agent_info,
    parse_agent_config,
    soft_delete_agent_info,
    update_agent_info,
)
from db.db_models import ApiKeyDB
from db.mcp_server_crud import UnknownMCPServersError, get_mcp_servers_by_ids, mcp_server_configs_for_chat
from db.session import get_db
from db.user_token_crud import has_user_tokens_batch
from supervisor.models import WorkerConfig
from toolkits.tasks import TasksToolkit

# Agent caching infrastructure
_agent_cache: Dict[str, Agent] = {}
_cache_lock = Lock()
_run_cache: Dict[str, CachedRun] = {}

# Toolkit execution cache for confirmation flow
_toolkit_execution_cache: Dict[str, Dict[str, Any]] = {}
_toolkit_execution_lock = Lock()

# Toolkits offered only by cached native chat, whose approval pause and commit gate their writes.
# TODO: move this to a toolkit registry once a second toolkit registers here.
# Keyed by available_tools name; each factory returns the toolkit's ordered provider candidates.
CHAT_TOOLKIT_FACTORIES = {"tasks": TasksToolkit.provider_candidates}


class AgnoJSONEncoder(json.JSONEncoder):
    """Custom JSON encoder for Agno media objects and other non-serializable types."""

    def default(self, obj: Any) -> Any:
        # Handle agno.media.File objects
        if hasattr(obj, "__class__") and obj.__class__.__name__ == "File":
            return {
                "_type": "File",
                "mime_type": getattr(obj, "mime_type", None),
                "size": len(getattr(obj, "content", b"")) if hasattr(obj, "content") else None,
            }
        # Handle agno.media.Image objects
        if hasattr(obj, "__class__") and obj.__class__.__name__ == "Image":
            return {
                "_type": "Image",
                "mime_type": getattr(obj, "mime_type", None),
                "size": len(getattr(obj, "content", b"")) if hasattr(obj, "content") else None,
            }
        # Handle bytes
        if isinstance(obj, bytes):
            return f"<bytes:{len(obj)}>"
        # Let the base class raise TypeError for other types
        return super().default(obj)


def _event_to_dict(ev: Any) -> Dict[str, Any]:
    """Convert event to dictionary for SSE streaming."""
    if hasattr(ev, "to_dict"):
        return copy.deepcopy(ev.to_dict())
    return {"error": "Could not serialize event"}


def _format_sse_event(event_type: str, data: Dict[str, Any]) -> str:
    """Format data as Server-Sent Event."""
    json_data = json.dumps(data, cls=AgnoJSONEncoder)
    return f"event: {event_type}\ndata: {json_data}\n\n"


def _process_tools_in_event(event_data: Dict[str, Any]) -> None:
    """
    Process tools in event data, converting them to dict format with parsed results.

    Modifies event_data in place, converting "tools" or "tool" to standardized "tools" array.

    Args:
        event_data: Event data dictionary (deep copied from chunk)
    """
    # Convert tools to dict format and add to event data
    # Work with event_data (deep copy) to avoid mutating the original chunk
    if "tools" in event_data and event_data["tools"]:
        # Tools already in event_data, process them
        tools_data = event_data["tools"] if isinstance(event_data["tools"], list) else [event_data["tools"]]
        tools_dict = []
        for tool_data in tools_data:
            if isinstance(tool_data, dict):
                # Already a dict, parse result if present
                if "result" in tool_data:
                    tool_data["result"] = _parse_result(tool_data["result"])
                tools_dict.append(tool_data)
            else:
                # Convert tool object to dict
                tool_dict = {
                    "tool_call_id": getattr(tool_data, "tool_call_id", None),
                    "tool_name": getattr(tool_data, "tool_name", None),
                    "requires_confirmation": getattr(tool_data, "requires_confirmation", False),
                    "tool_args": getattr(tool_data, "tool_args", None),
                    "result": _parse_result(getattr(tool_data, "result", None)),
                }
                tools_dict.append(tool_dict)
        event_data["tools"] = tools_dict
    elif "tool" in event_data and event_data["tool"]:
        # Single tool in event_data, convert to tools array
        tool_data = event_data.pop("tool")  # Remove "tool" key
        if isinstance(tool_data, dict):
            # Already a dict, parse result if present
            if "result" in tool_data:
                tool_data["result"] = _parse_result(tool_data["result"])
            event_data["tools"] = [tool_data]
        else:
            # Convert tool object to dict
            tool_dict = {
                "tool_call_id": getattr(tool_data, "tool_call_id", None),
                "tool_name": getattr(tool_data, "tool_name", None),
                "requires_confirmation": getattr(tool_data, "requires_confirmation", False),
                "tool_args": getattr(tool_data, "tool_args", None),
                "result": _parse_result(getattr(tool_data, "result", None)),
            }
            event_data["tools"] = [tool_dict]


def estimate_tokens(text: str) -> int:
    """
    Estimate the number of tokens in a text.

    Args:
        text: The text to estimate tokens for

    Returns:
        Estimated token count based on character length
    """
    # Rough heuristic: average 3–4 characters per token in English
    return int(len(text) / 4)


def _log_safe(value: object) -> str:
    """Strip CR/LF so request-derived values (agent/user/session ids) can't forge log lines."""
    return str(value).replace("\r", "").replace("\n", "")


def _cached_keys_of(agent_id: str) -> List[str]:
    """Cache keys of this agent. Matched on the key's agent_id segment (compute_cache_key):
    a cached Agent's own .id is its prompt slug, not the agent id. Call with _cache_lock held."""
    return [key for key in _agent_cache if key.split(":", 2)[1:2] == [agent_id]]


def _evict_cached_agent(agent_id: str) -> None:
    with _cache_lock:
        for key in _cached_keys_of(agent_id):
            del _agent_cache[key]


def compute_cache_key(
    prompt_template: str,
    agent_id: str,
    model: Model,
    user_id: str,
    session_id: str,
    prompt_name: Optional[str] = None,
    system_prompt: Optional[str] = None,
    tools: Optional[List[str]] = None,
) -> str:
    """
    Compute CRC32-based cache key for agent caching.

    Args:
        prompt_template: The prompt template text
        agent_id: Agent identifier
        model: Model identifier
        user_id: User identifier
        session_id: Session identifier
        prompt_name: Prompt identity, which also determines the session table
        system_prompt: Per-request system prompt, which changes the agent's instructions
        tools: Per-request toolkit filter, which changes the agent's tools

    Returns:
        Cache key string: "crc32_hash:agent_id:model_id"
    """
    prompt_identity = json.dumps([prompt_name, prompt_template]) if prompt_name is not None else prompt_template
    # Per-request overrides build a different agent, so they must not share its cache
    # entry. Only added when set, so keys without overrides are unchanged.
    # A blank system_prompt is ignored when the agent is built, so it is ignored here too.
    request_prompt = (system_prompt or "").strip() or None
    request_tools = normalize_toolkits(tools)
    if request_prompt is not None or request_tools is not None:
        overrides = [request_prompt, sorted(request_tools) if request_tools is not None else None]
        prompt_identity += json.dumps(overrides)
    crc32_hash = zlib.crc32(prompt_identity.encode("utf-8")) & 0xFFFFFFFF
    # The resolved id, not the alias: when "anthropic:sonnet-latest" moves to a newer
    # model, a cached agent built on the old one must not keep being served.
    return f"{crc32_hash}:{agent_id}:{resolve_model_id(model)}:{user_id}:{session_id}"


# Every model call is metered by api/services/usage.py: one priced token_usage row per
# run, failed runs included. Module-level so tests can patch it.
record_usage = usage_service.record


def upload_file_to_google(content_bytes: bytes, mime_type: str) -> File:
    """
    Upload a file to Google's File API and return file metadata.

    Args:
        content_bytes: Raw file bytes to upload
        mime_type: MIME type of the file (e.g., "image/jpeg", "application/pdf")

    Returns:
        Dictionary with 'uri' and 'name' fields from the uploaded file

    Raises:
        HTTPException: If upload fails or API key is missing
    """
    import io

    # Get API key from settings
    api_key = api_settings.gemini_api_key
    if not api_key:
        raise HTTPException(
            status_code=500, detail="GOOGLE_API_KEY not configured. Cannot upload files to Google File API."
        )

    try:
        # Initialize Google GenAI client
        client = genai.Client(api_key=api_key, http_options=gemini_http_options())

        # Create file-like object from bytes
        file_obj = io.BytesIO(content_bytes)
        file_obj.name = f"upload.{mime_type.split('/')[-1]}"  # e.g., "upload.jpeg"
        logging.info(
            "Uploading to File API: len=%s, mime_type=%s, first_12_bytes=%s",
            len(content_bytes),
            mime_type,
            content_bytes[:12],
        )
        uploaded_file = client.files.upload(file=file_obj, config={"mime_type": mime_type})

        logging.info(
            f"File uploaded successfully: uri={uploaded_file.uri}, name={uploaded_file.name}, "
            f"expires_at={uploaded_file.expiration_time}"
        )

        # Return both URI and name - we'll use name for Gemini API
        return uploaded_file
    except Exception as e:
        logging.error(f"Failed to upload file to Google File API: {type(e).__name__}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"File upload failed: {str(e)}")


######################################################
## V2 Routes for the Agent Interface
######################################################

v2_agents_router = APIRouter(prefix="/agents", tags=["V2 Agents"])


class AgentConfigResponse(BaseModel):
    """Agent configuration in responses."""

    enable_memory: bool = True
    enable_history: bool = True
    num_history_runs: int = 3
    enable_reasoning: bool = False
    reasoning_min_steps: int = 1
    reasoning_max_steps: int = 10
    mcp_server_ids: List[str] = []


class AgentInfo(BaseModel):
    """Agent information model for v2 API"""

    id: str
    name: str
    description: Optional[str] = None
    version: str = "2.0"
    template: Optional[str] = None  # Template/prompt from prompt service
    tags: Optional[List[str]] = None  # Tags from database or prompt service
    config: Optional[AgentConfigResponse] = None  # Agent configuration


class GetAgentsByIdsRequest(BaseModel):
    """Request model for getting agents by IDs"""

    agent_ids: List[str]


@v2_agents_router.get("", response_model=List[AgentInfo])
async def list_agents_v2(db: Session = Depends(get_db)):
    """
    Returns a list of all available agents from database with prompt service integration.

    Returns:
        List[AgentInfo]: List of agent information objects
    """
    logging.info("Request to list all available agents (v2) from database")

    if not is_cache_initialized:
        logging.info("Cache not yet initialized, may have slower response times")

    # Get all active agents from database
    db_agents = get_all_agent_info(db, include_inactive=False)

    # Transform database models to API response models with prompt service data
    agents = []
    for db_agent in db_agents:
        # Fetch template from prompt service
        template = None
        prompt_tags = None
        try:
            prompt_data = prompts_client.get_prompt(db_agent.prompt_service_id)  # type: ignore[arg-type]
            if prompt_data:
                template = prompt_data.template
                prompt_tags = prompt_data.tags
        except Exception as e:
            logging.warning(f"Failed to fetch template for agent {db_agent.id}: {e}")

        # Get tags from database, fallback to prompt service tags
        tags = get_agent_tags(db_agent) or prompt_tags

        # Get config from database
        agent_config = get_agent_config(db_agent)

        agents.append(
            AgentInfo(  # type: ignore[arg-type]
                id=db_agent.id,  # type: ignore[arg-type]
                name=db_agent.name,  # type: ignore[arg-type]
                description=db_agent.description,  # type: ignore[arg-type]
                version=db_agent.version,  # type: ignore[arg-type]
                template=template,
                tags=tags,
                config=AgentConfigResponse(**agent_config.model_dump()),
            )
        )

    logging.info(f"Returning {len(agents)} available agents (v2) from database")
    return agents


@v2_agents_router.post("/batch", response_model=List[AgentInfo])
async def get_agents_by_ids_v2(body: GetAgentsByIdsRequest, db: Session = Depends(get_db)):
    """
    Get multiple agents by their IDs from database with prompt service integration.

    Args:
        body: Request containing list of agent IDs
        db: Database session

    Returns:
        List[AgentInfo]: List of agent information objects for the specified IDs
    """
    logging.info(f"Request to get agents by IDs: {body.agent_ids} from database")

    # Get active agents from database by IDs
    db_agents = get_agents_by_ids(db, body.agent_ids)

    # Transform database models to API response models with prompt service data
    agents = []
    for db_agent in db_agents:
        # Fetch template from prompt service
        template = None
        prompt_tags = None
        try:
            prompt_data = prompts_client.get_prompt(db_agent.prompt_service_id)  # type: ignore[arg-type]
            if prompt_data:
                template = prompt_data.template
                prompt_tags = prompt_data.tags
        except Exception as e:
            logging.warning(f"Failed to fetch template for agent {db_agent.id}: {e}")

        # Get tags from database, fallback to prompt service tags
        tags = get_agent_tags(db_agent) or prompt_tags

        # Get config from database
        agent_config = get_agent_config(db_agent)

        agents.append(
            AgentInfo(  # type: ignore[arg-type]
                id=db_agent.id,  # type: ignore[arg-type]
                name=db_agent.name,  # type: ignore[arg-type]
                description=db_agent.description,  # type: ignore[arg-type]
                version=db_agent.version,  # type: ignore[arg-type]
                template=template,
                tags=tags,
                config=AgentConfigResponse(**agent_config.model_dump()),
            )
        )

    logging.info(f"Returning {len(agents)} agents for requested IDs from database")
    return agents


@v2_agents_router.get("/{agent_id}", response_model=AgentInfo)
async def get_agent_info_v2(agent_id: str, db: Session = Depends(get_db)):
    """
    Get detailed information about a specific agent from database.

    Args:
        agent_id: The ID of the agent to get information for
        db: Database session

    Returns:
        AgentInfo: Agent information object
    """
    logging.info(f"Request for agent info: {agent_id} from database")

    # Get agent data from database
    db_agent = get_agent_info(db, agent_id)
    if not db_agent:
        logging.error(f"Agent {_log_safe(agent_id)} not found in database")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found")

    # Fetch template from prompt service
    template = None
    prompt_tags = None
    try:
        prompt_data = prompts_client.get_prompt(db_agent.prompt_service_id)  # type: ignore[arg-type]
        if prompt_data:
            template = prompt_data.template
            prompt_tags = prompt_data.tags
    except Exception as e:
        logging.warning(f"Failed to fetch template for agent {db_agent.id}: {e}")

    # Get tags from database, fallback to prompt service tags
    tags = get_agent_tags(db_agent) or prompt_tags

    # Get config from database
    agent_config = get_agent_config(db_agent)

    agent_info = AgentInfo(  # type: ignore[arg-type]
        id=db_agent.id,  # type: ignore[arg-type]
        name=db_agent.name,  # type: ignore[arg-type]
        description=db_agent.description,  # type: ignore[arg-type]
        version=db_agent.version,  # type: ignore[arg-type]
        template=template,
        tags=tags,
        config=AgentConfigResponse(**agent_config.model_dump()),
    )

    logging.info(f"Returning agent info for: {agent_id} from database")
    return agent_info


class UserProfile(BaseModel):
    """User profile information"""

    profile_id: str
    email: str
    full_name: str
    role: str  # Role serves as the position/title
    department: Optional[str] = None
    skills: Optional[str] = None
    tools: Optional[str] = None
    tenant_id: str


class TenantProfile(BaseModel):
    """Tenant profile information"""

    tenant_id: str
    name: str
    description: Optional[str] = None
    website: str


class ChatRequest(BaseModel):
    """Chat request model for v2 API"""

    message: str
    stream: bool = True
    # Default when a caller omits `model`: the DEFAULT_CHAT_MODEL env var, else
    # gemini-3-flash-preview (see agents.DEFAULT_MODEL). A caller can always pass `model`.
    model: Model = DEFAULT_MODEL
    user_id: str
    session_id: str
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    user_profile: Optional[UserProfile] = None
    tenant_profile: Optional[TenantProfile] = None
    timezone: str  # User timezone (e.g., "America/New_York", "Asia/Jerusalem")
    locale: str  # User locale (e.g., "en-US", "he-IL")
    images: Optional[List[Dict[str, Any]]] = None  # Image file data for multimodal messages
    # Per-request instructions, appended to the agent's stored prompt (never replacing it).
    system_prompt: Optional[str] = None
    # Per-request toolkit filter (e.g. ["calendar", "email"]). It narrows the toolkits the
    # agent's prompt tag enables, never widens them; [] turns optional toolkits off. An
    # unknown name is a 400.
    tools: Optional[List[str]] = None


class CommitRequest(BaseModel):
    """Request model for resuming paused run with confirmed/edited tools"""

    run_id: str
    stream: bool = True
    model: Model = DEFAULT_MODEL  # see ChatRequest
    user_id: str
    session_id: str
    updated_tools: List[Dict[str, Any]]
    user_profile: Optional[UserProfile] = None
    # Send the same values as the chat that paused, so the commit finds that agent.
    system_prompt: Optional[str] = None
    tools: Optional[List[str]] = None


class ChatResponse(BaseModel):
    """Chat response model for v2 API"""

    content: Optional[str] = None
    agent_id: str
    session_id: Optional[str] = None
    model: Model = DEFAULT_MODEL
    token_usage: Optional[dict] = None
    status: Optional[str] = None
    run_id: Optional[str] = None
    tools: Optional[List[Dict[str, Any]]] = None


MAX_MCP_SERVERS_PER_AGENT = 20
MCP_SERVER_IDS_DESCRIPTION = (
    "Ids of servers registered at /v2/mcp-servers. Chat connects them in addition to any "
    "worker_config.mcp_servers. Each must exist (400 otherwise)."
)


def _check_mcp_server_ids(ids: List[str]) -> List[str]:
    """Shape only (existence is checked against the database by the route): valid ids, at
    most MAX_MCP_SERVERS_PER_AGENT, duplicates dropped in order."""
    unique = list(dict.fromkeys(ids))
    if len(unique) > MAX_MCP_SERVERS_PER_AGENT:
        raise ValueError(f"at most {MAX_MCP_SERVERS_PER_AGENT} MCP servers per agent")
    for server_id in unique:
        if not re.fullmatch(SERVER_ID_PATTERN, server_id):
            raise ValueError(f"invalid MCP server id {server_id!r}")
    return unique


MCPServerIds = Annotated[List[str], AfterValidator(_check_mcp_server_ids)]


def _require_registered_mcp_servers(db: Session, server_ids: List[str], lock: bool = False) -> None:
    """400 naming every id with no active registered server. lock=True holds the servers
    against a concurrent delete until the caller commits (see get_mcp_servers_by_ids)."""
    try:
        get_mcp_servers_by_ids(db, server_ids, lock=lock)
    except UnknownMCPServersError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"MCP servers not registered (or deleted): {', '.join(e.server_ids)}. Register them at /v2/mcp-servers first.",
        )


class AgentConfigRequest(BaseModel):
    """Agent configuration options for creation/update."""

    # Memory settings
    enable_memory: bool = True  # Controls MemoryManager creation

    # History settings
    enable_history: bool = True  # Controls read_chat_history + add_history_to_context
    num_history_runs: int = 3  # Number of history runs to include

    # Reasoning settings (Agno native reasoning support)
    enable_reasoning: bool = False  # Maps to Agent(reasoning=True)
    reasoning_min_steps: int = 1  # Minimum reasoning steps
    reasoning_max_steps: int = 10  # Maximum reasoning steps

    # Supervisor worker settings (optional)
    worker_config: Optional[Dict[str, Any]] = None

    # Registered MCP servers (/v2/mcp-servers) to connect on chat, by id (#91)
    mcp_server_ids: MCPServerIds = Field(default_factory=list, description=MCP_SERVER_IDS_DESCRIPTION)


class AgentMCPServersRequest(BaseModel):
    """The full list of registered MCP servers the agent uses; [] detaches them all."""

    mcp_server_ids: MCPServerIds = Field(..., description=MCP_SERVER_IDS_DESCRIPTION)


class AgentMCPServersResponse(BaseModel):
    agent_id: str
    mcp_server_ids: List[str]


class CreateAgentRequest(BaseModel):
    """Request model for creating a new agent"""

    id: str = Field(..., max_length=255)
    name: str = Field(..., max_length=255)
    template: str
    description: Optional[str] = Field(default=None, max_length=1000)
    tags: Optional[List[str]] = None
    config: Optional[AgentConfigRequest] = None  # Agent configuration


class CreateAgentResponse(BaseModel):
    """Response model for agent creation"""

    id: str
    name: str
    description: Optional[str] = None
    version: str = "2.0"
    message: str
    tags: Optional[List[str]] = None


class DeleteAgentResponse(BaseModel):
    """Response model for agent deletion"""

    id: str
    message: str


class ToolkitExecutionResponse(BaseModel):
    """Response model for direct toolkit execution"""

    status: str
    message: str
    result: Optional[Dict[str, Any]] = None


class ToolkitConfirmRequest(BaseModel):
    """Request model for toolkit confirmation"""

    execution_id: str
    toolkit_name: str
    method_name: str
    confirmed: Optional[bool] = None
    confirmation_note: Optional[str] = None
    args: Optional[Dict[str, Any]] = None


class ClearSessionRequest(BaseModel):
    """Request model for clearing agent session"""

    message: str = ""  # Can be empty
    user_id: Optional[str] = None
    session_id: Optional[str] = None


class ClearSessionResponse(BaseModel):
    """Response model for clearing agent session"""

    status: str
    message: str


async def commit_response_streamer_v2(
    agent: Agent,
    body: CommitRequest,
    cached_run: Any,
    db: Session = Depends(get_db),
    usage_ctx: Optional[usage_service.UsageContext] = None,
) -> AsyncGenerator:
    """
    Stream agent responses for commit/continue run chunk by chunk.

    Args:
        agent: The agent instance to interact with
        body: CommitRequest with run_id and updated_tools
        cached_run: Cached run output with updated tools
        db: Database session

    Yields:
        SSE-formatted event strings with agent response chunks including status, run_id, and tools
    """
    logging.debug(f"Starting v2 streaming commit response for run_id: {_log_safe(body.run_id)}")

    # agno 3 resumes from `requirements` and ignores `updated_tools` - see agents/hitl.py.
    run_response = agent.acontinue_run(
        run_id=body.run_id,
        requirements=requirements_for(cached_run, cached_run.tools),
        stream=True,
    )  # type: ignore[misc]
    chunk_count = 0
    full_output_text = ""
    collector = usage_service.UsageCollector(
        usage_ctx or usage_service.context_for(getattr(agent, "id", None), body, kind="commit")
    )
    collector.set_model(*usage_service.model_of(agent))
    collector.input_text = "[commit continuation]"

    try:
        async with aclosing(cast(AsyncGenerator[Any, None], run_response)):
            async for chunk in run_response:
                chunk_count += 1
                if chunk_count % 10 == 0:  # Log every 10 chunks to avoid excessive logging
                    logging.debug(f"V2 streaming commit chunk #{chunk_count}")

                # Convert chunk to dict
                event_data = _event_to_dict(chunk)
                collector.observe(event_data)
                failure = run_error_event(event_data, body.model)
                if failure is not None:
                    if not event_data.get("parent_run_id"):
                        failure["tools"] = call_outcomes(cached_run.tools)
                        yield _format_sse_event("error", failure)
                        return
                    event_data = failure

                # Only text content is part of the answer. Reasoning (and some other)
                # events can carry a dict `content`; str-concatenating those raised
                # "can only concatenate str (not dict) to str" and aborted the stream.
                if isinstance(event_data.get("content"), str):
                    full_output_text += event_data["content"]

                # Process tools using shared helper function
                _process_tools_in_event(event_data)

                yield _format_sse_event("message", event_data)

    except (asyncio.CancelledError, GeneratorExit):
        # The client hung up mid-stream. Record the run as cancelled, not completed:
        # its final metrics never arrived (api/services/usage.py, disconnect()).
        collector.disconnect()
        raise
    except (ModelAuthenticationError, ModelProviderError) as e:
        collector.fail(f"{type(e).__name__}: {e}")
        yield _format_sse_event("error", {**error_payload(body.model, e), "tools": call_outcomes(cached_run.tools)})
    except Exception as e:
        # Log the error and send error event to client
        logging.error(f"Error during streaming commit response: {type(e).__name__}: {str(e)}")
        collector.fail(f"{type(e).__name__}: {e}")
        error_data = {
            "status": "error",
            # The detail stays server-side (the log above and token_usage.error): an
            # exception message can carry provider or internal details.
            "error": "Streaming error",
            "content": full_output_text if full_output_text else None,
        }
        yield _format_sse_event("error", error_data)
    finally:
        # Meter the run after all chunks are processed, on error, or on a disconnect -
        # failed and abandoned runs are billed too. Shielded: after a disconnect the
        # stream's cancel scope would otherwise cancel this write as well.
        await usage_service.shielded(record_usage(collector))
        logging.debug(f"Completed v2 streaming commit response with {chunk_count} chunks")

        # Clean up run cache
        if body.run_id in _run_cache:
            del _run_cache[body.run_id]


async def chat_response_streamer_v2(
    agent: Agent,
    body: ChatRequest,
    db: Session = Depends(get_db),
    usage_ctx: Optional[usage_service.UsageContext] = None,
    chat_context: Optional[ChatContext] = None,
    keep_tools: bool = False,
) -> AsyncGenerator:
    """
    Stream agent responses chunk by chunk (v2 implementation).

    Args:
        agent: The agent instance to interact with
        body: User message to process
        db: Database session

    Yields:
        SSE-formatted event strings with agent response chunks including status, run_id, and tools
    """
    logging.debug(f"Starting v2 streaming response for message: {_log_safe(body.message[:50])}...")

    # Build knowledge_filters safely (handle None tenant_profile)
    # Prefix with "meta_data." since Qdrant stores metadata as nested field
    # DISABLE knowledge search for multimodal messages to reduce token count
    knowledge_filters = {"meta_data.tenant_id": body.tenant_profile.tenant_id} if body.tenant_profile else None

    # Build session_state safely (handle None attributes)
    session_state = {
        "user_name": body.user_profile.full_name if body.user_profile else None,
        "user_profile_json": body.user_profile.model_dump_json() if body.user_profile else None,
        "timezone": body.timezone,
        "locale": body.locale,
    }

    # Build multimodal message if images are provided
    image_objects = []
    file_objects = []
    if body.images:
        import base64
        import hashlib

        from agno.media import File

        for img_data in body.images:
            # Decode base64 content from client
            content_bytes = base64.b64decode(img_data["content"])
            mime_type = img_data.get("mime_type", "")

            # Verify data
            img_hash = hashlib.md5(content_bytes).hexdigest()
            img_size_mb = len(content_bytes) / (1024 * 1024)
            first_bytes = content_bytes[:20].hex()

            logging.info(f"[STREAMING] File data: size={img_size_mb:.2f}MB, hash={img_hash}, first_bytes={first_bytes}")
            logging.info(f"[STREAMING] File mime_type={_log_safe(mime_type)}")

            # Check if it's an image or PDF and create appropriate object with raw bytes
            if mime_type.startswith("image/"):
                # Create Image object with raw bytes
                img_obj = Image(content=content_bytes, mime_type=mime_type)
                image_objects.append(img_obj)
                logging.info(f"[STREAMING] Created Image object with raw bytes (size={img_size_mb:.2f}MB)")
            elif mime_type == "application/pdf":
                # Create File object with raw bytes
                file_obj = File(content=content_bytes, mime_type=mime_type)
                file_objects.append(file_obj)
                logging.info(f"[STREAMING] Created File object with raw bytes (size={img_size_mb:.2f}MB)")

        logging.debug(f"Built multimodal content with {len(image_objects)} images and {len(file_objects)} files")

    run_config = {
        "knowledge_filters": knowledge_filters,
        "session_state": session_state,
    }

    chunk_count = 0
    full_output_text = ""
    collector = usage_service.UsageCollector(usage_ctx or usage_service.context_for(getattr(agent, "id", None), body))
    collector.set_model(*usage_service.model_of(agent))
    collector.input_text = body.message

    try:
        run_response = agent.arun(
            body.message,
            images=image_objects if image_objects else None,
            files=file_objects if file_objects else None,
            stream=True,
            **run_config,
        )  # type: ignore[call-overload]
        async with aclosing(run_response):
            async for chunk in run_response:
                chunk_count += 1
                if chunk_count % 10 == 0:  # Log every 10 chunks to avoid excessive logging
                    logging.debug(f"V2 streaming chunk #{chunk_count}")

                # Convert chunk to dict
                event_data = _event_to_dict(chunk)
                collector.observe(event_data)
                failure = run_error_event(event_data, body.model)
                if failure is not None:
                    if not event_data.get("parent_run_id"):
                        yield _format_sse_event("error", failure)
                        return
                    event_data = failure

                # Only text content is part of the answer. Reasoning (and some other)
                # events can carry a dict `content`; str-concatenating those raised
                # "can only concatenate str (not dict) to str" and aborted the stream.
                if isinstance(event_data.get("content"), str):
                    full_output_text += event_data["content"]

                # Cache the run for later commit if run_id is present
                if "run_id" in event_data and event_data["run_id"]:
                    run_tools = agent.tools if keep_tools else None
                    _run_cache[event_data["run_id"]] = CachedRun(chunk, chat_context, run_tools)  # type: ignore[arg-type]

                # Process tools using shared helper function
                _process_tools_in_event(event_data)

                yield _format_sse_event("message", event_data)

    except (asyncio.CancelledError, GeneratorExit):
        # The client hung up mid-stream. Record the run as cancelled, not completed:
        # its final metrics never arrived (api/services/usage.py, disconnect()).
        collector.disconnect()
        raise
    except (ModelAuthenticationError, ModelProviderError) as e:
        collector.fail(f"{type(e).__name__}: {e}")
        yield _format_sse_event("error", error_payload(body.model, e))
    except Exception as e:
        # Log the error and send error event to client
        logging.error(f"Error during streaming response: {type(e).__name__}: {str(e)}")
        collector.fail(f"{type(e).__name__}: {e}")
        error_data = {
            "status": "error",
            # The detail stays server-side (the log above and token_usage.error): an
            # exception message can carry provider or internal details.
            "error": "Streaming error",
            "content": full_output_text if full_output_text else None,
        }
        yield _format_sse_event("error", error_data)
    finally:
        # Meter the run after all chunks are processed, on error, or on a disconnect -
        # failed and abandoned runs are billed too. Shielded: after a disconnect the
        # stream's cancel scope would otherwise cancel this write as well.
        await usage_service.shielded(record_usage(collector))
        logging.debug(f"Completed v2 streaming response with {chunk_count} chunks")


async def _mcp_chat_streamer(
    build_agent_fn,
    mcp_toolkits,
    body: "ChatRequest",
    db: Session,
    usage_ctx: Optional[usage_service.UsageContext] = None,
    chat_context: Optional[ChatContext] = None,
) -> AsyncGenerator:
    """Stream an MCP-tool agent: connect the MCP session(s), build the agent with the
    connected toolkits, then delegate to chat_response_streamer_v2. The AsyncExitStack
    stays open for the whole stream because this generator runs after the route returns.
    """
    async with AsyncExitStack() as stack:
        try:
            await stack.enter_async_context(connect_mcp_toolkits(mcp_toolkits))
            agent = build_agent_fn(mcp_toolkits)
        except Exception:
            # The stream's status (200) is already sent, so surface a structured SSE
            # error event (the route's try/except can't catch failures here — this
            # generator runs after the route frame exits). Log the detail server-side
            # only; the client gets a generic message (no exception data leaked).
            logging.error("MCP connect failed (streaming)", exc_info=True)
            yield _format_sse_event(
                "error",
                {"status": "error", "error": "MCP tool server unavailable"},
            )
            return
        async with aclosing(chat_response_streamer_v2(agent, body, db, usage_ctx, chat_context)) as events:
            async for event in events:
                yield event


def _get_agent_prompt(db: Session, agent_id: str, prompt_service_id: str) -> PullPromptResponse:
    """Resolve the configured prompt for both chat and session deletion."""
    prompt_data: Optional[PullPromptResponse] = None
    if os.environ.get("PROMPT_STORAGE_BACKEND", "postgres").lower() == "postgres":
        prompt_data = _get_prompt_from_local_storage(db, prompt_service_id)
    else:
        prompt_data = prompts_client.get_prompt(prompt_service_id)
        if not prompt_data:
            prompt_data = _get_prompt_from_local_storage(db, prompt_service_id)
    if not prompt_data:
        logging.error(f"Failed to fetch prompt for agent {_log_safe(agent_id)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to fetch prompt template for agent {agent_id}",
        )
    return prompt_data


async def get_agent(
    db: Session,
    agent_id: str,
    model: Model,
    user_id: str,
    session_id: str,
    system_prompt: Optional[str] = None,
    tools: Optional[List[str]] = None,
) -> tuple[Optional[Agent], PullPromptResponse, str, AgentConfig]:
    # An unknown toolkit name is the caller's mistake: say which, instead of dropping it.
    try:
        normalize_toolkits(tools)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    # Validate agent exists in database first
    db_agent = get_agent_info(db, agent_id)
    if not db_agent:
        logging.error(f"Agent {_log_safe(agent_id)} not found in database")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found")
    prompt_data = _get_agent_prompt(db, agent_id, str(db_agent.prompt_service_id))
    # Compute CRC32 cache key
    cache_key = compute_cache_key(
        prompt_data.template,
        agent_id,
        model,
        user_id,
        session_id,
        prompt_name=prompt_data.name,
        system_prompt=system_prompt,
        tools=tools,
    )
    logging.debug(f"Computed cache key for agent {_log_safe(agent_id)}: {_log_safe(cache_key)}")
    # Get agent config from database
    agent_config = get_agent_config(db_agent)
    # Get or create cached agent
    agent: Optional[Agent] = None
    with _cache_lock:
        if cache_key in _agent_cache:
            logging.debug(f"Using cached agent for {_log_safe(cache_key)}")
            agent = _agent_cache[cache_key]
    return agent, prompt_data, cache_key, agent_config


def validate_mcp_servers_for_chat(agent_config: AgentConfig | None) -> None:
    """Validate that declared MCP servers use supported transports for chat agents.

    Chat agents only support HTTP transports ('http', 'streamable-http') with a valid,
    absolute HTTP or HTTPS URL. Unsupported transports (e.g. 'stdio', 'sse'), malformed
    URLs, or unsupported schemes (e.g. 'ftp://') raise HTTPException(400) so callers fail
    loud rather than silently dropping tools.
    """
    worker_config = getattr(agent_config, "worker_config", None)
    servers = list(getattr(worker_config, "mcp_servers", None) or []) if worker_config else []
    if not servers:
        return

    supported_str = ", ".join(repr(t) for t in SUPPORTED_MCP_TRANSPORTS)
    for server in servers:
        if isinstance(server, dict):
            server_name = server.get("name") or "unknown"
            raw_transport = server.get("type") or "stdio"
            raw_url = server.get("url")
        else:
            server_name = getattr(server, "name", None) or "unknown"
            raw_transport = getattr(server, "type", None) or "stdio"
            raw_url = getattr(server, "url", None)

        if normalize_mcp_transport(raw_transport) is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Unsupported MCP transport '{raw_transport}' for server '{server_name}'. "
                    f"Supported transports for chat agents are: {supported_str}."
                ),
            )

        url_problem = mcp_url_problem(raw_url)
        if url_problem == "missing":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Missing or empty URL for MCP server '{server_name}' with transport '{raw_transport}'. "
                    f"Supported transports for chat agents are: {supported_str}. "
                    "HTTP MCP servers require a valid absolute URL with http:// or https:// scheme."
                ),
            )

        url_str = str(raw_url).strip()
        if url_problem is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid URL '{url_str}' for MCP server '{server_name}' with transport '{raw_transport}'. "
                    f"Supported transports for chat agents are: {supported_str}. "
                    "HTTP MCP servers require a valid absolute URL with http:// or https:// scheme."
                ),
            )


def _with_registered_mcp_servers(db: Session, agent_id: str, agent_config: AgentConfig | None) -> AgentConfig | None:
    """The config chat builds MCP toolkits from: the embedded worker_config.mcp_servers plus
    the registered servers in mcp_server_ids, resolved now so a server edited at
    /v2/mcp-servers takes effect on the next message. A per-request copy; nothing is saved.

    400 when a referenced server is gone (deletes of referenced servers are refused, so only
    a race gets here), 500 when its headers cannot be decrypted.
    """
    if agent_config is None or not agent_config.mcp_server_ids:
        return agent_config
    try:
        registered = mcp_server_configs_for_chat(db, agent_config.mcp_server_ids)
    except UnknownMCPServersError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Agent {agent_id} uses MCP servers that are not registered (or were deleted): "
                f"{', '.join(e.server_ids)}. Re-register them or update the agent's mcp_server_ids."
            ),
        )
    except TokenSecurityError:
        logging.exception("Cannot decrypt MCP server headers")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=ENCRYPTION_NOT_CONFIGURED)
    worker_config = agent_config.worker_config or WorkerConfig()
    merged = worker_config.model_copy(update={"mcp_servers": [*worker_config.mcp_servers, *registered]})
    return agent_config.model_copy(update={"worker_config": merged})


@v2_agents_router.post("/{agent_id}/chat", status_code=status.HTTP_200_OK)
async def chat_with_agent_v2(
    agent_id: str,
    body: ChatRequest,
    db: Session = Depends(get_db),
    api_key: Optional[ApiKeyDB] = Depends(get_api_key),
):
    """
    Chat with a specific agent using the v2 API with toolkit support.

    Args:
        agent_id: The ID of the agent to chat with
        body: Chat request parameters with optional user_profile and org_profile
        db: Database session

    Returns:
        Either a streaming response or a complete ChatResponse with optional paused status

        Non-streaming model failures return HTTP 502 with status="error" and
        a safe detail. Streaming keeps HTTP 200 and ends with an SSE event:error
        containing status, error and the same detail, without buffering startup
        events or exposing the provider's raw error as content.
    """
    # Who is calling, for the per-call cost record (api/services/usage.py).
    usage_ctx = usage_service.context_for(agent_id, body, api_key)
    chat_context = ChatContext(api_key.id if api_key else None, body.user_id, body.session_id, agent_id)  # type: ignore[arg-type]
    try:
        logging.info(f"Creating v2 chat request for agent_id: {_log_safe(agent_id)}")
        logging.debug(f"ChatRequest: {_log_safe(body)}")

        # Get or create cached agent (same for all messages including multimodal)
        agent, prompt_data, cache_key, agent_config = await get_agent(
            db, agent_id, body.model, body.user_id, body.session_id, body.system_prompt, body.tools
        )

        validate_mcp_servers_for_chat(agent_config)

        # MCP-tool agents (registered servers in config.mcp_server_ids, and servers embedded
        # in config.worker_config.mcp_servers): build a fresh agent per request and run it
        # inside the live MCP session(s). We bypass the agent cache because the agno MCP
        # toolkit holds a connection that isn't safe to reuse across requests. Non-MCP
        # agents fall through to the cached path below, unchanged.
        try:
            resolved_config = _with_registered_mcp_servers(db, agent_id, agent_config)
            if resolved_config and resolved_config.worker_config and resolved_config.worker_config.mcp_servers:
                from api.services.toolbox_auth import mint_user_jwt, resolve_delegated_user_id

                updated_servers = []
                for srv in resolved_config.worker_config.mcp_servers:
                    raw_headers = dict(getattr(srv, "headers", None) or {})
                    auth_mode = getattr(srv, "auth_mode", None) or raw_headers.pop("X-HiveGate-Auth", None)
                    if auth_mode in ("delegated-jwt", "delegated_jwt"):
                        authorized_uid = resolve_delegated_user_id(api_key, body.user_id)
                        raw_headers["Authorization"] = f"Bearer {mint_user_jwt(authorized_uid)}"
                        srv = srv.model_copy(update={"headers": raw_headers})
                    updated_servers.append(srv)
                resolved_config = resolved_config.model_copy(
                    update={
                        "worker_config": resolved_config.worker_config.model_copy(
                            update={"mcp_servers": updated_servers}
                        )
                    }
                )
            mcp_toolkits = build_mcp_toolkits(resolved_config)
        except PermissionError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
        if mcp_toolkits:

            def _build_mcp_agent(connected_toolkits):
                return get_agent_impl(
                    prompt=prompt_data,
                    model_id=body.model.value,
                    user_id=body.user_id,
                    session_id=body.session_id,
                    organizer_email=body.user_profile.email if body.user_profile else "",
                    fetch_token_func=fetch_access_token,
                    tenant_id=body.tenant_profile.tenant_id if body.tenant_profile else "default_tenant",
                    timezone=body.timezone,
                    config=agent_config,
                    extra_tools=connected_toolkits,
                    system_prompt=body.system_prompt,
                    tools=body.tools,
                )

            if body.stream:
                logging.info(f"Returning v2 streaming response (MCP) for agent: {_log_safe(agent_id)}")
                return StreamingResponse(
                    _mcp_chat_streamer(_build_mcp_agent, mcp_toolkits, body, db, usage_ctx, chat_context),
                    media_type="text/event-stream",
                )

            logging.info(f"Processing v2 non-streaming request (MCP) for agent: {agent_id}")
            async with AsyncExitStack() as stack:
                try:
                    await stack.enter_async_context(connect_mcp_toolkits(mcp_toolkits))
                except Exception:
                    logging.error("MCP connect failed (non-streaming)", exc_info=True)
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="MCP tool server unavailable",
                    )
                mcp_agent = _build_mcp_agent(mcp_toolkits)
                run_config = {
                    "knowledge_filters": (
                        {"meta_data.tenant_id": body.tenant_profile.tenant_id} if body.tenant_profile else None
                    ),
                    "session_state": {
                        "user_name": body.user_profile.full_name if body.user_profile else None,
                        "user_profile_json": body.user_profile.model_dump_json() if body.user_profile else None,
                        "timezone": body.timezone,
                        "locale": body.locale,
                    },
                }
                collector = usage_service.UsageCollector(usage_ctx)
                collector.set_model(*usage_service.model_of(mcp_agent))
                collector.input_text = body.message
                try:
                    response = await mcp_agent.arun(body.message, stream=False, **run_config)
                except (ModelAuthenticationError, ModelProviderError) as e:
                    collector.fail(f"{type(e).__name__}: {e}")
                    await record_usage(collector)
                    return JSONResponse(error_payload(body.model, e), status_code=502)
                except Exception as e:
                    collector.fail(f"{type(e).__name__}: {e}")
                    await record_usage(collector)
                    raise
                collector.observe_response(response)
                token_usage = await record_usage(collector)
                failure_response = failed_run_response(response, body.model)
                if failure_response is not None:
                    return failure_response
                if hasattr(response, "run_id") and response.run_id:
                    _run_cache[response.run_id] = CachedRun(response, chat_context)
                tools_dict = []
                if hasattr(response, "tools") and response.tools:
                    for tool in response.tools:
                        tools_dict.append(
                            {
                                "tool_call_id": getattr(tool, "tool_call_id", None),
                                "tool_name": getattr(tool, "tool_name", None),
                                "requires_confirmation": getattr(tool, "requires_confirmation", False),
                                "tool_args": getattr(tool, "tool_args", None),
                                "result": _parse_result(getattr(tool, "result", None)),
                            }
                        )
                return ChatResponse(
                    content=response.content if hasattr(response, "content") else None,
                    agent_id=agent_id,
                    session_id=body.session_id,
                    model=body.model,
                    token_usage=token_usage,
                    status=response.status,
                    run_id=response.run_id if hasattr(response, "run_id") else None,
                    tools=tools_dict,
                )

        if not agent:
            logging.info(f"Creating new agent for {_log_safe(cache_key)}")

            agent = get_agent_impl(
                prompt=prompt_data,
                model_id=body.model.value,
                user_id=body.user_id,
                session_id=body.session_id,
                organizer_email=body.user_profile.email if body.user_profile else "",
                fetch_token_func=fetch_access_token,
                tenant_id=body.tenant_profile.tenant_id if body.tenant_profile else "default_tenant",
                timezone=body.timezone,
                config=agent_config,
                system_prompt=body.system_prompt,
                tools=body.tools,
                toolkit_factories=CHAT_TOOLKIT_FACTORIES,
            )
            _agent_cache[cache_key] = agent
            logging.info(f"Agent cached with key: {_log_safe(cache_key)}")

        # Execute agent run
        if body.stream:
            logging.info(f"Returning v2 streaming response for agent: {_log_safe(agent_id)}")
            return StreamingResponse(
                chat_response_streamer_v2(agent, body, db, usage_ctx, chat_context, keep_tools=True),
                media_type="text/event-stream",
            )
        else:
            logging.info(f"Processing v2 non-streaming request for agent: {_log_safe(agent_id)}")

            # Build knowledge_filters safely (handle None tenant_profile)
            # Prefix with "meta_data." since Qdrant stores metadata as nested field
            # DISABLE knowledge search for multimodal messages to reduce token count
            knowledge_filters = {"meta_data.tenant_id": body.tenant_profile.tenant_id} if body.tenant_profile else None

            # Build session_state safely (handle None attributes)
            session_state = {
                "user_name": body.user_profile.full_name if body.user_profile else None,
                "user_profile_json": body.user_profile.model_dump_json() if body.user_profile else None,
                "timezone": body.timezone,
                "locale": body.locale,
            }

            # Build multimodal message if images are provided
            image_objects = []
            file_objects = []
            if body.images:
                import base64
                import hashlib

                from agno.media import File

                for img_data in body.images:
                    # Decode base64 content from client
                    content_bytes = base64.b64decode(img_data["content"])
                    mime_type = img_data.get("mime_type", "")

                    # Verify data
                    img_hash = hashlib.md5(content_bytes).hexdigest()
                    img_size_mb = len(content_bytes) / (1024 * 1024)
                    first_bytes = content_bytes[:20].hex()

                    logging.info(f"File data: size={img_size_mb:.2f}MB, hash={img_hash}, first_bytes={first_bytes}")
                    logging.info(f"File mime_type={_log_safe(mime_type)}")

                    # Check if it's an image or PDF and create appropriate object with raw bytes
                    if mime_type.startswith("image/"):
                        # Create Image object with raw bytes
                        img_obj = Image(content=content_bytes, mime_type=mime_type)
                        image_objects.append(img_obj)
                        logging.info(f"Created Image object with raw bytes (size={img_size_mb:.2f}MB)")
                    elif mime_type == "application/pdf":
                        # Create File object with raw bytes
                        file_obj = File(content=content_bytes, mime_type=mime_type)
                        file_objects.append(file_obj)
                        logging.info(f"Created File object with raw bytes (size={img_size_mb:.2f}MB)")

                logging.debug(
                    f"Built multimodal content with {len(image_objects)} images and {len(file_objects)} files (non-streaming)"
                )

            run_config = {
                "knowledge_filters": knowledge_filters,
                "session_state": session_state,
            }

            collector = usage_service.UsageCollector(usage_ctx)
            collector.set_model(*usage_service.model_of(agent))
            collector.input_text = body.message
            try:
                response = await agent.arun(
                    body.message,
                    images=image_objects if image_objects else None,
                    files=file_objects if file_objects else None,
                    stream=False,
                    **run_config,
                )  # type: ignore[call-overload]
            except (ModelAuthenticationError, ModelProviderError) as e:
                collector.fail(f"{type(e).__name__}: {e}")
                await record_usage(collector)
                return JSONResponse(error_payload(body.model, e), status_code=502)
            except Exception as e:
                collector.fail(f"{type(e).__name__}: {e}")
                await record_usage(collector)
                raise
            logging.debug(f"Completed v2 non-streaming request for agent: {_log_safe(agent_id)}")
            collector.observe_response(response)
            token_usage = await record_usage(collector)
            failure_response = failed_run_response(response, body.model)
            if failure_response is not None:
                return failure_response

            # Cache the run for later commit
            if hasattr(response, "run_id") and response.run_id:
                _run_cache[response.run_id] = CachedRun(response, chat_context, agent.tools)  # type: ignore[arg-type]

            # Convert tools to dict format
            tools_dict = []
            if hasattr(response, "tools") and response.tools:
                for tool in response.tools:
                    tool_dict = {
                        "tool_call_id": getattr(tool, "tool_call_id", None),
                        "tool_name": getattr(tool, "tool_name", None),
                        "requires_confirmation": getattr(tool, "requires_confirmation", False),
                        "tool_args": getattr(tool, "tool_args", None),
                        "result": _parse_result(getattr(tool, "result", None)),
                    }
                    tools_dict.append(tool_dict)

            return ChatResponse(
                content=response.content if hasattr(response, "content") else None,  # type: ignore[arg-type]
                agent_id=agent_id,
                session_id=body.session_id,
                model=body.model,
                token_usage=token_usage,
                status=response.status,
                run_id=response.run_id if hasattr(response, "run_id") else None,  # type: ignore[arg-type]
                tools=tools_dict,
            )

    except HTTPException:
        # Re-raise HTTP exceptions to maintain proper error responses
        raise
    except ProviderNotConfiguredError as e:
        # The model is valid but this deployment has no key for its provider -
        # say which, rather than a 500 that reads like a gateway bug.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except Exception as e:
        logging.exception(f"Unexpected error in chat_with_agent_v2 for agent {_log_safe(agent_id)}: {_log_safe(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error occurred while chatting with agent {agent_id}",
        )


@v2_agents_router.post("", response_model=CreateAgentResponse, status_code=status.HTTP_201_CREATED)
async def create_agent_v2(body: CreateAgentRequest, db: Session = Depends(get_db)):
    """
    Create a new agent with the provided configuration in both prompts service and database.

    Args:
        body: Agent creation request containing id, name, template, and optional fields
        db: Database session

    Returns:
        CreateAgentResponse: Confirmation of agent creation with details
    """
    logging.info(f"Request to create new agent: {_log_safe(body.id)}")

    # Check if agent already exists in database
    if agent_info_exists(db, body.id):
        logging.error(f"Agent {body.id} already exists in database")
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Agent {body.id} already exists")

    # Validate agent ID format (alphanumeric and underscores only)
    if not body.id.replace("_", "").replace("-", "").isalnum():
        logging.error(f"Invalid agent ID format: {body.id}")
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Agent ID can only contain letters, numbers, underscores, and hyphens",
        )

    if body.config and body.config.mcp_server_ids:
        _require_registered_mcp_servers(db, body.config.mcp_server_ids)

    try:
        # Create prompt using the configured storage backend (postgres, langsmith, or service)
        prompt_storage = get_prompt_storage(db)
        prompt_id = slug_to_table_name(body.name)

        try:
            # Hard delete existing prompt if it exists (cleanup from previous agent with same name)
            if hasattr(prompt_storage, "exists") and prompt_storage.exists(prompt_id):
                logging.info(f"Prompt '{prompt_id}' already exists, hard deleting before recreate")
                if hasattr(prompt_storage, "hard_delete"):
                    prompt_storage.hard_delete(prompt_id)
                else:
                    prompt_storage.delete(prompt_id)

            prompt_storage.create(
                prompt_id=prompt_id,
                name=body.name,
                template=body.template,
                description=body.description,
                tags=body.tags,
            )
            logging.info(f"Created prompt '{prompt_id}' in storage backend")
        except Exception as storage_error:
            logging.error(f"Failed to create agent {body.id} in storage backend: {storage_error}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create agent {body.id} in storage backend: {storage_error}",
            )

        # Create AgentInfo record in database
        try:
            # Convert API config to database config model if provided
            agent_config = None
            if body.config:
                config_kwargs: Dict[str, Any] = {
                    "enable_memory": body.config.enable_memory,
                    "enable_history": body.config.enable_history,
                    "num_history_runs": body.config.num_history_runs,
                    "enable_reasoning": body.config.enable_reasoning,
                    "reasoning_min_steps": body.config.reasoning_min_steps,
                    "reasoning_max_steps": body.config.reasoning_max_steps,
                    "mcp_server_ids": body.config.mcp_server_ids,
                }
                if body.config.worker_config:
                    from supervisor.models import WorkerConfig

                    config_kwargs["worker_config"] = WorkerConfig(**body.config.worker_config)
                agent_config = AgentConfig(**config_kwargs)

            if agent_config is not None and agent_config.mcp_server_ids:
                # Again, locked this time: the prompt write above may have committed.
                _require_registered_mcp_servers(db, agent_config.mcp_server_ids, lock=True)
            create_agent_info(
                db=db,
                agent_id=body.id,
                name=body.name,
                prompt_service_id=slug_to_table_name(body.name),
                description=body.description,
                tags=body.tags,
                version="2.0",
                config=agent_config,
            )
            logging.info(f"Agent {body.id} created successfully in database and storage backend")
        except Exception as db_error:
            # Rollback: Try to delete from storage backend if database creation fails
            db.rollback()
            logging.error(f"Failed to create agent {body.id} in database: {db_error}")
            try:
                prompt_storage.delete(prompt_id)
                logging.info(f"Rolled back agent {body.id} from storage backend")
            except Exception as rollback_error:
                logging.error(f"Failed to rollback agent {body.id} from storage backend: {rollback_error}")

            if isinstance(db_error, HTTPException):
                raise  # a server was deleted between the two checks: still the 400
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to create agent {body.id} in database",
            )

        response = CreateAgentResponse(
            id=body.id,
            name=body.name,
            description=body.description,
            version="2.0",
            message=f"Agent {body.name} created successfully",
            tags=body.tags,
        )

        return response

    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        logging.exception(f"Error creating agent {body.id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to create agent {body.id}: {str(e)}"
        )


@v2_agents_router.delete("/{agent_id}", response_model=DeleteAgentResponse, status_code=status.HTTP_200_OK)
async def delete_agent_v2(agent_id: str, db: Session = Depends(get_db)):
    """
    Delete an existing agent from both database and prompts service.

    Args:
        agent_id: The ID of the agent to delete
        db: Database session

    Returns:
        DeleteAgentResponse: Confirmation of agent deletion
    """
    logging.info(f"Request to delete agent: {agent_id}")

    # Check if agent exists in database
    db_agent = get_agent_info(db, agent_id)
    if not db_agent:
        logging.error(f"Agent {_log_safe(agent_id)} not found in database")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found")

    try:
        # Soft delete from database first
        success = soft_delete_agent_info(db, agent_id)
        if not success:
            logging.error(f"Failed to soft delete agent {agent_id} from database")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to delete agent {agent_id} from database",
            )

        # Delete from prompts service
        try:
            prompts_success = prompts_client.delete_prompt(db_agent.prompt_service_id)  # type: ignore[arg-type]
            if not prompts_success:
                logging.warning(
                    f"Failed to delete agent {agent_id} from prompts service, but database deletion succeeded"
                )
            else:
                logging.info(f"Agent {agent_id} deleted successfully from prompts service")
        except Exception as prompts_error:
            logging.warning(
                f"Error deleting agent {agent_id} from prompts service: {prompts_error}, but database deletion succeeded"
            )

        logging.info(f"Agent {agent_id} deleted successfully from database")

        response = DeleteAgentResponse(id=agent_id, message=f"Agent {agent_id} deleted successfully")

        return response

    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        logging.exception(f"Error deleting agent {agent_id}: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to delete agent {agent_id}: {str(e)}"
        )


@v2_agents_router.put("/{agent_id}/mcp-servers", response_model=AgentMCPServersResponse)
async def set_agent_mcp_servers_v2(agent_id: str, body: AgentMCPServersRequest, db: Session = Depends(get_db)):
    """Replace the registered MCP servers an agent's chat connects to. 400 for an id with no
    registered server, 404 for an unknown agent. Other config is left as it is."""
    db_agent = get_agent_info(db, agent_id)
    if not db_agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found")
    try:
        stored = parse_agent_config(db_agent)
    except Exception:
        # get_agent_config would hand back defaults, and saving them would wipe the rest of
        # the agent's config (worker_config, memory, reasoning).
        logging.exception(f"Stored config of agent {_log_safe(agent_id)} does not validate")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Agent {agent_id} has a stored config that no longer validates; fix it before changing MCP servers",
        )
    _require_registered_mcp_servers(db, body.mcp_server_ids, lock=True)
    config = stored.model_copy(update={"mcp_server_ids": body.mcp_server_ids})
    try:
        update_agent_info(db, agent_id, config=config)
    except Exception as e:
        db.rollback()
        logging.exception(f"Error updating MCP servers of agent {_log_safe(agent_id)}: {_log_safe(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to update agent {agent_id}"
        )
    _evict_cached_agent(agent_id)
    logging.info(f"Set MCP servers of agent {_log_safe(agent_id)}: {_log_safe(body.mcp_server_ids)}")
    return AgentMCPServersResponse(agent_id=agent_id, mcp_server_ids=body.mcp_server_ids)


@v2_agents_router.post("/{agent_id}/chat/commit", status_code=status.HTTP_200_OK)
async def commit_agent_chat_v2(
    agent_id: str,
    body: CommitRequest,
    db: Session = Depends(get_db),
    api_key: Optional[ApiKeyDB] = Depends(get_api_key),
):
    """
    Resume a paused agent run with confirmed/edited tools.

    Args:
        agent_id: The ID of the agent
        body: CommitRequest with run_id and updated_tools
        db: Database session

    Returns:
        ChatResponse with continued execution results
    """
    try:
        logging.info(f"Commit request for agent {_log_safe(agent_id)}, run_id: {_log_safe(body.run_id)}")

        # Whether every decided call was declined (confirmed=false); undecided calls are ignored.
        # Only matters when the run is no longer cached: see below.
        tools_with_confirmation = [tool for tool in body.updated_tools if tool.get("confirmed") is not None]
        all_denied = len(tools_with_confirmation) > 0 and all(
            tool.get("confirmed") is False for tool in tools_with_confirmation
        )

        # Retrieve cached run
        if body.run_id not in _run_cache:
            logging.error(f"Run ID {_log_safe(body.run_id)} not found in cache")
            # If all tools are denied and run_id not found, return denial response without error
            if all_denied:
                logging.info(
                    f"Run ID {_log_safe(body.run_id)} not found but all tools denied - returning denial response"
                )
                return ChatResponse(
                    content="Tool execution cancelled by user.",
                    agent_id=agent_id,
                    session_id=body.session_id,
                    model=body.model,
                    status="cancelled",
                )
            # Otherwise, the confirmation time window has elapsed
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Confirmation time window has elapsed. The run is no longer available for resumption.",
            )

        # A cached run resumes even when every call is declined: agno reports the
        # declined calls to the model as rejected, and the model replies.
        cached_run, run_context, run_tools = _run_cache[body.run_id]

        # Only the chat that started the run may decide its calls. Checked before anything is
        # changed, so a refused commit leaves the run as it was.
        chat_context = ChatContext(api_key.id if api_key else None, body.user_id, body.session_id, agent_id)  # type: ignore[arg-type]
        if chat_context != run_context:
            logging.warning(f"Commit refused: run {_log_safe(body.run_id)} belongs to a different chat")
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This run belongs to a different chat.")

        # Update tools with user confirmations/edits
        UPDATABLE_FIELDS = {"tool_args", "args", "confirmed", "confirmation_note"}
        for updated_tool_dict in body.updated_tools:
            tool_id = updated_tool_dict.get("tool_call_id") or updated_tool_dict.get("id")
            # Find and update the original tool object
            for original_tool in cached_run.tools:
                if getattr(original_tool, "tool_call_id", None) == tool_id:
                    # Update allowed fields
                    for key, value in updated_tool_dict.items():
                        if key in UPDATABLE_FIELDS and hasattr(original_tool, key):
                            setattr(original_tool, key, value)
                    break

        # An approval covers only the target the call was planned for. If that is gone, nothing runs.
        if run_tools is not None:
            gone = unavailable_targets(
                approved_targets(cached_run),
                run_tools,
                lambda targets: has_user_tokens_batch(db, cast(str, body.user_id), targets),
            )
            if gone:
                logging.warning(
                    f"Commit refused: run {_log_safe(body.run_id)} lost its target {_log_safe(sorted(gone))}"
                )
                _run_cache.pop(body.run_id, None)
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="The connection this action was approved for is no longer available. "
                    "Please send your request again.",
                )

        # Find agent in cache.
        agent, _, _, _ = await get_agent(
            db, agent_id, body.model, body.user_id, body.session_id, body.system_prompt, body.tools
        )
        if not agent:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found in cache")

        # Resume on a copy with the run's own tools: another message in this session can change
        # the shared agent's tools, and with them the provider a call reaches.
        if run_tools is not None:
            agent = copy.copy(agent)
            agent.set_tools(run_tools)

        # Continue the run with updated tools
        if body.stream:
            logging.info(f"Returning v2 streaming response for commit: {_log_safe(body.run_id)}")
            return StreamingResponse(
                commit_response_streamer_v2(
                    agent, body, cached_run, db, usage_service.context_for(agent_id, body, api_key, kind="commit")
                ),
                media_type="text/event-stream",
            )
        else:
            collector = usage_service.UsageCollector(usage_service.context_for(agent_id, body, api_key, kind="commit"))
            collector.set_model(*usage_service.model_of(agent))
            collector.input_text = "[commit continuation]"
            try:
                response = await agent.acontinue_run(
                    run_id=body.run_id, requirements=requirements_for(cached_run, cached_run.tools), stream=False
                )
            except (ModelAuthenticationError, ModelProviderError) as e:
                # A thrown provider error answers like a returned ERROR run, and drops the run the same way.
                collector.fail(f"{type(e).__name__}: {e}")
                await record_usage(collector)
                _run_cache.pop(body.run_id, None)
                return JSONResponse(
                    {**error_payload(body.model, e), "tools": call_outcomes(cached_run.tools)}, status_code=502
                )
            except Exception as e:
                collector.fail(f"{type(e).__name__}: {e}")
                await record_usage(collector)
                raise
            logging.debug(f"Completed commit request for agent: {_log_safe(agent_id)}")

            # Metered like every run; the summary (tokens, cost) goes back to the caller.
            collector.observe_response(response)
            token_usage = await record_usage(collector)

            # Clean up run cache. A failed run is dropped too: agno leaves a continued run's
            # tool results out of its stored messages, so a retry would send the model a call with no result.
            if body.run_id in _run_cache:
                del _run_cache[body.run_id]

            failure_response = failed_run_response(response, body.model, call_outcomes(cached_run.tools))
            if failure_response is not None:
                return failure_response

            return ChatResponse(
                content=response.content,  # type: ignore[arg-type]
                agent_id=agent_id,
                session_id=getattr(agent, "session_id", None),
                model=body.model,
                token_usage=token_usage,  # type: ignore[arg-type]
                status="completed",
            )

    except HTTPException:
        raise
    except ProviderNotConfiguredError as e:
        # The model is valid but this deployment has no key for its provider -
        # say which, rather than a 500 that reads like a gateway bug.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(e))
    except Exception as e:
        logging.exception(f"Unexpected error in commit_agent_chat_v2 for agent {_log_safe(agent_id)}: {_log_safe(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Internal server error occurred while committing chat with agent {agent_id}",
        )


# ---------------------------
# Toolkit Execution Helpers
# ---------------------------
def _parse_result(result: Any) -> Any:
    """
    Parse tool result, converting string representations to proper dicts.

    Args:
        result: The raw result from the tool (could be string, dict, or other)

    Returns:
        Parsed result as a dict if possible, otherwise the original value
    """
    if result is None:
        return None

    # If it's already a dict, return as-is
    if isinstance(result, dict):
        return result

    # If it's a string, try to parse it as JSON
    if isinstance(result, str):
        # Try JSON parsing first
        try:
            return json.loads(result)
        except json.JSONDecodeError:
            pass

        # Try ast.literal_eval for Python dict strings like "{'key': 'value'}"
        try:
            import ast

            return ast.literal_eval(result)
        except (ValueError, SyntaxError):
            pass

    # Return original if we can't parse it
    return result


def call_outcomes(tools: Any) -> List[Dict[str, Any]]:
    """What became of each call the user decided, for a commit whose model call failed afterwards.

    agno runs the approved calls before it calls the model, so they may have taken effect.
    agno's agent continue runs the cached calls themselves, so they hold the outcomes.
    A toolkit reports its own failures as an error card rather than raising. Any other approved
    call counts as `ran`, so a toolkit that reports failure in another shape shows as `ran`.
    """
    outcomes = []
    for tool in tools or []:
        confirmed = getattr(tool, "confirmed", None)
        if confirmed is None:
            continue
        result = _parse_result(getattr(tool, "result", None))
        if not confirmed:
            outcome = "declined"
        elif getattr(tool, "tool_call_error", False) or (isinstance(result, dict) and result.get("card") == "error"):
            outcome = "failed"
        else:
            outcome = "ran"
        outcomes.append(
            {
                "tool_call_id": getattr(tool, "tool_call_id", None),
                "tool_name": getattr(tool, "tool_name", None),
                "outcome": outcome,
            }
        )
    return outcomes


def _parse_query_params(request: Request) -> Dict[str, Any]:
    """
    Parse query parameters from request, handling multi-value parameters.

    Args:
        request: FastAPI Request object

    Returns:
        Dictionary of parsed parameters with multi-value params as lists
    """
    params: Dict[str, Any] = {}
    query_params = request.query_params

    # Get all keys including duplicates
    for key in query_params.keys():
        values = query_params.getlist(key)
        if len(values) == 1:
            params[key] = values[0]
        else:
            params[key] = values

    return params


def _convert_param_types(params: Dict[str, Any]) -> Dict[str, Any]:
    """
    Convert string query parameters to appropriate Python types.

    Handles:
    - Boolean strings: "true"/"false" -> True/False
    - Integer strings: "42" -> 42
    - List values remain as lists
    - Special handling for attendees to ensure it's always a list

    Args:
        params: Dictionary of string parameters

    Returns:
        Dictionary with converted types
    """
    converted: Dict[str, Any] = {}

    for key, value in params.items():
        # Handle lists (multi-value params like attendees)
        if isinstance(value, list):
            converted[key] = value
            continue

        # Special handling for attendees - always convert to list even if single value
        if key == "attendees" and isinstance(value, str):
            converted[key] = [value]
            continue

        # Handle boolean strings
        if isinstance(value, str):
            if value.lower() == "true":
                converted[key] = True
            elif value.lower() == "false":
                converted[key] = False
            # Try to convert to int for numeric params like duration_minutes
            elif value.isdigit():
                converted[key] = int(value)
            else:
                converted[key] = value
        else:
            converted[key] = value

    return converted


@v2_agents_router.get("/{agent_id}/toolkit/run", response_model=ToolkitExecutionResponse | ToolkitConfirmRequest)
async def run_toolkit_method_v2(
    request: Request,
    agent_id: str,
    toolkit_name: str,
    method_name: str,
    user_id: str,
    session_id: str,
    organizer_email: Optional[str] = None,
    model: Model = DEFAULT_MODEL,
    skip_confirmation: bool = False,
    db: Session = Depends(get_db),
):
    """
    Direct toolkit method execution endpoint.

    Args:
        agent_id: The ID of the agent
        toolkit_name: Name of the toolkit (e.g., "CalendarToolkit")
        method_name: Method name to execute (e.g., "cancel_meeting")
        user_id: User identifier
        session_id: Session identifier
        organizer_email: Optional organizer email
        model: The model identifier
        skip_confirmation: Whether to skip confirmation requirement
        db: Database session

    Returns:
        ToolkitExecutionResponse with execution results
    """
    try:
        logging.info(f"Toolkit execution request: {toolkit_name}.{method_name} for agent {agent_id}")

        # Parse query parameters
        raw_params = _parse_query_params(request)
        # Remove toolkit parameters (they're not method arguments)
        raw_params.pop("toolkit_name", None)
        raw_params.pop("method_name", None)
        raw_params.pop("user_id", None)
        raw_params.pop("session_id", None)
        raw_params.pop("organizer_email", None)
        raw_params.pop("model", None)
        raw_params.pop("skip_confirmation", None)

        # Convert types (booleans, integers, lists)
        method_kwargs = _convert_param_types(raw_params)
        logging.info(f"[toolkit/run] Method kwargs: {method_kwargs}")

        # Get agent from cache
        agent, _, _, _ = await get_agent(db, agent_id, model, user_id, session_id)
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Find toolkit in agent.tools
        if not agent.tools:
            raise HTTPException(
                status_code=404,
                detail="Agent has no tools configured",
            )

        toolkit = None
        tools_list = agent.tools if isinstance(agent.tools, list) else []
        for tool_item in tools_list:
            # Check if tool is a Toolkit instance and matches the requested name
            if hasattr(tool_item, "__class__") and tool_item.__class__.__name__ == toolkit_name:
                toolkit = tool_item
                break

        if toolkit is None:
            raise HTTPException(
                status_code=404,
                detail=f"Toolkit '{toolkit_name}' not found in agent tools. Available: {[t.__class__.__name__ for t in tools_list]}",
            )

        # Some toolkits gate their writes on the chat approval flow and are not run directly.
        # A JSONResponse, because the broad except below would turn an HTTPException into a 500.
        if not getattr(toolkit, "allow_direct_invocation", True):
            return JSONResponse(status_code=status.HTTP_403_FORBIDDEN, content={"detail": "Use chat for this toolkit."})

        # Check if method exists
        if not hasattr(toolkit, method_name):
            raise HTTPException(
                status_code=404,
                detail=f"Method '{method_name}' not found in toolkit '{toolkit_name}'. Available methods: {[m for m in dir(toolkit) if not m.startswith('_')]}",
            )

        # Check if method requires confirmation
        requires_confirmation = False
        if hasattr(toolkit, "requires_confirmation_tools"):
            requires_confirmation = method_name in toolkit.requires_confirmation_tools

        # Override confirmation requirement if skip_confirmation flag is set
        if skip_confirmation:
            logging.info(f"[toolkit/run] Skipping confirmation for {method_name} due to skip_confirmation flag")
            requires_confirmation = False

        logging.info(f"[toolkit/run] Method {method_name} requires_confirmation={requires_confirmation}")

        # If confirmation required, cache execution context
        if requires_confirmation:
            execution_id = str(uuid.uuid4())

            with _toolkit_execution_lock:
                _toolkit_execution_cache[execution_id] = {
                    "toolkit": toolkit,
                    "method_name": method_name,
                    "method_kwargs": method_kwargs,
                    "user_id": user_id,
                    "session_id": session_id,
                    "organizer_email": organizer_email,
                    "timestamp": time.time(),
                }

            logging.info(f"[toolkit/run] Cached execution {execution_id} for confirmation")

            return ToolkitConfirmRequest(
                execution_id=execution_id, toolkit_name=toolkit_name, method_name=method_name, args=method_kwargs
            )

        method = getattr(toolkit, method_name)
        result = method(**method_kwargs)
        logging.info(f"[toolkit/run] Method {method_name} executed successfully")
        return ToolkitExecutionResponse(
            status="success", message=f"[toolkit/run] Method {method_name} executed successfully", result=result
        )

    except Exception as e:
        logging.exception(f"Error executing toolkit method: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to execute toolkit method: {str(e)}",
        )


@v2_agents_router.post("/{agent_id}/toolkit/confirm", response_model=ToolkitExecutionResponse)
async def confirm_toolkit_method_v2(agent_id: str, body: ToolkitConfirmRequest, db: Session = Depends(get_db)):
    """
    Confirm toolkit method execution.

    Args:
        agent_id: The ID of the agent
        body: ToolkitConfirmRequest with confirmation details
        db: Database session

    Returns:
        ToolkitExecutionResponse with confirmation results
    """
    try:
        logging.info(f"Toolkit confirmation request: {body.toolkit_name}.{body.method_name} for agent {agent_id}")

        # Retrieve cached execution
        with _toolkit_execution_lock:
            execution = _toolkit_execution_cache.get(body.execution_id)

        if execution is None:
            raise HTTPException(
                status_code=404,
                detail=f"Execution {body.execution_id} not found in cache. It may have expired or been already executed.",
            )

        # Extract cached data
        toolkit = execution["toolkit"]
        method_name = execution["method_name"]
        method_kwargs = execution["method_kwargs"].copy()  # Copy to avoid modifying cache
        timestamp = execution.get("timestamp", 0)

        # Check if execution has expired (e.g., 1 hour TTL)
        ttl_seconds = 3600  # 1 hour
        if time.time() - timestamp > ttl_seconds:
            with _toolkit_execution_lock:
                _toolkit_execution_cache.pop(body.execution_id, None)
            raise HTTPException(
                status_code=410,
                detail=f"Execution {body.execution_id} has expired. Please initiate a new execution.",
            )

        # Update parameters if provided
        if body.args:
            logging.info(f"[toolkit/confirm] Updating args: {body.args}")
            method_kwargs.update(body.args)

        # Execute the method
        method = getattr(toolkit, method_name)
        result = method(**method_kwargs)
        logging.info(f"[toolkit/confirm] Method {method_name} executed successfully")

        # Remove from cache on success
        with _toolkit_execution_lock:
            _toolkit_execution_cache.pop(body.execution_id, None)

        return ToolkitExecutionResponse(
            status="status", message=f"[toolkit/confirm] Method {method_name} executed successfully", result=result
        )

    except Exception as e:
        logging.exception(f"Error confirming toolkit method: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to confirm toolkit method: {str(e)}",
        )


@v2_agents_router.delete("/{agent_id}/cache", status_code=status.HTTP_200_OK)
async def clear_agent_cache_v2(agent_id: str, user_id: Optional[str] = None, session_id: Optional[str] = None):
    """
    Clear agent cache for a specific agent or all agents.

    Args:
        agent_id: The ID of the agent (or "*" for all agents)
        user_id: Optional user ID filter
        session_id: Optional session ID filter

    Returns:
        dict with status and message
    """
    try:
        logging.info(f"Cache clear request for agent: {agent_id}")

        with _cache_lock:
            if agent_id == "*":
                # Clear all caches
                _agent_cache.clear()
                _run_cache.clear()
                _toolkit_execution_cache.clear()
                logging.info("Cleared all agent, run caches and toolkit execution cache.")
                return {"status": "success", "message": "All caches cleared"}
            else:
                # Clear specific agent caches
                keys_to_remove = _cached_keys_of(agent_id)
                for key in keys_to_remove:
                    del _agent_cache[key]
                logging.info(f"Cleared {len(keys_to_remove)} cache entries for agent {agent_id}")
                return {
                    "status": "success",
                    "message": f"Cleared {len(keys_to_remove)} cache entries for agent {agent_id}",
                }

    except Exception as e:
        logging.exception(f"Error clearing cache for agent {agent_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to clear cache: {str(e)}"
        )


@v2_agents_router.get("/{agent_id}/cache/info", status_code=status.HTTP_200_OK)
async def get_cache_info_v2(agent_id: str):
    """
    Get cache information for a specific agent or all agents.

    Args:
        agent_id: The ID of the agent (or "*" for all agents)

    Returns:
        dict with cache statistics
    """
    try:
        logging.info(f"Cache info request for agent: {agent_id}")

        with _cache_lock:
            if agent_id == "*":
                # Return all cache info
                return {
                    "agent_cache_count": len(_agent_cache),
                    "run_cache_count": len(_run_cache),
                    "agent_cache_keys": list(_agent_cache.keys()),
                    "run_cache_keys": list(_run_cache.keys()),
                }
            else:
                # Return specific agent cache info
                matching_keys = _cached_keys_of(agent_id)
                return {
                    "agent_id": agent_id,
                    "agent_cache_count": len(matching_keys),
                    "agent_cache_keys": matching_keys,
                }

    except Exception as e:
        logging.exception(f"Error getting cache info for agent {agent_id}: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"Failed to get cache info: {str(e)}"
        )


@v2_agents_router.post("/{agent_id}/session/clear", response_model=ClearSessionResponse, status_code=status.HTTP_200_OK)
async def clear_session_v2(agent_id: str, body: ClearSessionRequest, db: Session = Depends(get_db)):
    """
    Delete persisted conversation history from the same storage used by chat.

    A session_id selects one session; user_id alone selects that user's sessions
    for this agent. With both, the session must belong to that user. Missing or
    blank selectors return 400; no matching deletion returns 404. Separate user
    memories, account tokens and knowledge are not cleared.

    Each session deletion commits independently. On a storage error, stop and
    return 500 with the number already deleted; a retry targets the remaining
    sessions. Sessions created concurrently after selection are not included.

    Args:
        agent_id: The ID of the agent
        body: ClearSessionRequest with optional user_id and session_id
        db: Database session

    Returns:
        ClearSessionResponse with status and message
    """
    deleted_count = 0
    try:
        if body.user_id is None and body.session_id is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provide user_id or session_id")
        if any(value is not None and not value.strip() for value in (body.user_id, body.session_id)):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="user_id and session_id must not be blank"
            )

        logging.info(
            "Session clear request for agent: %s, user: %s, session: %s",
            _log_safe(agent_id),
            _log_safe(body.user_id),
            _log_safe(body.session_id),
        )

        # Validate agent exists
        db_agent = get_agent_info(db, agent_id)
        if not db_agent:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Agent {agent_id} not found")

        prompt = _get_agent_prompt(db, agent_id, str(db_agent.prompt_service_id))
        session_table_name = slug_to_table_name(f"a_{prompt.name}_agent")
        storage = get_agent_db(session_table_name)
        if body.session_id is not None:
            session_ids = [body.session_id]
        else:
            sessions, _ = cast(
                tuple[List[Dict[str, Any]], int],
                storage.get_sessions(
                    session_type=SessionType.AGENT,
                    component_id=prompt.name,
                    user_id=body.user_id,
                    deserialize=False,
                    include_runs=False,
                ),
            )
            session_ids = [session["session_id"] for session in sessions]

        for session_id in session_ids:
            session = cast(
                Optional[Dict[str, Any]],
                storage.get_session(session_id=session_id, user_id=body.user_id, deserialize=False, runs_limit=0),
            )
            # Different prompt names can normalize to the same table. Never
            # clear a row belonging to another prompt in that shared table.
            if session is None or session.get("agent_id") != prompt.name:
                continue
            # Keep the owner predicate on the delete itself, including after a
            # user-only lookup: ownership may change between reading and deleting.
            if storage.delete_session(session_id=session_id, user_id=body.user_id):
                deleted_count += 1

        if not deleted_count:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"No matching sessions for agent {agent_id}"
            )

        logging.info("Deleted %s session(s) for agent %s", deleted_count, _log_safe(agent_id))
        return ClearSessionResponse(
            status="success", message=f"Cleared {deleted_count} session(s) for agent {agent_id}"
        )

    except HTTPException:
        raise
    except Exception:
        logging.exception(
            "Error clearing sessions for agent %s after %s deletion(s)", _log_safe(agent_id), deleted_count
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to clear sessions for agent {agent_id}; {deleted_count} session(s) already deleted. "
            "Retry to clear remaining sessions.",
        )
