
import pytest

from inguard.catalog import load_catalog
from inguard.config import make_step
from inguard.engines import Connection, Target, target_from_url
from inguard.tools import ToolError, apply_step, ensure_package, render_context, sql_files

CATALOG = load_catalog()


def ephemeral(engine="postgres", port=5432):
    host = Connection("127.0.0.1", 55001, "postgres", "S3cret_pw", "inguard")
    docker = Connection("inguard-db", port, "postgres", "S3cret_pw", "inguard", network="inguard-net")
    return Target(engine, host, docker, ephemeral=True)


def step(tool, engine="postgres", **raw):
    return make_step(CATALOG, engine, {"tool": tool, **raw})


def test_flyway_context_uses_container_view_and_jdbc(tmp_path):
    ctx = render_context(step("flyway", path="db/sql"), ephemeral(), tmp_path)
    assert ctx["jdbc"] == "jdbc:postgresql://inguard-db:5432/inguard"
    assert ctx["path"] == "/work/db/sql"


def test_dbmate_ephemeral_disables_ssl_but_real_target_keeps_its_query(tmp_path):
    s = step("dbmate")
    assert render_context(s, ephemeral(), tmp_path)["url"].endswith("/inguard?sslmode=disable")
    real = target_from_url("postgres://u:p@db.example.com:5432/app?sslmode=require")
    assert render_context(s, real, tmp_path)["url"] == "postgres://u:p@db.example.com:5432/app?sslmode=require"


def test_mysql_public_key_retrieval_only_on_jdbc(tmp_path):
    target = ephemeral("mysql", 3306)
    ctx = render_context(step("flyway", engine="mysql"), target, tmp_path)
    assert "allowPublicKeyRetrieval=true" in ctx["jdbc"]
    ctx_go = render_context(step("golang-migrate", engine="mysql"), target, tmp_path)
    assert "allowPublicKeyRetrieval" not in ctx_go["url"]


def test_alembic_url_template_override_and_host_view(tmp_path):
    s = step(
        "alembic",
        workdir="backend",
        url_template="postgresql+asyncpg://{user_q}:{password_q}@{host}:{port}/{database}{query}",
    )
    ctx = render_context(s, ephemeral(), tmp_path)
    assert ctx["url"] == "postgresql+asyncpg://postgres:S3cret_pw@127.0.0.1:55001/inguard"
    assert ctx["workdir"] == str((tmp_path / "backend").resolve())


def test_docker_step_passes_secrets_by_env_name_only(runner, tmp_path):
    apply_step(step("liquibase", engine="mysql"), ephemeral("mysql", 3306), runner, tmp_path, None)
    assert runner.images == ["liquibase/liquibase:4.33"]  # garantida antes do run (com novas tentativas)
    run = runner.calls[0]
    assert run.args[:5] == ["docker", "run", "--rm", "--network", "inguard-net"]
    assert ["-e", "INSTALL_MYSQL"] == run.args[run.args.index("INSTALL_MYSQL") - 1 : run.args.index("INSTALL_MYSQL") + 1]
    assert run.env["INSTALL_MYSQL"] == "true"


def test_host_tool_installs_when_missing(runner, tmp_path, monkeypatch):
    s = step("dacpac", engine="sqlserver", path="out/db.dacpac")
    monkeypatch.setattr("inguard.tools.Path.home", lambda: tmp_path)
    calls = {"n": 0}

    def which(name):
        calls["n"] += 1
        return None if calls["n"] == 1 else "/usr/bin/sqlpackage"

    runner.which = which
    apply_step(s, ephemeral("sqlserver", 1433), runner, tmp_path, None)
    assert runner.calls[0].args == ["dotnet", "tool", "install", "--global", "microsoft.sqlpackage"]
    final = runner.calls[-1].args
    assert final[0] == "/usr/bin/sqlpackage"
    assert "/SourceFile:" + str((tmp_path / "out/db.dacpac").resolve()) in final


def test_host_tool_without_installer_raises(runner, tmp_path):
    with pytest.raises(ToolError, match="not found on PATH"):
        ensure_package(step("django"), runner)


def test_setup_commands_run_before_tool(runner, tmp_path):
    runner.binaries["alembic"] = "/bin/alembic"
    s = step("alembic", workdir="backend", setup=["pip install -r requirements.txt"])
    apply_step(s, ephemeral(), runner, tmp_path, None)
    assert runner.calls[0].args == ["pip", "install", "-r", "requirements.txt"]
    assert runner.calls[0].cwd == str(tmp_path / "backend")
    assert runner.calls[-1].env["DATABASE_URL"].startswith("postgresql://postgres:")


def test_sql_files_natural_order_without_down_files(tmp_path):
    base = tmp_path / "db"
    base.mkdir()
    for name in ["010_c.sql", "002_b.sql", "001_a.sql", "001_a.down.sql", "U2__undo.sql", "notes.txt"]:
        (base / name).write_text("SELECT 1;")
    assert sql_files(tmp_path, "db") == ["db/001_a.sql", "db/002_b.sql", "db/010_c.sql"]


def test_sql_scripts_run_inside_engine_image(runner, tmp_path):
    base = tmp_path / "m"
    base.mkdir()
    (base / "000_init.sql").write_text("CREATE TABLE t(id int);")
    apply_step(step("sql-scripts", path="m"), ephemeral(), runner, tmp_path, "15")
    call = runner.calls[0]
    assert runner.images == ["postgres:15"]
    assert "postgres:15" in call.args
    assert call.args[-2:] == ["-f", "/work/m/000_init.sql"]
    assert call.env["PGPASSWORD"] == "S3cret_pw"
    assert "S3cret_pw" not in call.args



def test_sql_scripts_phase_b_skips_files_identical_to_base(runner, tmp_path):
    root, base = tmp_path / "pr", tmp_path / "base"
    for d in (root / "m", base / "m"):
        d.mkdir(parents=True)
    (base / "m" / "000_base.sql").write_text("CREATE TABLE admin(id int);")  # nao idempotente
    (root / "m" / "000_base.sql").write_text("CREATE TABLE admin(id int);")
    (base / "m" / "001_alt.sql").write_text("SELECT 1;")
    (root / "m" / "001_alt.sql").write_text("SELECT 2;")  # alterado no PR
    (root / "m" / "002_novo.sql").write_text("SELECT 3;")  # novo no PR
    apply_step(step("sql-scripts", path="m"), ephemeral(), runner, root, "15", base_root=base)
    assert [c.args[-1] for c in runner.calls] == ["/work/m/001_alt.sql", "/work/m/002_novo.sql"]


def test_sql_scripts_without_base_applies_everything(runner, tmp_path):
    (tmp_path / "m").mkdir()
    for name in ("000_a.sql", "001_b.sql"):
        (tmp_path / "m" / name).write_text("SELECT 1;")
    apply_step(step("sql-scripts", path="m"), ephemeral(), runner, tmp_path, "15", base_root=None)
    assert [c.args[-1] for c in runner.calls] == ["/work/m/000_a.sql", "/work/m/001_b.sql"]

def test_missing_url_template_is_explicit(tmp_path):
    s = make_step(
        load_catalog({"x": {"engines": ["postgres"], "runtime": "host", "command": ["x", "{url}"]}}),
        "postgres",
        {"tool": "x"},
    )
    from inguard.tools import render_command

    with pytest.raises(ToolError, match="url_template"):
        render_command(s, render_context(s, ephemeral(), tmp_path))


def test_step_args_are_appended_and_rendered(tmp_path):
    from inguard.tools import render_command

    s = step("flyway", args=["-schemas=app", "-defaultSchema={database}"])
    cmd = render_command(s, render_context(s, ephemeral(), tmp_path))
    assert cmd[-2:] == ["-schemas=app", "-defaultSchema=inguard"]


def test_sqlserver_scripts_run_with_quoted_identifier_on(runner, tmp_path):
    base = tmp_path / "m"
    base.mkdir()
    (base / "001.sql").write_text("SELECT 1;")
    apply_step(step("sql-scripts", engine="sqlserver", path="m"), ephemeral("sqlserver", 1433), runner, tmp_path, None)
    call = runner.calls[0]
    assert "-I" in call.args and call.args[-2:] == ["-i", "/work/m/001.sql"]


def test_mount_warns_once_when_folder_is_not_world_readable(tmp_path, capsys):
    import os

    from inguard import clients

    if os.name != "posix":
        pytest.skip("permissao POSIX")
    private = tmp_path / "privado"
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    clients._WARNED.discard(str(private))
    assert clients.mount_args(private) == ["-v", f"{private}:/work"]
    clients.mount_args(private)
    err = capsys.readouterr().err
    assert err.count("warning") == 1 and "chmod o+rx" in err
    public = tmp_path / "publico"
    public.mkdir()
    public.chmod(0o755)
    clients.mount_args(public)
    assert "warning" not in capsys.readouterr().err
