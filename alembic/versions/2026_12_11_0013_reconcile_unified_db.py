"""Reconcile any missing source records from AR/SMM into aminoid_unified_db.

Revision ID: 2026_12_11_0013
Revises: 2026_12_09_0012
Create Date: 2026-12-11
"""
from typing import Sequence, Union
from alembic import op
from sqlalchemy import text

revision: str = "2026_12_11_0013"
down_revision: Union[str, None] = "2026_12_09_0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SMM_TABLE_MAP = {
    "audit_logs": "smm_audit_logs",
    "campaigns": "smm_campaigns",
    "notifications": "smm_notifications",
    "organizations": "smm_organizations",
    "subscriptions": "smm_subscriptions",
    "user_organizations": "smm_user_organizations",
    "users": "smm_users",
}


def _reconcile_schema(conn, source_schema: str, target_schema: str, table_map: dict[str, str] | None = None) -> None:
    has_src = conn.execute(
        text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=:s"),
        {"s": source_schema},
    ).scalar()
    if not has_src:
        return

    src_tables = [
        r[0]
        for r in conn.execute(
            text("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=:s ORDER BY TABLE_NAME"),
            {"s": source_schema},
        ).fetchall()
    ]
    tmap = table_map or {}
    conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
    try:
        for st in src_tables:
            if st in ("alembic_version", "apscheduler_jobs"):
                continue
            tt = tmap.get(st, st)
            has_tgt = conn.execute(
                text("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=:s AND TABLE_NAME=:t"),
                {"s": target_schema, "t": tt},
            ).scalar()
            if not has_tgt:
                continue
            s_cols = [
                r[0]
                for r in conn.execute(
                    text("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=:s AND TABLE_NAME=:t ORDER BY ORDINAL_POSITION"),
                    {"s": source_schema, "t": st},
                ).fetchall()
            ]
            t_cols = {
                r[0]
                for r in conn.execute(
                    text("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=:s AND TABLE_NAME=:t"),
                    {"s": target_schema, "t": tt},
                ).fetchall()
            }
            common = [c for c in s_cols if c in t_cols]
            if not common:
                continue
            col_sql = ", ".join(f"`{c}`" for c in common)
            conn.execute(text(f"INSERT IGNORE INTO `{target_schema}`.`{tt}` ({col_sql}) SELECT {col_sql} FROM `{source_schema}`.`{st}`"))
    finally:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))


def upgrade() -> None:
    conn = op.get_bind()
    target_schema = conn.execute(text("SELECT DATABASE()")).scalar()
    if not target_schema:
        return
    _reconcile_schema(conn, "auto_resolution_platform", target_schema)
    _reconcile_schema(conn, "zivvy", target_schema, SMM_TABLE_MAP)


def downgrade() -> None:
    # Non-destructive downgrade: preserves unified customer/organization data.
    pass
