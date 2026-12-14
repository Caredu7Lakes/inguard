import base64
import json

import pytest

from inguard.snapshot import (
    SNAPSHOT_SQL,
    SnapshotError,
    decode_sqlserver_base64,
    extract_json,
    parse_output,
    take,
)

PG_OUTPUT = json.dumps(
    {
        "tables": [{"table": "public.cliente", "table_id": "16386"}],
        "columns": [
            {"table": "public.cliente", "name": "id", "column_id": "1", "type": "integer",
             "nullable": False, "default": "nextval('cliente_id_seq'::regclass)", "identity": False},
            {"table": "public.cliente", "name": "nome", "column_id": "2",
             "type": "character varying(50)", "nullable": True, "default": None, "identity": False},
        ],
        "uniques": [{"table": "public.cliente", "name": "cliente_pkey", "columns": "CREATE UNIQUE INDEX"}],
    }
)


def test_parse_postgres_output():
    s = parse_output("postgres", PG_OUTPUT + "\n")
    t = s.tables["public.cliente"]
    assert t.ident == "16386"
    assert t.columns["nome"].type == "character varying(50)" and t.columns["nome"].nullable
    assert t.columns["id"].ident == "1" and t.columns["id"].default.startswith("nextval")
    assert ("public.cliente", "cliente_pkey") in s.uniques


def test_parse_mysql_output_with_mariadb_null_default_and_int_booleans():
    data = {
        "tables": [{"table": "db.t", "table_id": None}],
        "columns": [{"table": "db.t", "name": "a", "column_id": None, "type": "int(11)",
                     "nullable": 1, "default": "NULL", "identity": 0}],
        "uniques": None,
    }
    s = parse_output("mysql", json.dumps(data))
    c = s.tables["db.t"].columns["a"]
    assert c.nullable is True and c.default is None and c.identity is False and c.ident is None
    assert s.uniques == {}


def test_empty_database():
    s = parse_output("postgres", '{"tables": [], "columns": [], "uniques": []}')
    assert s.tables == {} and s.uniques == {}


def _sqlserver_lines(text: str, chunk_bytes: int = 3000) -> str:
    raw = text.encode("utf-16-le")
    chunks = [raw[i:i + chunk_bytes] for i in range(0, len(raw), chunk_bytes)]
    return "\n".join(base64.b64encode(c).decode() for c in chunks) + "\n"


def test_sqlserver_base64_chunks_roundtrip_with_unicode():
    text = json.dumps({"tables": [], "columns": [], "uniques": [], "nota": "a\u00e7\u00e3o " * 2000})
    assert decode_sqlserver_base64(_sqlserver_lines(text)) == text


def test_parse_sqlserver_output():
    payload = json.dumps(
        {"tables": [{"table": "dbo.t", "table_id": "565577053"}],
         "columns": [{"table": "dbo.t", "name": "x", "column_id": "1", "type": "nvarchar(50)",
                      "nullable": True, "default": None, "identity": False}],
         "uniques": None}
    )
    s = parse_output("sqlserver", _sqlserver_lines(payload))
    assert s.tables["dbo.t"].columns["x"].type == "nvarchar(50)"


def test_extract_json_skips_leading_noise():
    assert extract_json("aviso qualquer\n{\"a\": [1]}\n(1 row)") == {"a": [1]}


def test_garbage_output_is_snapshot_error():
    with pytest.raises(SnapshotError):
        parse_output("postgres", "ERROR: relation does not exist")
    with pytest.raises(SnapshotError):
        parse_output("sqlserver", "Msg 102, Level 15")


def test_take_uses_engine_query():
    class FakeDb:
        engine = "mysql"

        def __init__(self):
            self.sql = None

        def exec_sql(self, sql):
            self.sql = sql
            return '{"tables": [], "columns": [], "uniques": []}'

    db = FakeDb()
    take(db)
    assert db.sql == SNAPSHOT_SQL["mysql"]


def test_queries_exist_for_every_engine():
    assert set(SNAPSHOT_SQL) == {"postgres", "mysql", "sqlserver"}
    assert "FOR JSON PATH" in SNAPSHOT_SQL["sqlserver"]
    assert "xs:base64Binary" in SNAPSHOT_SQL["sqlserver"]
