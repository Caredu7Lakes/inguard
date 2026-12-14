"""Captura dos comandos que o banco efetivamente executou durante as migracoes.

Nao importa a ferramenta (Alembic, Flyway, Prisma, scripts...): o banco registra
o que recebeu. Marcadores `SELECT 'inguard:<nonce>:<rotulo>'` delimitam as janelas
da fase base (A) e da fase do PR (B).

  postgres   log_statement=all em csvlog (arquivo lido com docker exec)
  mysql      general_log em tabela (mysql.general_log)
  sqlserver  sessao Extended Events com alvo event_file
"""

from __future__ import annotations

import csv
import io
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from inguard.snapshot import decode_sqlserver_base64, extract_json, sqlserver_base64

PG_LOG_DIR = "/tmp/inguard-log"
PG_LOG_FILE = f"{PG_LOG_DIR}/inguard.csv"
XE_SESSION = "inguard_trace"
XE_FILE = "/var/opt/mssql/log/inguard_trace.xel"

_PG_SEVERITY, _PG_MESSAGE = 11, 13  # colunas fixas do csvlog desde o Postgres 9
_PG_STATEMENT = re.compile(r"^(?:statement|execute [^:\s]*): ", re.DOTALL)

SERVER_ARGS: dict[str, tuple[str, ...]] = {
    "postgres": (
        "-c", "logging_collector=on", "-c", "log_destination=csvlog",
        "-c", "log_statement=all", "-c", f"log_directory={PG_LOG_DIR}",
        "-c", "log_filename=inguard.log", "-c", "log_rotation_age=0",
        "-c", "log_rotation_size=0",
    ),
    "mysql": ("--general-log=ON", "--log-output=TABLE"),
    "sqlserver": (),
}

SQLSERVER_START = f"""CREATE EVENT SESSION [{XE_SESSION}] ON SERVER
 ADD EVENT sqlserver.sql_batch_completed (ACTION (sqlserver.sql_text)),
 ADD EVENT sqlserver.rpc_completed (ACTION (sqlserver.sql_text))
 ADD TARGET package0.event_file (SET filename = N'{XE_FILE}')
 WITH (MAX_DISPATCH_LATENCY = 1 SECONDS, EVENT_RETENTION_MODE = NO_EVENT_LOSS);
ALTER EVENT SESSION [{XE_SESSION}] ON SERVER STATE = START;"""

SQLSERVER_COLLECT = sqlserver_base64(
    """SELECT ROW_NUMBER() OVER (ORDER BY e.ts, e.file_offset) AS n,
   COALESCE(e.x.value('(event/data[@name="batch_text"]/value)[1]', 'nvarchar(max)'),
            e.x.value('(event/data[@name="statement"]/value)[1]', 'nvarchar(max)'),
            e.x.value('(event/action[@name="sql_text"]/value)[1]', 'nvarchar(max)')) AS [text]
 FROM (SELECT CAST(event_data AS XML) AS x, timestamp_utc AS ts, file_offset
       FROM sys.fn_xe_file_target_read_file(N'/var/opt/mssql/log/inguard_trace*.xel', NULL, NULL, NULL)) AS e
 FOR JSON PATH""",
    # timestamp_utc (SQL Server 2017+) tem precisao de 100 ns; um comando por vez => ordem estrita
    # STOP descarrega os buffers no arquivo; so roda se a sessao ainda estiver ativa
    prefix=(
        f"IF EXISTS (SELECT 1 FROM sys.dm_xe_sessions WHERE name = '{XE_SESSION}') "
        f"ALTER EVENT SESSION [{XE_SESSION}] ON SERVER STATE = STOP;"
    ),
)

MYSQL_COLLECT = """SELECT COALESCE(JSON_ARRAYAGG(JSON_ARRAY(g.n, CONVERT(g.argument USING utf8mb4))), JSON_ARRAY())
FROM (SELECT ROW_NUMBER() OVER (ORDER BY event_time, thread_id) AS n, argument
      FROM mysql.general_log WHERE command_type IN ('Query', 'Execute')) AS g"""
# event_time e TIMESTAMP(6): o inguard executa um comando por vez, entao a ordem e estrita


class TraceError(RuntimeError):
    pass


class SqlExecutor(Protocol):
    engine: str

    def exec_sql(self, sql: str) -> str: ...

    def read_file(self, path: str) -> str: ...


@dataclass(frozen=True)
class Windows:
    base: list[str]  # comandos da fase A (estado da branch base)
    change: list[str]  # comandos da fase B (o que o PR executa)


def marker(nonce: str, label: str) -> str:
    return f"SELECT 'inguard:{nonce}:{label}'"


def prepare(db: SqlExecutor) -> None:
    if db.engine == "sqlserver":
        db.exec_sql(SQLSERVER_START)


# --------------------------------------------------------------------- parsing
def parse_postgres_csv(text: str) -> list[str]:
    statements: list[str] = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) <= _PG_MESSAGE or row[_PG_SEVERITY] != "LOG":
            continue
        match = _PG_STATEMENT.match(row[_PG_MESSAGE])
        if match:
            statements.append(row[_PG_MESSAGE][match.end():])
    return statements


def parse_rows(value: object) -> list[str]:
    """Linhas [n, texto] (MySQL) ou {n, text} (SQL Server), ordenadas por n."""
    rows: list[tuple[int, str]] = []
    for item in value or []:
        if isinstance(item, dict):
            n, text = item.get("n"), item.get("text")
        else:
            n, text = item[0], item[1]
        if text is not None:
            rows.append((int(n), str(text)))
    return [text for _, text in sorted(rows)]


def read_statements(db: SqlExecutor) -> list[str]:
    try:
        if db.engine == "postgres":
            return parse_postgres_csv(db.read_file(PG_LOG_FILE))
        if db.engine == "mysql":
            return parse_rows(extract_json(db.exec_sql(MYSQL_COLLECT)))
        return parse_rows(extract_json(decode_sqlserver_base64(db.exec_sql(SQLSERVER_COLLECT))))
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise TraceError(f"nao consegui ler o log de comandos do banco: {exc}") from exc


def _index(statements: list[str], tag: str) -> int:
    for i, stmt in enumerate(statements):
        if tag in stmt:
            return i
    raise TraceError(f"marcador '{tag}' nao encontrado no log de comandos do banco")


def split_windows(statements: list[str], nonce: str) -> Windows:
    idx = {
        label: _index(statements, f"inguard:{nonce}:{label}")
        for label in ("begin-a", "end-a", "begin-b", "end-b")
    }
    return Windows(
        base=statements[idx["begin-a"] + 1: idx["end-a"]],
        change=statements[idx["begin-b"] + 1: idx["end-b"]],
    )


def collect(
    db: SqlExecutor,
    nonce: str,
    *,
    attempts: int = 10,
    sleep: Callable[[float], None] | None = None,
) -> Windows:
    """Le o log ate o marcador final aparecer (o coletor do Postgres grava assincrono)."""
    sleep = sleep or time.sleep
    last: TraceError | None = None
    for _ in range(max(1, attempts)):
        try:
            return split_windows(read_statements(db), nonce)
        except TraceError as exc:
            last = exc
            sleep(1)
    raise last or TraceError("log de comandos vazio")
