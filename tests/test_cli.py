import csv
import io
import json
import subprocess

import pytest

import inguard.cli as cli
from inguard import snapshot, trace
from inguard.cli import EXIT_ERROR, EXIT_FAILED, EXIT_FINDINGS, EXIT_OK, main
from inguard.engines import Connection, Target

EMPTY_SNAP = json.dumps({"tables": [], "columns": [], "uniques": []})


def snap_json(*columns):
    """columns: (tabela, coluna, id) no formato da consulta do Postgres."""
    tables = sorted({t for t, _, _ in columns})
    return json.dumps(
        {
            "tables": [{"table": t, "table_id": "1"} for t in tables],
            "columns": [
                {"table": t, "name": c, "column_id": i, "type": "integer", "nullable": True,
                 "default": None, "identity": False}
                for t, c, i in columns
            ],
            "uniques": [],
        }
    )


class FakeDb:
    """Banco efemero em memoria: guarda o log de comandos e devolve fotografias programadas."""

    instances: list["FakeDb"] = []
    snapshots: list[str] = []
    root = None  # raiz do repo do teste: fase A roda em outra raiz (worktree)

    def __init__(self, engine, version, runner, **kwargs):
        self.engine = engine
        self.server_args = kwargs.get("server_args")
        self.log: list[str] = []
        self.snaps = list(FakeDb.snapshots)
        self.stopped = False
        FakeDb.instances.append(self)

    def start(self):
        conn = Connection("127.0.0.1", 5432, "postgres", "pw", "inguard")
        return Target(self.engine, conn, conn, ephemeral=True)

    def exec_sql(self, sql):
        if sql == snapshot.SNAPSHOT_SQL[self.engine]:
            return self.snaps.pop(0)
        self.log.append(sql)
        return ""

    def read_file(self, path):
        buf = io.StringIO()
        writer = csv.writer(buf)
        for stmt in self.log:
            row = [""] * 23
            row[11], row[13] = "LOG", f"statement: {stmt}"
            writer.writerow(row)
        return buf.getvalue()

    def stop(self):
        self.stopped = True


@pytest.fixture
def fake(monkeypatch):
    FakeDb.instances = []
    FakeDb.snapshots = [EMPTY_SNAP, EMPTY_SNAP]
    calls = []
    phases = {"base": [], "change": []}

    def apply_all(cfg, target, runner, steps, base_root=None):
        db = FakeDb.instances[-1]
        phase = "base" if cfg.root != FakeDb.root else "change"
        calls.append((phase, cfg.root, tuple(s.path for s in steps), base_root))
        db.log.extend(phases[phase])

    monkeypatch.setattr(cli, "EphemeralDatabase", FakeDb)
    monkeypatch.setattr(cli, "_apply_all", apply_all)
    monkeypatch.setattr(cli, "run_squawk", lambda *a, **k: [])
    return {"calls": calls, "phases": phases}


def write_repo(tmp_path, extra=""):
    (tmp_path / "inguard.yml").write_text(
        "engine: postgres\nmigrations:\n  - tool: sql-scripts\n    path: migrations\n" + extra
    )
    (tmp_path / "migrations").mkdir(exist_ok=True)
    (tmp_path / "migrations" / "001_init.sql").write_text("CREATE TABLE a(id int);")
    FakeDb.root = tmp_path.resolve()
    return str(tmp_path / "inguard.yml")


def test_lint_clean(tmp_path, fake):
    cfg = write_repo(tmp_path)
    fake["phases"]["change"] = ["CREATE TABLE a(id int)"]
    code = main(["-q", "-c", cfg, "lint", "--report", str(tmp_path / "r.md")])
    assert code == EXIT_OK
    assert "No destructive or risky effect found." in (tmp_path / "r.md").read_text(encoding="utf-8")
    db = FakeDb.instances[-1]
    assert db.server_args == trace.SERVER_ARGS["postgres"] and db.stopped


def test_lint_blocks_effect_from_statements(tmp_path, fake):
    cfg = write_repo(tmp_path)
    fake["phases"]["change"] = ["DELETE FROM pedido"]
    assert main(["-q", "-c", cfg, "lint"]) == EXIT_FINDINGS


def test_lint_blocks_effect_from_catalog(tmp_path, fake):
    cfg = write_repo(tmp_path)
    FakeDb.snapshots = [snap_json(("public.c", "legado", "2")), snap_json()]
    assert main(["-q", "-c", cfg, "lint", "--report", str(tmp_path / "r.md")]) == EXIT_FINDINGS
    assert "drop-table" in (tmp_path / "r.md").read_text(encoding="utf-8")


def test_lint_allow_unblocks(tmp_path, fake):
    cfg = write_repo(tmp_path, "lint:\n  allow: ['delete-without-where:pedido']\n")
    fake["phases"]["change"] = ["DELETE FROM pedido"]
    assert main(["-q", "-c", cfg, "lint"]) == EXIT_OK


def test_lint_calls_squawk_only_for_postgres_and_when_enabled(tmp_path, fake, monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "run_squawk", lambda runner, stmts, **kw: seen.append((stmts, kw)) or [])
    cfg = write_repo(tmp_path)
    fake["phases"]["change"] = ["ALTER TABLE a ADD COLUMN b int"]
    main(["-q", "-c", cfg, "lint"])
    assert seen and seen[0][0] == ["ALTER TABLE a ADD COLUMN b int"]
    seen.clear()
    cfg = write_repo(tmp_path, "lint:\n  squawk:\n    enabled: false\n")
    main(["-q", "-c", cfg, "lint"])
    assert seen == []


def test_lint_missing_markers_is_execution_failure(tmp_path, fake, monkeypatch):
    cfg = write_repo(tmp_path)
    monkeypatch.setattr(FakeDb, "read_file", lambda self, path: "")
    monkeypatch.setattr("inguard.trace.time.sleep", lambda _: None)
    assert main(["-q", "-c", cfg, "lint"]) == EXIT_FAILED
    assert FakeDb.instances[-1].stopped


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_lint_with_base_runs_phase_a_in_worktree_and_cleans_up(tmp_path, fake):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    cfg = write_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "checkout", "-qb", "pr")
    (repo / "inguard.yml").write_text(
        "engine: postgres\nmigrations:\n  - tool: sql-scripts\n    path: migrations\n"
        "  - tool: sql-scripts\n    path: novos\n"
    )
    (repo / "novos").mkdir()
    (repo / "novos" / "x.sql").write_text("SELECT 1;")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pr")
    fake["phases"]["base"] = ["DELETE FROM seed"]
    fake["phases"]["change"] = ["DELETE FROM seed"]  # ja rodava na base: nao e achado

    assert main(["-q", "-c", cfg, "lint", "--base", "main"]) == EXIT_OK
    base_call, change_call = fake["calls"]
    assert base_call[0] == "base" and base_call[1] != repo.resolve()
    assert base_call[2] == ("migrations",)  # 'novos' nao existe na base
    assert change_call[2] == ("migrations", "novos")
    assert base_call[3] is None  # fase A aplica tudo
    assert change_call[3] == base_call[1]  # fase B pula o que ja estava identico na base
    listing = subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout
    assert len(listing.strip().splitlines()) == 1


def test_review_reads_lint_report(tmp_path, monkeypatch):
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    cfg = write_repo(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        for prefix in ("INGUARD_", "DBGUARD_"):
            monkeypatch.delenv(prefix + var, raising=False)
    (repo / "lint.md").write_text("### inguard lint", encoding="utf-8")
    out = repo / "review.md"
    code = main(["-q", "-c", cfg, "review", "--base", "main", "--lint-report", str(repo / "lint.md"), "--report", str(out)])
    assert code == EXIT_OK and "AI review disabled" in out.read_text(encoding="utf-8")


def test_pg_version_from_image_tag():
    assert cli._pg_version("16") == "16"
    assert cli._pg_version("15.4-alpine") == "15.4"
    assert cli._pg_version(None) is None


def test_tools_lists_catalog(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["tools"]) == EXIT_OK
    out = capsys.readouterr().out
    for name in ("alembic", "flyway", "liquibase", "dacpac", "sql-scripts"):
        assert name in out


def test_adhoc_migrate_without_config_requires_engine(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert main(["-q", "migrate", "--tool", "flyway"]) == EXIT_ERROR


def test_bad_config_is_usage_error(tmp_path):
    (tmp_path / "inguard.yml").write_text("engine: oracle\nmigrations: []\n")
    assert main(["-q", "-c", str(tmp_path / "inguard.yml"), "lint"]) == EXIT_ERROR


def test_command_failure_is_distinct_from_findings(tmp_path, monkeypatch):
    from inguard.runner import CommandError

    write_repo(tmp_path)

    def boom(*args, **kwargs):
        raise CommandError("docker run", 125)

    monkeypatch.setattr("inguard.cli.EphemeralDatabase.start", boom)
    monkeypatch.setenv("INGUARD_TARGET_URL", "postgres://u:p@h:5432/db")
    assert main(["-q", "-c", str(tmp_path / "inguard.yml"), "drift"]) == EXIT_FAILED


def test_lint_writes_json_report(tmp_path, fake):
    cfg = write_repo(tmp_path)
    fake["phases"]["change"] = ["DELETE FROM pedido"]
    out = tmp_path / "lint.json"
    assert main(["-q", "-c", cfg, "lint", "--json-report", str(out)]) == EXIT_FINDINGS
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["blocking"] == 1
    assert data["findings"][0]["rule"] == "delete-without-where" and data["findings"][0]["obj"] == "pedido"


def test_lint_passes_engine_image_to_ephemeral_database(tmp_path, fake, monkeypatch):
    seen = {}
    original = FakeDb.__init__

    def spy(self, engine, version, runner, **kwargs):
        seen.update(kwargs)
        original(self, engine, version, runner, **kwargs)

    monkeypatch.setattr(FakeDb, "__init__", spy)
    cfg = write_repo(tmp_path, "engine_image: pgvector/pgvector:pg16\n")
    main(["-q", "-c", cfg, "lint"])
    assert seen["image"] == "pgvector/pgvector:pg16"
