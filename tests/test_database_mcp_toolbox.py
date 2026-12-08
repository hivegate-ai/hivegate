"""Tests for HiveGate Issue #197: PostgreSQL and MySQL via Google MCP Toolbox for Databases."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from api.routes.well_known import well_known_router
from api.services.toolbox_auth import (
    JWTValidationError,
    get_jwks,
    get_openid_configuration,
    mint_user_jwt,
    resolve_delegated_user_id,
    verify_user_jwt,
)

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples" / "database-mcp"


class TestDelegatedJWTIssuer:
    """Identity propagation: RS256 JWT minting, verification, and JWKS discovery."""

    def test_mint_and_verify_valid_user_jwt(self):
        token = mint_user_jwt("alice")
        claims = verify_user_jwt(token)
        assert claims["sub"] == "alice"
        assert claims["iss"] == "https://hivegate.local"
        assert claims["aud"] == "mcp-toolbox"
        assert claims["exp"] > claims["iat"]

    def test_rejects_empty_user_id(self):
        with pytest.raises(ValueError, match="non-empty user_id"):
            mint_user_jwt("   ")

    def test_extra_claims_cannot_override_reserved_claims(self):
        token = mint_user_jwt("alice", extra_claims={"sub": "bob", "iss": "evil", "role": "reader"})
        claims = verify_user_jwt(token)
        assert claims["sub"] == "alice"
        assert claims["iss"] == "https://hivegate.local"
        assert claims["role"] == "reader"

    def test_rejects_malformed_token(self):
        with pytest.raises(JWTValidationError, match="Malformed"):
            verify_user_jwt("not.a.valid.jwt.here")
        with pytest.raises(JWTValidationError, match="Missing or malformed"):
            verify_user_jwt("")

    def test_rejects_tampered_signature(self):
        token = mint_user_jwt("alice")
        header, payload, sig = token.split(".")
        tampered_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
        with pytest.raises(JWTValidationError, match="Invalid JWT signature"):
            verify_user_jwt(f"{header}.{payload}.{tampered_sig}")

    def test_rejects_wrong_issuer_and_audience(self):
        token = mint_user_jwt("alice")
        with pytest.raises(JWTValidationError, match="Invalid JWT issuer"):
            verify_user_jwt(token, issuer="https://other.example.com")
        with pytest.raises(JWTValidationError, match="Invalid JWT audience"):
            verify_user_jwt(token, audience="other-audience")

    def test_rejects_expired_token(self):
        token = mint_user_jwt("alice")
        claims = verify_user_jwt(token)
        with pytest.raises(JWTValidationError, match="Expired JWT"):
            verify_user_jwt(token, now=int(claims["exp"]) + 1)

    def test_rejects_not_before_future_token(self):
        token = mint_user_jwt("alice")
        claims = verify_user_jwt(token)
        with pytest.raises(JWTValidationError, match="not yet valid"):
            verify_user_jwt(token, now=int(claims["nbf"]) - 10)

    def test_concurrent_alice_and_bob_tokens_isolated(self):
        async def _mint_both():
            t_alice, t_bob = await asyncio.gather(
                asyncio.to_thread(mint_user_jwt, "alice"),
                asyncio.to_thread(mint_user_jwt, "bob"),
            )
            return t_alice, t_bob

        t_alice, t_bob = asyncio.run(_mint_both())
        assert verify_user_jwt(t_alice)["sub"] == "alice"
        assert verify_user_jwt(t_bob)["sub"] == "bob"
        assert t_alice != t_bob

    def test_jwks_and_openid_discovery_endpoints(self):
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(well_known_router)
        client = TestClient(app)

        oidc = client.get("/.well-known/openid-configuration")
        assert oidc.status_code == 200
        oidc_data = oidc.json()
        assert oidc_data["jwks_uri"].endswith("/.well-known/jwks.json")
        assert "RS256" in oidc_data["id_token_signing_alg_values_supported"]

        jwks_resp = client.get("/.well-known/jwks.json")
        assert jwks_resp.status_code == 200
        keys = jwks_resp.json()["keys"]
        assert len(keys) == 1
        assert keys[0]["kty"] == "RSA"
        assert keys[0]["alg"] == "RS256"
        assert keys[0]["use"] == "sig"

        # Sanity check helper functions directly
        assert get_jwks()["keys"][0]["kid"] == keys[0]["kid"]
        assert (
            get_openid_configuration("http://hivegate:8000")["jwks_uri"] == "http://hivegate:8000/.well-known/jwks.json"
        )


class TestAPIKeyIdentityAuthorization:
    """User-owned API keys cannot impersonate other users; service keys require delegation scope."""

    def test_alice_key_requesting_alice_succeeds(self):
        alice_key = SimpleNamespace(owner_id="alice", scopes=None)
        uid = resolve_delegated_user_id(alice_key, "alice")
        assert uid == "alice"
        assert verify_user_jwt(mint_user_jwt(uid))["sub"] == "alice"

    def test_alice_key_requesting_bob_rejected(self):
        alice_key = SimpleNamespace(owner_id="alice", scopes=None)
        with pytest.raises(PermissionError, match="cannot act as a different user"):
            resolve_delegated_user_id(alice_key, "bob")

    def test_bob_key_requesting_bob_succeeds(self):
        bob_key = SimpleNamespace(owner_id="bob", scopes=None)
        uid = resolve_delegated_user_id(bob_key, "bob")
        assert uid == "bob"
        assert verify_user_jwt(mint_user_jwt(uid))["sub"] == "bob"

    def test_service_key_with_delegation_scope_succeeds(self):
        svc_key = SimpleNamespace(owner_id=None, scopes='["agents:delegate"]')
        assert resolve_delegated_user_id(svc_key, "alice") == "alice"

    def test_service_key_without_delegation_scope_rejected(self):
        svc_key = SimpleNamespace(owner_id=None, scopes='["agents:read"]')
        with pytest.raises(PermissionError, match="not authorized for user delegation"):
            resolve_delegated_user_id(svc_key, "alice")


class TestReadOnlyApprovalEnforcement:
    """Any MCP tool without readOnlyHint: true must require human approval."""

    def test_enforces_approval_unless_read_only_hint_is_strictly_true(self):
        # Import directly from agents.agent if agno is available; otherwise skip
        try:
            from agents.agent import enforce_mcp_read_only_approval
        except ModuleNotFoundError:
            pytest.skip("agno not installed in this environment")

        ro_func = SimpleNamespace(requires_confirmation=False, annotations={"readOnlyHint": True})
        rw_func = SimpleNamespace(requires_confirmation=False, annotations={"readOnlyHint": False})
        missing_func = SimpleNamespace(requires_confirmation=False, annotations=None)
        malformed_func = SimpleNamespace(requires_confirmation=False, annotations={"readOnlyHint": "true"})

        tk = SimpleNamespace(
            functions={
                "get_my_customers": ro_func,
                "delete_customer": rw_func,
                "unknown_tool": missing_func,
                "string_hint_tool": malformed_func,
            },
            requires_confirmation_tools=[],
        )

        enforce_mcp_read_only_approval([tk])

        assert ro_func.requires_confirmation is False
        assert rw_func.requires_confirmation is True
        assert missing_func.requires_confirmation is True
        assert malformed_func.requires_confirmation is True
        assert set(tk.requires_confirmation_tools) == {
            "delete_customer",
            "unknown_tool",
            "string_hint_tool",
        }


class TestToolboxExampleConfigs:
    """Validate PostgreSQL and MySQL Toolbox YAML and Docker Compose configurations."""

    @pytest.mark.parametrize(
        "engine,kind,placeholder",
        [
            ("postgres", "postgres-sql", "$1"),
            ("mysql", "mysql-sql", "?"),
        ],
    )
    def test_toolbox_yaml_has_auth_and_prepared_statements(self, engine: str, kind: str, placeholder: str):
        cfg = yaml.safe_load((EXAMPLES_DIR / engine / "toolbox.yaml").read_text(encoding="utf-8"))
        assert "hivegate-oidc" in cfg["authServices"]
        assert cfg["authServices"]["hivegate-oidc"]["mcpEnabled"] is True

        expected_tools = {
            "get_my_customers",
            "get_customer_by_id",
            "search_my_orders",
            "get_order_summary",
            "get_my_order_count",
        }
        assert expected_tools.issubset(cfg["tools"].keys())

        for name in expected_tools:
            tool = cfg["tools"][name]
            assert tool["kind"] == kind
            assert "hivegate-oidc" in tool["authRequired"]
            assert tool["annotations"]["readOnlyHint"] is True
            assert placeholder in tool["statement"]
            owner_param = next(p for p in tool["parameters"] if p["name"] == "owner_id")
            assert owner_param["authServices"][0]["field"] == "sub"

    def test_compose_yaml_valid_and_pinned(self):
        compose = yaml.safe_load((EXAMPLES_DIR / "compose.yaml").read_text(encoding="utf-8"))
        services = compose["services"]
        assert {"postgres", "toolbox-postgres", "mysql", "toolbox-mysql"} == set(services.keys())
        for svc in services.values():
            assert ":latest" not in svc["image"]
