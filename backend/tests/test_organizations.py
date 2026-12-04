"""Organization creation, membership, role permissions, and org-switch tests."""

from httpx import AsyncClient


async def test_org_lifecycle_and_rbac(client: AsyncClient) -> None:
    # Register Admin
    await client.post(
        "/api/v1/auth/register",
        json={"email": "admin@org.com", "full_name": "Admin", "password": "Password123!"},
    )
    org_res = await client.post("/api/v1/organizations", json={"name": "Acme Corp"})
    assert org_res.status_code == 201
    org_id = org_res.json()["id"]
    assert org_res.json()["role"] == "admin"

    # Register Viewer in separate cookie jar (logout first)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/register",
        json={"email": "viewer@org.com", "full_name": "Viewer", "password": "Password123!"},
    )
    await client.post("/api/v1/auth/logout")

    # Admin logs back in and adds Viewer
    await client.post(
        "/api/v1/auth/login",
        json={"email": "admin@org.com", "password": "Password123!"},
    )
    add_res = await client.post(
        "/api/v1/organizations/current/members",
        json={"email": "viewer@org.com", "role": "viewer"},
        headers={"X-Organization-Id": org_id},
    )
    assert add_res.status_code == 201
    member_id = add_res.json()["id"]

    # Audit event recorded
    audit_res = await client.get("/api/v1/audit", headers={"X-Organization-Id": org_id})
    assert audit_res.status_code == 200
    assert len(audit_res.json()) >= 2

    # Viewer cannot update org or manage members (403)
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@org.com", "password": "Password123!"},
    )
    patch_res = await client.patch(
        "/api/v1/organizations/current",
        json={"name": "Hacked Corp"},
        headers={"X-Organization-Id": org_id},
    )
    assert patch_res.status_code == 403

    # Admin updates role and removes viewer
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "admin@org.com", "password": "Password123!"},
    )
    role_res = await client.patch(
        f"/api/v1/organizations/current/members/{member_id}",
        json={"role": "reviewer"},
        headers={"X-Organization-Id": org_id},
    )
    assert role_res.status_code == 200
    assert role_res.json()["role"] == "reviewer"

    del_res = await client.delete(
        f"/api/v1/organizations/current/members/{member_id}",
        headers={"X-Organization-Id": org_id},
    )
    assert del_res.status_code == 200

    # Removed user gets 404 when trying to access org
    await client.post("/api/v1/auth/logout")
    await client.post(
        "/api/v1/auth/login",
        json={"email": "viewer@org.com", "password": "Password123!"},
    )
    denied_res = await client.get(
        "/api/v1/organizations/current",
        headers={"X-Organization-Id": org_id},
    )
    assert denied_res.status_code == 404
