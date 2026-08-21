"""Organization A attempts to reach organization B data, over real HTTP.

The brief asks for this explicitly:

    Organization A user -> attempts to access -> Organization B vehicle
    Expected: 403 or 404

**This implementation returns 404, deliberately.** A 403 confirms the resource
id exists, which lets one tenant enumerate another primary keys by probing ids
and watching for the status change. "Not yours" and "not there" are made
indistinguishable, so the response leaks nothing.

These run through the HTTP stack rather than calling services directly, because
the authorization dependencies live in the route layer. A service-level test
cannot catch a route that forgot to declare its scope dependency — and that
omission is precisely the bug worth guarding against, since it fails by
returning *more* data rather than by crashing.
"""

from __future__ import annotations

import uuid

import pytest

from tests.conftest import requires_postgres, requires_redis
from tests.db_fixtures import auth, login

pytestmark = [requires_postgres, requires_redis, pytest.mark.security]


@pytest.fixture
async def token_a(client, tenant_a):  # noqa: ANN001, ANN201
    return await login(client, tenant_a.user.email)


@pytest.fixture
async def token_a_admin(client, tenant_a):  # noqa: ANN001, ANN201
    return await login(client, tenant_a.admin.email)


@pytest.fixture
async def token_b(client, tenant_b):  # noqa: ANN001, ANN201
    return await login(client, tenant_b.user.email)


@pytest.fixture
async def token_root(client, platform_admin):  # noqa: ANN001, ANN201
    return await login(client, platform_admin.email)


class TestVehicleIsolation:
    async def test_cannot_read_another_tenants_vehicle(
        self, client, tenant_b, token_a
    ) -> None:
        """The headline case from the brief."""
        response = await client.get(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}", headers=auth(token_a)
        )
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "resource_not_found"

    async def test_indistinguishable_from_a_missing_vehicle(
        self, client, tenant_b, token_a
    ) -> None:
        """The anti-enumeration property, asserted directly.

        A real-but-foreign id and a nonexistent id must produce identical bodies
        apart from the request id.
        """
        foreign = await client.get(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}", headers=auth(token_a)
        )
        absent = await client.get(
            f"/api/v1/vehicles/{uuid.uuid4()}", headers=auth(token_a)
        )
        assert foreign.status_code == absent.status_code == 404
        assert foreign.json()["error"]["code"] == absent.json()["error"]["code"]
        assert foreign.json()["error"]["message"] == absent.json()["error"]["message"]

    async def test_vehicle_list_contains_only_own_fleet(
        self, client, tenant_a, tenant_b, token_a
    ) -> None:
        response = await client.get("/api/v1/vehicles?limit=200", headers=auth(token_a))
        assert response.status_code == 200
        returned = {item["id"] for item in response.json()["items"]}
        assert returned == {str(v.id) for v in tenant_a.vehicles}
        assert returned.isdisjoint({str(v.id) for v in tenant_b.vehicles})

    async def test_total_count_excludes_other_tenants(
        self, client, tenant_a, tenant_b, token_a
    ) -> None:
        """The pagination total must be scoped too.

        A leaked count is a smaller leak than leaked rows, but it still reveals
        another tenant fleet size.
        """
        response = await client.get("/api/v1/vehicles", headers=auth(token_a))
        assert response.json()["total"] == len(tenant_a.vehicles)

    async def test_organization_id_parameter_cannot_widen_scope(
        self, client, tenant_b, token_a
    ) -> None:
        """Never allow an organization_id supplied by a normal user to override
        the organization encoded in their authentication context.
        """
        response = await client.get(
            f"/api/v1/vehicles?organization_id={tenant_b.id}", headers=auth(token_a)
        )
        assert response.status_code == 404

    async def test_own_organization_id_parameter_is_harmless(
        self, client, tenant_a, token_a
    ) -> None:
        """Narrowing to ones own tenant is a no-op, not an error — the frontend
        may send it unconditionally.
        """
        response = await client.get(
            f"/api/v1/vehicles?organization_id={tenant_a.id}", headers=auth(token_a)
        )
        assert response.status_code == 200
        assert response.json()["total"] == len(tenant_a.vehicles)

    async def test_cannot_patch_another_tenants_vehicle(
        self, client, tenant_b, token_a_admin
    ) -> None:
        response = await client.patch(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}",
            headers=auth(token_a_admin),
            json={"name": "hijacked"},
        )
        assert response.status_code == 404

    async def test_cannot_create_a_vehicle_in_another_organization(
        self, client, tenant_b, token_a_admin
    ) -> None:
        """A body-supplied organization_id must not redirect the write."""
        response = await client.post(
            "/api/v1/vehicles",
            headers=auth(token_a_admin),
            json={
                "device_code": "INJECTED-1",
                "name": "Injected",
                "organization_id": str(tenant_b.id),
            },
        )
        assert response.status_code == 404


class TestTripIsolation:
    async def test_cannot_start_a_trip_on_a_foreign_vehicle(
        self, client, tenant_b, token_a
    ) -> None:
        response = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_a),
            json={},
        )
        assert response.status_code == 404

    async def test_cannot_stop_a_foreign_vehicles_trip(
        self, client, tenant_b, token_a, token_b
    ) -> None:
        started = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_b),
            json={},
        )
        assert started.status_code == 201

        response = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/stop",
            headers=auth(token_a),
            json={},
        )
        assert response.status_code == 404

    async def test_cannot_read_a_foreign_trip(
        self, client, tenant_b, token_a, token_b
    ) -> None:
        started = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_b),
            json={},
        )
        trip_id = started.json()["id"]
        response = await client.get(f"/api/v1/trips/{trip_id}", headers=auth(token_a))
        assert response.status_code == 404

    async def test_trip_list_is_scoped(
        self, client, tenant_a, tenant_b, token_a, token_b
    ) -> None:
        await client.post(
            f"/api/v1/vehicles/{tenant_a.vehicle.id}/trips/start",
            headers=auth(token_a),
            json={},
        )
        await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_b),
            json={},
        )
        response = await client.get("/api/v1/trips?limit=200", headers=auth(token_a))
        organizations = {item["organization_id"] for item in response.json()["items"]}
        assert organizations == {str(tenant_a.id)}

    async def test_cannot_export_a_foreign_trip(
        self, client, tenant_b, token_a, token_b
    ) -> None:
        """The brief calls this out specifically: guessing a trip id must not
        yield another organization CSV.

        This is the one endpoint that emits raw customer location data in bulk,
        so it has two independent barriers — the scoped trip lookup and a scoped
        row query.
        """
        started = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_b),
            json={},
        )
        trip_id = started.json()["id"]

        response = await client.get(
            f"/api/v1/trips/{trip_id}/export", headers=auth(token_a)
        )
        assert response.status_code == 404
        # Critically, no CSV body leaked out before the check ran.
        assert "text/csv" not in response.headers.get("content-type", "")

    async def test_cannot_read_foreign_telemetry(
        self, client, tenant_b, token_a, token_b
    ) -> None:
        started = await client.post(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}/trips/start",
            headers=auth(token_b),
            json={},
        )
        trip_id = started.json()["id"]
        for path in ("telemetry", "track", "deviations"):
            response = await client.get(
                f"/api/v1/trips/{trip_id}/{path}", headers=auth(token_a)
            )
            assert response.status_code == 404, path


class TestRouteIsolation:
    async def test_cannot_read_a_foreign_route(
        self, client, tenant_b, token_a
    ) -> None:
        response = await client.get(
            f"/api/v1/routes/{tenant_b.route.id}", headers=auth(token_a)
        )
        assert response.status_code == 404

    async def test_route_list_is_scoped(
        self, client, tenant_a, tenant_b, token_a
    ) -> None:
        response = await client.get("/api/v1/routes?limit=200", headers=auth(token_a))
        ids = {item["id"] for item in response.json()["items"]}
        assert str(tenant_a.route.id) in ids
        assert str(tenant_b.route.id) not in ids

    async def test_cannot_attach_a_foreign_route_to_an_own_trip(
        self, client, tenant_a, tenant_b, token_a
    ) -> None:
        """Cross-tenant *linking*, which is subtler than cross-tenant reading: it
        would make organization B route geometry drive organization A deviation
        alerts.
        """
        response = await client.post(
            f"/api/v1/vehicles/{tenant_a.vehicle.id}/trips/start",
            headers=auth(token_a),
            json={"planned_route_id": str(tenant_b.route.id)},
        )
        assert response.status_code == 404

    async def test_cannot_delete_a_foreign_route(
        self, client, tenant_b, token_a_admin
    ) -> None:
        response = await client.delete(
            f"/api/v1/routes/{tenant_b.route.id}", headers=auth(token_a_admin)
        )
        assert response.status_code == 404


class TestUserAndOrganizationIsolation:
    async def test_cannot_list_another_organizations_users(
        self, client, tenant_b, token_a
    ) -> None:
        response = await client.get(
            f"/api/v1/organizations/{tenant_b.id}/users", headers=auth(token_a)
        )
        assert response.status_code == 404

    async def test_cannot_read_another_organization(
        self, client, tenant_b, token_a
    ) -> None:
        response = await client.get(
            f"/api/v1/organizations/{tenant_b.id}", headers=auth(token_a)
        )
        assert response.status_code == 404

    async def test_can_read_own_organization(
        self, client, tenant_a, token_a
    ) -> None:
        response = await client.get(
            f"/api/v1/organizations/{tenant_a.id}", headers=auth(token_a)
        )
        assert response.status_code == 200
        assert response.json()["id"] == str(tenant_a.id)

    async def test_org_user_cannot_list_all_organizations(
        self, client, token_a
    ) -> None:
        """Platform-wide visibility is a super-admin capability.

        403 here, not 404: the *endpoint* is not a tenant-owned resource, so
        there is nothing to conceal — the caller simply lacks the permission.
        """
        response = await client.get("/api/v1/organizations", headers=auth(token_a))
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "authorization_failed"

    async def test_org_user_cannot_create_an_organization(
        self, client, token_a
    ) -> None:
        response = await client.post(
            "/api/v1/organizations",
            headers=auth(token_a),
            json={"name": "Rogue Corp", "slug": "rogue"},
        )
        assert response.status_code == 403

    async def test_org_admin_cannot_invite_users(
        self, client, tenant_a, token_a_admin
    ) -> None:
        """ORG_ADMIN manages its fleet, not its user roster. Onboarding is
        invite-only *by the platform operator*.
        """
        response = await client.post(
            f"/api/v1/organizations/{tenant_a.id}/users",
            headers=auth(token_a_admin),
            json={"email": "new@northwind.example.com", "full_name": "New", "role": "ORG_USER"},
        )
        assert response.status_code == 403


class TestSuperAdminScope:
    async def test_super_admin_sees_every_tenants_vehicles(
        self, client, tenant_a, tenant_b, token_root
    ) -> None:
        response = await client.get("/api/v1/vehicles?limit=200", headers=auth(token_root))
        assert response.status_code == 200
        returned = {item["id"] for item in response.json()["items"]}
        assert {str(v.id) for v in tenant_a.vehicles} <= returned
        assert {str(v.id) for v in tenant_b.vehicles} <= returned

    async def test_super_admin_can_narrow_to_one_organization(
        self, client, tenant_a, tenant_b, token_root
    ) -> None:
        """The organization selector in the admin dashboard."""
        response = await client.get(
            f"/api/v1/vehicles?organization_id={tenant_b.id}&limit=200",
            headers=auth(token_root),
        )
        assert response.status_code == 200
        organizations = {item["organization_id"] for item in response.json()["items"]}
        assert organizations == {str(tenant_b.id)}

    async def test_super_admin_can_read_any_vehicle(
        self, client, tenant_b, token_root
    ) -> None:
        response = await client.get(
            f"/api/v1/vehicles/{tenant_b.vehicle.id}", headers=auth(token_root)
        )
        assert response.status_code == 200

    async def test_super_admin_token_carries_no_organization(
        self, client, token_root
    ) -> None:
        """The brief specifies organization_id = null for super admins, and
        TenantScope relies on that to mean "all organizations".
        """
        response = await client.get("/api/v1/auth/me", headers=auth(token_root))
        body = response.json()
        assert body["role"] == "SUPER_ADMIN"
        assert body["organization_id"] is None

    async def test_super_admin_must_name_a_target_organization_for_writes(
        self, client, token_root
    ) -> None:
        """There is no sensible "all organizations" target for a create, and
        defaulting to one would be how cross-tenant writes happen.
        """
        response = await client.post(
            "/api/v1/vehicles",
            headers=auth(token_root),
            json={"device_code": "ROOT-1", "name": "Rootless"},
        )
        assert response.status_code == 403
        assert "organization_id" in response.json()["error"]["message"]

    async def test_super_admin_write_into_a_named_organization_succeeds(
        self, client, tenant_b, token_root
    ) -> None:
        response = await client.post(
            "/api/v1/vehicles",
            headers=auth(token_root),
            json={
                "device_code": "ROOT-2",
                "name": "Provisioned by platform",
                "organization_id": str(tenant_b.id),
            },
        )
        assert response.status_code == 201
        assert response.json()["organization_id"] == str(tenant_b.id)


class TestAuthenticationRequired:
    """Every data endpoint must reject an unauthenticated call.

    Parameterised over the whole surface so a newly added route that forgets its
    auth dependency shows up here rather than in production.
    """

    ENDPOINTS = [
        ("GET", "/api/v1/vehicles"),
        ("GET", "/api/v1/fleet/snapshot"),
        ("GET", "/api/v1/trips"),
        ("GET", "/api/v1/routes"),
        ("GET", "/api/v1/alerts"),
        ("GET", "/api/v1/deviations"),
        ("GET", "/api/v1/organizations"),
        ("GET", "/api/v1/auth/me"),
    ]

    @pytest.mark.parametrize(("method", "path"), ENDPOINTS)
    async def test_missing_token_is_401(self, client, method: str, path: str) -> None:
        response = await client.request(method, path)
        assert response.status_code == 401
        assert response.json()["error"]["code"] in {
            "authentication_failed",
            "token_expired",
        }

    @pytest.mark.parametrize(("method", "path"), ENDPOINTS)
    async def test_garbage_token_is_401(self, client, method: str, path: str) -> None:
        response = await client.request(
            method, path, headers={"Authorization": "Bearer not-a-real-token"}
        )
        assert response.status_code == 401

    async def test_401_carries_the_www_authenticate_header(self, client) -> None:
        """So a standards-aware client knows which scheme to use."""
        response = await client.get("/api/v1/vehicles")
        assert response.headers.get("www-authenticate") == "Bearer"


class TestDeactivationTakesEffectImmediately:
    async def test_deactivating_a_user_invalidates_their_existing_token(
        self, client, tenant_a, token_a, db_session
    ) -> None:
        """The reason the user row is re-read on every request.

        A token is valid for 60 minutes; if revocation waited for expiry, a
        dismissed employee would keep access for up to an hour.
        """
        ok = await client.get("/api/v1/vehicles", headers=auth(token_a))
        assert ok.status_code == 200

        tenant_a.user.is_active = False
        db_session.add(tenant_a.user)
        await db_session.commit()

        after = await client.get("/api/v1/vehicles", headers=auth(token_a))
        assert after.status_code == 401

    async def test_deactivating_an_organization_locks_out_its_users(
        self, client, tenant_a, token_a, db_session
    ) -> None:
        """A soft tenant disable must take effect for already-issued tokens, or
        "suspend this customer" would not actually suspend anything.
        """
        tenant_a.organization.is_active = False
        db_session.add(tenant_a.organization)
        await db_session.commit()

        response = await client.get("/api/v1/vehicles", headers=auth(token_a))
        assert response.status_code == 401

    async def test_a_deactivated_user_cannot_log_in_again(
        self, client, tenant_a, db_session
    ) -> None:
        tenant_a.user.is_active = False
        db_session.add(tenant_a.user)
        await db_session.commit()

        response = await client.post(
            "/api/v1/auth/login",
            json={"email": tenant_a.user.email, "password": "IntegrationTest123!"},
        )
        assert response.status_code == 401
        # Same message as a wrong password: no account-state enumeration.
        assert response.json()["error"]["message"] == "Invalid credentials."
