"""Fotografia estruturada do catalogo (tabelas, colunas, indices unicos).

A consulta roda no proprio banco e devolve JSON; nada aqui interpreta DDL em
texto. Postgres e SQL Server trazem identificadores estaveis (oid/attnum e
object_id/column_id), o que separa RENAME de DROP+ADD sem adivinhar. O MySQL
nao expoe identificador estavel de coluna; nele o rename vem do log de comandos.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field

_PG_SCHEMAS = (
    "n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg\\_%'"
)

POSTGRES_SQL = f"""SELECT json_build_object(
 'tables', COALESCE((SELECT json_agg(json_build_object(
     'table', n.nspname || '.' || c.relname, 'table_id', c.oid::text))
   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE c.relkind IN ('r', 'p') AND {_PG_SCHEMAS}), '[]'::json),
 'columns', COALESCE((SELECT json_agg(json_build_object(
     'table', n.nspname || '.' || c.relname, 'name', a.attname,
     'column_id', a.attnum::text, 'type', format_type(a.atttypid, a.atttypmod),
     'nullable', NOT a.attnotnull, 'default', pg_get_expr(d.adbin, d.adrelid),
     'identity', a.attidentity <> '' OR a.attgenerated <> ''))
   FROM pg_attribute a
   JOIN pg_class c ON c.oid = a.attrelid
   JOIN pg_namespace n ON n.oid = c.relnamespace
   LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
   WHERE c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
     AND {_PG_SCHEMAS}), '[]'::json),
 'uniques', COALESCE((SELECT json_agg(json_build_object(
     'table', n.nspname || '.' || c.relname, 'name', i.relname,
     'columns', pg_get_indexdef(x.indexrelid)))
   FROM pg_index x
   JOIN pg_class i ON i.oid = x.indexrelid
   JOIN pg_class c ON c.oid = x.indrelid
   JOIN pg_namespace n ON n.oid = c.relnamespace
   WHERE x.indisunique AND {_PG_SCHEMAS}), '[]'::json)
)"""

MYSQL_SQL = """SELECT JSON_OBJECT(
 'tables', COALESCE((SELECT JSON_ARRAYAGG(JSON_OBJECT(
     'table', CONCAT(TABLE_SCHEMA, '.', TABLE_NAME), 'table_id', NULL))
   FROM information_schema.TABLES
   WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE'), JSON_ARRAY()),
 'columns', COALESCE((SELECT JSON_ARRAYAGG(JSON_OBJECT(
     'table', CONCAT(c.TABLE_SCHEMA, '.', c.TABLE_NAME), 'name', c.COLUMN_NAME,
     'column_id', NULL, 'type', c.COLUMN_TYPE, 'nullable', c.IS_NULLABLE = 'YES',
     'default', c.COLUMN_DEFAULT,
     'identity', c.EXTRA LIKE '%auto_increment%' OR IFNULL(c.GENERATION_EXPRESSION, '') <> ''))
   FROM information_schema.COLUMNS c
   JOIN information_schema.TABLES t
     ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
    AND t.TABLE_TYPE = 'BASE TABLE'
   WHERE c.TABLE_SCHEMA = DATABASE()), JSON_ARRAY()),
 'uniques', COALESCE((SELECT JSON_ARRAYAGG(JSON_OBJECT(
     'table', CONCAT(u.TABLE_SCHEMA, '.', u.TABLE_NAME), 'name', u.INDEX_NAME,
     'columns', u.cols))
   FROM (SELECT TABLE_SCHEMA, TABLE_NAME, INDEX_NAME,
                GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX) AS cols
         FROM information_schema.STATISTICS
         WHERE TABLE_SCHEMA = DATABASE() AND NON_UNIQUE = 0
         GROUP BY TABLE_SCHEMA, TABLE_NAME, INDEX_NAME) u), JSON_ARRAY())
)"""

_MSSQL_TYPE = """ty.name + CASE
   WHEN ty.name IN ('varchar', 'char', 'varbinary', 'binary') THEN '(' + CASE WHEN c.max_length = -1
        THEN 'max' ELSE CAST(c.max_length AS varchar(10)) END + ')'
   WHEN ty.name IN ('nvarchar', 'nchar') THEN '(' + CASE WHEN c.max_length = -1
        THEN 'max' ELSE CAST(c.max_length / 2 AS varchar(10)) END + ')'
   WHEN ty.name IN ('decimal', 'numeric') THEN '(' + CAST(c.precision AS varchar(10)) + ','
        + CAST(c.scale AS varchar(10)) + ')'
   ELSE '' END"""


def sqlserver_base64(json_expr: str, prefix: str = "") -> str:
    """Envolve uma expressao NVARCHAR(MAX) para sair em linhas base64 de ate 4000 caracteres.

    O sqlcmd quebra e trunca linhas longas; base64 em blocos fixos chega intacto
    e e decodificado por `decode_sqlserver_base64`.
    """
    return f"""SET NOCOUNT ON;
{prefix}
DECLARE @j NVARCHAR(MAX) = ({json_expr});
DECLARE @b VARBINARY(MAX) = CAST(COALESCE(@j, N'null') AS VARBINARY(MAX));
WITH n AS (SELECT 0 AS i UNION ALL SELECT i + 1 FROM n WHERE (i + 1) * 3000 < DATALENGTH(@b))
SELECT CAST('' AS XML).value('xs:base64Binary(sql:column("x.c"))', 'VARCHAR(MAX)')
FROM (SELECT i, SUBSTRING(@b, i * 3000 + 1, 3000) AS c FROM n) AS x
ORDER BY x.i
OPTION (MAXRECURSION 0);"""


SQLSERVER_SQL = sqlserver_base64(
    f"""SELECT
 (SELECT s.name + '.' + t.name AS [table], CAST(t.object_id AS varchar(20)) AS table_id
  FROM sys.tables t JOIN sys.schemas s ON s.schema_id = t.schema_id
  WHERE t.is_ms_shipped = 0
  FOR JSON PATH, INCLUDE_NULL_VALUES) AS [tables],
 (SELECT s.name + '.' + t.name AS [table], c.name AS name,
         CAST(c.column_id AS varchar(10)) AS column_id, {_MSSQL_TYPE} AS type,
         c.is_nullable AS nullable, dc.definition AS [default],
         CAST(CASE WHEN c.is_identity = 1 OR c.is_computed = 1 THEN 1 ELSE 0 END AS bit) AS [identity]
  FROM sys.columns c
  JOIN sys.tables t ON t.object_id = c.object_id
  JOIN sys.schemas s ON s.schema_id = t.schema_id
  JOIN sys.types ty ON ty.user_type_id = c.user_type_id
  LEFT JOIN sys.default_constraints dc ON dc.object_id = c.default_object_id
  WHERE t.is_ms_shipped = 0
  FOR JSON PATH, INCLUDE_NULL_VALUES) AS [columns],
 (SELECT s.name + '.' + t.name AS [table], i.name AS name,
         STRING_AGG(col.name, ',') WITHIN GROUP (ORDER BY ic.key_ordinal) AS [columns]
  FROM sys.indexes i
  JOIN sys.tables t ON t.object_id = i.object_id
  JOIN sys.schemas s ON s.schema_id = t.schema_id
  JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
  JOIN sys.columns col ON col.object_id = ic.object_id AND col.column_id = ic.column_id
  WHERE i.is_unique = 1 AND ic.is_included_column = 0 AND t.is_ms_shipped = 0
  GROUP BY s.name, t.name, i.name
  FOR JSON PATH, INCLUDE_NULL_VALUES) AS [uniques]
 FOR JSON PATH, WITHOUT_ARRAY_WRAPPER, INCLUDE_NULL_VALUES"""
)

SNAPSHOT_SQL = {"postgres": POSTGRES_SQL, "mysql": MYSQL_SQL, "sqlserver": SQLSERVER_SQL}


class SnapshotError(RuntimeError):
    """Saida do banco nao pode ser lida como catalogo (falha de execucao, nao de config)."""


# ----------------------------------------------------------------------- modelo
@dataclass(frozen=True)
class Column:
    name: str
    type: str
    nullable: bool
    default: str | None
    identity: bool
    ident: str | None = None  # attnum (PG) / column_id (SQL Server); None no MySQL


@dataclass(frozen=True)
class Table:
    name: str
    ident: str | None
    columns: dict[str, Column] = field(default_factory=dict)


@dataclass(frozen=True)
class Snapshot:
    tables: dict[str, Table]
    uniques: dict[tuple[str, str], str]  # (tabela, nome) -> definicao/colunas


# ----------------------------------------------------------------- decodificacao
def decode_sqlserver_base64(output: str) -> str:
    chunks = [line.strip() for line in output.splitlines() if line.strip()]
    return base64.b64decode("".join(chunks)).decode("utf-16-le")


def extract_json(output: str) -> object:
    """Le o primeiro valor JSON da saida do cliente (ignora linhas antes dele)."""
    starts = [i for i in (output.find("{"), output.find("[")) if i >= 0]
    if not starts:
        raise ValueError(f"saida sem JSON: {output[:200]!r}")
    value, _ = json.JSONDecoder().raw_decode(output[min(starts):])
    return value


def _default(value: object) -> str | None:
    if value is None:
        return None
    text = str(value)
    return None if text.upper() == "NULL" else text  # MariaDB devolve o texto 'NULL'


def parse_snapshot(data: dict) -> Snapshot:
    tables: dict[str, Table] = {}
    for row in data.get("tables") or []:
        tables[row["table"]] = Table(row["table"], row.get("table_id"), {})
    for row in data.get("columns") or []:
        table = tables.setdefault(row["table"], Table(row["table"], None, {}))
        table.columns[row["name"]] = Column(
            name=row["name"],
            type=str(row["type"]),
            nullable=bool(row["nullable"]),
            default=_default(row.get("default")),
            identity=bool(row.get("identity")),
            ident=row.get("column_id"),
        )
    uniques = {
        (row["table"], row["name"]): str(row.get("columns") or "")
        for row in data.get("uniques") or []
    }
    return Snapshot(tables, uniques)


def parse_output(engine: str, output: str) -> Snapshot:
    try:
        text = decode_sqlserver_base64(output) if engine == "sqlserver" else output
        data = extract_json(text)
        if not isinstance(data, dict):
            raise ValueError("fotografia do catalogo nao e um objeto JSON")
        return parse_snapshot(data)
    except (ValueError, KeyError, TypeError) as exc:
        raise SnapshotError(f"nao consegui ler o catalogo do banco: {exc}") from exc


def take(db) -> Snapshot:
    """Fotografa o catalogo do banco efemero (`db` expoe engine e exec_sql)."""
    return parse_output(db.engine, db.exec_sql(SNAPSHOT_SQL[db.engine]))
