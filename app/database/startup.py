import logging
from pathlib import Path

from alembic import command
from alembic.config import Config

from app.config.settings import settings
from app.database.session import check_db_health

logger = logging.getLogger("aminoid.database")
BACKEND_ROOT = Path(__file__).resolve().parents[2]


def initialize_database() -> None:
    if settings.NODE_ENV.lower() == "production" and (
        settings.jwt_secret == "dev_secret_change_me"
        or settings.jwt_refresh_secret == "dev_refresh_secret_change_me"
    ):
        raise RuntimeError("Set strong JWT_SECRET and JWT_REFRESH_SECRET values in production.")

    migration_config = Config(str(BACKEND_ROOT / "alembic.ini"))
    migration_config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    command.upgrade(migration_config, "head")

    from scripts.seed_master_data import seed_master_data

    plans_added, superadmin_created = seed_master_data()
    if not check_db_health():
        raise RuntimeError("Database health check failed after migrations and seeding.")

    logger.info(
        "Database initialized: plans_added=%d, superadmin_created=%s",
        plans_added,
        superadmin_created,
    )
