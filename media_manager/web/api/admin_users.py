import logging
import re
import time
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from media_manager.database import get_async_db
from media_manager.models import RecoveryCode, User
from media_manager import permissions as perm
from media_manager.web.api.auth import (
    FRESH_SESSION_SECONDS, check_current_password, enforce_admin_totp_policy, get_admin_user,
    get_current_active_user, revoke_sessions, signed_in_at,
)
from media_manager.web.services import media_signin as media_signin_service, oidc_signin as oidc_signin_service, plex_signin as plex_signin_service, request_policy, totp
from media_manager.web.services.auth import MIN_PASSWORD_LENGTH, hash_password

router = APIRouter(prefix="/api/v1/admin/users", tags=["admin-users"])
logger = logging.getLogger(__name__)

class CreateUserRequest(BaseModel):
    username: str
    password: str
    first_name: str
    last_name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = "user"
    two_factor_method: Optional[str] = "none"  # "email", "phone", or "none"

# Contact fields are rendered in the admin Users view; reject anything that is not
# plausibly an address/number so markup can never be stored (the UI escapes too).
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_PHONE_RE = re.compile(r"^\+?[0-9 ().-]{3,32}$")
_TWO_FACTOR_METHODS = ("none", "email", "phone")


def _validate_contact(email: Optional[str], phone: Optional[str], method: str) -> None:
    if email and (len(email) > 254 or not _EMAIL_RE.match(email)):
        raise HTTPException(status_code=400, detail="Email address is not valid.")
    if phone and not _PHONE_RE.match(phone):
        raise HTTPException(status_code=400, detail="Phone number may contain only digits, spaces, +, -, ., ( and ).")
    if method not in _TWO_FACTOR_METHODS:
        raise HTTPException(status_code=400, detail="two_factor_method must be none, email, or phone.")


class UpdateUserRoleRequest(BaseModel):
    role: str

class UpdateUserRequest(BaseModel):
    first_name: str
    last_name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[str] = None
    two_factor_method: Optional[str] = "none"
    current_password: Optional[str] = None  # required to change your own email, phone or 2FA method

def _require_fresh_session(request: Request) -> None:
    """External sign-in users have no password to step up with: require a recent sign-in."""
    if time.time() - signed_in_at(request) > FRESH_SESSION_SECONDS:
        raise HTTPException(status_code=403, detail="sign in again to change this")


def _require_password_length(password: Optional[str]) -> None:
    if not password or len(password.strip()) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400,
                            detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters long")

@router.get("")
async def list_users(current_user: User = Depends(get_current_active_user), db: AsyncSession = Depends(get_async_db)):
    await enforce_admin_totp_policy(db, current_user)
    if current_user.role == "admin":
        result = await db.execute(select(User).order_by(User.username.asc()))
        users = result.scalars().all()
    else:
        users = [current_user]
    return {
        "users": [
            {
                "id": u.id,
                "username": u.username,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "email": u.email,
                "phone": u.phone,
                "role": u.role,
                "two_factor_method": u.two_factor_method,
                "two_factor_enabled": u.two_factor_enabled,
                "totp_enabled": bool(u.totp_enabled),
                "is_active": u.is_active,
                "created_at": u.created_at.isoformat() + "Z" if u.created_at else None,
                "last_login_at": u.last_login_at.isoformat() + "Z" if u.last_login_at else None,
                "must_change_password": u.must_change_password,
                "permissions": perm.effective_permissions(u),
                "quota_movie": u.quota_movie,
                "quota_tv": u.quota_tv,
            }
            for u in users
        ]
    }

@router.post("")
async def create_user(
    req: CreateUserRequest,
    admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_db)
):
    if not req.first_name.strip():
        raise HTTPException(status_code=400, detail="First name is required.")
    if not req.last_name.strip():
        raise HTTPException(status_code=400, detail="Last name is required.")
    
    email_clean = req.email.strip() if req.email else None
    phone_clean = req.phone.strip() if req.phone else None
    
    if not email_clean and not phone_clean:
        raise HTTPException(status_code=400, detail="Either email or phone number is required.")

    method = req.two_factor_method or "none"
    _validate_contact(email_clean, phone_clean, method)
    if method == "email" and not email_clean:
        raise HTTPException(status_code=400, detail="Email is required to enable Email Two-Factor Authentication.")
    if method == "phone" and not phone_clean:
        raise HTTPException(status_code=400, detail="Phone number is required to enable SMS Two-Factor Authentication.")

    _require_password_length(req.password)

    result = await db.execute(select(User).where(User.username == req.username.strip()))
    existing = result.scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=400, detail="Username already exists")

    new_role = req.role if req.role in ["admin", "user"] else "user"
    policy = await request_policy.get_policy(db)
    new_user = User(
        username=req.username.strip(),
        password_hash=hash_password(req.password),
        first_name=req.first_name.strip(),
        last_name=req.last_name.strip(),
        email=email_clean,
        phone=phone_clean,
        role=new_role,
        permissions=perm.ALL if new_role == "admin" else policy["default_permissions"],
        two_factor_method=method,
        two_factor_enabled=(method != "none"),
        is_active=True,
        must_change_password=True
    )
    db.add(new_user)
    await db.commit()
    await db.refresh(new_user)

    return {
        "user": {
            "id": new_user.id,
            "username": new_user.username,
            "role": new_user.role
        }
    }

class ResetUserPasswordRequest(BaseModel):
    new_password: str
    current_password: Optional[str] = None  # required when resetting your own

@router.put("/{user_id}/role")
async def update_user_role(
    user_id: str,
    req: UpdateUserRoleRequest,
    admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_db)
):
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Guardrail: Admin accounts cannot be demoted to a lower permissions level
    if user.role == "admin" and req.role != "admin":
        raise HTTPException(
            status_code=400,
            detail="Admin accounts cannot be moved to a lower permissions level."
        )

    user.role = req.role if req.role in ["admin", "user"] else "user"
    if user.role == "admin":
        user.permissions = perm.ALL
    await db.commit()
    return {"message": "User role updated successfully"}

@router.put("/{user_id}/password")
async def admin_reset_user_password(
    user_id: str,
    req: ResetUserPasswordRequest,
    request: Request,
    admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Allows an Admin to reset any user's password directly from the Admin console.
    """
    _require_password_length(req.new_password)

    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if user.id == admin.id and user.password_hash:
        await check_current_password(db, user, req.current_password)
    elif user.id == admin.id:
        _require_fresh_session(request)

    user.password_hash = hash_password(req.new_password.strip())
    user.must_change_password = True
    revoke_sessions(user)
    await db.commit()
    return {"message": f"Password for user '{user.username}' reset successfully"}

# ---- Authenticator app (TOTP): admin view, reset and the admins-must-use-it setting -----

class AuthPolicyRequest(BaseModel):
    """Every field optional: only the ones sent change."""
    require_totp_for_admins: Optional[bool] = None
    require_totp_for_external: Optional[bool] = None
    plex_signin_enabled: Optional[bool] = None
    plex_signin_mode: Optional[Literal["link_only", "auto_create"]] = None
    jellyfin_signin_enabled: Optional[bool] = None
    jellyfin_signin_mode: Optional[Literal["link_only", "auto_create"]] = None
    emby_signin_enabled: Optional[bool] = None
    emby_signin_mode: Optional[Literal["link_only", "auto_create"]] = None
    oidc_signin_enabled: Optional[bool] = None
    oidc_signin_mode: Optional[Literal["link_only", "auto_create"]] = None


@router.get("/auth-policy")
async def get_auth_policy(admin: User = Depends(get_admin_user), db: AsyncSession = Depends(get_async_db)):
    return await totp.get_policy(db)


@router.put("/auth-policy")
async def update_auth_policy(req: AuthPolicyRequest, admin: User = Depends(get_admin_user),
                             db: AsyncSession = Depends(get_async_db)):
    """Default off, so an upgrade cannot lock the owner out. Admin only."""
    updates = req.model_dump(exclude_none=True)
    if updates.get("plex_signin_enabled") and not await plex_signin_service.plex_configured(db):
        raise HTTPException(status_code=400, detail="Set up and enable the Plex integration first.")
    for name in media_signin_service.PROVIDERS:
        if updates.get(f"{name}_signin_enabled") and not await media_signin_service.configured(db, name):
            raise HTTPException(status_code=400, detail=f"Set up and enable the {name.capitalize()} integration first.")
    if updates.get("oidc_signin_enabled") and not await oidc_signin_service.configured(db):
        raise HTTPException(status_code=400, detail="Set up the OIDC provider first.")
    policy = await totp.save_policy(db, **updates)
    logger.warning("[AUTH_POLICY] %s changed %s", admin.username,
                   ", ".join(f"{k}={policy[k]}" for k in sorted(updates)) or "nothing")
    return policy


@router.delete("/{user_id}/plex-link")
async def admin_unlink_plex(user_id: str, admin: User = Depends(get_admin_user),
                            db: AsyncSession = Depends(get_async_db)):
    """Remove a user's linked Plex account (wrong account linked, or the person left)."""
    user = await _get_user_or_404(db, user_id)
    if user.auth_provider != "plex":
        raise HTTPException(status_code=404, detail="That user has no linked Plex account.")
    user.auth_provider = None
    user.external_id = None
    user.external_server_id = None
    revoke_sessions(user)
    await db.commit()
    logger.warning("[PLEX_UNLINK] admin %s unlinked the Plex account of user %s", admin.username, user.username)
    return {"message": f"Plex account unlinked for '{user.username}'"}


@router.delete("/{user_id}/media-link")
async def admin_unlink_media(user_id: str, admin: User = Depends(get_admin_user),
                             db: AsyncSession = Depends(get_async_db)):
    """Remove a user's linked Jellyfin or Emby account."""
    user = await _get_user_or_404(db, user_id)
    if user.auth_provider not in media_signin_service.PROVIDERS:
        raise HTTPException(status_code=404, detail="That user has no linked Jellyfin or Emby account.")
    provider = user.auth_provider
    user.auth_provider = None
    user.external_id = None
    user.external_server_id = None
    revoke_sessions(user)
    await db.commit()
    logger.warning("[MEDIA_UNLINK] admin %s unlinked the %s account of user %s", admin.username, provider, user.username)
    return {"message": f"{provider.capitalize()} account unlinked for '{user.username}'"}


@router.delete("/{user_id}/oidc-link")
async def admin_unlink_oidc(user_id: str, admin: User = Depends(get_admin_user),
                            db: AsyncSession = Depends(get_async_db)):
    """Remove a user's linked OIDC account."""
    user = await _get_user_or_404(db, user_id)
    if user.auth_provider != "oidc":
        raise HTTPException(status_code=404, detail="That user has no linked OIDC account.")
    user.auth_provider = None
    user.external_id = None
    user.external_server_id = None
    revoke_sessions(user)
    await db.commit()
    logger.warning("[OIDC_UNLINK] admin %s unlinked the OIDC account of user %s", admin.username, user.username)
    return {"message": f"OIDC account unlinked for '{user.username}'"}


async def _get_user_or_404(db: AsyncSession, user_id: str) -> User:
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.get("/{user_id}/totp")
async def admin_get_user_totp(user_id: str, admin: User = Depends(get_admin_user),
                              db: AsyncSession = Depends(get_async_db)):
    user = await _get_user_or_404(db, user_id)
    remaining = (await db.execute(select(func.count()).select_from(RecoveryCode).where(
        RecoveryCode.user_id == user.id, RecoveryCode.used_at.is_(None)))).scalar() or 0
    return {"totp_enabled": bool(user.totp_enabled), "recovery_codes_remaining": remaining}


@router.post("/{user_id}/totp/reset")
async def admin_reset_user_totp(user_id: str, admin: User = Depends(get_admin_user),
                                db: AsyncSession = Depends(get_async_db)):
    """Remove a user's authenticator app (lost phone). They sign in with the old method and
    can enrol again. Logged, and their other sessions are signed out."""
    user = await _get_user_or_404(db, user_id)
    was_enabled = bool(user.totp_enabled)
    user.totp_enabled = False
    user.totp_secret_enc = None
    user.totp_last_step = 0
    await db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user.id))
    revoke_sessions(user)
    await db.commit()
    logger.warning("[TOTP_RESET] admin %s reset the authenticator app of user %s (was enabled: %s)",
                   admin.username, user.username, was_enabled)
    return {"message": f"Authenticator app removed for '{user.username}'"}


# ---- Permissions, quotas and request policy ---------------------------------

class UpdateUserPermissionsRequest(BaseModel):
    permissions: Optional[int] = None
    # The ADMIN bit is only honoured when this is "admin" (the editor's Account type).
    role: Optional[str] = None
    # Explicit null clears the override (falls back to the global limit); 0 = unlimited.
    quota_movie: Optional[int] = None
    quota_tv: Optional[int] = None


class UpdateRequestPolicyRequest(BaseModel):
    default_permissions: Optional[int] = None
    quota_movie_limit: Optional[int] = None
    quota_tv_limit: Optional[int] = None
    quota_days: Optional[int] = None


def _can_manage_users(actor) -> bool:
    return actor.role == "admin" or perm.has_permission(actor, perm.MANAGE_USERS)


def _permissions_view(u: User) -> dict:
    return {
        "id": u.id, "username": u.username, "role": u.role,
        "permissions": perm.effective_permissions(u),
        "names": perm.describe(perm.effective_permissions(u)),
        "quota_movie": u.quota_movie, "quota_tv": u.quota_tv,
    }


@router.get("/request-policy")
async def get_request_policy(
    actor: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db),
):
    await enforce_admin_totp_policy(db, actor)
    if not _can_manage_users(actor):
        raise HTTPException(status_code=403, detail="Not authorized")
    return await request_policy.get_policy(db)


@router.put("/request-policy")
async def update_request_policy(
    req: UpdateRequestPolicyRequest,
    admin: User = Depends(get_admin_user),
    db: AsyncSession = Depends(get_async_db),
):
    """Default permissions for new users and the global request quotas. Admin only."""
    updates = {k: v for k, v in req.model_dump().items() if v is not None}
    if "default_permissions" in updates:
        bits = updates["default_permissions"]
        if bits < 0 or bits & ~perm.ALL:
            raise HTTPException(status_code=400, detail="Unknown permission bits.")
        if bits & perm.ADMIN:
            raise HTTPException(status_code=400, detail="New users cannot default to admin.")
    for key in ("quota_movie_limit", "quota_tv_limit", "quota_days"):
        if key in updates and updates[key] < 0:
            raise HTTPException(status_code=400, detail=f"{key} cannot be negative.")
    return await request_policy.save_policy(db, updates)


@router.get("/{user_id}/permissions")
async def get_user_permissions(
    user_id: str,
    actor: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db),
):
    await enforce_admin_totp_policy(db, actor)
    if actor.id != user_id and not _can_manage_users(actor):
        raise HTTPException(status_code=403, detail="Not authorized")
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return _permissions_view(user)


@router.put("/{user_id}/permissions")
async def update_user_permissions(
    user_id: str,
    req: UpdateUserPermissionsRequest,
    actor: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Change a user's permission bits and/or quota overrides.
    Rules: admin, or MANAGE_USERS acting on a non-admin; never your own account;
    you can only grant or revoke bits you hold yourself; ADMIN and MANAGE_USERS
    can only be granted or revoked by an admin; granting ADMIN also sets role=admin and requires role=admin in the request.
    """
    await enforce_admin_totp_policy(db, actor)
    if not _can_manage_users(actor):
        raise HTTPException(status_code=403, detail="Not authorized to change permissions")
    if actor.id == user_id:
        raise HTTPException(status_code=403, detail="You cannot change your own permissions")
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    actor_is_admin = actor.role == "admin"
    if user.role == "admin" and not actor_is_admin:
        raise HTTPException(status_code=403, detail="Only an admin can change an admin account")

    fields = req.model_fields_set
    if "permissions" in fields and req.permissions is not None:
        new_bits = req.permissions
        if new_bits < 0 or new_bits & ~perm.ALL:
            raise HTTPException(status_code=400, detail="Unknown permission bits.")
        if user.role == "admin":
            raise HTTPException(status_code=400, detail="Admin accounts always have every permission.")
        old_bits = perm.effective_permissions(user)
        changed = old_bits ^ new_bits
        if not actor_is_admin:
            if changed & (perm.ADMIN | perm.MANAGE_USERS):
                raise HTTPException(status_code=403, detail="Only an admin can grant or revoke ADMIN or MANAGE_USERS")
            if changed & ~perm.effective_permissions(actor):
                raise HTTPException(status_code=403, detail="You cannot grant or revoke a permission you do not have")
        if new_bits & perm.ADMIN and req.role != "admin":
            raise HTTPException(status_code=400, detail="Choose Account type Admin to grant admin.")
        if new_bits & perm.ADMIN:
            user.role = "admin"
            user.permissions = perm.ALL
        else:
            user.permissions = new_bits
    for attr in ("quota_movie", "quota_tv"):
        if attr in fields:
            value = getattr(req, attr)
            if value is not None and value < 0:
                raise HTTPException(status_code=400, detail=f"{attr} cannot be negative.")
            setattr(user, attr, value)
    await db.commit()
    return _permissions_view(user)

@router.put("/{user_id}")
async def update_user(
    user_id: str,
    req: UpdateUserRequest,
    request: Request,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db)
):
    await enforce_admin_totp_policy(db, current_user)
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Guard: must be admin OR the user themselves
    if current_user.role != "admin" and current_user.id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to edit this user's information")

    if not req.first_name.strip():
        raise HTTPException(status_code=400, detail="First name is required.")
    if not req.last_name.strip():
        raise HTTPException(status_code=400, detail="Last name is required.")
    
    email_clean = req.email.strip() if req.email else None
    phone_clean = req.phone.strip() if req.phone else None
    
    if not email_clean and not phone_clean:
        raise HTTPException(status_code=400, detail="Either email or phone number is required.")

    method = req.two_factor_method or "none"
    _validate_contact(email_clean, phone_clean, method)
    if method == "email" and not email_clean:
        raise HTTPException(status_code=400, detail="Email is required to enable Email Two-Factor Authentication.")
    if method == "phone" and not phone_clean:
        raise HTTPException(status_code=400, detail="Phone number is required to enable SMS Two-Factor Authentication.")

    # A borrowed session must not be able to redirect sign-in codes and password resets.
    contact_changed = (
        (email_clean or None) != (user.email or None)
        or (phone_clean or None) != (user.phone or None)
        or method != (user.two_factor_method or "none")
    )
    if current_user.id == user.id and user.password_hash and contact_changed:
        if not req.current_password:
            raise HTTPException(status_code=400,
                                detail="Enter your current password to change your email, phone or 2FA method.")
        await check_current_password(db, user, req.current_password)
    elif current_user.id == user.id and contact_changed and not user.password_hash:
        _require_fresh_session(request)

    user.first_name = req.first_name.strip()
    user.last_name = req.last_name.strip()
    user.email = email_clean
    user.phone = phone_clean
    user.two_factor_method = method
    user.two_factor_enabled = (method != "none")

    # Only admin can edit role
    if req.role is not None and current_user.role == "admin":
        if user.role == "admin" and req.role != "admin":
            # Check if there are other admin users
            admins_result = await db.execute(select(User).where(User.role == "admin"))
            admins = admins_result.scalars().all()
            if len(admins) <= 1:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot demote the last remaining admin account."
                )
            raise HTTPException(
                status_code=400,
                detail="Admin accounts cannot be moved to a lower permissions level."
            )
        if req.role in ["admin", "user"]:
            user.role = req.role
            if user.role == "admin":
                user.permissions = perm.ALL

    await db.commit()
    return {"message": "User information updated successfully"}

@router.delete("/{user_id}")
async def delete_user(
    user_id: str,
    current_user: User = Depends(get_current_active_user),
    db: AsyncSession = Depends(get_async_db)
):
    await enforce_admin_totp_policy(db, current_user)
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Guard: must be admin OR the user themselves
    if current_user.role != "admin" and current_user.id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to delete this user")

    if user.role == "admin":
        admins_result = await db.execute(select(User).where(User.role == "admin"))
        admins = admins_result.scalars().all()
        if len(admins) <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last remaining admin account.")

    await db.delete(user)
    await db.commit()
    return {"message": "User deleted successfully"}

