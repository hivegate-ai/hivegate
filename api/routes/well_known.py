"""OIDC discovery and JWKS endpoints for MCP Toolbox delegated authentication."""

from fastapi import APIRouter, Request

from api.services.toolbox_auth import get_jwks, get_openid_configuration

well_known_router = APIRouter(tags=["OIDC"])


@well_known_router.get("/.well-known/openid-configuration")
async def openid_configuration(request: Request):
    """OIDC discovery document for MCP Toolbox JWT validation."""
    base_url = str(request.base_url).rstrip("/")
    return get_openid_configuration(base_url=base_url)


@well_known_router.get("/.well-known/jwks.json")
async def jwks():
    """Public JSON Web Key Set for verifying delegated Toolbox JWTs."""
    return get_jwks()
