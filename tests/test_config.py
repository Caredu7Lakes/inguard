from pathlib import Path

import pytest

from inguard.catalog import BUILTIN_TOOLS, load_catalog
from inguard.config import ConfigError, load_config, parse_config

MOSHE_LIKE = {
    "engine": "postgres",
    "engine_version": 16,
    "migrations": [
        {"tool": "sql-scripts", "path": "database/migrations"},
        {
            "tool": "alembic",
            "workdir": "backend",
            "path": "backend/alembic/versions",
            "setup": "python -m pip install -r requirements.txt",
            "url_template": "postgresql+asyncpg://{user_q}:{password_q}@{host}:{port}/{database}{query}",
        },
    ],
    "tests": {"command": "pytest -q", "workdir": "backend"},
}


def test_every_builtin_tool_loads():
    catalog = load_catalog()
    assert set(catalog) == set(BUILTIN_TOOLS)


def test_parse_multi_step_config():
    cfg = parse_config(MOSHE_LIKE, Path("/repo"))
    assert [s.tool.name for s in cfg.steps] == ["sql-scripts", "alembic"]
    assert cfg.steps[1].setup == ("python -m pip install -r requirements.txt",)
    assert cfg.engine_version == "16"
    assert cfg.lint_paths == ("database/migrations", "backend/alembic/versions")
    assert cfg.tests.workdir == "backend"


def test_unknown_tool_lists_options():
    data = {"engine": "postgres", "migrations": [{"tool": "nao-existe"}]}
    with pytest.raises(ConfigError, match="unknown tool"):
        parse_config(data, Path("."))


def test_tool_engine_mismatch():
    data = {"engine": "sqlserver", "migrations": [{"tool": "dbmate"}]}
    with pytest.raises(ConfigError, match="does not support"):
        parse_config(data, Path("."))


def test_custom_tool_is_accepted():
    data = {
        "engine": "postgres",
        "custom_tools": {
            "knex": {
                "engines": ["postgres"],
                "runtime": "host",
                "binary": "npx",
                "command": ["npx", "knex", "migrate:latest"],
                "env": {"DATABASE_URL": "{url}"},
                "url": {"postgres": "postgres://{user}:{password}@{host}:{port}/{database}"},
            }
        },
        "migrations": [{"tool": "knex"}],
    }
    cfg = parse_config(data, Path("."))
    assert cfg.steps[0].tool.command == ("npx", "knex", "migrate:latest")


def test_invalid_custom_tool():
    data = {
        "engine": "postgres",
        "custom_tools": {"x": {"engines": ["postgres"], "runtime": "docker", "command": ["a"]}},
        "migrations": [{"tool": "x"}],
    }
    with pytest.raises(ConfigError, match="image"):
        parse_config(data, Path("."))


def test_load_config_tolerates_bom(tmp_path):
    file = tmp_path / "inguard.yml"
    file.write_bytes(b"\xef\xbb\xbfengine: mysql\nmigrations:\n  - tool: flyway\n")
    cfg = load_config(file)
    assert cfg.engine == "mysql"
    assert cfg.root == tmp_path.resolve()


def test_missing_config_file(tmp_path):
    with pytest.raises(ConfigError, match="config file not found"):
        load_config(tmp_path / "inguard.yml")


def test_lint_options():
    data = {
        **MOSHE_LIKE,
        "lint": {
            "allow": ["drop-column:public.cliente.legado"],
            "ignore_tables": ["controle"],
            "squawk": {"enabled": False, "exclude": ["prefer-robust-stmts"]},
        },
    }
    cfg = parse_config(data, Path("/repo"))
    assert cfg.lint_allow == ("drop-column:public.cliente.legado",)
    assert cfg.lint_ignore_tables == ("controle",)
    assert cfg.squawk_enabled is False and cfg.squawk_exclude == ("prefer-robust-stmts",)


def test_lint_defaults():
    cfg = parse_config(MOSHE_LIKE, Path("/repo"))
    assert cfg.lint_allow == () and cfg.squawk_enabled is True


@pytest.mark.parametrize("lint", [{"squawk": ["x"]}, {"allow": "drop-table:*"}, {"ignore_tables": "t"}])
def test_lint_options_types_are_validated(lint):
    with pytest.raises(ConfigError):
        parse_config({**MOSHE_LIKE, "lint": lint}, Path("/repo"))


def test_meta_tables_in_catalog_and_custom_tools():
    catalog = load_catalog({"knex": {"engines": ["postgres"], "runtime": "host", "command": ["x"],
                                     "meta_tables": ["knex_migrations", "knex_migrations_lock"]}})
    assert catalog["alembic"].meta_tables == ("alembic_version",)
    assert catalog["golang-migrate"].meta_tables == ("schema_migrations",)
    assert catalog["knex"].meta_tables == ("knex_migrations", "knex_migrations_lock")


def test_atlas_uses_pinned_community_edition_image():
    atlas = load_catalog()["atlas"]
    assert atlas.image.startswith("arigaio/atlas:") and atlas.image.endswith("-community")
    assert "latest" not in atlas.image
    assert set(atlas.engines) == {"postgres", "mysql"}  # Community nao tem driver SQL Server


def test_engine_image_is_optional_and_validated():
    assert parse_config(MOSHE_LIKE, Path("/repo")).engine_image is None
    cfg = parse_config({**MOSHE_LIKE, "engine_image": "pgvector/pgvector:pg15"}, Path("/repo"))
    assert cfg.engine_image == "pgvector/pgvector:pg15"
    for bad in ("", "pgvector pg15", 15):
        with pytest.raises(ConfigError, match="engine_image"):
            parse_config({**MOSHE_LIKE, "engine_image": bad}, Path("/repo"))
