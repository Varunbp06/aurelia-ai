"""Regression tests for audit findings AUR-01 (tenant IDOR) and AUR-02 (login limiter)."""
import uuid

import pytest
from sqlalchemy import select

import database
from api.endpoints.auth import _check_login_rate_limit, _check_register_rate_limit
from models import AdminUser, Agent, KbDocument, KnowledgeBase, Tenant, Workspace, WorkspaceQuota
from services.auth_service import AuthService


async def _make_owner(tag: str):
    async with database.AsyncSessionLocal() as s:
        email = f"{tag}-{uuid.uuid4().hex[:8]}@example.com"
        ws = Workspace(name=f"ws-{tag}", owner_email=email)
        s.add(ws)
        await s.flush()
        s.add(WorkspaceQuota(workspace_id=ws.id))
        await s.flush()
        svc = AuthService(s)
        admin = await svc.create_admin(
            email=email, password="TestOnly-12345", name=tag, role="super_admin", workspace_id=ws.id
        )
        await s.commit()
        token = svc.create_access_token(data={"sub": str(admin.id)})
        return ws.id, token


async def _make_kb(workspace_id):
    async with database.AsyncSessionLocal() as s:
        tenant = Tenant(id=str(uuid.uuid4()), name="t", slug=f"s-{uuid.uuid4().hex[:8]}")
        s.add(tenant)
        await s.flush()
        kb = KnowledgeBase(tenant_id=tenant.id, name="kb", qdrant_collection=f"kb_{uuid.uuid4().hex[:8]}")
        s.add(kb)
        await s.flush()
        s.add(KbDocument(kb_id=kb.id, tenant_id=tenant.id, filename="victim-secret.pdf"))
        s.add(
            Agent(
                id=f"agt_{uuid.uuid4().hex[:12]}",
                name="victim agent",
                workspace_id=workspace_id,
                system_prompt="x",
                kb_id=kb.id,
            )
        )
        await s.commit()
        return tenant.id, kb.id


@pytest.mark.asyncio
async def test_owner_can_list_own_kb_documents(client):
    ws, token = await _make_owner("owner")
    tenant_id, kb_id = await _make_kb(ws)
    r = await client.get(
        f"/api/tenants/{tenant_id}/knowledge_bases/{kb_id}/documents",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    assert r.json()[0]["filename"] == "victim-secret.pdf"


@pytest.mark.asyncio
async def test_other_workspace_cannot_read_kb_documents(client):
    ws, _ = await _make_owner("victim")
    tenant_id, kb_id = await _make_kb(ws)
    _, attacker = await _make_owner("attacker")
    r = await client.get(
        f"/api/tenants/{tenant_id}/knowledge_bases/{kb_id}/documents",
        headers={"Authorization": f"Bearer {attacker}"},
    )
    assert r.status_code in (403, 404), f"cross-tenant read allowed: {r.status_code} {r.text[:200]}"


@pytest.mark.parametrize("check", [_check_login_rate_limit, _check_register_rate_limit])
def test_memory_limiter_blocks_after_max_attempts(check):
    ip = f"203.0.113.{uuid.uuid4().int % 250}"
    results = [check(ip, 5, 300)[0] for _ in range(20)]
    assert results.count(True) == 5, f"{results.count(True)} of 20 attempts allowed, expected 5"
