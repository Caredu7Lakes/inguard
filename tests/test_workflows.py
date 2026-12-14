"""Contratos dos workflows e da validacao e2e (sem Docker)."""

import importlib.util
import json
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
REUSABLE = ["db-pr.yml", "db-drift.yml"]


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def triggers(data: dict) -> dict:
    return data.get("on") or data.get(True)  # PyYAML le a chave `on` como booleano


@pytest.mark.parametrize("path", sorted((ROOT / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name)
def test_workflow_parses(path):
    assert load(path)["jobs"]


@pytest.mark.parametrize("name", REUSABLE)
def test_inguard_ref_is_required_without_mutable_default(name):
    ref = triggers(load(ROOT / ".github" / "workflows" / name))["workflow_call"]["inputs"]["inguard-ref"]
    assert ref.get("required") is True and "default" not in ref


@pytest.mark.parametrize("name", ["caller-pr.yml", "caller-drift.yml"])
def test_examples_install_the_same_tag_they_call(name):
    job = load(ROOT / "examples" / name)["jobs"]["inguard"]
    tag = job["uses"].rsplit("@", 1)[1]
    assert job["with"]["inguard-ref"] == tag


def _e2e():
    spec = importlib.util.spec_from_file_location("e2e_run", ROOT / "e2e" / "run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_e2e_matrix_covers_every_engine_and_tool():
    e2e = _e2e()
    matrix = load(ROOT / ".github" / "workflows" / "e2e.yml")["jobs"]["lint"]["strategy"]["matrix"]
    assert set(matrix["engine"]) == set(e2e.ENGINES)
    assert set(matrix["tool"]) == set(e2e.LAYOUT)
    for engine in e2e.ENGINES:
        expected = json.loads((ROOT / "e2e" / engine / "expected.json").read_text(encoding="utf-8"))
        assert expected["blocking"] and "warnings" in expected
        assert expected["squawk"] is (engine == "postgres")
        assert (ROOT / "e2e" / engine / "base.sql").is_file() and (ROOT / "e2e" / engine / "pr.sql").is_file()


def _finding(rule, obj, level="bloqueia", source="catalogo"):
    return {"rule": rule, "obj": obj, "level": level, "source": source, "allowed": False}


def test_e2e_check_accepts_exact_match():
    expected = {"blocking": ["drop-column:t.a"], "warnings": ["set-not-null:t.b"], "squawk": True}
    report = {"findings": [
        _finding("drop-column", "t.a"), _finding("set-not-null", "t.b", "aviso"),
        _finding("squawk:x", "comandos do PR", "aviso", "squawk"),
    ]}
    assert _e2e().check(expected, 1, report) == []


def test_e2e_check_reports_false_positive_negative_and_exit_code():
    expected = {"blocking": ["drop-column:t.a"], "warnings": [], "squawk": False}
    report = {"findings": [_finding("truncate", "t"), _finding("squawk:x", "c", "aviso", "squawk")]}
    errors = _e2e().check(expected, 0, report)
    assert any("codigo de saida 0" in e for e in errors)
    assert any("falso negativo (bloqueia): drop-column:t.a" in e for e in errors)
    assert any("falso positivo (bloqueia): truncate:t" in e for e in errors)
    assert any("squawk produziu" in e for e in errors)


def test_e2e_build_repo_creates_base_and_pr_branches(tmp_path):
    import subprocess

    e2e = _e2e()
    e2e.build_repo("postgres", "flyway", tmp_path)
    assert (tmp_path / "sql" / "V1__base.sql").is_file() and (tmp_path / "sql" / "V2__pr.sql").is_file()
    files_on_main = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "main"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "sql/V2__pr.sql" not in files_on_main and "inguard.yml" in files_on_main


# majors que ainda rodam em Node 20 (depreciado pelo GitHub) -> nao podem voltar
NODE20_MAJORS = (
    "actions/checkout@v4", "actions/setup-python@v5", "actions/upload-artifact@v4",
    "actions/download-artifact@v4", "github/codeql-action/init@v3", "github/codeql-action/analyze@v3",
)


@pytest.mark.parametrize("path", sorted((ROOT / ".github" / "workflows").glob("*.yml")), ids=lambda p: p.name)
def test_no_node20_action_majors(path):
    text = path.read_text(encoding="utf-8")
    assert not [ref for ref in NODE20_MAJORS if ref in text]


def test_artifact_majors_are_compatible_pair():
    text = (ROOT / ".github" / "workflows" / "db-pr.yml").read_text(encoding="utf-8")
    # download v8 deixou de descompactar; o par v6/v7 mantem o comportamento do v4
    assert "actions/upload-artifact@v6" in text and "actions/download-artifact@v7" in text


def test_e2e_repo_is_world_readable_like_a_real_checkout(monkeypatch, tmp_path):
    import os
    import stat
    import subprocess

    e2e = _e2e()
    seen = {}

    def fake_run(args, cwd=None, **kwargs):
        seen["mode"] = stat.S_IMODE(os.stat(cwd).st_mode)
        return subprocess.CompletedProcess(args, 3)

    monkeypatch.setattr(e2e.subprocess, "run", fake_run)
    monkeypatch.setattr(e2e, "build_repo", lambda engine, tool, root: None)
    assert e2e.main(["--engine", "sqlserver", "--tool", "sql-scripts"]) == 1
    if os.name == "posix":
        assert seen["mode"] & 0o005 == 0o005


def test_drift_uses_repository_secret_by_default_and_environment_when_given():
    data = load(ROOT / ".github" / "workflows" / "db-drift.yml")
    env_input = triggers(data)["workflow_call"]["inputs"]["environment"]
    assert env_input["default"] == ""  # plano Free: segredo do repositorio
    repo_job, env_job = data["jobs"]["drift"], data["jobs"]["drift-env"]
    assert repo_job["if"] == "inputs.environment == ''"
    assert env_job["if"] == "inputs.environment != ''"
    assert "environment" not in repo_job
    assert env_job["environment"] == "${{ inputs.environment }}"
    assert repo_job["steps"] == env_job["steps"] and repo_job["permissions"] == env_job["permissions"]


def test_drift_fails_fast_without_target_secret():
    steps = load(ROOT / ".github" / "workflows" / "db-drift.yml")["jobs"]["drift"]["steps"]
    script = next(s for s in steps if s.get("id") == "drift")["run"]
    assert script.index('-z "$INGUARD_TARGET_URL"') < script.index("inguard -c")


def test_example_drift_works_on_free_plan():
    job = load(ROOT / "examples" / "caller-drift.yml")["jobs"]["inguard"]
    assert "environment" not in job["with"] and job["secrets"] == "inherit"


def test_package_version_matches_example_tags():
    from inguard import __version__

    for name in ("caller-pr.yml", "caller-drift.yml"):
        tag = load(ROOT / "examples" / name)["jobs"]["inguard"]["uses"].rsplit("@", 1)[1]
        assert tag == f"v{__version__}"


def test_reusable_workflows_accept_legacy_secret_names_until_0_4_0():
    # Quem vem do dbguard ainda tem segredos DBGUARD_*: o nome novo tem precedencia.
    drift = (ROOT / ".github" / "workflows" / "db-drift.yml").read_text(encoding="utf-8")
    assert "${{ secrets.INGUARD_TARGET_URL || secrets.DBGUARD_TARGET_URL }}" in drift
    pr = (ROOT / ".github" / "workflows" / "db-pr.yml").read_text(encoding="utf-8")
    for var in ("BASE_URL", "API_KEY", "MODEL", "AUTH"):
        assert f"${{{{ secrets.INGUARD_LLM_{var} || secrets.DBGUARD_LLM_{var} }}}}" in pr


def test_nothing_still_points_to_the_old_repository():
    # GitHub Actions nao segue redirect de repo renomeado em `uses:`
    for path in [*(ROOT / ".github" / "workflows").glob("*.yml"), *(ROOT / "examples").glob("*.yml")]:
        assert "Caredu7Lakes/dbguard" not in path.read_text(encoding="utf-8"), path.name
