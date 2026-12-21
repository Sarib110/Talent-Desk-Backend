import logging
import os
import time
from typing import Optional

import jwt
from fastapi import HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from talentdesk.adapters.inbound.http.access import resolve_is_super_user
from talentdesk.domain.user import AuthenticatedUser

logger = logging.getLogger(__name__)


def _diagnostic_claims(token: str) -> dict:
    try:
        return jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except Exception as exc:
        return {"_decode_error": f"{type(exc).__name__}: {exc}"}


def _log_token_rejection(context: str, token: str, exc: Optional[BaseException], reason: str) -> None:
    claims = _diagnostic_claims(token) if token else {}
    now = int(time.time())
    exp = claims.get("exp") if isinstance(claims, dict) else None
    exp_info = ""
    if isinstance(exp, (int, float)):
        exp_info = f"exp={exp} now={now} expired_by_seconds={now - int(exp)}"
    email_claims = {k: v for k, v in claims.items() if "email" in k.lower()} if isinstance(claims, dict) else None
    logger.warning(
        "%s: REJECTED reason=%s exc_type=%s exc=%s token_len=%d token_prefix=%s "
        "claims_keys=%s iss=%s aud=%s user_id_claim=%s workspace_id_claim=%s "
        "UserId_claim=%s email_claims=%s %s",
        context,
        reason,
        type(exc).__name__ if exc else None,
        str(exc) if exc else None,
        len(token or ""),
        (token or "")[:16],
        sorted(claims.keys()) if isinstance(claims, dict) else claims,
        claims.get("iss") if isinstance(claims, dict) else None,
        claims.get("aud") if isinstance(claims, dict) else None,
        claims.get("user_id") if isinstance(claims, dict) else None,
        claims.get("workspace_id") if isinstance(claims, dict) else None,
        claims.get("UserId") if isinstance(claims, dict) else None,
        email_claims,
        exp_info,
    )


security = HTTPBearer(auto_error=False)

SECRET_KEY = os.environ.get("JWT_SECRET_KEY")
if not SECRET_KEY:
    raise RuntimeError(
        "JWT_SECRET_KEY environment variable is required. Set it to the secret the portal signs user tokens with."
    )
ALGORITHM = "HS256"


def _extract_bearer_token(request: Request, credentials) -> tuple[Optional[str], str]:
    xfa = request.headers.get("x-forwarded-authorization") or request.headers.get("X-Forwarded-Authorization")

    def _strip(v: str) -> str:
        v = v.strip()
        if v.lower().startswith("bearer "):
            return v[7:].strip()
        return v

    if xfa:
        return _strip(xfa), "x-forwarded-authorization"
    if credentials:
        return credentials.credentials, "security-credentials"
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    if auth:
        return _strip(auth), "authorization-header"
    query_token = (request.query_params.get("token") or "").strip()
    if query_token:
        return _strip(query_token), "query-token"
    return None, "none"


async def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Security(security),
) -> AuthenticatedUser:
    token, source = _extract_bearer_token(request, credentials)
    path = request.url.path
    if not token:
        logger.info(
            "get_current_user[%s]: REJECTED reason=no_token_found "
            "(checked X-Forwarded-Authorization, HTTPBearer credentials, Authorization header, ?token= — all empty) -> 401",
            path,
        )
        raise HTTPException(status_code=401, detail="Authentication required")

    try:
        payload = jwt.decode(
            token,
            SECRET_KEY,
            algorithms=[ALGORITHM],
            options={
                "verify_iss": False,
                "verify_aud": False,
            },
        )

        user_id: str = payload.get("user_id")
        workspace_id: str = payload.get("workspace_id")

        if user_id is None or workspace_id is None:
            _log_token_rejection(
                f"get_current_user[{path}] (token_source={source})",
                token,
                None,
                "signature_valid_but_missing_user_id_or_workspace_id_claim "
                "(likely a different token type — e.g. portal login JWT — not a Delve agent token) -> 401",
            )
            raise HTTPException(
                status_code=401,
                detail="Invalid token: missing required user_id or workspace_id claims",
            )

        email = payload.get("email")
        user = AuthenticatedUser(
            user_id=user_id,
            workspace_id=workspace_id,
            email=email,
            name=payload.get("name"),
            agent_code=payload.get("agent_code"),
            is_super_user=resolve_is_super_user(email),
            employee_number=payload.get("employee_number"),
            is_watermark_enabled=str(payload.get("is_watermark_enabled", "true")).lower() == "true",
            raw_token=token,
        )
        request.state.user = user
        logger.info(
            "get_current_user[%s]: ACCEPTED token_source=%s user_id=%s email=%s is_super_user=%s agent_code=%s",
            path,
            source,
            user_id,
            email,
            user.is_super_user,
            user.agent_code,
        )
        return user

    except jwt.ExpiredSignatureError as exc:
        _log_token_rejection(
            f"get_current_user[{path}] (token_source={source})", token, exc, "expired_signature -> 401"
        )
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidSignatureError as exc:
        _log_token_rejection(
            f"get_current_user[{path}] (token_source={source})",
            token,
            exc,
            "invalid_signature (token not signed with our JWT_SECRET_KEY — likely issued by a different service) -> 401",
        )
        raise HTTPException(status_code=401, detail="Invalid authentication token")
    except jwt.InvalidTokenError as exc:
        _log_token_rejection(
            f"get_current_user[{path}] (token_source={source})", token, exc, "invalid_token_other -> 401"
        )
        raise HTTPException(status_code=401, detail="Invalid authentication token")
    except HTTPException:
        raise
    except Exception as exc:
        _log_token_rejection(
            f"get_current_user[{path}] (token_source={source})", token, exc, "unexpected_exception -> 401"
        )
        raise HTTPException(status_code=401, detail="Authentication failed")
