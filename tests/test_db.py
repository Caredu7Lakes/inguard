import pytest

from inguard.db import NETWORK, EphemeralDatabase
from inguard.runner import Result


def _wire(runner, port_line="127.0.0.1:55432"):
    runner.on(lambda a: a[:3] == ["docker", "network", "inspect"], Result(1))
    runner.on(lambda a: a[:2] == ["docker", "port"], Result(0, port_line + "\n"))


def test_postgres_start_builds_target(runner):
    _wire(runner)
    db = EphemeralDatabase("postgres", "15", runner, sleep=lambda _: None)
    target = db.start()
    cmds = [c.args for c in runner.calls]
    assert ["docker", "network", "create", NETWORK] in cmds
    run = next(c for c in cmds if c[:3] == ["docker", "run", "-d"])
    assert "postgres:15" in run and "127.0.0.1::5432" in run
    assert runner.images == ["postgres:15"]  # imagem garantida (pull com novas tentativas) antes do run
    assert target.host_view.port == 55432
    assert target.docker_view.host == "inguard-db" and target.docker_view.network == NETWORK
    assert target.ephemeral


def test_sqlserver_creates_database_after_ready(runner):
    _wire(runner, "127.0.0.1:51433")
    target = EphemeralDatabase("sqlserver", None, runner, sleep=lambda _: None).start()
    creates = [c.args for c in runner.calls if "CREATE DATABASE [inguard]" in c.args]
    assert creates
    assert target.host_view.user == "sa"


def test_waits_until_probe_succeeds(runner):
    _wire(runner)
    attempts = {"n": 0}

    def probe(args):
        if args[:2] == ["docker", "exec"] and "pg_isready" in args:
            attempts["n"] += 1
            return attempts["n"] < 3
        return False

    runner.on(probe, Result(1))
    EphemeralDatabase("postgres", None, runner, sleep=lambda _: None).start()
    assert attempts["n"] == 3


def test_times_out(runner):
    _wire(runner)
    runner.on(lambda a: a[:2] == ["docker", "exec"], Result(1))
    db = EphemeralDatabase("mysql", None, runner, timeout=0, sleep=lambda _: None)
    with pytest.raises(TimeoutError):
        db.start()


def test_password_is_masked(runner):
    db = EphemeralDatabase("postgres", None, runner)
    assert runner.mask(f"x {db.password} y") == "x *** y"


def test_secrets_never_in_argv_and_go_by_env(runner):
    _wire(runner, "127.0.0.1:51433")
    db = EphemeralDatabase("sqlserver", None, runner, sleep=lambda _: None)
    db.start()
    for call in runner.calls:
        assert all(db.password not in arg for arg in call.args)
    run = next(c for c in runner.calls if c.args[:3] == ["docker", "run", "-d"])
    assert "MSSQL_SA_PASSWORD" in run.args and run.env["MSSQL_SA_PASSWORD"] == db.password
    create = next(c for c in runner.calls if "CREATE DATABASE [inguard]" in c.args)
    assert create.env["SQLCMDPASSWORD"] == db.password and "-y" in create.args


def test_server_args_go_after_image(runner):
    _wire(runner)
    db = EphemeralDatabase("postgres", "16", runner, sleep=lambda _: None, server_args=("-c", "log_statement=all"))
    db.start()
    run = next(c.args for c in runner.calls if c.args[:3] == ["docker", "run", "-d"])
    assert run[-3:] == ["postgres:16", "-c", "log_statement=all"]


@pytest.mark.parametrize(
    "engine,client,secret",
    [("postgres", "psql", "PGPASSWORD"), ("mysql", "mysql", "MYSQL_PWD"), ("sqlserver", "/opt/mssql-tools18/bin/sqlcmd", "SQLCMDPASSWORD")],
)
def test_exec_sql_runs_native_client_inside_container(runner, engine, client, secret):
    runner.on(lambda a: a[:2] == ["docker", "exec"], Result(0, "saida"))
    db = EphemeralDatabase(engine, None, runner)
    assert db.exec_sql("SELECT 1") == "saida"
    call = runner.calls[-1]
    assert call.args[:4] == ["docker", "exec", "-e", secret]
    assert call.args[4] == "inguard-db" and call.args[5] == client and call.args[-2:] != ["-p", db.password]
    assert "SELECT 1" in call.args and call.env[secret] == db.password


def test_read_file(runner):
    runner.on(lambda a: a[-2:] == ["cat", "/tmp/x.csv"], Result(0, "conteudo"))
    assert EphemeralDatabase("postgres", None, runner).read_file("/tmp/x.csv") == "conteudo"


def test_sqlserver_client_enables_quoted_identifier(runner):
    runner.on(lambda a: a[:2] == ["docker", "exec"], Result(0, ""))
    EphemeralDatabase("sqlserver", None, runner).exec_sql("SELECT 1")
    assert "-I" in runner.calls[-1].args


def test_engine_image_overrides_official_image(runner):
    _wire(runner)
    db = EphemeralDatabase("postgres", "16", runner, sleep=lambda _: None, image="pgvector/pgvector:pg16")
    db.start()
    run = next(c.args for c in runner.calls if c.args[:3] == ["docker", "run", "-d"])
    assert "pgvector/pgvector:pg16" in run and "postgres:16" not in run
    assert "POSTGRES_PASSWORD" in run  # mesma convencao de variaveis da imagem oficial
