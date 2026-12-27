import asyncio
from typing import Deque, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel
from sqlalchemy import select, func, delete
from database import get_db
from models import AdminUser, Workspace, WorkspaceQuota, AgentMember
from services.auth_service import (
    AuthService,
    AuthError,
    TokenExpiredError,
    TokenInvalidError,
    AdminNotFoundError,
    AdminDeactivatedError,
)
from i18n.core import get_locale_from_request, _

import time
from collections import defaultdict, deque

router = APIRouter()
security = HTTPBearer(auto_error=False)

# In-memory login rate limiter (fallback when Redis is unavailable)
_login_attempt_history: dict[str, Deque[float]] = defaultdict(deque)


def _check_login_rate_limit(
    ip: str, max_attempts: int, window_seconds: int
) -> tuple[bool, int]:
    """In-memory sliding-window rate limit. Returns (allowed, retry_after_seconds)."""
    now = time.time()
    history = _login_attempt_history[ip]
    while history and now - history[0] >= window_seconds:
        history.popleft()
    if len(history) >= max_attempts:
        retry_after = int(window_seconds - (now - history[0])) + 1
        return False, max(retry_after, 1)
    history.append(now)
    return True, 0


# Prevent concurrent first-admin bootstrap from creating multiple super_admin accounts
_bootstrap_lock = asyncio.Lock()


def _check_register_rate_limit(
    ip: str, max_attempts: int, window_seconds: int
) -> tuple[bool, int]:
    """In-memory sliding-window rate limit for registrations (Redis fallback)."""
    now = time.time()
    history = _login_attempt_history[f"register:{ip}"]
    while history and now - history[0] >= window_seconds:
        history.popleft()
    if len(history) >= max_attempts:
        retry_after = int(window_seconds - (now - history[0])) + 1
        return False, max(retry_after, 1)
    history.append(now)
    return True, 0


class LoginRequest(BaseModel):
    email: str
    password: str


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: str


class CreateAdminRequest(BaseModel):
    email: str
    password: str
    name: str
    role: str = "admin"


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    admin: dict


class AdminResponse(BaseModel):
    id: int
    email: str
    name: str
    role: str


class AdminUserOut(BaseModel):
    id: int
    email: str
    name: str
    is_active: bool
    role: str


class UpdateAdminRequest(BaseModel):
    email: Optional[str] = None
    name: Optional[str] = None
    password: Optional[str] = None
    is_active: Optional[bool] = None
    role: Optional[str] = None


class RegistrationSettingsResponse(BaseModel):
    public_registration_enabled: bool
    bootstrap_required: bool


class RegistrationSettingsUpdate(BaseModel):
    public_registration_enabled: bool


async def get_current_admin(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
    db: AsyncSession = Depends(get_db),
) -> AdminUser:
    locale = get_locale_from_request(request)

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("Not logged in", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )

    auth_service = AuthService(db)
    try:
        admin = await auth_service.get_current_admin(credentials.credentials)
    except TokenExpiredError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("Session expired, please log in again", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )
    except TokenInvalidError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("Invalid credentials", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )
    except AdminNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("User not found", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )
    except AdminDeactivatedError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("Account has been deactivated", locale=locale),
        )

    return admin


VALID_ADMIN_ROLES = {"super_admin", "admin", "support"}


def require_super_admin(current_admin: AdminUser):
    if current_admin.role != "super_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only super administrators can manage users",
        )


async def require_admin_or_super_admin(
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUser:
    if current_admin.role not in ("super_admin", "admin"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )
    return current_admin


async def require_chat_operator(
    current_admin: AdminUser = Depends(get_current_admin),
) -> AdminUser:
    if current_admin.role not in ("super_admin", "admin", "support"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient permissions",
        )
    return current_admin


async def require_tenant_access(
    tenant_id: str,
    current_user: AdminUser = Depends(require_admin_or_super_admin),
    db: AsyncSession = Depends(get_db),
) -> str:
    """Allow only tenants whose knowledge base is bound to an agent the caller manages.

    Unknown tenants and tenants owned by another workspace both return 404, so the
    response cannot be used to test whether a tenant id exists.
    """
    if not tenant_id:
        raise HTTPException(status_code=400, detail="tenant_id required")
    from models import Agent, KnowledgeBase

    query = (
        select(Agent.id)
        .join(KnowledgeBase, KnowledgeBase.id == Agent.kb_id)
        .where(
            KnowledgeBase.tenant_id == tenant_id,
            Agent.workspace_id == current_user.workspace_id,
        )
    )
    if current_user.role != "super_admin":
        query = query.join(AgentMember, AgentMember.agent_id == Agent.id).where(
            AgentMember.admin_user_id == current_user.id,
            AgentMember.role == "admin",
        )
    if (await db.execute(query.limit(1))).first() is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant_id


def validate_admin_role(role: str):
    if role not in VALID_ADMIN_ROLES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid role",
        )


@router.post("/register", response_model=LoginResponse)
async def register(
    request: Request, req: RegisterRequest, db: AsyncSession = Depends(get_db)
):
    locale = get_locale_from_request(request)

    # Rate-limit signups per client IP (Redis-first, in-memory fallback).
    from middleware.rate_limit import get_request_client_ip
    from services.redis_service import get_redis
    from config import settings as cfg

    ip = get_request_client_ip(request)
    redis_svc = await get_redis()
    reg_max = cfg.register_rate_limit_max_attempts
    reg_window = cfg.register_rate_limit_window_seconds
    try:
        if redis_svc is not None:
            allowed, _remaining = await redis_svc.check_rate_limit(
                f"register:ip:{ip}", max_requests=reg_max, window_seconds=reg_window
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=_("Too many attempts. Please try again later.", locale=locale),
                    headers={"Retry-After": str(reg_window)},
                )
        else:
            raise RuntimeError("redis unavailable")
    except HTTPException:
        raise
    except Exception:
        allowed, retry_after = _check_register_rate_limit(ip, reg_max, reg_window)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=_("Too many attempts. Please try again later.", locale=locale),
                headers={"Retry-After": str(retry_after)},
            )

    # Check if registration is allowed:
    # - Always allowed if public_registration_enabled is True
    # - If public_registration_enabled is False, only allowed when bootstrap is required (no admins yet)
    from sqlalchemy import select, func

    admin_count_result = await db.execute(select(func.count(AdminUser.id)))
    admin_count = admin_count_result.scalar() or 0

    if not cfg.public_registration_enabled and admin_count > 0:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("Registration is disabled. Contact an administrator.", locale=locale),
        )

    auth_service = AuthService(db)

    async with _bootstrap_lock:
        result = await db.execute(select(AdminUser).where(AdminUser.email == req.email))
        existing_admin = result.scalar_one_or_none()

        if existing_admin:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_("Email already registered", locale=locale),
            )

        if len(req.password) < 8:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=_("Password too short", locale=locale),
            )

        # Every signup gets its own isolated workspace + quota (tenant isolation).
        workspace = Workspace(
            name=f"Workspace of {req.name or req.email}",
            owner_email=req.email,
        )
        db.add(workspace)
        await db.flush()

        quota = WorkspaceQuota(workspace_id=workspace.id)
        db.add(quota)
        await db.flush()

        admin = await auth_service.create_admin(
            email=req.email,
            password=req.password,
            name=req.name,
            role="super_admin",
            workspace_id=workspace.id,
        )

    access_token = auth_service.create_access_token(data={"sub": str(admin.id)})
    return LoginResponse(
        access_token=access_token,
        token_type="bearer",
        admin={
            "id": admin.id,
            "email": admin.email,
            "name": admin.name,
            "role": admin.role,
        },
    )


@router.get("/registration-settings", response_model=RegistrationSettingsResponse)
async def get_registration_settings(db: AsyncSession = Depends(get_db)):
    admin_count_result = await db.execute(select(func.count(AdminUser.id)))
    admin_count = admin_count_result.scalar() or 0

    from config import settings as cfg

    return RegistrationSettingsResponse(
        public_registration_enabled=bool(cfg.public_registration_enabled),
        bootstrap_required=admin_count == 0,
    )


@router.patch("/registration-settings", response_model=RegistrationSettingsResponse)
async def update_registration_settings(
    req: RegistrationSettingsUpdate,
    current_admin: AdminUser = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    require_super_admin(current_admin)

    from config import settings as cfg

    admin_count_result = await db.execute(select(func.count(AdminUser.id)))
    admin_count = admin_count_result.scalar() or 0

    return RegistrationSettingsResponse(
        public_registration_enabled=bool(cfg.public_registration_enabled),
        bootstrap_required=admin_count == 0,
    )


@router.post("/users", response_model=AdminResponse)
async def create_admin_user(
    request: Request,
    req: CreateAdminRequest,
    current_admin: AdminUser = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    require_super_admin(current_admin)
    validate_admin_role(req.role)
    locale = get_locale_from_request(request)
    auth_service = AuthService(db)

    if not current_admin.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current admin has no workspace assigned",
        )

    result = await db.execute(select(AdminUser).where(AdminUser.email == req.email))
    existing_admin = result.scalar_one_or_none()

    if existing_admin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("Email already registered", locale=locale),
        )

    if len(req.password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=_("Password too short", locale=locale),
        )

    admin = await auth_service.create_admin(
        email=req.email,
        password=req.password,
        name=req.name,
        role=req.role,
        workspace_id=current_admin.workspace_id,
    )

    return AdminResponse(
        id=admin.id, email=admin.email, name=admin.name, role=admin.role
    )


@router.get("/users", response_model=list[AdminUserOut])
async def list_admin_users(
    current_admin: AdminUser = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    require_super_admin(current_admin)
    if not current_admin.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current admin has no workspace assigned",
        )
    result = await db.execute(
        select(AdminUser)
        .where(AdminUser.workspace_id == current_admin.workspace_id)
        .order_by(AdminUser.id.asc())
    )
    return result.scalars().all()


@router.patch("/users/{admin_id}", response_model=AdminUserOut)
async def update_admin_user(
    admin_id: int,
    req: UpdateAdminRequest,
    current_admin: AdminUser = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    require_super_admin(current_admin)
    if not current_admin.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current admin has no workspace assigned",
        )
    result = await db.execute(
        select(AdminUser).where(
            AdminUser.id == admin_id,
            AdminUser.workspace_id == current_admin.workspace_id,
        )
    )
    admin = result.scalar_one_or_none()

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Admin user not found in your workspace",
        )

    if req.email and req.email != admin.email:
        existing = await db.execute(
            select(AdminUser).where(AdminUser.email == req.email)
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered",
            )
        admin.email = req.email

    if req.name is not None:
        admin.name = req.name

    if req.password:
        if len(req.password) < 8:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Password too short"
            )
        admin.hashed_password = AuthService.hash_password(req.password)

    if req.role is not None:
        validate_admin_role(req.role)
        if admin.id == current_admin.id and req.role != "super_admin":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot remove your own super admin role",
            )
        # When downgrading from super_admin, delete ALL AgentMember records
        # Super admins use workspace-based auth (no membership needed)
        # After downgrade, agent access must be explicitly re-assigned via /agents/{id}/members
        if admin.role == "super_admin" and req.role != "super_admin":
            await db.execute(
                delete(AgentMember).where(AgentMember.admin_user_id == admin.id)
            )
        admin.role = req.role

    if req.is_active is not None:
        if admin.id == current_admin.id and req.is_active is False:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You cannot disable yourself",
            )
        admin.is_active = req.is_active

    await db.commit()
    await db.refresh(admin)
    return admin


@router.delete("/users/{admin_id}")
async def delete_admin_user(
    admin_id: int,
    current_admin: AdminUser = Depends(get_current_admin),
    db: AsyncSession = Depends(get_db),
):
    require_super_admin(current_admin)
    if admin_id == current_admin.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="You cannot delete yourself"
        )

    if not current_admin.workspace_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current admin has no workspace assigned",
        )

    result = await db.execute(
        select(AdminUser).where(
            AdminUser.id == admin_id,
            AdminUser.workspace_id == current_admin.workspace_id,
        )
    )
    admin = result.scalar_one_or_none()

    if not admin:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Admin user not found in your workspace",
        )

    await db.delete(admin)
    await db.commit()
    return {"ok": True}


DEMO_EMAIL = "demo@aurelia.local"
DEMO_TENANT_ID = "demo-tenant-aurelia"
DEMO_KB_ID = "demo-kb-aurelia"
DEMO_AGENT_ID = "agt_demo_sample"
DEMO_TOKEN_MINUTES = 30


@router.post("/demo", response_model=LoginResponse)
async def open_demo(db: AsyncSession = Depends(get_db)):
    """Issue a short-lived read-only token for the seeded sample workspace.

    A new visitor can reach a populated dashboard in one click without a
    password. The token carries a `demo: true` claim; middleware rejects every
    non-GET request that uses it, so the workspace stays read-only even if a
    write is attempted directly.
    """
    import secrets as _secrets
    from datetime import timedelta
    from models import Agent, KnowledgeBase, KbDocument, Tenant, WorkspaceQuota

    ws = (
        await db.execute(select(Workspace).where(Workspace.owner_email == DEMO_EMAIL))
    ).scalar_one_or_none()
    if ws is None:
        ws = Workspace(name="Demo workspace", owner_email=DEMO_EMAIL)
        db.add(ws)
        await db.flush()

    quota = (
        await db.execute(
            select(WorkspaceQuota).where(WorkspaceQuota.workspace_id == ws.id)
        )
    ).scalar_one_or_none()
    if quota is None:
        db.add(WorkspaceQuota(workspace_id=ws.id))

    auth_service = AuthService(db)
    demo_admin = (
        await db.execute(select(AdminUser).where(AdminUser.email == DEMO_EMAIL))
    ).scalar_one_or_none()
    if demo_admin is None:
        # Random password; never exposed or stored in the frontend.
        demo_admin = AdminUser(
            email=DEMO_EMAIL,
            hashed_password=auth_service.hash_password(_secrets.token_urlsafe(32)),
            name="Demo visitor",
            role="admin",
            is_active=True,
            workspace_id=ws.id,
        )
        db.add(demo_admin)
        await db.flush()
    else:
        demo_admin.is_active = True
        demo_admin.workspace_id = ws.id

    tenant = (
        await db.execute(select(Tenant).where(Tenant.slug == "demo-sample"))
    ).scalar_one_or_none()
    if tenant is None:
        tenant = Tenant(id=DEMO_TENANT_ID, name="Demo tenant", slug="demo-sample")
        db.add(tenant)
        await db.flush()

    kb = (
        await db.execute(select(KnowledgeBase).where(KnowledgeBase.id == DEMO_KB_ID))
    ).scalar_one_or_none()
    if kb is None:
        kb = KnowledgeBase(
            id=DEMO_KB_ID,
            tenant_id=tenant.id,
            name="Sample Handbook",
            qdrant_collection="demo_kb_sample",
        )
        db.add(kb)
        await db.flush()

    agent = (
        await db.execute(select(Agent).where(Agent.id == DEMO_AGENT_ID))
    ).scalar_one_or_none()
    if agent is None:
        agent = Agent(
            id=DEMO_AGENT_ID,
            workspace_id=ws.id,
            name="Sample Website Assistant",
            description="Sample workspace agent with demo documents.",
            system_prompt=(
                "You are the sample assistant for the read-only Aurelia demo."
            ),
            model="demo-sample",
            kb_id=kb.id,
            kb_setup_completed=True,
        )
        db.add(agent)
        await db.flush()

    member = (
        await db.execute(
            select(AgentMember).where(
                AgentMember.agent_id == agent.id,
                AgentMember.admin_user_id == demo_admin.id,
            )
        )
    ).scalar_one_or_none()
    if member is None:
        db.add(
            AgentMember(
                agent_id=agent.id, admin_user_id=demo_admin.id, role="admin"
            )
        )

    for filename, chunks in (
        ("sample-leave-policy.md", 2),
        ("sample-handbook.md", 2),
        ("sample-faq.md", 1),
    ):
        doc = (
            await db.execute(
                select(KbDocument).where(
                    KbDocument.kb_id == kb.id, KbDocument.filename == filename
                )
            )
        ).scalar_one_or_none()
        if doc is None:
            db.add(
                KbDocument(
                    kb_id=kb.id,
                    tenant_id=tenant.id,
                    filename=filename,
                    file_type="md",
                    status="ready",
                    chunk_count=chunks,
                    file_size=1024,
                )
            )

    await db.commit()

    token = auth_service.create_access_token(
        data={"sub": str(demo_admin.id), "demo": True},
        expires_delta=timedelta(minutes=DEMO_TOKEN_MINUTES),
    )
    return LoginResponse(
        access_token=token,
        admin={
            "id": demo_admin.id,
            "email": demo_admin.email,
            "name": demo_admin.name,
            "role": demo_admin.role,
            "is_demo": True,
        },
    )


@router.post("/login", response_model=LoginResponse)
async def login(
    request: Request, req: LoginRequest, db: AsyncSession = Depends(get_db)
):
    from middleware.rate_limit import get_request_client_ip
    from services.redis_service import get_redis

    locale = get_locale_from_request(request)

    # Rate-limit login attempts per client IP to prevent brute-force attacks.
    # Redis-first with in-memory fallback so protection never disappears.
    from config import settings as cfg

    max_attempts = cfg.login_rate_limit_max_attempts
    window_seconds = cfg.login_rate_limit_window_seconds
    ip = get_request_client_ip(request)
    redis_svc = await get_redis()
    if redis_svc is not None:
        try:
            login_key = f"login:ip:{ip}"
            allowed, _remaining = await redis_svc.check_rate_limit(
                login_key, max_requests=max_attempts, window_seconds=window_seconds
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=_(
                        "Too many login attempts. Please try again later.",
                        locale=locale,
                    ),
                    headers={"Retry-After": str(window_seconds)},
                )
        except HTTPException:
            raise
        except Exception:
            # Redis error — fall through to in-memory limiter.
            allowed, retry_after = _check_login_rate_limit(
                ip, max_attempts, window_seconds
            )
            if not allowed:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=_(
                        "Too many login attempts. Please try again later.",
                        locale=locale,
                    ),
                    headers={"Retry-After": str(retry_after)},
                )
    else:
        allowed, retry_after = _check_login_rate_limit(ip, max_attempts, window_seconds)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=_(
                    "Too many login attempts. Please try again later.", locale=locale
                ),
                headers={"Retry-After": str(retry_after)},
            )

    auth_service = AuthService(db)

    try:
        admin = await auth_service.authenticate_admin(
            email=req.email, password=req.password
        )
    except AdminNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("No account found with this email", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )
    except AdminDeactivatedError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_("Account has been deactivated", locale=locale),
        )
    except AuthError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=_("Incorrect password", locale=locale),
            headers={"WWW-Authenticate": "Bearer"},
        )

    access_token = auth_service.create_access_token(data={"sub": str(admin.id)})

    return LoginResponse(
        access_token=access_token,
        admin={
            "id": admin.id,
            "email": admin.email,
            "name": admin.name,
            "role": admin.role,
        },
    )


@router.get("/me", response_model=AdminResponse)
async def get_me(current_admin: AdminUser = Depends(get_current_admin)):
    return AdminResponse(
        id=current_admin.id,
        email=current_admin.email,
        name=current_admin.name,
        role=current_admin.role,
    )
