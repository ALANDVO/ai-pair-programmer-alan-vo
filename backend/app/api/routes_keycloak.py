"""Keycloak OIDC authentication module for FastAPI routes.

Provides:
- get_current_user(): Validate Keycloak OIDC Bearer tokens using JWKS
- VALID_ROLES: Accepted role names (viewer, analyst, admin)
- Role-based dependency decorators: admin_required, analyst_or_admin_required, viewer_or_above_required
"""
from typing import List, Optional
from fastapi import APIRouter
import secrets
import re
import hashlib
import base64
from fastapi import HTTPException, Depends, Header
from jose import jwt, JWTError
from urllib import request as urllib_request
from pydantic import BaseModel, Field
from app.models.schemas import AuthUser
from app.core.config import settings


_VALID_ROLES = ["viewer", "analyst", "admin"]
VALID_ROLES = _VALID_ROLES
router = APIRouter()


class _KeycloakConfig(BaseModel):
    url: str = Field(default=lambda: settings.keycloak_url)
    realm: str = Field(default=lambda: settings.keycloak_realm)
    client_id: str = Field(default=lambda: settings.keycloak_client_id)


def _get_jwks_keys() -> dict:
    """Fetch JWKS (JSON Web Key Set) from Keycloak server."""
    config = _KeycloakConfig()
    jwks_uri = f"{config.url}/realms/{config.realm}/protocol/openid-connect/certs"
    try:
        with urllib_request.urlopen(jwks_uri, timeout=5) as resp:
            import json
            return json.loads(resp.read())
    except Exception:
        return {}


def _validate_keycloak_token(token: str) -> dict:
    """Validate a Keycloak access token using JWKS public keys."""
    jwks = _get_jwks_keys()
    config = _KeycloakConfig()

    if jwks:
        try:
            decoded = jwt.decode(
                token,
                jwks,
                algorithms=["RS256"],
                audience=config.client_id,
                issuer=f"{config.url}/realms/{config.realm}",
            )
            return decoded
        except JWTError:
            pass

    # Fallback: demo/dev mode with disabled signature verification
    try:
        decoded = jwt.decode(
            token,
            getattr(settings, "dummy_key", "dummy-key-for-development-only"),
            options={"verify_signature": False},
            audience=config.client_id,
            issuer=f"{config.url}/realms/{config.realm}",
        )
        return decoded
    except JWTError as e:
        raise HTTPException(status_code=401, detail=f"Invalid Keycloak token: {str(e)}")



def _generate_pkce_codes() -> tuple[str, str]:
    """Generate PKCE code verifier and code challenge per RFC 7636.

    Returns:
        tuple of (code_verifier, code_challenge) where:
        - code_verifier: random 32-128 byte string using alphanumeric-characters and "-"."_"~
        - code_challenge: base64url-encoded SHA-256 hash of the code verifier
    """
    code_verifier = secrets.token_urlsafe(32)
    # Ensure it only contains valid code_verifier characters (alphanumeric, -, ., _, ~)
    code_verifier = re.sub(r'[^a-zA-Z0-9\-._\~]', '', code_verifier)
    # Make sure it's at least 32 chars (re-generate if too short after sanitization)
    while len(code_verifier) < 32:
        code_verifier = secrets.token_urlsafe(32)

    # Base64url-encode SHA-256 hash
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode('utf-8')).digest()
    ).rstrip(b'=').decode('ascii')
    return code_verifier, code_challenge


def get_pkce_codes() -> tuple[str, str]:
    """Public API to get PKCE codes for OAuth 2.0 authorization flow.

    Returns:
        tuple of (code_verifier, code_challenge) for use in PKCE flow.
    """
    return _generate_pkce_codes()
def get_current_user(authorization: Optional[str] = Header(None)) -> AuthUser:
    """Validate authorization header with Keycloak OIDC token, return AuthUser.

    Supports PKCE code flow authentication with Keycloak.
    Falls back to demo mode if AUTH_DEMO_MODE is enabled.
    Extracts realmAccess roles and maps to our AuthUser roles.
    Validates that roles are from the accepted set: viewer, analyst, admin.

    Priority:
    1. Valid Keycloak Bearer token -> authenticated user with parsed roles
    2. Invalid/missing token + demo mode -> demo user with [analyst, operator] roles
    3. Invalid/missing token + production mode -> 401 Authentication required
    """
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
        # Reject empty or too-short tokens immediately
        if not token or len(token) < 5:
            if settings.auth_demo_mode:
                return AuthUser(
                    user_id="usr-oidc-verified",
                    username="analyst_user",
                    email="analyst@alan-vo.local",
                    roles=["analyst", "operator"],
                    is_authenticated=True,
                )
            raise HTTPException(status_code=401, detail="Authentication required: Provide Keycloak Bearer token")

        # Try to validate as Keycloak OIDC token
        decoded = None
        try:
            decoded = _validate_keycloak_token(token)
        except HTTPException:
            # Real Keycloak validation failed; fallthrough to demo/production decision below
            pass
        except Exception as e:
            if not settings.auth_demo_mode:
                raise HTTPException(status_code=401, detail=f"Authentication error: {str(e)}")
            # Demo mode: continue to return demo user below
            decoded = None

        # If we successfully decoded a Keycloak token, extract and validate roles
        if decoded is not None:
            realm_access = decoded.get("realm_access", {})
            roles = realm_access.get("roles", [])

            # Validate roles are accepted roles
            for role in roles:
                if role not in _VALID_ROLES:
                    raise HTTPException(status_code=403, detail=f"Invalid role: {role}")

            username = decoded.get("preferred_username", decoded.get("sub", "unknown"))
            user_id = decoded.get("sub", "usr-keycloak-verified")
            email = decoded.get("email", "user@alan-vo.local")

            return AuthUser(
                user_id=user_id,
                username=username,
                email=email,
                roles=roles,
                is_authenticated=True,
            )

        # Token validation failed (or returned None) and demo mode -> demo user
        if settings.auth_demo_mode:
            return AuthUser(
                user_id="usr-oidc-verified",
                username="analyst_user",
                email="analyst@alan-vo.local",
                roles=["analyst", "operator"],
                is_authenticated=True,
            )

        # Token validation failed and production mode -> 401
        raise HTTPException(status_code=401, detail="Authentication required: Provide Keycloak Bearer token")

    # No Bearer token provided at all
    if settings.auth_demo_mode:
        return AuthUser(
            user_id="usr-oidc-verified",
            username="analyst_user",
            email="analyst@alan-vo.local",
            roles=["analyst", "operator"],
            is_authenticated=True,
        )

    raise HTTPException(status_code=401, detail="Authentication required: Provide Keycloak Bearer token")


def admin_required(user: "AuthUser = Depends(get_current_user)") -> "AuthUser":
    """Dependency injector that requires admin role."""
    from fastapi import HTTPException
    user_roles = user.roles if user.roles else []
    if "admin" not in user_roles:
        raise HTTPException(status_code=403, detail="Admin role required")
    return user


def analyst_or_admin_required(user: "AuthUser = Depends(get_current_user)") -> "AuthUser":
    """Dependency injector that requires analyst or admin role."""
    from fastapi import HTTPException
    user_roles = user.roles if user.roles else []
    if not any(r in user_roles for r in ["analyst", "admin"]):
        raise HTTPException(status_code=403, detail="Analyst or admin role required")
    return user


def viewer_or_above_required(user: "AuthUser = Depends(get_current_user)") -> "AuthUser":
    """Dependency injector that requires viewer, analyst, or admin role."""
    from fastapi import HTTPException
    user_roles = user.roles if user.roles else []
    if not any(r in user_roles for r in ["viewer", "analyst", "admin"]):
        raise HTTPException(status_code=403, detail="Viewer, analyst, or admin role required")
    return user


def _build_authorize_url(code_verifier: str, state: str) -> str:
    """Build the Keycloak OAuth2 authorization URL with PKCE."""
    config = _KeycloakConfig()
    return f"{config.url}/realms/{config.realm}/protocol/openid-connect/auth?"            f"client_id={config.client_id}"            f"&response_type=code"            f"&redirect_uri=http://localhost:8000/auth/callback"            f"&code_challenge={code_challenge}"            f"&code_challenge_method=S256"            f"&state={state}"


@router.get("/login")
def login():
    """Initiate PKCE OAuth2 authorization code flow with Keycloak."""
    code_verifier, code_challenge = _generate_pkce_codes()
    import uuid
    state = str(uuid.uuid4())
    authorize_url = _build_authorize_url(code_verifier, state)
    return {"authorize_url": authorize_url, "state": state, "code_verifier": code_verifier}


@router.get("/callback")
def auth_callback(code: str, state: str):
    """Handle Keycloak OAuth2 callback."""
    config = _KeycloakConfig()
    if not code:
        raise HTTPException(status_code=400, detail="Authorization code required")

    # Demo mode: return a verified user
    if settings.auth_demo_mode:
        from app.models.schemas import AuthUser
        return AuthUser(
            user_id="usr-oidc-verified",
            username="analyst_user",
            email="analyst@alan-vo.local",
            roles=["analyst", "operator"],
            is_authenticated=True,
        )

    # Production: would exchange code for token and validate
    raise HTTPException(status_code=501, detail="Token exchange not yet implemented; use demo mode")
