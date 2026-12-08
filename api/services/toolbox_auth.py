"""Delegated RS256 JWT issuer and OIDC/JWKS provider for MCP Toolbox for Databases.

HiveGate authenticates callers via X-API-Key and resolves a trusted user_id.
MCP Toolbox for Databases validates OIDC/JWT Bearer tokens against a JWKS endpoint
and binds claims (such as `sub`) to `authenticatedParams` in prepared-statement tools.

This module bridges the two without trusting client-supplied identity headers or
allowing LLM tool arguments to override the authenticated user.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from typing import Any, Dict, Optional

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

DEFAULT_ISSUER = "https://hivegate.local"
DEFAULT_AUDIENCE = "mcp-toolbox"
DEFAULT_TTL_SECONDS = 60

_lock = threading.Lock()
_cached_private_key: Optional[rsa.RSAPrivateKey] = None
_cached_kid: Optional[str] = None


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


def _int_to_b64url(value: int) -> str:
    byte_len = (value.bit_length() + 7) // 8 or 1
    return _b64url_encode(value.to_bytes(byte_len, "big"))


def _get_signing_key() -> tuple[rsa.RSAPrivateKey, str]:
    """Return the process-wide RS256 private key and its key ID (kid)."""
    global _cached_private_key, _cached_kid
    with _lock:
        if _cached_private_key is not None and _cached_kid is not None:
            return _cached_private_key, _cached_kid

        pem = os.environ.get("TOOLBOX_JWT_PRIVATE_KEY", "").strip()
        if pem:
            # Support escaped newlines in env vars
            pem_bytes = pem.replace("\\n", "\n").encode("utf-8")
            key = serialization.load_pem_private_key(pem_bytes, password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                raise ValueError("TOOLBOX_JWT_PRIVATE_KEY must be an RSA private key")
        else:
            if os.environ.get("ENVIRONMENT", "").lower() == "production" or os.environ.get(
                "TOOLBOX_JWT_REQUIRE_PERSISTENT_KEY", ""
            ).lower() in ("true", "1", "yes"):
                raise RuntimeError("TOOLBOX_JWT_PRIVATE_KEY must be configured in production")
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

        pub_der = key.public_key().public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        kid = os.environ.get("TOOLBOX_JWT_KEY_ID", "").strip() or hashlib.sha256(pub_der).hexdigest()[:16]
        _cached_private_key = key
        _cached_kid = kid
        return key, kid


def get_issuer() -> str:
    return os.environ.get("TOOLBOX_JWT_ISSUER", DEFAULT_ISSUER).strip() or DEFAULT_ISSUER


def get_audience() -> str:
    return os.environ.get("TOOLBOX_JWT_AUDIENCE", DEFAULT_AUDIENCE).strip() or DEFAULT_AUDIENCE


def get_ttl_seconds() -> int:
    raw = os.environ.get("TOOLBOX_JWT_TTL_SECONDS", str(DEFAULT_TTL_SECONDS)).strip()
    try:
        ttl = int(raw)
        return max(10, min(ttl, 3600))
    except ValueError:
        return DEFAULT_TTL_SECONDS


def get_jwks() -> Dict[str, Any]:
    """Return the public JSON Web Key Set for verifying delegated Toolbox JWTs."""
    key, kid = _get_signing_key()
    pub_numbers = key.public_key().public_numbers()
    return {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_to_b64url(pub_numbers.n),
                "e": _int_to_b64url(pub_numbers.e),
            }
        ]
    }


def get_openid_configuration(base_url: Optional[str] = None) -> Dict[str, Any]:
    """Return OIDC discovery metadata pointing to HiveGate's JWKS endpoint."""
    issuer = get_issuer()
    jwks_base = (base_url or issuer).rstrip("/")
    return {
        "issuer": issuer,
        "jwks_uri": f"{jwks_base}/.well-known/jwks.json",
        "id_token_signing_alg_values_supported": ["RS256"],
        "response_types_supported": ["id_token"],
        "subject_types_supported": ["public"],
    }


def mint_user_jwt(user_id: str, extra_claims: Optional[Dict[str, Any]] = None) -> str:
    """Mint a short-lived RS256 JWT bound to the authenticated user_id."""
    clean_user_id = (user_id or "").strip()
    if not clean_user_id:
        raise ValueError("Cannot mint delegated JWT without a non-empty user_id")

    key, kid = _get_signing_key()
    now = int(time.time())
    ttl = get_ttl_seconds()

    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    payload: Dict[str, Any] = {
        "iss": get_issuer(),
        "aud": get_audience(),
        "sub": clean_user_id,
        "iat": now,
        "nbf": now,
        "exp": now + ttl,
        "jti": str(uuid.uuid4()),
    }
    if extra_claims:
        for k, v in extra_claims.items():
            if k not in ("iss", "aud", "sub", "iat", "nbf", "exp", "jti"):
                payload[k] = v

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


class JWTValidationError(ValueError):
    """Raised when a delegated JWT fails signature or claim validation."""


def resolve_delegated_user_id(api_key: Any, requested_user_id: Optional[str]) -> str:
    """Resolve the authoritative user_id for delegated MCP Toolbox JWTs.

    - User-owned API keys (owner_id set) are bound to api_key.owner_id and
      cannot impersonate another user.
    - Service/tenant keys (owner_id is None) may delegate to requested_user_id
      unless their scopes explicitly restrict delegation.
    """
    req_uid = (requested_user_id or "").strip()
    if api_key is not None:
        owner_id = (getattr(api_key, "owner_id", None) or "").strip()
        if owner_id:
            if req_uid and req_uid != owner_id:
                raise PermissionError("User-owned API key cannot act as a different user")
            return owner_id

        raw_scopes = getattr(api_key, "scopes", None)
        if raw_scopes:
            try:
                scopes = json.loads(raw_scopes) if isinstance(raw_scopes, str) else list(raw_scopes)
            except Exception:
                scopes = []
            if scopes and not any(s in ("*", "agents:delegate", "delegate") for s in scopes):
                raise PermissionError("Service API key is not authorized for user delegation")

    if not req_uid:
        raise ValueError("Authenticated user_id is required for delegated JWT MCP server")
    return req_uid


def verify_user_jwt(
    token: str,
    *,
    issuer: Optional[str] = None,
    audience: Optional[str] = None,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Verify a delegated RS256 JWT's signature, issuer, audience, exp, nbf, and sub."""
    if not token or not isinstance(token, str):
        raise JWTValidationError("Missing or malformed token")

    parts = token.split(".")
    if len(parts) != 3:
        raise JWTValidationError("Malformed JWT structure")

    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        signature = _b64url_decode(sig_b64)
    except Exception as exc:
        raise JWTValidationError("Invalid JWT encoding") from exc

    if header.get("alg") != "RS256":
        raise JWTValidationError("Unsupported JWT algorithm")

    key, _ = _get_signing_key()
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    try:
        key.public_key().verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as exc:
        raise JWTValidationError("Invalid JWT signature") from exc

    expected_iss = issuer or get_issuer()
    if payload.get("iss") != expected_iss:
        raise JWTValidationError("Invalid JWT issuer")

    expected_aud = audience or get_audience()
    aud = payload.get("aud")
    if isinstance(aud, list):
        if expected_aud not in aud:
            raise JWTValidationError("Invalid JWT audience")
    elif aud != expected_aud:
        raise JWTValidationError("Invalid JWT audience")

    current_time = int(time.time()) if now is None else now
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)) or current_time >= exp:
        raise JWTValidationError("Expired JWT")

    nbf = payload.get("nbf")
    if nbf is not None and (not isinstance(nbf, (int, float)) or current_time < nbf):
        raise JWTValidationError("JWT not yet valid")

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise JWTValidationError("Missing subject claim")

    return payload
