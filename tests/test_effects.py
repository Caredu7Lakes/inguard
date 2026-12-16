import pytest

from inguard.effects import (
    BLOCK,
    INFO,
    WARN,
    Finding,
    analyze,
    apply_allow,
    classify_statements,
    is_widening,
    new_statements,
    to_dict,
    to_markdown,
)
from inguard.snapshot import Column, Snapshot, Table


def col(name, type_="integer", nullable=True, default=None, identity=False, ident=None):
    return Column(name, type_, nullable, default, identity, ident)


def snap(*tables, uniques=None):
    return Snapshot({t.name: t for t in tables}, dict(uniques or {}))


def table(name, ident, *cols):
    return Table(name, ident, {c.name: c for c in cols})


def rules(report_or_findings):
    findings = getattr(report_or_findings, "findings", report_or_findings)
    return {(f.rule, f.obj) for f in findings}


def run(engine, before, after, change, base=(), meta=(), allow=()):
    return analyze(engine, before, after, list(base), list(change), meta_tables=set(meta), allow=allow)


EMPTY = snap()


# ------------------------------------------- casos de regressao do lint por regex
def test_string_literal_with_drop_is_not_a_finding():
    r = run("postgres", EMPTY, EMPTY, ["INSERT INTO t VALUES ('DROP TABLE x; DELETE FROM y')"])
    assert r.findings == [] and r.unparsed == []


def test_check_constraint_is_not_null_is_not_a_finding():
    before = snap(table("public.t", "1", col("x", ident="1")))
    after = snap(table("public.t", "1", col("x", ident="1")))
    r = run("postgres", before, after, ["ALTER TABLE t ADD CONSTRAINT ck CHECK (x IS NOT NULL)"])
    assert r.findings == []


def test_sqlserver_alter_column_same_type_only_nullability_is_warning():
    before = snap(table("dbo.t", "10", col("nome", "nvarchar(50)", True, ident="2")))
    after = snap(table("dbo.t", "10", col("nome", "nvarchar(50)", False, ident="2")))
    r = run("sqlserver", before, after, ["ALTER TABLE t ALTER COLUMN nome NVARCHAR(50) NOT NULL"])
    assert rules(r) == {("set-not-null", "dbo.t.nome")}
    assert r.blocking == []


def test_sqlserver_temp_table_drop_and_delete_are_ignored():
    r = run("sqlserver", EMPTY, EMPTY, ["DELETE FROM #staging", "TRUNCATE TABLE #staging", "DROP TABLE #staging"])
    assert r.findings == []


def test_mysql_drop_without_column_keyword_is_caught_by_catalog():
    before = snap(table("db.t", None, col("a"), col("c")))
    after = snap(table("db.t", None, col("a")))
    r = run("mysql", before, after, ["ALTER TABLE t DROP c"])
    assert ("drop-column", "db.t.c") in rules(r)


def test_mysql_multi_table_delete_without_where_is_caught():
    r = run("mysql", EMPTY, EMPTY, ["DELETE t FROM pedidos t JOIN x ON x.id = t.id"])
    assert rules(r) == {("delete-without-where", "pedidos")}
    assert r.blocking


def test_delete_with_where_is_clean():
    assert run("mysql", EMPTY, EMPTY, ["DELETE FROM pedidos WHERE id = 1"]).findings == []


# ------------------------------------------------------------------ catalogo
def test_postgres_rename_column_by_stable_id():
    before = snap(table("public.c", "100", col("nome", ident="2")))
    after = snap(table("public.c", "100", col("nome_completo", ident="2")))
    assert rules(run("postgres", before, after, [])) == {("rename-column", "public.c.nome")}


def test_postgres_drop_and_readd_same_name_is_drop():
    before = snap(table("public.c", "100", col("x", ident="2")))
    after = snap(table("public.c", "100", col("x", ident="3")))
    assert ("drop-column", "public.c.x") in rules(run("postgres", before, after, []))


def test_table_rename_by_id_and_drop():
    before = snap(table("public.a", "1", col("id", ident="1")), table("public.b", "2", col("id", ident="1")))
    after = snap(table("public.a2", "1", col("id", ident="1")))
    assert rules(run("postgres", before, after, [])) == {
        ("rename-table", "public.a"),
        ("drop-table", "public.b"),
    }


def test_recreated_table_with_same_name_is_warning_not_drop():
    before = snap(table("dbo.t", "1", col("id", ident="1")))
    after = snap(table("dbo.t", "9", col("id", ident="1")))
    r = run("sqlserver", before, after, [])
    assert rules(r) == {("table-recreated", "dbo.t")}
    assert r.blocking == []


def test_mysql_renames_come_from_statements():
    before = snap(table("db.velha", None, col("id")), table("db.p", None, col("codigo")))
    after = snap(table("db.nova", None, col("id")), table("db.p", None, col("cod")))
    r = run("mysql", before, after, ["RENAME TABLE velha TO nova", "ALTER TABLE p CHANGE COLUMN codigo cod int"])
    assert rules(r) == {("rename-table", "db.velha"), ("rename-column", "db.p.codigo")}


def test_mysql_rename_column_syntax():
    before = snap(table("db.p", None, col("a")))
    after = snap(table("db.p", None, col("b")))
    r = run("mysql", before, after, ["ALTER TABLE p RENAME COLUMN a TO b"])
    assert rules(r) == {("rename-column", "db.p.a")}


def test_type_change_narrowing_blocks_and_widening_warns():
    before = snap(table("public.c", "1", col("a", "integer", ident="1"), col("b", "character varying(50)", ident="2")))
    after = snap(table("public.c", "1", col("a", "smallint", ident="1"), col("b", "character varying(100)", ident="2")))
    r = run("postgres", before, after, [])
    levels = {f.rule: f.level for f in r.findings}
    assert levels == {"alter-type": BLOCK, "alter-type-widening": WARN}


def test_new_not_null_column_without_default_on_existing_table_warns():
    before = snap(table("public.c", "1", col("id", ident="1")))
    after = snap(
        table(
            "public.c", "1", col("id", ident="1"),
            col("cpf", "text", nullable=False, ident="2"),
            col("ok", "text", nullable=False, default="''", ident="3"),
            col("seq", "bigint", nullable=False, identity=True, ident="4"),
        )
    )
    assert rules(run("postgres", before, after, [])) == {("add-not-null-without-default", "public.c.cpf")}


def test_new_table_is_not_a_finding():
    after = snap(table("public.n", "5", col("id", nullable=False, ident="1")), uniques={("public.n", "n_pkey"): "x"})
    assert run("postgres", EMPTY, after, ["CREATE TABLE n (id int PRIMARY KEY)"]).findings == []


def test_new_unique_on_existing_table_warns():
    before = snap(table("public.c", "1", col("id", ident="1")))
    after = snap(table("public.c", "1", col("id", ident="1")), uniques={("public.c", "uq"): "def"})
    assert rules(run("postgres", before, after, [])) == {("add-unique", "public.c.uq")}


@pytest.mark.parametrize(
    "old,new,expected",
    [
        ("character varying(50)", "character varying(100)", True),
        ("character varying(50)", "character varying(10)", False),
        ("character varying(50)", "text", True),
        ("character varying(50)", "character varying", True),
        ("integer", "bigint", True),
        ("bigint", "integer", False),
        ("int(11)", "bigint(20)", True),
        ("int(11) unsigned", "bigint(20)", False),
        ("numeric(10,2)", "numeric(12,2)", True),
        ("numeric(10,2)", "numeric(10,4)", False),
        ("nvarchar(50)", "nvarchar(max)", True),
        ("varchar(50)", "nvarchar(80)", True),
        ("nvarchar(max)", "nvarchar(50)", False),
        ("varchar(40)", "mediumtext", True),
        ("text", "integer", False),
        ("integer", "text", False),
    ],
)
def test_is_widening(old, new, expected):
    assert is_widening(old, new) is expected


# ------------------------------------------------------------------ comandos
def test_statements_that_already_ran_on_base_are_discounted():
    base = ["DELETE FROM seed", "SELECT 1"]
    change = ["DELETE  FROM   seed", "SELECT 1", "DELETE FROM seed"]
    assert new_statements(base, change) == ["DELETE FROM seed"]


def test_tool_meta_tables_are_ignored():
    r = run(
        "postgres", EMPTY, EMPTY,
        ['TRUNCATE "schema_migrations"', "DELETE FROM alembic_version", "UPDATE flyway_schema_history SET x = 1"],
        meta={"schema_migrations", "alembic_version", "flyway_schema_history"},
    )
    assert r.findings == []


def test_truncate_and_update_without_where():
    r = run("postgres", EMPTY, EMPTY, ["TRUNCATE public.pedido", "UPDATE pedido SET a = 1"])
    assert rules(r) == {("truncate", "public.pedido"), ("update-without-where", "pedido")}


def test_postgres_temp_table_created_in_same_run_is_ignored():
    r = run("postgres", EMPTY, EMPTY, ["CREATE TEMP TABLE stg (a int)", "DELETE FROM stg"])
    assert r.findings == []


def test_sp_executesql_is_unwrapped():
    facts = classify_statements(
        "sqlserver", ["exec sp_executesql N'DELETE FROM dbo.t',N'@p0 int',@p0=1"], set()
    )
    assert [(f.rule, f.obj) for f in facts.findings] == [("delete-without-where", "dbo.t")]


def test_do_block_is_reported_as_unparsed_without_blocking():
    r = run("postgres", EMPTY, EMPTY, ["DO $$ BEGIN DELETE FROM t; END $$", "SET lock_timeout = '2s'"])
    assert r.findings == [] and len(r.unparsed) == 1


def test_allow_list_marks_finding_and_unblocks():
    findings = [Finding("drop-column", "public.c.legado", "", "catalog")]
    allowed = apply_allow(findings, ("drop-column:public.c.*",))
    assert allowed[0].allowed


def test_report_blocking_respects_allow():
    before = snap(table("public.c", "1", col("legado", ident="1")))
    after = snap(table("public.c", "1"))
    r = run("postgres", before, after, [], allow=("drop-column:public.c.legado",))
    assert r.findings and r.blocking == []


def test_markdown_lists_findings_and_unparsed():
    before = snap(table("public.c", "1", col("legado", ident="1")))
    r = run("postgres", before, snap(table("public.c", "1")), ["DO $$ BEGIN END $$"])
    md = to_markdown(r, [Finding("squawk:x", "PR statements", "msg | pipe", "squawk", level=WARN)])
    assert "drop-column" in md and "squawk:x" in md and "msg \\| pipe" in md
    assert "could not structure" in md and "lint.allow" in md


def test_markdown_clean():
    assert "No destructive or risky effect found." in to_markdown(run("postgres", EMPTY, EMPTY, []))


def test_info_level_rule_exists():
    assert Finding("unparsed", "x", "", "statement").level == INFO


def test_to_dict_includes_extra_and_counts_blocking():
    before = snap(table("public.c", "1", col("legado", ident="1")))
    r = run("postgres", before, snap(table("public.c", "1")), ["DO $$ BEGIN END $$"])
    data = to_dict(r, [Finding("squawk:x", "PR statements", "m", "squawk", level=WARN)])
    assert data["blocking"] == 1 and data["unparsed"] == ["DO $$ BEGIN END $$"]
    assert {(f["rule"], f["level"], f["source"]) for f in data["findings"]} == {
        ("drop-column", BLOCK, "catalog"), ("squawk:x", WARN, "squawk"),
    }
