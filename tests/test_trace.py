import csv
import io
import json

import pytest

from inguard import trace


def pg_csv(rows):
    """Linhas no formato csvlog: severidade na coluna 11, mensagem na 13."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    for severity, message in rows:
        row = [""] * 23
        row[11], row[13] = severity, message
        writer.writerow(row)
    return buf.getvalue()


def test_parse_postgres_csv_handles_multiline_and_extended_protocol():
    text = pg_csv(
        [
            ("LOG", "statement: CREATE TABLE a (\n  id int,\n  nome text\n)"),
            ("LOG", "execute __asyncpg_stmt_1__: DELETE FROM a WHERE id = $1"),
            ("LOG", "execute <unnamed>: SELECT 1"),
            ("LOG", "database system is ready to accept connections"),
            ("ERROR", "statement: nao deve entrar"),
        ]
    )
    assert trace.parse_postgres_csv(text) == [
        "CREATE TABLE a (\n  id int,\n  nome text\n)",
        "DELETE FROM a WHERE id = $1",
        "SELECT 1",
    ]


def test_parse_rows_sorts_by_sequence():
    assert trace.parse_rows([[2, "b"], [1, "a"]]) == ["a", "b"]
    assert trace.parse_rows([{"n": 2, "text": "y"}, {"n": 1, "text": "x"}, {"n": 3}]) == ["x", "y"]
    assert trace.parse_rows(None) == []


def _with_markers(nonce, base, change):
    m = lambda label: trace.marker(nonce, label)  # noqa: E731
    return ["SELECT @@version", m("begin-a"), *base, m("end-a"), "snapshot", m("begin-b"), *change, m("end-b"), "x"]


def test_split_windows():
    w = trace.split_windows(_with_markers("n1", ["A1"], ["B1", "B2"]), "n1")
    assert w.base == ["A1"] and w.change == ["B1", "B2"]


def test_missing_marker_raises():
    with pytest.raises(trace.TraceError, match="end-b"):
        trace.split_windows([trace.marker("n", "begin-a"), trace.marker("n", "end-a"), trace.marker("n", "begin-b")], "n")


class FakeDb:
    def __init__(self, engine, outputs, file_text=""):
        self.engine = engine
        self.outputs = list(outputs)
        self.file_text = file_text
        self.sql: list[str] = []

    def exec_sql(self, sql):
        self.sql.append(sql)
        return self.outputs.pop(0) if self.outputs else ""

    def read_file(self, path):
        assert path == trace.PG_LOG_FILE
        return self.file_text


def test_collect_mysql():
    rows = [[i, s] for i, s in enumerate(_with_markers("ab", [], ["DROP TABLE t"]), 1)]
    db = FakeDb("mysql", [json.dumps(rows)])
    w = trace.collect(db, "ab", sleep=lambda _: None)
    assert w.change == ["DROP TABLE t"]
    assert db.sql == [trace.MYSQL_COLLECT]


def test_collect_postgres_retries_until_end_marker_is_flushed():
    full = pg_csv([("LOG", f"statement: {s}") for s in _with_markers("cd", [], ["TRUNCATE t"])])
    partial = pg_csv([("LOG", f"statement: {s}") for s in _with_markers("cd", [], ["TRUNCATE t"])[:5]])

    class Flaky(FakeDb):
        reads = 0

        def read_file(self, path):
            Flaky.reads += 1
            return partial if Flaky.reads == 1 else full

    sleeps = []
    w = trace.collect(Flaky("postgres", []), "cd", sleep=sleeps.append)
    assert w.change == ["TRUNCATE t"] and sleeps == [1]


def test_collect_gives_up():
    with pytest.raises(trace.TraceError):
        trace.collect(FakeDb("postgres", [], file_text=""), "zz", attempts=2, sleep=lambda _: None)


def test_bad_output_becomes_trace_error():
    with pytest.raises(trace.TraceError):
        trace.read_statements(FakeDb("mysql", ["ERROR 1146: Table doesn't exist"]))


def test_prepare_starts_extended_events_only_on_sqlserver():
    sql = FakeDb("sqlserver", [])
    trace.prepare(sql)
    assert sql.sql == [trace.SQLSERVER_START]
    pg = FakeDb("postgres", [])
    trace.prepare(pg)
    assert pg.sql == []


def test_server_args():
    assert "log_statement=all" in trace.SERVER_ARGS["postgres"]
    assert "--log-output=TABLE" in trace.SERVER_ARGS["mysql"]
    assert trace.SERVER_ARGS["sqlserver"] == ()


def test_sqlserver_collect_stops_session_only_if_running():
    assert "sys.dm_xe_sessions" in trace.SQLSERVER_COLLECT
    assert "ORDER BY e.ts" in trace.SQLSERVER_COLLECT
