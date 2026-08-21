"""Development / demo data seeding.

Separate from migrations, on purpose.  A migration defines *schema*; data is a
different lifecycle — it must be re-runnable, it differs per environment, and it
must never run automatically in production.  Putting demo tenants in a migration
would make them permanent and un-skippable.

Idempotent: every insert is guarded by a lookup, so running it twice does not
duplicate anything and running it against a partly-seeded database completes the
rest.  That matters because the natural way to use it is
``docker compose up`` -> it runs -> you realise you wanted another vehicle ->
run it again.

Refuses to run when ``ENVIRONMENT=production`` unless ``--force`` is given, and
even then it will not create the demo tenants.  Creating a fleet called
"Northwind Logistics" with a published password in production is not a mistake
worth leaving available.

Usage
-----
    python -m scripts.seed                 # super admin + demo data
    python -m scripts.seed --admin-only    # super admin only (real deployment)
    python -m scripts.seed --force         # allow in production (admin only)
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from pathlib import Path

# Allow `python scripts/seed.py` as well as `python -m scripts.seed`.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import dispose_engine, init_engine, session_scope
from app.core.logging import configure_logging, get_logger
from app.core.security import BcryptPasswordHasher
from app.domain.routes.geometry import RouteGeometry
from app.domain.users.roles import Role
from app.models.organization import Organization
from app.models.planned_route import PlannedRoute
from app.models.user import User
from app.models.vehicle import Vehicle

logger = get_logger("seed")


# --------------------------------------------------------------------------- #
# Demo geometry.  Three real-world corridors so the live map looks like a fleet
# rather than three dots in the ocean, and so route-deviation demos are
# meaningful (the simulator can be told to wander off these).
# --------------------------------------------------------------------------- #
DEMO_ROUTES: dict[str, list[tuple[float, float]]] = {
    # Bengaluru: Electronic City -> Koramangala -> MG Road (approx.)
    "Bengaluru South Corridor": [
        (77.6664, 12.8452), (77.6710, 12.8600), (77.6740, 12.8800),
        (77.6700, 12.9000), (77.6620, 12.9180), (77.6480, 12.9310),
        (77.6330, 12.9350), (77.6200, 12.9380), (77.6100, 12.9450),
        (77.6035, 12.9560), (77.5990, 12.9670), (77.5946, 12.9716),
    ],
    # Mumbai: Bandra -> Worli Sea Link -> Nariman Point (approx.)
    "Mumbai Coastal Run": [
        (72.8296, 19.0596), (72.8250, 19.0480), (72.8180, 19.0350),
        (72.8150, 19.0200), (72.8170, 19.0080), (72.8210, 18.9960),
        (72.8250, 18.9820), (72.8290, 18.9700), (72.8330, 18.9580),
        (72.8340, 18.9400), (72.8280, 18.9270),
    ],
    # Delhi NCR: Gurugram Cyber City -> Dhaula Kuan -> Connaught Place (approx.)
    "Delhi NCR Ring": [
        (77.0880, 28.4950), (77.1000, 28.5050), (77.1150, 28.5200),
        (77.1300, 28.5350), (77.1450, 28.5500), (77.1600, 28.5680),
        (77.1750, 28.5820), (77.1900, 28.5950), (77.2050, 28.6080),
        (77.2170, 28.6180), (77.2197, 28.6280),
    ],
}

DEMO_ORGANIZATIONS = [
    {
        "name": "Northwind Logistics",
        "slug": "northwind",
        "contact_email": "ops@northwind.example.com",
        "users": [
            ("admin@northwind.example.com", "Nora Whitfield", Role.ORG_ADMIN),
            ("dispatch@northwind.example.com", "Dev Patel", Role.ORG_USER),
        ],
        "vehicles": [
            ("NW-TRK-001", "Northwind Truck 1", "Tata", "Ace"),
            ("NW-TRK-002", "Northwind Truck 2", "Ashok Leyland", "Dost"),
            ("NW-VAN-003", "Northwind Van 3", "Mahindra", "Supro"),
        ],
        "routes": ["Bengaluru South Corridor", "Mumbai Coastal Run"],
    },
    {
        # A second tenant exists so tenant isolation is demonstrable by *using*
        # the product, not only by reading the tests: log in as Meridian and
        # Northwind's vehicles are simply not there.
        "name": "Meridian Cold Chain",
        "slug": "meridian",
        "contact_email": "ops@meridian.example.com",
        "users": [
            ("admin@meridian.example.com", "Maya Iyer", Role.ORG_ADMIN),
            ("driver@meridian.example.com", "Rohit Sharma", Role.ORG_USER),
        ],
        "vehicles": [
            ("MC-RFR-101", "Meridian Reefer 101", "Volvo", "FL"),
            ("MC-RFR-102", "Meridian Reefer 102", "Eicher", "Pro 2049"),
        ],
        "routes": ["Delhi NCR Ring"],
    },
]


async def _ensure_super_admin(session, hasher, settings) -> User:  # noqa: ANN001
    email = settings.SEED_SUPER_ADMIN_EMAIL.strip().lower()
    existing = (
        await session.execute(select(User).where(User.email == email))
    ).scalar_one_or_none()
    if existing is not None:
        logger.info("super admin already exists", extra={"email": email})
        return existing

    # A known default password on a public deployment is worse than no admin at
    # all, so say so loudly. Not fatal: refusing to seed would leave the platform
    # with no way in, which is the problem this is solving.
    if (
        settings.ENVIRONMENT.is_production
        and settings.SEED_SUPER_ADMIN_PASSWORD == "ChangeMe123!"
    ):
        logger.warning(
            "creating the super admin with the BUILT-IN DEFAULT password. "
            "Set SEED_SUPER_ADMIN_PASSWORD, or change it immediately after "
            "first login.",
            extra={"email": email},
        )

    user = User(
        organization_id=None,  # the CHECK constraint requires NULL for this role
        email=email,
        password_hash=hasher.hash(settings.SEED_SUPER_ADMIN_PASSWORD),
        full_name="Platform Administrator",
        role=Role.SUPER_ADMIN.value,
        receives_alerts=False,  # platform operator, not a fleet contact
    )
    session.add(user)
    await session.flush()
    logger.info("created super admin", extra={"email": email, "user_id": str(user.id)})
    return user


async def _ensure_organization(session, spec: dict) -> Organization:  # noqa: ANN001
    existing = (
        await session.execute(
            select(Organization).where(Organization.slug == spec["slug"])
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    organization = Organization(
        name=spec["name"], slug=spec["slug"], contact_email=spec["contact_email"]
    )
    session.add(organization)
    await session.flush()
    logger.info(
        "created organization",
        extra={"slug": organization.slug, "organization_id": str(organization.id)},
    )
    return organization


async def _ensure_user(  # noqa: ANN001
    session, hasher, organization_id: uuid.UUID, email: str, name: str, role: Role,
    password: str,
) -> None:
    normalised = email.strip().lower()
    existing = (
        await session.execute(select(User).where(User.email == normalised))
    ).scalar_one_or_none()
    if existing is not None:
        return
    session.add(
        User(
            organization_id=organization_id,
            email=normalised,
            password_hash=hasher.hash(password),
            full_name=name,
            role=role.value,
            receives_alerts=True,
        )
    )
    await session.flush()
    logger.info("created user", extra={"email": normalised, "role": role.value})


async def _ensure_vehicle(  # noqa: ANN001
    session, organization_id: uuid.UUID, device_code: str, name: str,
    make: str, model: str,
) -> Vehicle:
    existing = (
        await session.execute(
            select(Vehicle).where(
                Vehicle.organization_id == organization_id,
                Vehicle.device_code == device_code,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    vehicle = Vehicle(
        organization_id=organization_id,
        device_code=device_code,
        name=name,
        make=make,
        model=model,
    )
    session.add(vehicle)
    await session.flush()
    logger.info(
        "created vehicle",
        extra={"device_code": device_code, "vehicle_id": str(vehicle.id)},
    )
    return vehicle


async def _ensure_route(  # noqa: ANN001
    session, organization_id: uuid.UUID, name: str, created_by: uuid.UUID | None
) -> PlannedRoute:
    existing = (
        await session.execute(
            select(PlannedRoute).where(
                PlannedRoute.organization_id == organization_id,
                PlannedRoute.name == name,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    # Built through the same domain object the KML upload path uses, so seeded
    # routes are validated and shaped identically to uploaded ones.  Seeding via
    # a raw INSERT could produce geometry the parser would have rejected.
    geometry = RouteGeometry.from_points(DEMO_ROUTES[name])
    route = PlannedRoute(
        organization_id=organization_id,
        name=name,
        description="Seeded demo route",
        source_filename=None,
        source_format="seed",
        geometry=geometry.to_stored(),
        point_count=len(geometry.points),
        total_length_meters=geometry.total_length_meters,
        bbox=geometry.bounding_box.to_dict(),
        created_by_user_id=created_by,
    )
    session.add(route)
    await session.flush()
    logger.info(
        "created route",
        extra={
            # NOT "name": that is a reserved LogRecord attribute (the logger
            # name) and stdlib logging raises rather than overwriting it.
            "route_name": name,
            "planned_route_id": str(route.id),
            "length_km": round(geometry.total_length_meters / 1000, 1),
        },
    )
    return route


async def seed(admin_only: bool, force: bool) -> None:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL, json_output=False)

    if settings.ENVIRONMENT.is_production and not force:
        logger.error(
            "refusing to seed a production environment; pass --force to create "
            "the super admin only"
        )
        raise SystemExit(2)
    if settings.ENVIRONMENT.is_production:
        # --force gets you the admin account, never the demo tenants.
        admin_only = True
        logger.warning("production seeding: super admin only, no demo data")

    init_engine(settings)
    hasher = BcryptPasswordHasher()
    summary: list[str] = []

    try:
        # One transaction for the whole seed: a half-seeded database (an
        # organization with no users, or vehicles with no route) is worse than an
        # unseeded one, because it looks like it worked.
        async with session_scope() as session:
            admin = await _ensure_super_admin(session, hasher, settings)
            summary.append(
                f"SUPER_ADMIN  {admin.email}  /  {settings.SEED_SUPER_ADMIN_PASSWORD}"
            )

            if admin_only:
                return

            for spec in DEMO_ORGANIZATIONS:
                organization = await _ensure_organization(session, spec)
                summary.append(f"\n{organization.name}  (slug: {organization.slug})")

                for email, name, role in spec["users"]:
                    await _ensure_user(
                        session,
                        hasher,
                        organization.id,
                        email,
                        name,
                        role,
                        settings.SEED_DEMO_USER_PASSWORD,
                    )
                    summary.append(
                        f"  {role.value:<11} {email}  /  "
                        f"{settings.SEED_DEMO_USER_PASSWORD}"
                    )

                for route_name in spec["routes"]:
                    await _ensure_route(
                        session, organization.id, route_name, admin.id
                    )

                for device_code, name, make, model in spec["vehicles"]:
                    vehicle = await _ensure_vehicle(
                        session, organization.id, device_code, name, make, model
                    )
                    # The simulator needs the vehicle UUID (it is the MQTT topic
                    # segment), so it is printed rather than left to be looked
                    # up in the database.
                    summary.append(
                        f"  VEHICLE     {device_code}  id={vehicle.id}"
                    )
    finally:
        await dispose_engine()

    print("\n" + "=" * 72)
    print("SEED COMPLETE — credentials below")
    print("=" * 72)
    print("\n".join(summary))
    print("=" * 72)
    print(
        "\nMQTT topic prefix: "
        f"{settings.MQTT_TOPIC_PREFIX}\n"
        "Start the simulator with:\n"
        "    python -m simulator.vehicle_simulator --auto-trip\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed development data.")
    parser.add_argument(
        "--admin-only",
        action="store_true",
        help="Create only the super admin (no demo tenants).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Allow running against ENVIRONMENT=production (admin only).",
    )
    args = parser.parse_args()
    asyncio.run(seed(admin_only=args.admin_only, force=args.force))


if __name__ == "__main__":
    main()
