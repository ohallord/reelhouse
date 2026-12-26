import os
import time
from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Response, Request, status
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from media_manager.database import get_async_db
from media_manager.models import User, PasskeyCredential, RecoveryCode
from media_manager.permissions import ALL as ALL_PERMISSIONS, effective_permissions, has_permission
from media_manager.config import INITIAL_ADMIN_USER, INITIAL_ADMIN_PASSWORD
from media_manager.web.services import auth_challenges, totp
from media_manager.web.services.rate_limit import SlidingWindowLimiter, enforce, pad_to_floor
from media_manager.web.services.auth import (
    MIN_PASSWORD_LENGTH, hash_password, verify_password, create_access_token, decode_access_token
)

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

class LoginRequest(BaseModel):
    username: str
    password: str

def _request_token(request: Request) -> Optional[str]:
    token = request.cookies.get("access_token")
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]
    return token


FRESH_SESSION_SECONDS = 600


def signed_in_at(request: Request) -> int:
    """When this session's sign-in happened (0 when unknown)."""
    token = _request_token(request)
    payload = decode_access_token(token) if token else None
    return int((payload or {}).get("iat") or 0)


async def get_current_user_optional(request: Request, db: AsyncSession = Depends(get_async_db)) -> Optional[User]:
    token = _request_token(request)
    if not token:
        return None

    payload = decode_access_token(token)
    if not payload or "sub" not in payload:
        return None

    user_id = payload["sub"]
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    # Tokens issued before the last password change are revoked.
    if payload.get("tv", 0) != (user.token_version or 0):
        return None
    return user


def cookie_secure(request: Request) -> bool:
    """Mark the cookie Secure when the browser reached us over HTTPS (directly or via the ingress)."""
    mode = (os.getenv("COOKIE_SECURE") or "auto").strip().lower()
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or proto == "https"


def issue_session(user: User, request: Request, response: Response, issued_at: Optional[int] = None) -> str:
    """Create the JWT for `user` and set it as the session cookie. Pass `issued_at` when
    re-issuing without a new sign-in, so the session does not count as fresh."""
    token = create_access_token({
        "sub": user.id, "username": user.username, "role": user.role,
        "tv": user.token_version or 0,
        "iat": int(time.time()) if issued_at is None else issued_at,
    })
    response.set_cookie(
        key="access_token", value=token, httponly=True, samesite="lax",
        secure=cookie_secure(request),
    )
    return token


def revoke_sessions(user: User) -> None:
    """Invalidate every JWT issued to `user` so far."""
    user.token_version = (user.token_version or 0) + 1

async def get_current_user(user: Optional[User] = Depends(get_current_user_optional)) -> User:
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return user

async def get_current_active_user(user: User = Depends(get_current_user)) -> User:
    """
    Same as get_current_user, but also enforces a pending forced password
    change server-side. Use this (not get_current_user) for every route
    except the ones a user must still be able to reach while
    must_change_password is set: /auth/change-password itself (the only way
    to clear the flag), /auth/me (so the frontend can even discover the
    flag is set), /auth/logout, and the unauthenticated recovery flows.
    Without this, the flag was purely a client-side UI prompt that any
    direct API call (or a user who just ignores the modal) could bypass
    entirely.
    """
    # getattr, not direct attribute access: some tests override get_current_user
    # with lightweight fakes (dicts, MagicMocks) that don't carry every User
    # field - treat those as "not pending a reset" rather than erroring.
    if getattr(user, "must_change_password", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Password change required before continuing"
        )
    return user

async def admin_totp_blocked(db: AsyncSession, user) -> bool:
    """Non-raising form of the policy check: True for an admin who must enrol an
    authenticator. Read-only handlers that serve every role use it to treat such an
    admin as a non-admin (redact) instead of returning 403."""
    return await totp.enrol_required(db, user)


async def enforce_admin_totp_policy(db: AsyncSession, user: User) -> None:
    """403 totp_enrol_required for an admin without an authenticator while
    require_totp_for_admins is on. The one place the policy is enforced: call it from
    every dependency or handler that grants admin power. Routes built on
    get_current_active_user (/me, /logout, /auth/totp/*) stay open so the admin can enrol."""
    if await admin_totp_blocked(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="totp_enrol_required")


async def get_admin_user(user: User = Depends(get_current_active_user),
                         db: AsyncSession = Depends(get_async_db)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    await enforce_admin_totp_policy(db, user)
    return user


def require_permission(flag: int):
    """
    Dependency factory: 403 unless the (DB-loaded) user holds `flag`. Admins hold
    every permission. Permissions are never read from the JWT.
    """
    async def _require_permission(user: User = Depends(get_current_active_user),
                                  db: AsyncSession = Depends(get_async_db)) -> User:
        # An admin holds every permission, so the authenticator policy applies to them here too.
        await enforce_admin_totp_policy(db, user)
        if not has_permission(user, flag):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You do not have permission to do this")
        return user
    return _require_permission

import asyncio
import secrets
import logging
import time

logger = logging.getLogger(__name__)

_DUMMY_HASH = hash_password(secrets.token_hex(16))

# One-time codes for 2FA login and password reset live in the database
# (web/services/auth_challenges.py), not in this process, so any portal replica can
# verify a code another replica issued.
CODE_TTL_SECONDS = auth_challenges.CODE_TTL_SECONDS
MAX_CODE_ATTEMPTS = auth_challenges.MAX_CODE_ATTEMPTS
MAX_CODES_PER_WINDOW = auth_challenges.MAX_CODES_PER_WINDOW

# forgot-password never answers faster than this, so the extra database work done for a
# known username (rate-limit row, challenge row, two commits) cannot be timed.
FORGOT_MIN_SECONDS = 0.3

# Per-process (per-pod) flood limiters in front of the code endpoints; the hard limits
# (5 guesses per code, 5 codes per user per 10 minutes) are in the database and shared.
# They sit well above those limits so honest retries are never blocked. The IP is the
# direct peer address (behind an ingress that is the ingress, hence the generous caps).
_forgot_ip_limiter = SlidingWindowLimiter(30, 600)
_forgot_user_limiter = SlidingWindowLimiter(10, 600)
_verify_ip_limiter = SlidingWindowLimiter(60, 60)
_verify_token_limiter = SlidingWindowLimiter(10, 60)
# Code checks for a signed-in user (enrol, disable, regenerate), keyed by user id.
_totp_user_limiter = SlidingWindowLimiter(20, 60)
# Password sign-ins per direct peer (the whole ingress, when there is one), so generous.
# The hard limit (wrong passwords per username) is in the database.
_login_ip_limiter = SlidingWindowLimiter(120, 60)


def reset_rate_limiters() -> None:
    from media_manager.web.api import plex_signin
    plex_signin.reset_limiters()
    from media_manager.web.api import media_signin
    media_signin.reset_limiters()
    from media_manager.web.api import oidc_signin
    oidc_signin.reset_limiters()
    for lim in (_forgot_ip_limiter, _forgot_user_limiter, _verify_ip_limiter, _verify_token_limiter,
                _totp_user_limiter, _login_ip_limiter):
        lim.reset()


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _limit_verify(request: Request, temp_token: str) -> None:
    enforce(_verify_ip_limiter, _client_ip(request))
    enforce(_verify_token_limiter, auth_challenges.hash_token(temp_token))

class Verify2FARequest(BaseModel):
    temp_token: str
    code: str
    method: str = "email"  # "email" (emailed code), "totp" (authenticator app) or "recovery"

async def second_factor_challenge(db: AsyncSession, user: User) -> Optional[dict]:
    """The second-factor challenge for a user who has passed their first factor (password or
    Plex, Jellyfin or Emby), or None when they have no second factor. Shared by password and Plex sign-in so
    both always enforce the same rule. Raises 429 when challenges are rate limited."""
    if user.totp_enabled and user.totp_secret_enc:
        # Authenticator app: no code is generated or emailed. The challenge only proves the
        # password step passed; the code itself is checked against the user's TOTP secret.
        if not await auth_challenges.issue_allowed(db, "totp", user.id):
            raise HTTPException(status_code=429, detail="Too many sign-in attempts. Try again in a few minutes.")
        temp_token, _unused = await auth_challenges.issue(db, "totp", user.id)
        return {"status": "requires_2fa", "two_factor_method": "totp", "temp_token": temp_token}

    if user.two_factor_enabled:
        if not await auth_challenges.issue_allowed(db, "2fa", user.id):
            raise HTTPException(status_code=429, detail="Too many verification codes requested. Try again in a few minutes.")
        temp_token, code = await auth_challenges.issue(db, "2fa", user.id)

        # There is no SMS sender, so a "phone" second factor is delivered by email too.
        # Without this the code was generated and never sent.
        if user.email and user.two_factor_method in ("email", "phone"):
            from media_manager.web.services.email import send_email_notification
            logging.info(f"[2FA_CODE] Verification code for user {user.username} sent via email")
            asyncio.create_task(send_email_notification(
                user.email,
                "Your 2FA Verification Code",
                f"Hello {user.username},\n\nYour two-factor verification code is: {code}\n\nThis code expires in {CODE_TTL_SECONDS // 60} minutes."
            ))
        else:
            logging.warning(f"[2FA_CODE] No delivery channel for user {user.username} (method {user.two_factor_method}); no code sent")

        return {
            "status": "requires_2fa",
            "two_factor_method": user.two_factor_method,
            "temp_token": temp_token
        }
    return None


@router.post("/login")
async def login(req: LoginRequest, request: Request, response: Response, db: AsyncSession = Depends(get_async_db)):
    enforce(_login_ip_limiter, _client_ip(request))
    attempt = await auth_challenges.reserve_password_attempt(db, "login_fail", req.username)
    result = await db.execute(select(User).where(User.username == req.username))
    user = result.scalar_one_or_none()

    if (
        not user
        and INITIAL_ADMIN_PASSWORD
        and req.username == INITIAL_ADMIN_USER
        and secrets.compare_digest(req.password.encode(), INITIAL_ADMIN_PASSWORD.encode())
    ):
        # Bootstrap admin from env; the env password is a one-time credential,
        # so force a change on first login.
        user = User(
            username=INITIAL_ADMIN_USER,
            password_hash=hash_password(INITIAL_ADMIN_PASSWORD),
            role="admin",
            permissions=ALL_PERMISSIONS,
            is_active=True,
            must_change_password=True,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    # Unknown and password-less accounts cost one argon2 verify too, so timing does not name them.
    stored = user.password_hash if user else None
    matches = await asyncio.to_thread(verify_password, stored or _DUMMY_HASH, req.password)
    if not stored or not matches:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    await auth_challenges.release(db, attempt)
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account is disabled")

    challenge = await second_factor_challenge(db, user)
    if challenge is not None:
        return challenge

    user.last_login_at = datetime.utcnow()
    await db.commit()

    token = issue_session(user, request, response)

    return {
        "status": "success",
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "must_change_password": user.must_change_password
        },
        "totp_enrol_required": await totp.enrol_required(db, user),
        "access_token": token
    }

async def accept_totp_code(db: AsyncSession, user: User, code: str) -> bool:
    """True once for each valid current code: the matched step must be newer than the last
    accepted one, and the update is conditional so two replicas cannot both accept it."""
    if not user.totp_secret_enc:
        return False
    try:
        secret = totp.decrypt_secret(user.totp_secret_enc)
    except ValueError:
        return False
    step = totp.match_step(secret, code)
    if step is None:
        return False
    res = await db.execute(update(User).where(User.id == user.id, User.totp_last_step < step)
                           .values(totp_last_step=step))
    await db.commit()
    return res.rowcount == 1


async def accept_recovery_code(db: AsyncSession, user: User, code: str) -> bool:
    res = await db.execute(update(RecoveryCode).where(
        RecoveryCode.user_id == user.id, RecoveryCode.code_hash == totp.hash_recovery_code(code),
        RecoveryCode.used_at.is_(None)).values(used_at=datetime.utcnow()))
    await db.commit()
    return res.rowcount == 1


async def check_code_for_user(db: AsyncSession, user: User, code: str, allow_recovery: bool = False) -> None:
    """Fail-closed key check, attempt reservation (429 over the limit), then the code check.
    A wrong code keeps its reserved attempt; a right one refunds it. Raises 503, 429 or 400."""
    enforce(_totp_user_limiter, user.id)
    totp.ensure_usable(user)
    attempt = await totp.begin_attempt(db, user.id)
    ok = await accept_totp_code(db, user, code)
    if not ok and allow_recovery:
        ok = await accept_recovery_code(db, user, code)
    if not ok:
        raise HTTPException(status_code=400, detail="Incorrect verification code.")
    await totp.refund_attempt(db, attempt)


async def _check_totp_login(req: Verify2FARequest, db: AsyncSession) -> User:
    user_id = await auth_challenges.claim(
        db, "totp", req.temp_token, "Invalid or expired session.", "Incorrect verification code.")
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or not user.is_active or not user.totp_enabled:
        raise HTTPException(status_code=400, detail="Invalid or expired session.")
    totp.ensure_usable(user)
    attempt = await totp.begin_attempt(db, user.id)
    if req.method == "recovery":
        ok = await accept_recovery_code(db, user, req.code)
    else:
        ok = await accept_totp_code(db, user, req.code)
    if not ok:
        raise HTTPException(status_code=400, detail="Incorrect verification code.")
    # The challenge is single-use: exactly one request wins it.
    if not await auth_challenges.consume(db, req.temp_token):
        raise HTTPException(status_code=400, detail="Invalid or expired session.")
    await totp.refund_attempt(db, attempt)
    return user


@router.post("/verify-2fa")
async def verify_2fa(req: Verify2FARequest, request: Request, response: Response, db: AsyncSession = Depends(get_async_db)):
    _limit_verify(request, req.temp_token)
    if req.method in ("totp", "recovery"):
        started = time.monotonic()
        try:
            user = await _check_totp_login(req, db)
        finally:
            # Same answer time whether the code was right, wrong or the user is locked out.
            await pad_to_floor(started, totp.PAD_SECONDS)
        user.last_login_at = datetime.utcnow()
        await db.commit()
        token = issue_session(user, request, response)
        return {
            "status": "success",
            "user": {"id": user.id, "username": user.username, "role": user.role,
                     "must_change_password": user.must_change_password},
            "totp_enrol_required": await totp.enrol_required(db, user),
            "access_token": token,
        }
    if req.method != "email":
        raise HTTPException(status_code=400, detail="Unknown verification method.")
    user_id = await auth_challenges.verify(
        db, "2fa", req.temp_token, req.code,
        "Invalid or expired session.", "Incorrect 2FA verification code.",
    )

    # Code is correct: it is single-use, so exactly one request (on any replica) wins it.
    if not await auth_challenges.consume(db, req.temp_token):
        raise HTTPException(status_code=400, detail="Invalid or expired session.")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    
    if not user:
        raise HTTPException(status_code=404, detail="User account not found.")

    user.last_login_at = datetime.utcnow()
    await db.commit()

    token = issue_session(user, request, response)

    return {
        "status": "success",
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "must_change_password": user.must_change_password
        },
        "totp_enrol_required": await totp.enrol_required(db, user),
        "access_token": token
    }

@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie("access_token")
    return {"message": "Successfully logged out"}

@router.get("/me")
async def get_me(user: Optional[User] = Depends(get_current_user_optional),
                 db: AsyncSession = Depends(get_async_db)):
    if not user:
        return {"user": None}
    return {
        "user": {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "must_change_password": user.must_change_password,
            "notify_on_available": bool(getattr(user, "notify_on_available", True)),
            "has_email": bool(user.email),
            "permissions": effective_permissions(user),
            "totp_enabled": bool(user.totp_enabled),
            "totp_enrol_required": await totp.enrol_required(db, user),
            "auth_provider": user.auth_provider,
            "has_password": bool(user.password_hash),
        }
    }


class NotificationPrefsRequest(BaseModel):
    notify_on_available: bool


@router.put("/me/notifications")
async def update_my_notifications(
    req: NotificationPrefsRequest,
    user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db)
):
    """The current user's own 'email me when my requests are ready' setting."""
    user.notify_on_available = req.notify_on_available
    await db.commit()
    return {"notify_on_available": user.notify_on_available, "has_email": bool(user.email)}

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

async def check_current_password(db: AsyncSession, user: User, password: Optional[str]) -> None:
    """Re-check a signed-in user's password before a sensitive change. 400 or 429."""
    attempt = await auth_challenges.reserve_password_attempt(db, "chpw_fail", user.id)
    if not user.password_hash or not await asyncio.to_thread(verify_password, user.password_hash, password or ""):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    await auth_challenges.release(db, attempt)


@router.post("/change-password")
async def change_password(
    req: ChangePasswordRequest,
    request: Request,
    response: Response,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Allows the currently logged in user to change their password.
    """
    await check_current_password(db, user, req.current_password)

    if not req.new_password or len(req.new_password.strip()) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400,
                            detail=f"New password must be at least {MIN_PASSWORD_LENGTH} characters long")

    user.password_hash = hash_password(req.new_password.strip())
    user.must_change_password = False
    revoke_sessions(user)
    await db.commit()
    # Keep this browser signed in; every other session is now revoked.
    issue_session(user, request, response)
    return {"message": "Password changed successfully"}

class ForgotPasswordRequest(BaseModel):
    username: str

class ResetPasswordSubmitRequest(BaseModel):
    temp_token: str
    code: str
    new_password: str

@router.post("/forgot-password")
async def forgot_password_request(
    req: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_async_db)
):
    enforce(_forgot_ip_limiter, _client_ip(request))
    enforce(_forgot_user_limiter, req.username.strip().lower())
    started = time.monotonic()
    try:
        return await _forgot_password(req, db)
    finally:
        await pad_to_floor(started, FORGOT_MIN_SECONDS)


async def _forgot_password(req: ForgotPasswordRequest, db: AsyncSession):
    # Unknown users and users without contact details get the same response as a
    # real request (a decoy temp_token that never verifies), so this endpoint is
    # not a username or contact-info oracle.
    result = await db.execute(select(User).where(User.username == req.username.strip()))
    user = result.scalar_one_or_none()
    generic = {"status": "requires_verification"}
    # Accounts made by an external sign-in have no password; email must not create one.
    if not user or not user.password_hash:
        temp_token = auth_challenges.decoy_token()
        return {**generic, "temp_token": temp_token}

    method = user.two_factor_method if user.two_factor_method != "none" else "email"
    contact_value = user.email if method == "email" else user.phone
    if not contact_value:
        # Fall back to whichever one is configured
        if user.email:
            method = "email"
        elif user.phone:
            method = "phone"
        else:
            logger.info(f"[RESET_PASSWORD_CODE] User {user.username} has no email or phone; reset not possible")
            temp_token = auth_challenges.decoy_token()
            return {**generic, "temp_token": temp_token}

    if not await auth_challenges.issue_allowed(db, "reset", user.id):
        logger.warning(f"[RESET_PASSWORD_CODE] Rate limit hit for user {user.username}; no code sent")
        temp_token = auth_challenges.decoy_token()
        return {**generic, "temp_token": temp_token}
    temp_token, code = await auth_challenges.issue(db, "reset", user.id)

    logger.info(f"[RESET_PASSWORD_CODE] Verification code for user {user.username} sent via {method.upper()}")

    if method == "email" and user.email:
        from media_manager.web.services.email import send_email_notification
        asyncio.create_task(send_email_notification(
            user.email,
            "Your Password Reset Code",
            f"Hello {user.username},\n\nYour password reset verification code is: {code}\n\nIf you did not request this, please ignore this message."
        ))

    return {**generic, "temp_token": temp_token}

@router.post("/reset-password")
async def reset_password_submit(
    req: ResetPasswordSubmitRequest,
    request: Request,
    db: AsyncSession = Depends(get_async_db)
):
    _limit_verify(request, req.temp_token)
    user_id = await auth_challenges.verify(
        db, "reset", req.temp_token, req.code,
        "Invalid or expired reset session.", "Incorrect verification code.",
    )

    if not req.new_password or len(req.new_password.strip()) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400,
                            detail=f"New password must be at least {MIN_PASSWORD_LENGTH} characters long.")

    if not await auth_challenges.consume(db, req.temp_token):
        raise HTTPException(status_code=400, detail="Invalid or expired reset session.")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.password_hash:
        raise HTTPException(status_code=404, detail="User account not found.")

    user.password_hash = hash_password(req.new_password.strip())
    user.must_change_password = False
    revoke_sessions(user)
    await db.commit()
    # The owner proved control of the account: lift any lockout from earlier wrong guesses.
    await auth_challenges.clear(db, "login_fail", auth_challenges.account_key(user.username))
    return {"status": "success", "message": "Your password has been successfully reset."}
