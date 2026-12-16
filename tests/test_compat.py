"""Compatibilidade com o nome antigo (dbguard.yml e DBGUARD_*) ate a 0.4.0."""

import pytest

from inguard import compat
from inguard.cli import EXIT_ERROR, EXIT_FAILED, main
from inguard.review import review_diff
from inguard.runner import CommandError

from test_review import ENV, fake_post

MIGRATIONS = "engine: postgres\nmigrations:\n  - tool: sql-scripts\n    path: migrations\n"


@pytest.fixture
def clean_env(monkeypatch):
    for prefix in (compat.ENV_PREFIX, compat.LEGACY_ENV_PREFIX):
        for suffix in ("TARGET_URL", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_AUTH"):
            monkeypatch.delenv(prefix + suffix, raising=False)


# ---------------------------------------------------------------- config
def test_explicit_config_is_kept_even_if_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dbguard.yml").write_text(MIGRATIONS)
    assert compat.resolve_config_path("outro.yml") == "outro.yml"
    assert capsys.readouterr().err == ""


def test_legacy_config_is_used_with_warning_when_new_is_missing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dbguard.yml").write_text(MIGRATIONS)
    assert compat.resolve_config_path(None) == "dbguard.yml"
    err = capsys.readouterr().err
    assert "dbguard.yml" in err and "inguard.yml" in err and compat.REMOVAL in err


def test_new_config_wins_when_both_exist(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dbguard.yml").write_text(MIGRATIONS)
    (tmp_path / "inguard.yml").write_text(MIGRATIONS)
    assert compat.resolve_config_path(None) == "inguard.yml"
    assert capsys.readouterr().err == ""


def test_default_is_new_name_when_no_config_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert compat.resolve_config_path(None) == "inguard.yml"
    assert capsys.readouterr().err == ""


# ---------------------------------------------------------------- variaveis
def test_new_env_var_wins_without_warning(capsys):
    env = {"INGUARD_TARGET_URL": "novo", "DBGUARD_TARGET_URL": "antigo"}
    assert compat.getenv("INGUARD_TARGET_URL", env) == "novo"
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("env", [{"DBGUARD_TARGET_URL": "antigo"}, {"INGUARD_TARGET_URL": "", "DBGUARD_TARGET_URL": "antigo"}])
def test_legacy_env_var_is_used_with_warning(env, capsys):
    assert compat.getenv("INGUARD_TARGET_URL", env) == "antigo"
    err = capsys.readouterr().err
    assert "DBGUARD_TARGET_URL" in err and "INGUARD_TARGET_URL" in err


def test_no_fallback_for_names_outside_the_prefix(capsys):
    # --target-env aceita qualquer nome de variavel: so INGUARD_* tem equivalente antigo
    assert compat.getenv("DATABASE_URL", {"DBGUARD_URL": "x"}) == ""
    assert capsys.readouterr().err == ""


def test_missing_everywhere_is_empty():
    assert compat.getenv("INGUARD_LLM_MODEL", {}) == ""


# ---------------------------------------------------------------- integracao
def _drift_until_database(tmp_path, monkeypatch, argv):
    """Roda o drift ate subir o banco efemero; EXIT_FAILED prova que a URL e a config foram lidas."""
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001.sql").write_text("CREATE TABLE a(id int);")

    def boom(*args, **kwargs):
        raise CommandError("docker run", 125)

    monkeypatch.setattr("inguard.cli.EphemeralDatabase.start", boom)
    monkeypatch.chdir(tmp_path)
    return main(argv)


def test_drift_reads_legacy_config_and_secret(tmp_path, monkeypatch, capsys, clean_env):
    (tmp_path / "dbguard.yml").write_text(MIGRATIONS)
    monkeypatch.setenv("DBGUARD_TARGET_URL", "postgres://u:p@h:5432/db")
    assert _drift_until_database(tmp_path, monkeypatch, ["-q", "drift"]) == EXIT_FAILED
    err = capsys.readouterr().err
    assert "using dbguard.yml" in err and "using DBGUARD_TARGET_URL" in err


def test_drift_without_any_target_secret_is_usage_error(tmp_path, monkeypatch, clean_env):
    (tmp_path / "inguard.yml").write_text(MIGRATIONS)
    assert _drift_until_database(tmp_path, monkeypatch, ["-q", "drift"]) == EXIT_ERROR


def test_review_accepts_legacy_llm_variables(capsys):
    legacy = {k.replace("INGUARD_", "DBGUARD_"): v for k, v in ENV.items()}
    captured = {}
    out = review_diff("+DROP TABLE x;", "lint", environ=legacy, post=fake_post(captured))
    assert out.endswith("Sem riscos.") and captured["body"]["model"] == "model-x"
    assert captured["headers"]["Authorization"] == "Bearer k-123"
    assert "DBGUARD_LLM_" in capsys.readouterr().err


# ---------------------------------------------------------------- ids de regra antigos
@pytest.mark.parametrize(("old", "new"), sorted(compat.LEGACY_RULES.items()))
def test_legacy_rule_ids_in_lint_allow_are_translated_with_warning(old, new, capsys):
    assert compat.translate_allow([f"{old}:pedido", "drop-column:*"]) == (f"{new}:pedido", "drop-column:*")
    err = capsys.readouterr().err
    assert f"lint.allow '{old}:pedido'" in err and f"'{new}:pedido'" in err


def test_current_rule_ids_pass_through_silently(capsys):
    assert compat.translate_allow(["delete-without-where:*", "squawk:prefer-robust-stmts:*"]) == (
        "delete-without-where:*", "squawk:prefer-robust-stmts:*",
    )
    assert capsys.readouterr().err == ""


def test_every_legacy_rule_maps_to_an_existing_rule():
    from inguard.effects import RULES

    assert set(compat.LEGACY_RULES.values()) <= set(RULES)
    assert not set(compat.LEGACY_RULES) & set(RULES)


def test_lint_allow_with_legacy_rule_id_still_allows_the_finding(tmp_path):
    from inguard.config import parse_config

    cfg = parse_config(
        {"engine": "postgres", "migrations": [{"tool": "sql-scripts", "path": "m"}],
         "lint": {"allow": ["delete-sem-where:pedido"]}},
        tmp_path,
    )
    assert cfg.lint_allow == ("delete-without-where:pedido",)
