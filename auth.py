"""Approver authentication. Slack identities originate from Bolt, not requests."""
from __future__ import annotations

import hmac
import json
import logging
import os
from functools import lru_cache
from urllib.parse import urlparse
from urllib.request import urlopen

from fastapi import Header, HTTPException

log = logging.getLogger(__name__)


def _string_map(name: str) -> dict[str, str]:
    value = json.loads(os.getenv(name, "{}"))
    if not isinstance(value, dict) or any(
        not isinstance(v, str) or not v.strip() or not k.strip() for k, v in value.items()
    ):
        raise ValueError(f"{name} must be a JSON object of nonempty strings")
    return value


def slack_unrestricted() -> bool:
    return os.getenv("ALLOW_ANY_SLACK_APPROVER", "").strip().lower() == "true"


def slack_approver_allowed(user_id: str, allowlist: set[str]) -> bool:
    return bool(user_id) and (user_id in allowlist if allowlist else slack_unrestricted())


def canonical_identity(identity: str) -> str:
    """Map verified identities in different channels to one principal, if configured."""
    return _string_map("APPROVER_IDENTITY_ALIASES").get(identity, identity)


def validate_auth_settings(allowlist: set[str]) -> None:
    _string_map("API_APPROVER_TOKENS")
    _string_map("APPROVER_IDENTITY_ALIASES")
    if os.getenv("OIDC_ISSUER"):
        import jwt  # noqa: F401 — fail at startup if the optional integration isn't usable
        if not os.getenv("OIDC_AUDIENCE"):
            raise ValueError("OIDC_AUDIENCE is required when OIDC_ISSUER is set")
        _https_url(os.environ["OIDC_ISSUER"])
        if os.getenv("OIDC_JWKS_URL"):
            _https_url(os.environ["OIDC_JWKS_URL"])
    if not allowlist and slack_unrestricted():
        log.warning("UNRESTRICTED SLACK APPROVALS ENABLED: any Slack user who sees a card can authorize cluster writes")


def _https_url(value: str) -> str:
    url = urlparse(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ValueError("OIDC URLs must use HTTPS and have no credentials or fragment")
    return value


@lru_cache(maxsize=8)
def _jwks_client(issuer: str, override: str):
    import jwt
    if not override:
        url = _https_url(issuer.rstrip("/") + "/.well-known/openid-configuration")
        with urlopen(url, timeout=4) as response:
            discovery = json.loads(response.read(64 * 1024 + 1))
        if discovery.get("issuer") != issuer:
            raise ValueError("Discovery issuer mismatch")
        override = discovery["jwks_uri"]
    return jwt.PyJWKClient(_https_url(override), timeout=4)


def _oidc_identity(token: str) -> str | None:
    issuer = os.getenv("OIDC_ISSUER")
    audience = os.getenv("OIDC_AUDIENCE")
    if not issuer or not audience:
        return None
    import jwt

    # Only keys configured by the deployment's issuer are trusted. Never use a
    # JWT-provided JWKS URL or a symmetric algorithm with a public signing key.
    algorithms = ["RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "EdDSA"]
    header = jwt.get_unverified_header(token)
    if header.get("alg") not in algorithms or not isinstance(header.get("kid"), str):
        return None
    key = _jwks_client(issuer, os.getenv("OIDC_JWKS_URL", "")).get_signing_key(header["kid"])
    if key.algorithm_name != header["alg"]:
        return None
    claims = jwt.decode(
        token, key.key, algorithms=[header["alg"]], issuer=issuer, audience=audience,
        options={"require": ["exp", "iss", "aud", "sub"]},
    )
    return f"oidc:{claims['sub']}" if claims["sub"] else None


def require_approver(authorization: str | None = Header(default=None)) -> str:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and token and len(token) <= 16384:
        try:
            identity = None
            for candidate, principal in _string_map("API_APPROVER_TOKENS").items():
                if hmac.compare_digest(candidate.encode(), token.encode()):
                    identity = principal
            identity = identity or _oidc_identity(token)
            if identity:
                return canonical_identity(identity)
        except Exception as exc:
            # Do not emit JWTs, token maps, key responses or exception messages.
            log.debug("Approver authentication failed (%s)", type(exc).__name__)
    raise HTTPException(401, "Valid approver bearer token required", headers={"WWW-Authenticate": "Bearer"})
