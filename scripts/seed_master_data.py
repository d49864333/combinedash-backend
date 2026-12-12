"""Idempotent master-data seed for fresh production installations.

Seeds only:
1. Default subscription plans (free, starter, pro, enterprise) if missing.
2. Initial super_admin account ONLY when SEED_SUPERADMIN_EMAIL and
   SEED_SUPERADMIN_PASSWORD environment variables are explicitly provided.

Does not seed dummy users, organizations, contacts, leads, campaigns, or analytics.
"""

import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config.settings import settings
from app.core.security import hash_password
from app.database.session import SessionLocal
from app.models.core_ar import Organization, Plan, User
from app.models.smm import SmmOrganization, SmmUser, SmmUserOrganization

DEFAULT_PLANS = [
    {
        "key": "free",
        "name": "Free",
        "description": "Starter free tier",
        "price_usd": 0.00,
        "max_users": 3,
        "max_bots": 1,
        "max_knowledge_base_entries": 25,
        "max_conversations_per_month": 100,
    },
    {
        "key": "starter",
        "name": "Starter",
        "description": "Small team plan",
        "price_usd": 49.00,
        "max_users": 10,
        "max_bots": 3,
        "max_knowledge_base_entries": 200,
        "max_conversations_per_month": 1000,
    },
    {
        "key": "pro",
        "name": "Professional",
        "description": "Growing business plan",
        "price_usd": 199.00,
        "max_users": 50,
        "max_bots": 10,
        "max_knowledge_base_entries": 2000,
        "max_conversations_per_month": 10000,
    },
    {
        "key": "enterprise",
        "name": "Enterprise",
        "description": "Unlimited enterprise plan",
        "price_usd": 999.00,
        "max_users": -1,
        "max_bots": -1,
        "max_knowledge_base_entries": -1,
        "max_conversations_per_month": -1,
    },
]


def seed_plans(db) -> int:
    inserted = 0
    for item in DEFAULT_PLANS:
        exists = db.query(Plan).filter(Plan.key == item["key"]).first()
        if not exists:
            db.add(Plan(**item, is_custom=False, is_active=True))
            inserted += 1
    db.commit()
    return inserted


def seed_superadmin_from_env(db) -> bool:
    email = (os.getenv("SEED_SUPERADMIN_EMAIL") or settings.SEED_SUPERADMIN_EMAIL).strip().lower()
    password = os.getenv("SEED_SUPERADMIN_PASSWORD") or settings.SEED_SUPERADMIN_PASSWORD
    name = (os.getenv("SEED_SUPERADMIN_NAME") or settings.SEED_SUPERADMIN_NAME).strip()
    if bool(email) != bool(password):
        raise ValueError(
            "Set both SEED_SUPERADMIN_EMAIL and SEED_SUPERADMIN_PASSWORD to create the initial admin."
        )
    if not email or not password:
        return False

    existing = db.query(User).filter(User.email == email).first()
    if existing:
        return False

    org = db.query(Organization).filter(Organization.slug == "platform-admin").first()
    if not org:
        org = Organization(
            name="Platform Administration",
            slug="platform-admin",
            owner_email=email,
            is_active=True,
        )
        db.add(org)
        db.flush()

    pw_hash = hash_password(password)
    ar_user = User(
        organization_id=org.id,
        name=name,
        email=email,
        password=pw_hash,
        role="super_admin",
        is_active=True,
    )
    db.add(ar_user)

    smm_org = db.query(SmmOrganization).filter(SmmOrganization.slug == f"ar-{org.id}").first()
    if not smm_org:
        smm_org = SmmOrganization(
            name=org.name,
            slug=f"ar-{org.id}",
            settings={"ar_organization_id": org.id},
            is_active=True,
        )
        db.add(smm_org)
        db.flush()

    smm_user = db.query(SmmUser).filter(SmmUser.email == email).first()
    if not smm_user:
        smm_user = SmmUser(
            email=email,
            hashed_password=pw_hash,
            full_name=name,
            role="super_admin",
            organization_id=smm_org.id,
            is_active=True,
        )
        db.add(smm_user)
        db.flush()
        db.add(SmmUserOrganization(user_id=smm_user.id, organization_id=smm_org.id, role="super_admin"))

    db.commit()
    return True


def seed_master_data() -> tuple[int, bool]:
    db = SessionLocal()
    try:
        plans_added = seed_plans(db)
        superadmin_created = seed_superadmin_from_env(db)
        return plans_added, superadmin_created
    finally:
        db.close()


def main() -> None:
    plans_added, superadmin_created = seed_master_data()
    print(f"SEED_COMPLETE: plans_added={plans_added}, superadmin_created={superadmin_created}")


if __name__ == "__main__":
    main()
