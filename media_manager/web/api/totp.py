"""Authenticator app (TOTP) enrolment and management for the signed-in user.

Login with a code is in auth.py (/login, /verify-2fa). Admin reset and the
require_totp_for_admins setting are in admin_users.py.
"""
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from media_manager.database import get_async_db
from media_manager.models import RecoveryCode, User
from media_manager.web.api.auth import (
    check_code_for_user, get_current_active_user, issue_session, pad_to_floor, revoke_sessions,
    signed_in_at,
)
from media_manager.web.api import auth as auth_module
from media_manager.web.services import totp
from media_manager.web.services.rate_limit import enforce
from media_manager.web.services.auth import verify_password

router = APIRouter(prefix="/api/v1/auth/totp", tags=["auth"])


class CodeRequest(BaseModel):
    code: str


class DisableRequest(BaseModel):
    password: str
    code: str


async def _store_recovery_codes(db: AsyncSession, user: User, commit: bool = True) -> list:
    """Replace the user's recovery codes; the plain codes are returned once and never stored."""
    codes = totp.new_recovery_codes()
    await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user.id))
    for c in codes:
        db.add(RecoveryCode(user_id=user.id, code_hash=totp.hash_recovery_code(c)))
    if commit:
        await db.commit()
    return codes


async def _padded(coro_fn):
    started = time.monotonic()
    try:
        return await coro_fn()
    finally:
        await pad_to_floor(started, totp.PAD_SECONDS)


@router.get("/status")
async def totp_status(user: User = Depends(get_current_active_user), db: AsyncSession = Depends(get_async_db)):
    remaining = (await db.execute(select(func.count()).select_from(RecoveryCode).where(
        RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None)))).scalar() or 0
    return {
        "enabled": bool(user.totp_enabled),
        "recovery_codes_remaining": remaining if user.totp_enabled else 0,
        "enrol_required": await totp.enrol_required(db, user),
    }


@router.post("/setup")
async def totp_setup(user: User = Depends(get_current_active_user), db: AsyncSession = Depends(get_async_db)):
    """Start enrolment: a fresh secret, kept (encrypted) but inactive until /enable."""
    if user.totp_enabled:
        raise HTTPException(status_code=409, detail="An authenticator app is already set up. Disable it first.")
    totp.ensure_key_persistent_for_enrol()
    secret = totp.generate_secret()
    user.totp_secret_enc = totp.encrypt_secret(secret)
    user.totp_last_step = 0
    await db.commit()
    uri = totp.otpauth_uri(secret, user.username)
    return {"secret": secret, "otpauth_uri": uri, "qr": totp.qr_data_uri(uri)}


@router.post("/enable")
async def totp_enable(req: CodeRequest, request: Request, response: Response,
                      user: User = Depends(get_current_active_user),
                      db: AsyncSession = Depends(get_async_db)):
    """Turn TOTP on once the user proves their app shows the right code; returns the recovery codes.

    Every other session is revoked (a cookie stolen before enrolment must not skip the new
    second factor); this browser gets a fresh one. The flip is a conditional UPDATE, so of two
    concurrent calls only one wins and gets recovery codes; the other gets 409."""
    if user.totp_enabled:
        raise HTTPException(status_code=409, detail="An authenticator app is already set up.")
    totp.ensure_key_persistent_for_enrol()
    if not user.totp_secret_enc:
        raise HTTPException(status_code=400, detail="Start setup first.")

    async def _go():
        await check_code_for_user(db, user, req.code)
        won = await db.execute(update(User).where(User.id == user.id, User.totp_enabled.is_(False))
                               .values(totp_enabled=True))
        if won.rowcount != 1:
            await db.rollback()
            raise HTTPException(status_code=409, detail="An authenticator app is already set up.")
        user.totp_enabled = True
        revoke_sessions(user)
        codes = await _store_recovery_codes(db, user, commit=False)
        await db.commit()
        issue_session(user, request, response, issued_at=signed_in_at(request))
        return codes

    return {"recovery_codes": await _padded(_go)}


@router.post("/disable")
async def totp_disable(req: DisableRequest, user: User = Depends(get_current_active_user),
                       db: AsyncSession = Depends(get_async_db)):
    """Needs the password and a current code (or an unused recovery code)."""
    if not user.totp_enabled:
        raise HTTPException(status_code=400, detail="No authenticator app is set up.")

    async def _go():
        # The password guess shares the wrong-code limiter and lockout: the attempt row is
        # kept when the password is wrong and refunded when it is right (the code check
        # then reserves its own).
        enforce(auth_module._totp_user_limiter, user.id)
        attempt = await totp.begin_attempt(db, user.id)
        if not user.password_hash or not verify_password(user.password_hash, req.password):
            raise HTTPException(status_code=400, detail="Password is incorrect.")
        await totp.refund_attempt(db, attempt)
        await check_code_for_user(db, user, req.code, allow_recovery=True)
        user.totp_enabled = False
        user.totp_secret_enc = None
        user.totp_last_step = 0
        await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user.id))
        await db.commit()

    await _padded(_go)
    return {"enabled": False}


@router.post("/recovery-codes")
async def totp_regenerate_recovery_codes(req: CodeRequest, user: User = Depends(get_current_active_user),
                                         db: AsyncSession = Depends(get_async_db)):
    """New set of 10 codes (the old ones stop working). Needs a current app code."""
    if not user.totp_enabled:
        raise HTTPException(status_code=400, detail="No authenticator app is set up.")

    async def _go():
        await check_code_for_user(db, user, req.code)
        return await _store_recovery_codes(db, user)

    return {"recovery_codes": await _padded(_go)}
