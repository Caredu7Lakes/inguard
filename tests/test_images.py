"""Imagens Docker fixadas por digest (images.digests / images.require_digest)."""

import pytest

from inguard.cli import EXIT_ERROR, EXIT_FINDINGS, EXIT_OK, main
from inguard.config import ConfigError, parse_config
from inguard.db import EphemeralDatabase
from inguard.images import ResolveError, digests_block, images_for, missing_digests, resolve_digest
from inguard.runner import Result, Runner, UnpinnedImageError, repository
from inguard.tools import apply_step

from test_db import _wire
from test_runner import ScriptedRunner
from test_tools import ephemeral, step

D1 = "sha256:" + "a" * 64
D2 = "sha256:" + "b" * 64
D3 = "sha256:" + "c" * 64
BASE = {"engine": "postgres", "engine_version": "15", "migrations": [{"tool": "sql-scripts", "path": "m"}]}


def cfg(tmp_path, **extra):
    return parse_config({**BASE, **extra}, tmp_path)


# ---------------------------------------------------------------- referencia
@pytest.mark.parametrize(("image", "repo"), [
    ("postgres:15", "postgres"),
    ("pgvector/pgvector:0.8.0-pg15", "pgvector/pgvector"),
    ("mcr.microsoft.com/mssql/server:2022-latest", "mcr.microsoft.com/mssql/server"),
    ("localhost:5000/app:1", "localhost:5000/app"),
    ("localhost:5000/app", "localhost:5000/app"),
    ("postgres:15@" + D1, "postgres"),
])
def test_repository_drops_tag_and_digest(image, repo):
    assert repository(image) == repo


def test_pinned_uses_repository_at_digest():
    r = Runner(verbose=False, image_digests={"pgvector/pgvector:0.8.0-pg15": D1})
    assert r.pinned("pgvector/pgvector:0.8.0-pg15") == f"pgvector/pgvector@{D1}"
    assert r.pinned("postgres:15") == "postgres:15"  # sem digest e sem require: tag, como antes
    assert r.pinned(f"postgres@{D2}") == f"postgres@{D2}"  # ja fixada na propria referencia


def test_require_digest_refuses_unpinned_image():
    r = Runner(verbose=False, require_digest=True, image_digests={"postgres:15": D1})
    assert r.pinned("postgres:15") == f"postgres@{D1}"
    with pytest.raises(UnpinnedImageError, match="flyway/flyway:10"):
        r.pinned("flyway/flyway:10")


def test_ensure_image_inspects_pulls_and_returns_the_pinned_reference():
    r = ScriptedRunner([(0, "")])
    r.image_digests = {"postgres:15": D1}
    assert r.ensure_image("postgres:15") == f"postgres@{D1}"
    assert r.ensure_image("postgres:15") == f"postgres@{D1}"  # cache por referencia fixada
    assert r.calls == [["docker", "image", "inspect"], ["docker", "pull"]]


# ---------------------------------------------------------------- config
def test_config_reads_images_section(tmp_path):
    c = cfg(tmp_path, images={"require_digest": True, "digests": {"postgres:15": D1}})
    assert c.image_digests == {"postgres:15": D1} and c.require_digest is True
    assert cfg(tmp_path).image_digests == {} and cfg(tmp_path).require_digest is False


@pytest.mark.parametrize("images", [
    {"digests": {"postgres:15": "sha256:abc"}},
    {"digests": {"postgres:15": "md5:" + "a" * 64}},
    {"digests": {"postgres:15@" + D1: D1}},
    {"digests": {"postgres 15": D1}},
    {"digests": ["postgres:15"]},
    {"require_digest": "yes"},
    {"digest": {"postgres:15": D1}},
    "postgres:15",
])
def test_config_rejects_invalid_images_section(tmp_path, images):
    with pytest.raises(ConfigError, match="images"):
        cfg(tmp_path, images=images)


# ---------------------------------------------------------------- inventario
def test_images_for_lists_engine_clients_and_docker_tools_once(tmp_path):
    c = cfg(
        tmp_path,
        engine_image="pgvector/pgvector:0.8.0-pg15",
        migrations=[
            {"tool": "sql-scripts", "path": "m"},
            {"tool": "flyway", "path": "f"},
            {"tool": "flyway", "path": "g"},
            {"tool": "alembic"},  # runtime host: sem imagem
            {"tool": "liquibase", "image": "liquibase/liquibase:4.33-alpine"},
        ],
    )
    assert images_for(c) == [
        "pgvector/pgvector:0.8.0-pg15",  # banco efemero
        "postgres:15",  # clientes (pg_dump, psql)
        "flyway/flyway:10",
        "liquibase/liquibase:4.33-alpine",
    ]


def test_images_for_without_engine_image_uses_official_once(tmp_path):
    assert images_for(cfg(tmp_path)) == ["postgres:15"]


def test_missing_digests_ignores_references_that_carry_one(tmp_path):
    c = cfg(tmp_path, engine_image=f"pgvector/pgvector@{D2}", images={"digests": {"postgres:15": D1}})
    assert missing_digests(c) == []
    assert missing_digests(cfg(tmp_path)) == ["postgres:15"]


# ---------------------------------------------------------------- resolve
class PullRunner(Runner):
    def __init__(self, pull_out, inspect_out="null"):
        super().__init__(verbose=False, sleep=lambda _: None)
        self.pull_out, self.inspect_out, self.calls = pull_out, inspect_out, []

    def run(self, args, **kwargs):
        self.calls.append(args)
        if args[:2] == ["docker", "pull"]:
            return Result(0, self.pull_out, "")
        return Result(0, self.inspect_out, "")


def test_resolve_uses_the_digest_printed_by_docker_pull():
    out = f"15: Pulling from library/postgres\nDigest: {D1}\nStatus: Image is up to date for postgres:15\n"
    r = PullRunner(out)
    assert resolve_digest(r, "postgres:15") == D1
    assert r.calls == [["docker", "pull", "postgres:15"]]  # sempre pull: a tag pode ter mudado


def test_resolve_falls_back_to_a_single_repo_digest():
    r = PullRunner("", f'["docker.io/library/postgres@{D2}", "outro/repo@{D3}"]')
    assert resolve_digest(r, "postgres:15") == D2


def test_resolve_refuses_ambiguous_repo_digests():
    r = PullRunner("", f'["postgres@{D1}", "postgres@{D2}"]')
    with pytest.raises(ResolveError, match="single digest"):
        resolve_digest(r, "postgres:15")


def test_digests_block_is_valid_config(tmp_path):
    import yaml

    block = digests_block({"postgres:15": D1, "pgvector/pgvector:0.8.0-pg15": D2})
    c = cfg(tmp_path, **yaml.safe_load(block))
    assert c.require_digest and c.image_digests == {"postgres:15": D1, "pgvector/pgvector:0.8.0-pg15": D2}


# ---------------------------------------------------------------- docker run usa o digest
def test_ephemeral_database_runs_the_pinned_image(runner):
    _wire(runner)
    runner.image_digests = {"postgres:15": D1}
    EphemeralDatabase("postgres", "15", runner, sleep=lambda _: None).start()
    run = next(c.args for c in runner.calls if c.args[:3] == ["docker", "run", "-d"])
    assert f"postgres@{D1}" in run and "postgres:15" not in run


def test_client_and_docker_tool_run_pinned_images(runner, tmp_path):
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "001.sql").write_text("SELECT 1;")
    runner.image_digests = {"postgres:15": D1, "flyway/flyway:10": D2}
    apply_step(step("sql-scripts", path="m"), ephemeral(), runner, tmp_path, "15")
    apply_step(step("flyway", path="m"), ephemeral(), runner, tmp_path, "15")
    runs = [c.args for c in runner.calls if c.args[:2] == ["docker", "run"]]
    assert f"postgres@{D1}" in runs[0] and f"flyway/flyway@{D2}" in runs[1]


# ---------------------------------------------------------------- CLI
def _repo(tmp_path, images=""):
    (tmp_path / "inguard.yml").write_text(
        "engine: postgres\nengine_version: '15'\nmigrations:\n  - tool: sql-scripts\n    path: m\n" + images
    )
    (tmp_path / "m").mkdir(exist_ok=True)
    return str(tmp_path / "inguard.yml")


def test_cli_images_lists_status_and_fails_only_when_required(tmp_path, capsys):
    assert main(["-q", "-c", _repo(tmp_path), "images"]) == EXIT_OK
    assert "postgres:15  (no digest)" in capsys.readouterr().out
    path = _repo(tmp_path, "images:\n  require_digest: true\n")
    assert main(["-q", "-c", path, "images"]) == EXIT_FINDINGS
    path = _repo(tmp_path, f"images:\n  require_digest: true\n  digests:\n    'postgres:15': '{D1}'\n")
    assert main(["-q", "-c", path, "images"]) == EXIT_OK
    assert f"postgres:15  {D1}" in capsys.readouterr().out


def test_cli_images_resolve_prints_block(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("inguard.cli.resolve_digest", lambda runner, image: D3)
    assert main(["-q", "-c", _repo(tmp_path), "images", "--resolve"]) == EXIT_OK
    assert capsys.readouterr().out == f'images:\n  require_digest: true\n  digests:\n    "postgres:15": "{D3}"\n'


def test_cli_fails_before_any_container_when_a_required_digest_is_missing(tmp_path, capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("nao deveria subir banco")

    monkeypatch.setattr("inguard.cli.EphemeralDatabase.start", boom)
    path = _repo(tmp_path, "images:\n  require_digest: true\n")
    assert main(["-q", "-c", path, "migrate"]) == EXIT_ERROR
    assert "images without a digest: postgres:15" in capsys.readouterr().err
