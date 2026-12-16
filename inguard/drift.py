"""Drift de schema: compara o banco real com o schema que as migracoes do repo produzem."""

from __future__ import annotations

import difflib
import re

from inguard.clients import SQLCMD, run_client, sqlcmd_args
from inguard.engines import Connection
from inguard.runner import Runner

SQLSERVER_CATALOG = """SET NOCOUNT ON;
SELECT 'COLUMN|' + s.name + '.' + t.name + '|' + c.name + '|' + ty.name + '|'
  + CAST(c.max_length AS varchar(10)) + '|' + CAST(c.precision AS varchar(10)) + '|'
  + CAST(c.scale AS varchar(10)) + '|'
  + CASE WHEN c.is_nullable = 1 THEN 'NULL' ELSE 'NOT NULL' END
  + CASE WHEN c.is_identity = 1 THEN '|IDENTITY' ELSE '' END
FROM sys.columns c
JOIN sys.tables t ON c.object_id = t.object_id
JOIN sys.schemas s ON t.schema_id = s.schema_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
UNION ALL
SELECT 'INDEX|' + s.name + '.' + t.name + '|' + i.name + '|' + i.type_desc
  + CASE WHEN i.is_unique = 1 THEN '|UNIQUE' ELSE '' END + '|'
  + STRING_AGG(col.name, ',') WITHIN GROUP (ORDER BY ic.key_ordinal)
FROM sys.indexes i
JOIN sys.tables t ON i.object_id = t.object_id
JOIN sys.schemas s ON t.schema_id = s.schema_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns col ON col.object_id = ic.object_id AND col.column_id = ic.column_id
WHERE i.name IS NOT NULL
GROUP BY s.name, t.name, i.name, i.type_desc, i.is_unique
UNION ALL
SELECT 'FK|' + OBJECT_SCHEMA_NAME(fk.parent_object_id) + '.' + OBJECT_NAME(fk.parent_object_id)
  + '|' + fk.name + '|' + OBJECT_SCHEMA_NAME(fk.referenced_object_id) + '.'
  + OBJECT_NAME(fk.referenced_object_id)
FROM sys.foreign_keys fk
UNION ALL
SELECT 'CHECK|' + OBJECT_SCHEMA_NAME(parent_object_id) + '.' + OBJECT_NAME(parent_object_id)
  + '|' + name + '|' + definition
FROM sys.check_constraints
UNION ALL
SELECT 'MODULE|' + OBJECT_SCHEMA_NAME(m.object_id) + '.' + OBJECT_NAME(m.object_id) + '|'
  + CONVERT(varchar(64), HASHBYTES('SHA2_256', m.definition), 2)
FROM sys.sql_modules m
ORDER BY 1;"""

_PG_DROP = re.compile(r"^(--|SET |SELECT pg_catalog\.set_config|\\restrict|\\unrestrict)")
_MY_DROP = re.compile(r"^(--|/\*!\d+ SET |SET |/\*!40\d+ )")
_MY_AUTO_INC = re.compile(r" AUTO_INCREMENT=\d+")
_MY_DEFINER = re.compile(r"DEFINER=`[^`]*`@`[^`]*`\s*")
_MSSQL_AUTONAME = re.compile(r"\b(PK|UQ|DF|FK|CK)__[A-Za-z0-9_]*?__[0-9A-F]{8,}\b")


def dump_schema(runner: Runner, engine: str, version: str | None, conn: Connection) -> str:
    if engine == "postgres":
        args = [
            "pg_dump", "-h", conn.host, "-p", str(conn.port), "-U", conn.user,
            "-d", conn.database, "--schema-only", "--no-owner", "--no-privileges",
            "--no-comments",
        ]
        return run_client(runner, engine, version, conn, args, capture=True).stdout
    if engine == "mysql":
        args = [
            "mysqldump", "-h", conn.host, "-P", str(conn.port), "-u", conn.user,
            "--no-data", "--skip-comments", "--skip-dump-date", "--routines",
            "--triggers", "--events", "--no-tablespaces", conn.database,
        ]
        return run_client(runner, engine, version, conn, args, capture=True).stdout
    args = sqlcmd_args(conn) + ["-h", "-1", "-w", "65535", "-y", "8000", "-Q", SQLSERVER_CATALOG]
    return run_client(runner, engine, version, conn, args, capture=True, entrypoint=SQLCMD).stdout


def normalize(engine: str, text: str, ignore: tuple[str, ...] = ()) -> list[str]:
    ignore_res = [re.compile(p) for p in ignore]
    lines: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue
        if engine == "postgres" and _PG_DROP.match(line):
            continue
        if engine == "mysql":
            if _MY_DROP.match(line):
                continue
            line = _MY_DEFINER.sub("", _MY_AUTO_INC.sub("", line))
        if engine == "sqlserver":
            line = _MSSQL_AUTONAME.sub(lambda m: f"{m.group(1)}__auto", line)
        if any(r.search(line) for r in ignore_res):
            continue
        lines.append(line)
    return lines


def diff_schemas(expected: list[str], actual: list[str], target_label: str) -> list[str]:
    return list(
        difflib.unified_diff(
            expected, actual, fromfile="expected (repository migrations)", tofile=target_label, lineterm=""
        )
    )


def to_markdown(diff: list[str], target_label: str, limit: int = 300) -> str:
    if not diff:
        return f"### inguard drift\nNo drift: `{target_label}` matches the repository migrations."
    shown = diff[:limit]
    more = f"\n... (+{len(diff) - limit} lines)" if len(diff) > limit else ""
    return (
        "### inguard drift\n"
        f"`{target_label}` differs from the schema produced by the repository migrations.\n\n"
        "Lines with `-` exist only in the repository; lines with `+`, only in the database (manual change or hotfix).\n\n"
        "```diff\n" + "\n".join(shown) + more + "\n```"
    )
