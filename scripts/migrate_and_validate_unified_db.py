"""Idempotent migration & validation utility for aminoid_unified_db."""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pymysql
from app.config.settings import settings

AR_SOURCE = os.getenv("AR_SOURCE_DB", "auto_resolution_platform")
SMM_SOURCE = os.getenv("SMM_SOURCE_DB", "zivvy")
TARGET_DB = settings.DB_NAME

SMM_MAP = {
    "audit_logs": "smm_audit_logs",
    "campaigns": "smm_campaigns",
    "notifications": "smm_notifications",
    "organizations": "smm_organizations",
    "subscriptions": "smm_subscriptions",
    "user_organizations": "smm_user_organizations",
    "users": "smm_users",
}


def connect():
    return pymysql.connect(
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        autocommit=False,
    )


def validate_and_reconcile(apply: bool = False) -> int:
    conn = connect()
    cur = conn.cursor()
    cur.execute("SHOW DATABASES")
    dbs = {r[0] for r in cur.fetchall()}
    assert TARGET_DB in dbs, f"Target DB {TARGET_DB} does not exist"

    missing_tables = []
    missing_cols = []
    missing_rows = []
    inserted = []

    sources = []
    if AR_SOURCE in dbs:
        sources.append((AR_SOURCE, {}))
    if SMM_SOURCE in dbs:
        sources.append((SMM_SOURCE, SMM_MAP))

    if apply:
        cur.execute("SET FOREIGN_KEY_CHECKS=0")

    for src_db, tmap in sources:
        cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s ORDER BY TABLE_NAME", (src_db,))
        for (st,) in cur.fetchall():
            tt = tmap.get(st, st)
            cur.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s", (TARGET_DB, tt))
            if not cur.fetchone()[0]:
                missing_tables.append((src_db, st, tt))
                continue

            cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION", (src_db, st))
            s_cols = [r[0] for r in cur.fetchall()]
            cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s", (TARGET_DB, tt))
            t_cols = {r[0] for r in cur.fetchall()}
            if set(s_cols) - t_cols:
                missing_cols.append((src_db, st, tt, sorted(set(s_cols) - t_cols)))

            if st in ("alembic_version", "apscheduler_jobs"):
                continue

            cur.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_KEY=%s", (src_db, st, "PRI"))
            pks = [r[0] for r in cur.fetchall()]
            if len(pks) == 1:
                pk = pks[0]
                cur.execute(f"SELECT COUNT(*) FROM `{src_db}`.`{st}` a LEFT JOIN `{TARGET_DB}`.`{tt}` u ON a.`{pk}`=u.`{pk}` WHERE u.`{pk}` IS NULL")
                diff = cur.fetchone()[0]
                if diff > 0:
                    if apply:
                        common = [c for c in s_cols if c in t_cols]
                        col_sql = ", ".join(f"`{c}`" for c in common)
                        cur.execute(f"INSERT IGNORE INTO `{TARGET_DB}`.`{tt}` ({col_sql}) SELECT {col_sql} FROM `{src_db}`.`{st}`")
                        inserted.append((src_db, st, tt, cur.rowcount))
                    else:
                        missing_rows.append((src_db, st, tt, diff))

    if apply:
        cur.execute("SET FOREIGN_KEY_CHECKS=1")
        conn.commit()

    cur.execute(
        "SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME "
        "FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=%s AND REFERENCED_TABLE_NAME IS NOT NULL",
        (TARGET_DB,),
    )
    orphans = []
    for tbl, col, rtbl, rcol in cur.fetchall():
        cur.execute(f"SELECT COUNT(*) FROM `{TARGET_DB}`.`{tbl}` c LEFT JOIN `{TARGET_DB}`.`{rtbl}` p ON c.`{col}`=p.`{rcol}` WHERE c.`{col}` IS NOT NULL AND p.`{rcol}` IS NULL")
        cnt = cur.fetchone()[0]
        if cnt > 0:
            orphans.append((tbl, col, rtbl, rcol, cnt))

    cur.execute(f"SELECT version_num FROM `{TARGET_DB}`.`alembic_version`")
    alembic_ver = cur.fetchall()
    conn.close()

    print("Target DB:", TARGET_DB)
    print("Alembic version:", alembic_ver)
    print("Missing tables:", missing_tables)
    print("Missing columns:", missing_cols)
    print("Missing rows:", missing_rows)
    if apply:
        print("Inserted rows:", inserted)
    print("FK orphans:", orphans)

    ok = not missing_tables and not missing_cols and not missing_rows and not orphans
    print("VALIDATION_STATUS:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--validate", action="store_true")
    args = parser.parse_args()
    sys.exit(validate_and_reconcile(apply=args.apply))
