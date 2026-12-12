"""Safely copy local MySQL application rows into Railway MySQL without updates/deletes."""

import argparse
import base64
import json
import os
import re
import sys
import uuid
import zipfile
from datetime import date, datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pymysql
from pymysql.cursors import SSCursor


SYSTEM_DATABASES = {"information_schema", "mysql", "performance_schema", "sys"}
SMM_TABLE_MAP = {
    "audit_logs": "smm_audit_logs",
    "campaigns": "smm_campaigns",
    "notifications": "smm_notifications",
    "organizations": "smm_organizations",
    "subscriptions": "smm_subscriptions",
    "user_organizations": "smm_user_organizations",
    "users": "smm_users",
}
INTEGER_TYPES = ["tinyint", "smallint", "mediumint", "int", "bigint"]
TEXT_TYPES = ["tinytext", "text", "mediumtext", "longtext"]
BINARY_TYPES = ["tinyblob", "blob", "mediumblob", "longblob"]
STRING_TYPES = {"char", "varchar", "binary", "varbinary"}
EXCLUDED_TABLES = {"alembic_version"}


def quote_identifier(value: str) -> str:
    return "`" + value.replace("`", "``") + "`"


def qualified_name(schema: str, table: str) -> str:
    return f"{quote_identifier(schema)}.{quote_identifier(table)}"


def parse_mysql_url(url: str, label: str, database_override: str | None = None) -> dict:
    parsed = urlsplit(url)
    if parsed.scheme not in {"mysql", "mysql+pymysql"}:
        raise ValueError(f"{label} URL must use mysql:// or mysql+pymysql://.")
    if not parsed.hostname:
        raise ValueError(f"{label} URL is missing a MySQL host.")

    database = database_override or unquote(parsed.path.lstrip("/")) or None
    query = parse_qs(parsed.query)
    options = {
        "host": parsed.hostname,
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "charset": query.get("charset", ["utf8mb4"])[0],
        "connect_timeout": 10,
        "read_timeout": 60,
        "write_timeout": 60,
        "autocommit": False,
    }
    if database:
        options["database"] = database

    label_prefix = "SOURCE" if label == "Source" else "TARGET"
    ssl_ca = os.getenv(f"{label_prefix}_MYSQL_SSL_CA", "").strip()
    if ssl_ca:
        options["ssl"] = {"ca": ssl_ca}

    return {"options": options, "database": database}


def connect_mysql_url(url: str, label: str, database_override: str | None = None):
    config = parse_mysql_url(url, label, database_override)
    connection = pymysql.connect(**config["options"])
    return connection, config


def source_url() -> str:
    url = os.getenv("SOURCE_MYSQL_URL", "").strip()
    if not url:
        raise ValueError("Set SOURCE_MYSQL_URL to the local MySQL connection URL.")
    return url


def target_url() -> str:
    url = (
        os.getenv("TARGET_MYSQL_URL")
        or os.getenv("RAILWAY_MYSQL_URL")
        or os.getenv("RAILWAY_DATABASE_URL")
        or ""
    ).strip()
    if not url:
        raise ValueError(
            "Set TARGET_MYSQL_URL to Railway's network-accessible MySQL URL; "
            "do not pass credentials as command-line arguments."
        )
    return url


def list_databases(connection) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute("SHOW DATABASES")
        return sorted(row[0] for row in cursor.fetchall() if row[0] not in SYSTEM_DATABASES)


def selected_source_databases(connection) -> list[str]:
    discovered = list_databases(connection)
    configured = os.getenv("MIGRATION_SOURCE_DATABASES", "").strip()
    if not configured:
        selected = discovered
    else:
        selected = [name.strip() for name in configured.split(",") if name.strip()]
        unknown = sorted(set(selected) - set(discovered))
        if unknown:
            raise ValueError(
                "MIGRATION_SOURCE_DATABASES contains databases not visible on the source server."
            )
    if not selected:
        raise ValueError("No non-system local MySQL databases were discovered.")
    return selected


def list_tables(connection, schema: str) -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME",
            (schema,),
        )
        return [row[0] for row in cursor.fetchall()]


def table_count(connection, schema: str, table: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT COUNT(*) FROM {qualified_name(schema, table)}")
        return int(cursor.fetchone()[0])


def discover_source(connection, databases: list[str]) -> list[dict]:
    result = []
    for schema in databases:
        for table in list_tables(connection, schema):
            result.append(
                {
                    "database": schema,
                    "table": table,
                    "source_records": table_count(connection, schema, table),
                }
            )
    return result


def json_safe(value):
    if isinstance(value, bytes):
        return {"__type__": "bytes", "base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (datetime, date, time)):
        return {"__type__": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {"__type__": "decimal", "value": str(value)}
    return value


def archive_table(zip_file, connection, schema: str, table: str, entry_name: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(f"SHOW CREATE TABLE {qualified_name(schema, table)}")
        create_statement = cursor.fetchone()[1]

    encoded_schema = quote(schema, safe="")
    encoded_table = quote(table, safe="")
    ddl_name = f"schema/{encoded_schema}/{encoded_table}.sql"
    zip_file.writestr(ddl_name, create_statement + ";\n")

    row_count = 0
    with zip_file.open(entry_name, "w") as archive_entry:
        cursor = connection.cursor(SSCursor)
        try:
            cursor.execute(f"SELECT * FROM {qualified_name(schema, table)}")
            columns = [item[0] for item in cursor.description]
            while True:
                rows = cursor.fetchmany(500)
                if not rows:
                    break
                for values in rows:
                    row = {name: json_safe(value) for name, value in zip(columns, values)}
                    archive_entry.write((json.dumps(row, ensure_ascii=False, default=json_safe) + "\n").encode("utf-8"))
                    row_count += 1
        finally:
            cursor.close()
    return row_count


def create_backup(source, source_databases: list[str], target, target_database: str) -> Path:
    repository_root = Path(__file__).resolve().parents[1]
    root = Path(os.getenv("MIGRATION_BACKUP_DIR", Path.home() / "AminoidMigration" / "backups")).resolve()
    if root.is_relative_to(repository_root):
        raise ValueError("Migration backups must be stored outside the repository.")
    root.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        root.chmod(0o700)

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = root / f"mysql-migration-{timestamp}-{uuid.uuid4().hex[:8]}.zip"
    manifest = {"created_at_utc": timestamp, "schemas": []}
    created = False

    try:
        with zipfile.ZipFile(backup_path, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            created = True
            for side, connection, schemas in (
                ("local", source, source_databases),
                ("railway", target, [target_database]),
            ):
                for schema in schemas:
                    tables = list_tables(connection, schema)
                    schema_entry = {"side": side, "database": schema, "tables": []}
                    manifest["schemas"].append(schema_entry)
                    for table in tables:
                        encoded_schema = quote(schema, safe="")
                        encoded_table = quote(table, safe="")
                        data_entry = f"data/{side}/{encoded_schema}/{encoded_table}.jsonl"
                        count = archive_table(archive, connection, schema, table, data_entry)
                        schema_entry["tables"].append(
                            {
                                "table": table,
                                "data_entry": data_entry,
                                "source_records": count,
                            }
                        )
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        if os.name != "nt":
            backup_path.chmod(0o600)
        return backup_path
    except Exception:
        if created:
            backup_path.unlink(missing_ok=True)
        raise


def table_columns(connection, schema: str, table: str) -> list[dict]:
    with connection.cursor(pymysql.cursors.DictCursor) as cursor:
        cursor.execute(
            "SELECT COLUMN_NAME, DATA_TYPE, COLUMN_TYPE, IS_NULLABLE, COLUMN_DEFAULT, EXTRA, "
            "CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, NUMERIC_SCALE, CHARACTER_SET_NAME, "
            "GENERATION_EXPRESSION, DATETIME_PRECISION "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s "
            "ORDER BY ORDINAL_POSITION",
            (schema, table),
        )
        return list(cursor.fetchall())


def unique_indexes(connection, schema: str, table: str) -> list[list[str]]:
    with connection.cursor(pymysql.cursors.DictCursor) as cursor:
        cursor.execute(f"SHOW INDEX FROM {qualified_name(schema, table)}")
        rows = cursor.fetchall()

    grouped = {}
    for row in rows:
        if row["Non_unique"] == 0 and row["Column_name"]:
            grouped.setdefault(row["Key_name"], []).append(
                (int(row["Seq_in_index"]), row["Column_name"])
            )
    return [
        [column for _, column in sorted(columns)]
        for columns in grouped.values()
        if columns
    ]


def _column_is_generated(column: dict) -> bool:
    extra = (column.get("EXTRA") or "").lower()
    return "generated" in extra or bool(column.get("GENERATION_EXPRESSION"))


def _type_is_widening(source: dict, target: dict) -> bool:
    source_type = source["DATA_TYPE"].lower()
    target_type = target["DATA_TYPE"].lower()
    source_column_type = source["COLUMN_TYPE"].lower()
    target_column_type = target["COLUMN_TYPE"].lower()

    if source_type == target_type:
        if source_type in STRING_TYPES:
            return (target["CHARACTER_MAXIMUM_LENGTH"] or 0) >= (
                source["CHARACTER_MAXIMUM_LENGTH"] or 0
            )
        if source_type in TEXT_TYPES:
            return TEXT_TYPES.index(target_type) >= TEXT_TYPES.index(source_type)
        if source_type in BINARY_TYPES:
            return BINARY_TYPES.index(target_type) >= BINARY_TYPES.index(source_type)
        if source_type in INTEGER_TYPES:
            source_unsigned = "unsigned" in source_column_type
            target_unsigned = "unsigned" in target_column_type
            return (
                INTEGER_TYPES.index(target_type) >= INTEGER_TYPES.index(source_type)
                and source_unsigned == target_unsigned
            )
        if source_type in {"decimal", "numeric"}:
            source_scale = source["NUMERIC_SCALE"] or 0
            target_scale = target["NUMERIC_SCALE"] or 0
            source_integer_digits = (source["NUMERIC_PRECISION"] or 0) - source_scale
            target_integer_digits = (target["NUMERIC_PRECISION"] or 0) - target_scale
            return target_scale >= source_scale and target_integer_digits >= source_integer_digits
        if source_type in {"enum", "set"}:
            return source_column_type == target_column_type
        if source_type == "date" or source_type == "json":
            return True
        if source_type in {"datetime", "timestamp", "time"}:
            return (target["DATETIME_PRECISION"] or 0) >= (source["DATETIME_PRECISION"] or 0)
        if source_type in {"float", "double"}:
            return source_column_type == target_column_type
        if source_type in BINARY_TYPES:
            return BINARY_TYPES.index(target_type) >= BINARY_TYPES.index(source_type)
        return source_column_type == target_column_type

    if source_type in {"char", "varchar"} and target_type in {"char", "varchar", *TEXT_TYPES}:
        return (target["CHARACTER_MAXIMUM_LENGTH"] or 0) >= (
            source["CHARACTER_MAXIMUM_LENGTH"] or 0
        )
    if source_type in TEXT_TYPES and target_type in TEXT_TYPES:
        return TEXT_TYPES.index(target_type) >= TEXT_TYPES.index(source_type)
    if source_type in BINARY_TYPES and target_type in BINARY_TYPES:
        return BINARY_TYPES.index(target_type) >= BINARY_TYPES.index(source_type)
    if source_type in INTEGER_TYPES and target_type in INTEGER_TYPES:
        return (
            INTEGER_TYPES.index(target_type) >= INTEGER_TYPES.index(source_type)
            and ("unsigned" in source_column_type) == ("unsigned" in target_column_type)
        )
    return source_type == "float" and target_type == "double"


def schema_issues(source_columns: list[dict], target_columns: list[dict]) -> list[str]:
    source_by_name = {column["COLUMN_NAME"]: column for column in source_columns}
    target_by_name = {column["COLUMN_NAME"]: column for column in target_columns}
    issues = []

    for name, source in source_by_name.items():
        target = target_by_name.get(name)
        if not target:
            issues.append(f"source column missing in target: {name}")
            continue
        if not _type_is_widening(source, target):
            issues.append(
                f"incompatible type for {name}: {source['COLUMN_TYPE']} -> {target['COLUMN_TYPE']}"
            )
        if (
            source.get("CHARACTER_SET_NAME")
            and target.get("CHARACTER_SET_NAME")
            and source["CHARACTER_SET_NAME"] != target["CHARACTER_SET_NAME"]
            and target["CHARACTER_SET_NAME"].lower() not in {"utf8mb4"}
        ):
            issues.append(f"character set differs for {name}")
        if _column_is_generated(target):
            if not _column_is_generated(source):
                issues.append(f"target column is generated but source column is not: {name}")
            elif (source.get("GENERATION_EXPRESSION") or "") != (
                target.get("GENERATION_EXPRESSION") or ""
            ):
                issues.append(f"generated expression differs for {name}")

    for name, target in target_by_name.items():
        if name in source_by_name:
            continue
        if _column_is_generated(target) or "auto_increment" in (target.get("EXTRA") or "").lower():
            continue
        if target["IS_NULLABLE"] == "NO" and target["COLUMN_DEFAULT"] is None:
            issues.append(f"required target column missing from source: {name}")

    return issues


def _row_dict(cursor, row) -> dict:
    return {item[0]: value for item, value in zip(cursor.description, row)}


def _values_equal(left, right) -> bool:
    if isinstance(left, memoryview):
        left = left.tobytes()
    if isinstance(right, memoryview):
        right = right.tobytes()
    return left == right


def _rows_equal(source_row: dict, target_row: dict, columns: list[str]) -> bool:
    return all(_values_equal(source_row.get(column), target_row.get(column)) for column in columns)


def _row_signature(row: dict, columns: list[str]) -> str:
    values = {column: json_safe(row.get(column)) for column in columns}
    return json.dumps(values, ensure_ascii=False, sort_keys=True, default=json_safe)


def _count_exact_target_rows(target, target_schema: str, target_table: str, row: dict, columns: list[str]) -> int:
    where = " AND ".join(f"{quote_identifier(column)} <=> %s" for column in columns)
    with target.cursor() as cursor:
        cursor.execute(
            f"SELECT COUNT(*) FROM {qualified_name(target_schema, target_table)} WHERE {where}",
            tuple(row[column] for column in columns),
        )
        return int(cursor.fetchone()[0])


def _find_target_row(target, target_schema: str, target_table: str, row: dict, columns: list[str], indexes: list[list[str]]):
    available_indexes = [
        index for index in indexes if all(column in row and column in columns for column in index)
    ]
    probes = []
    for index in available_indexes:
        values = [row[column] for column in index]
        if all(value is not None for value in values):
            probes.append(index)

    if not probes:
        probes = [columns]

    matched_rows = []
    for key_columns in probes:
        where = " AND ".join(f"{quote_identifier(column)} <=> %s" for column in key_columns)
        sql = (
            f"SELECT {', '.join(quote_identifier(column) for column in columns)} "
            f"FROM {qualified_name(target_schema, target_table)} WHERE {where} LIMIT 1"
        )
        with target.cursor() as cursor:
            cursor.execute(sql, tuple(row[column] for column in key_columns))
            found = cursor.fetchone()
            if found:
                matched_rows.append(_row_dict(cursor, found))

    if not matched_rows:
        return "missing", None
    if any(not _rows_equal(row, matched, columns) for matched in matched_rows):
        return "conflict", matched_rows[0]
    return "existing", matched_rows[0]


def _source_table_map(schema: str, table: str) -> str:
    if _source_database_role(schema) == "smm":
        return SMM_TABLE_MAP.get(table, table)
    return table


def _configured_names(many_name: str, single_name: str, default: str) -> set[str]:
    configured = os.getenv(many_name, "").strip()
    if configured:
        return {name.strip() for name in configured.split(",") if name.strip()}
    return {os.getenv(single_name, default).strip()}


def _source_database_role(schema: str) -> str | None:
    roles = {
        "ar": _configured_names("AR_SOURCE_DATABASES", "AR_SOURCE_DB", "auto_resolution_platform"),
        "smm": _configured_names("SMM_SOURCE_DATABASES", "SMM_SOURCE_DB", "zivvy"),
        "unified": _configured_names("UNIFIED_SOURCE_DATABASES", "UNIFIED_SOURCE_DB", "aminoid_unified_db"),
    }
    matches = [role for role, databases in roles.items() if schema in databases]
    if len(matches) > 1:
        raise ValueError(f"Source database role is ambiguous for schema: {schema}")
    return matches[0] if matches else None


def _key_columns(indexes: list[list[str]]) -> list[str]:
    if not indexes:
        return []
    return indexes[0]


def _safe_key_values(row: dict, key_columns: list[str]) -> dict:
    result = {}
    for column in key_columns:
        if re.search(r"password|secret|token|credential", column, re.IGNORECASE):
            result[column] = "[redacted]"
        elif column in row:
            result[column] = json_safe(row[column])
    return result


def _source_rows(source, schema: str, table: str):
    cursor = source.cursor(SSCursor)
    cursor.execute(f"SELECT * FROM {qualified_name(schema, table)}")
    columns = [item[0] for item in cursor.description]
    return cursor, columns


def _result(source_schema: str, source_table: str, target_table: str, count: int) -> dict:
    return {
        "source_database": source_schema,
        "source_table": source_table,
        "target_table": target_table,
        "source_records": count,
        "inserted": 0,
        "existing": 0,
        "would_insert": 0,
        "conflicts": 0,
        "failed": 0,
        "verified_present": 0,
        "verification_conflicts": 0,
        "verification_missing": 0,
        "schema_issues": [],
        "conflict_samples": [],
        "failure_samples": [],
    }


def _add_sample(report: dict, key: str, value: dict, limit: int = 20) -> None:
    if len(report[key]) < limit:
        report[key].append(value)


def _process_table(
    source,
    target,
    source_schema: str,
    source_table: str,
    target_schema: str,
    target_tables: set[str],
    apply: bool,
) -> dict:
    target_table = _source_table_map(source_schema, source_table)
    source_records = table_count(source, source_schema, source_table)
    report = _result(source_schema, source_table, target_table, source_records)

    if source_table in EXCLUDED_TABLES:
        report["note"] = "Alembic schema-version metadata is not copied."
        return report
    if _source_database_role(source_schema) is None:
        report["failed"] = source_records
        report["schema_issues"].append(
            "source database role is unconfigured; assign it through AR_SOURCE_DATABASES, "
            "SMM_SOURCE_DATABASES, or UNIFIED_SOURCE_DATABASES"
        )
        return report
    if target_table not in target_tables:
        report["failed"] = source_records
        report["schema_issues"].append("target table does not exist; run the Railway app migrations first")
        return report

    source_columns = table_columns(source, source_schema, source_table)
    target_columns = table_columns(target, target_schema, target_table)
    issues = schema_issues(source_columns, target_columns)
    report["schema_issues"] = issues
    if issues:
        report["failed"] = source_records
        return report

    target_generated = {
        column["COLUMN_NAME"] for column in target_columns if _column_is_generated(column)
    }
    target_by_name = {column["COLUMN_NAME"]: column for column in target_columns}
    compare_columns = [
        column["COLUMN_NAME"]
        for column in source_columns
        if column["COLUMN_NAME"] not in target_generated
    ]
    insert_columns = compare_columns
    if not insert_columns:
        report["failed"] = source_records
        report["schema_issues"].append("source table has no writable columns")
        return report

    indexes = unique_indexes(target, target_schema, target_table)
    key_columns = _key_columns(indexes)
    source_occurrences = {}
    target_occurrences = {}
    source_cursor, source_names = _source_rows(source, source_schema, source_table)
    try:
        while True:
            rows = source_cursor.fetchmany(500)
            if not rows:
                break
            for values in rows:
                row = dict(zip(source_names, values))
                if any(
                    row.get(column["COLUMN_NAME"]) is None
                    and column["COLUMN_NAME"] in target_by_name
                    and column["COLUMN_NAME"] not in target_generated
                    and target_by_name[column["COLUMN_NAME"]]["IS_NULLABLE"] == "NO"
                    for column in source_columns
                ):
                    report["failed"] += 1
                    _add_sample(report, "failure_samples", {"reason": "source NULL cannot fit target NOT NULL column"})
                    continue

                if indexes:
                    status, _ = _find_target_row(
                        target,
                        target_schema,
                        target_table,
                        row,
                        compare_columns,
                        indexes,
                    )
                else:
                    signature = _row_signature(row, compare_columns)
                    source_occurrences[signature] = source_occurrences.get(signature, 0) + 1
                    if signature not in target_occurrences:
                        target_occurrences[signature] = _count_exact_target_rows(
                            target,
                            target_schema,
                            target_table,
                            row,
                            compare_columns,
                        )
                    status = (
                        "existing"
                        if source_occurrences[signature] <= target_occurrences[signature]
                        else "missing"
                    )
                if status == "existing":
                    report["existing"] += 1
                    continue
                if status == "conflict":
                    report["conflicts"] += 1
                    _add_sample(
                        report,
                        "conflict_samples",
                        {
                            "key": _safe_key_values(row, key_columns),
                            "reason": "target key exists with different source-column values",
                        },
                    )
                    continue

                if not apply:
                    report["would_insert"] += 1
                    continue

                insert_sql = (
                    f"INSERT INTO {qualified_name(target_schema, target_table)} "
                    f"({', '.join(quote_identifier(column) for column in insert_columns)}) "
                    f"VALUES ({', '.join(['%s'] * len(insert_columns))})"
                )
                with target.cursor() as cursor:
                    cursor.execute("SAVEPOINT migration_row")
                    try:
                        cursor.execute(insert_sql, tuple(row[column] for column in insert_columns))
                        cursor.execute("RELEASE SAVEPOINT migration_row")
                        report["inserted"] += 1
                        if not indexes:
                            target_occurrences[signature] += 1
                    except pymysql.MySQLError as exc:
                        cursor.execute("ROLLBACK TO SAVEPOINT migration_row")
                        cursor.execute("RELEASE SAVEPOINT migration_row")
                        code = exc.args[0] if exc.args else None
                        if code == 1062:
                            report["conflicts"] += 1
                            _add_sample(
                                report,
                                "conflict_samples",
                                {"key": _safe_key_values(row, key_columns), "reason": "unique-key conflict during insert"},
                            )
                        else:
                            report["failed"] += 1
                            _add_sample(
                                report,
                                "failure_samples",
                                {"reason": "database rejected row", "database_error_code": code},
                            )
        if apply:
            target.commit()
    except Exception:
        if apply:
            target.rollback()
        raise
    finally:
        source_cursor.close()
    return report


def _target_table_order(target, target_schema: str, tables: set[str]) -> dict[str, int]:
    dependencies = {table: set() for table in tables}
    with target.cursor() as cursor:
        cursor.execute(
            "SELECT TABLE_NAME, REFERENCED_TABLE_NAME FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA=%s AND REFERENCED_TABLE_SCHEMA=%s "
            "AND REFERENCED_TABLE_NAME IS NOT NULL",
            (target_schema, target_schema),
        )
        for child, parent in cursor.fetchall():
            if child in dependencies and parent in dependencies and child != parent:
                dependencies[child].add(parent)

    ordered = []
    remaining = set(tables)
    while remaining:
        ready = sorted(table for table in remaining if not (dependencies[table] & remaining))
        if not ready:
            ready = [sorted(remaining)[0]]
        ordered.extend(ready)
        remaining.difference_update(ready)
    return {table: index for index, table in enumerate(ordered)}


def _insert_triggers(target, target_schema: str, tables: set[str]) -> list[str]:
    if not tables:
        return []
    placeholders = ", ".join(["%s"] * len(tables))
    with target.cursor() as cursor:
        cursor.execute(
            "SELECT DISTINCT EVENT_OBJECT_TABLE FROM information_schema.TRIGGERS "
            f"WHERE TRIGGER_SCHEMA=%s AND EVENT_MANIPULATION='INSERT' "
            f"AND EVENT_OBJECT_TABLE IN ({placeholders})",
            (target_schema, *sorted(tables)),
        )
        return sorted(row[0] for row in cursor.fetchall())


def _verify_table(source, target, report: dict, target_schema: str) -> None:
    source_schema = report["source_database"]
    source_table = report["source_table"]
    target_table = report["target_table"]
    source_columns = table_columns(source, source_schema, source_table)
    target_columns = table_columns(target, target_schema, target_table)
    if schema_issues(source_columns, target_columns):
        report["verification_missing"] = report["source_records"]
        return
    target_generated = {
        column["COLUMN_NAME"] for column in target_columns if _column_is_generated(column)
    }
    compare_columns = [
        column["COLUMN_NAME"]
        for column in source_columns
        if column["COLUMN_NAME"] not in target_generated
    ]
    indexes = unique_indexes(target, target_schema, target_table)
    source_occurrences = {}
    target_occurrences = {}
    cursor, source_names = _source_rows(source, source_schema, source_table)
    try:
        while True:
            rows = cursor.fetchmany(500)
            if not rows:
                break
            for values in rows:
                row = dict(zip(source_names, values))
                if indexes:
                    status, _ = _find_target_row(
                        target,
                        target_schema,
                        target_table,
                        row,
                        compare_columns,
                        indexes,
                    )
                else:
                    signature = _row_signature(row, compare_columns)
                    source_occurrences[signature] = source_occurrences.get(signature, 0) + 1
                    if signature not in target_occurrences:
                        target_occurrences[signature] = _count_exact_target_rows(
                            target,
                            target_schema,
                            target_table,
                            row,
                            compare_columns,
                        )
                    status = (
                        "existing"
                        if source_occurrences[signature] <= target_occurrences[signature]
                        else "missing"
                    )
                if status == "existing":
                    report["verified_present"] += 1
                elif status == "conflict":
                    report["verification_conflicts"] += 1
                else:
                    report["verification_missing"] += 1
    finally:
        cursor.close()


def _report_root() -> Path:
    return Path(os.getenv("MIGRATION_REPORT_DIR", Path.home() / "AminoidMigration" / "reports"))


def save_report(report: dict, requested_path: str | None) -> Path:
    repository_root = Path(__file__).resolve().parents[1]
    root = _report_root().resolve()
    if root.is_relative_to(repository_root):
        raise ValueError("Migration reports must be stored outside the repository.")
    root.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        root.chmod(0o700)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output = (
        Path(requested_path).resolve()
        if requested_path
        else root / f"mysql-migration-report-{timestamp}-{uuid.uuid4().hex[:8]}.json"
    )
    if output.is_relative_to(repository_root):
        raise ValueError("Migration reports must be stored outside the repository.")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as file:
        json.dump(report, file, indent=2, ensure_ascii=False, default=json_safe)
        file.write("\n")
    if os.name != "nt":
        output.chmod(0o600)
    return output


def print_table_report(report: dict) -> None:
    print(
        "SOURCE DATABASE | SOURCE TABLE | TARGET TABLE | SOURCE | INSERTED | EXISTING | "
        "WOULD INSERT | CONFLICTS | FAILED | VERIFIED | VERIFY CONFLICTS | VERIFY MISSING"
    )
    for item in report.get("tables", []):
        print(
            f"{item['source_database']} | {item['source_table']} | {item['target_table']} | "
            f"{item['source_records']} | {item['inserted']} | {item['existing']} | "
            f"{item['would_insert']} | {item['conflicts']} | {item['failed']} | "
            f"{item['verified_present']} | {item['verification_conflicts']} | "
            f"{item['verification_missing']}"
        )
    print(
        "TOTAL: source={source_records}, inserted={inserted}, existing={existing}, "
        "would_insert={would_insert}, conflicts={conflicts}, failed={failed}, "
        "verified={verified_present}, verification_conflicts={verification_conflicts}, "
        "verification_missing={verification_missing}".format(**report.get("totals", {}))
    )


def _totals(tables: list[dict]) -> dict:
    keys = (
        "source_records",
        "inserted",
        "existing",
        "would_insert",
        "conflicts",
        "failed",
        "verified_present",
        "verification_conflicts",
        "verification_missing",
    )
    return {key: sum(item.get(key, 0) for item in tables) for key in keys}


def _check_same_target(source_config: dict, target_config: dict, source_databases: list[str]) -> list[str]:
    same_server = (
        source_config["options"]["host"].lower() == target_config["options"]["host"].lower()
        and source_config["options"]["port"] == target_config["options"]["port"]
    )
    if same_server and target_config["database"] in source_databases:
        raise ValueError(
            "The source and target resolve to the same MySQL server and database; refusing self-migration."
        )
    return source_databases


def run(mode: str, report_path: str | None) -> int:
    source, source_config = connect_mysql_url(source_url(), "Source")
    target = None
    try:
        databases = selected_source_databases(source)
        target_config = None
        target_database = None
        if mode == "discover":
            tables = discover_source(source, databases)
            print("Discovered local MySQL tables (credentials and row contents are not printed):")
            for item in tables:
                print(
                    f"{item['database']}.{item['table']}: "
                    f"{item['source_records']} records"
                )
            print(f"LOCAL_DATABASES={len(databases)} LOCAL_TABLES={len(tables)}")
            return 0

        target_database = os.getenv("TARGET_DATABASE", "").strip() or None
        target, target_config = connect_mysql_url(target_url(), "Target", target_database)
        target_database = target_config["database"]
        if not target_database:
            raise ValueError("The Railway URL must include a database name or TARGET_DATABASE must be set.")
        databases = _check_same_target(source_config, target_config, databases)
        target_tables = set(list_tables(target, target_database))
        source_tables = [
            (schema, table)
            for schema in databases
            for table in list_tables(source, schema)
        ]
        mapped_target_tables = {
            _source_table_map(schema, table)
            for schema, table in source_tables
            if table not in EXCLUDED_TABLES and _source_database_role(schema) is not None
        }

        report = {
            "mode": mode,
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source_databases": databases,
            "target_database": target_database,
            "backup_file": None,
            "write_operations": {
                "insert": mode == "apply",
                "update": False,
                "delete": False,
                "truncate": False,
                "drop": False,
            },
            "tables": [],
        }

        triggers = _insert_triggers(target, target_database, mapped_target_tables & target_tables)
        report["blocking_target_insert_triggers"] = triggers
        report["target_table_counts_before"] = {
            table: table_count(target, target_database, table)
            for table in sorted(mapped_target_tables & target_tables)
        }
        if mode == "apply" and triggers:
            report["totals"] = _totals(report["tables"])
            output = save_report(report, report_path)
            print_table_report(report)
            print("MIGRATION_STOPPED: target insert triggers must be reviewed before applying.")
            print(f"REPORT_FILE={output}")
            return 2
        if mode == "apply":
            backup_path = create_backup(source, databases, target, target_database)
            report["backup_file"] = str(backup_path)

        order = _target_table_order(target, target_database, mapped_target_tables & target_tables)
        source_tables.sort(
            key=lambda item: (
                order.get(_source_table_map(item[0], item[1]), len(order)),
                item[0],
                item[1],
            )
        )

        for schema, table in source_tables:
            try:
                table_report = _process_table(
                    source,
                    target,
                    schema,
                    table,
                    target_database,
                    target_tables,
                    apply=mode == "apply",
                )
            except Exception as exc:
                table_report = _result(
                    schema,
                    table,
                    _source_table_map(schema, table),
                    table_count(source, schema, table),
                )
                table_report["failed"] = table_report["source_records"]
                table_report["failure_samples"].append(
                    {"reason": "table processing failed", "error_type": type(exc).__name__}
                )
                if mode == "apply":
                    target.rollback()
            report["tables"].append(table_report)

        if mode in {"apply", "verify"}:
            for table_report in report["tables"]:
                if table_report["target_table"] in target_tables and table_report["source_table"] not in EXCLUDED_TABLES:
                    try:
                        _verify_table(source, target, table_report, target_database)
                    except Exception as exc:
                        table_report["failure_samples"].append(
                            {"reason": "post-migration verification failed", "error_type": type(exc).__name__}
                        )
                        table_report["failed"] += 1

        inserted_by_target = {}
        for table_report in report["tables"]:
            inserted_by_target[table_report["target_table"]] = (
                inserted_by_target.get(table_report["target_table"], 0) + table_report["inserted"]
            )
        report["target_table_counts_after"] = {
            table: table_count(target, target_database, table)
            for table in sorted(mapped_target_tables & target_tables)
        }
        report["target_table_count_checks"] = {}
        for table, before_count in report["target_table_counts_before"].items():
            after_count = report["target_table_counts_after"][table]
            expected_count = before_count + inserted_by_target.get(table, 0)
            report["target_table_count_checks"][table] = {
                "before": before_count,
                "after": after_count,
                "expected_after": expected_count,
                "passed": after_count == expected_count,
            }
        for table_report in report["tables"]:
            table_report["target_records_before"] = report["target_table_counts_before"].get(
                table_report["target_table"]
            )
            table_report["target_records_after"] = report["target_table_counts_after"].get(
                table_report["target_table"]
            )

        report["totals"] = _totals(report["tables"])
        output = save_report(report, report_path)
        print_table_report(report)
        print(f"REPORT_FILE={output}")
        if report["backup_file"]:
            print(f"BACKUP_FILE={report['backup_file']}")

        total = report["totals"]
        if (
            total["conflicts"]
            or total["failed"]
            or total["verification_conflicts"]
            or total["verification_missing"]
            or report["blocking_target_insert_triggers"]
            or any(not item["passed"] for item in report["target_table_count_checks"].values())
        ):
            return 2
        if mode == "verify" and total["verification_missing"]:
            return 2
        return 0
    finally:
        source.close()
        if target is not None:
            target.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Discover, dry-run, copy, or verify local MySQL records in Railway MySQL."
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--discover", action="store_true", help="List local databases, tables, and row counts.")
    modes.add_argument("--dry-run", action="store_true", help="Report insertions/conflicts without writing (default).")
    modes.add_argument("--apply", action="store_true", help="Back up both sides, then insert only missing rows.")
    modes.add_argument("--verify", action="store_true", help="Compare source rows with the target without writing.")
    parser.add_argument("--report", help="Optional JSON report path; default is outside the repository.")
    args = parser.parse_args()
    mode = "discover" if args.discover else "apply" if args.apply else "verify" if args.verify else "dry-run"
    try:
        return run(mode, args.report)
    except Exception as exc:
        message = str(exc)
        for key in ("SOURCE_MYSQL_URL", "TARGET_MYSQL_URL", "RAILWAY_MYSQL_URL", "RAILWAY_DATABASE_URL"):
            secret = os.getenv(key, "").strip()
            if secret:
                message = message.replace(secret, "[redacted connection URL]")
        print(f"MIGRATION_STOPPED: {type(exc).__name__}: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
