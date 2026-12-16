"""Contratos dos workflows e da validacao e2e (sem Docker)."""

import importlib.util
import json
import re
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
    assert matrix["pinned"] == [False, True]  # cada combinacao tambem roda com imagens por digest
    for engine in e2e.ENGINES:
        expected = json.loads((ROOT / "e2e" / engine / "expected.json").read_text(encoding="utf-8"))
        assert expected["blocking"] and "warnings" in expected
        assert expected["squawk"] is (engine == "postgres")
        assert (ROOT / "e2e" / engine / "base.sql").is_file() and (ROOT / "e2e" / engine / "pr.sql").is_file()


def _finding(rule, obj, level="blocking", source="catalog"):
    return {"rule": rule, "obj": obj, "level": level, "source": source, "allowed": False}


def test_e2e_check_accepts_exact_match():
    expected = {"blocking": ["drop-column:t.a"], "warnings": ["set-not-null:t.b"], "squawk": True}
    report = {"findings": [
        _finding("drop-column", "t.a"), _finding("set-not-null", "t.b", "warning"),
        _finding("squawk:x", "PR statements", "warning", "squawk"),
    ]}
    assert _e2e().check(expected, 1, report) == []


def test_e2e_check_reports_false_positive_negative_and_exit_code():
    expected = {"blocking": ["drop-column:t.a"], "warnings": [], "squawk": False}
    report = {"findings": [_finding("truncate", "t"), _finding("squawk:x", "c", "warning", "squawk")]}
    errors = _e2e().check(expected, 0, report)
    assert any("exit code 0" in e for e in errors)
    assert any("false negative (blocking): drop-column:t.a" in e for e in errors)
    assert any("false positive (blocking): truncate:t" in e for e in errors)
    assert any("squawk produced findings" in e for e in errors)


def test_e2e_build_repo_creates_base_and_pr_branches(tmp_path):
    import subprocess

    e2e = _e2e()
    e2e.build_repo("postgres", "flyway", tmp_path)
    assert (tmp_path / "sql" / "V1__base.sql").is_file() and (tmp_path / "sql" / "V2__pr.sql").is_file()
    files_on_main = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "main"], cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.split()
    assert "sql/V2__pr.sql" not in files_on_main and "inguard.yml" in files_on_main


_PINNED = re.compile(r"uses:\s*([\w.\-]+/[\w.\-/]+)@([0-9a-f]{40}) # v(\d+)\.(\d+)\.(\d+)\s*$")
_USES = re.compile(r"^\s*(?:-\s*)?uses:\s*(\S+)", re.MULTILINE)
# majors minimos: os anteriores rodam em Node 20 (depreciado pelo GitHub) e nao podem voltar
MIN_MAJOR = {
    "actions/checkout": 5, "actions/setup-python": 6, "actions/upload-artifact": 6,
    "actions/download-artifact": 7, "github/codeql-action/init": 4, "github/codeql-action/analyze": 4,
    "gitleaks/gitleaks-action": 3,  # v2 roda em Node 20 e parou de funcionar em 16/09/2026
}
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _action_uses(text):
    """Linhas `uses:` de Actions externas (exclui workflows locais `./`)."""
    return [line.strip() for line in text.splitlines() if _USES.match(line) and "uses: ./" not in line]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_full_commit_sha(path):
    # Tag de Action e mutavel; o SHA do commit nao. O comentario guarda a versao (Dependabot o atualiza).
    lines = _action_uses(path.read_text(encoding="utf-8"))
    assert lines
    for line in lines:
        assert _PINNED.search(line), f"{path.name}: Action sem SHA de 40 caracteres + '# vX.Y.Z': {line}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_node20_action_majors(path):
    for line in _action_uses(path.read_text(encoding="utf-8")):
        name, _sha, major = _PINNED.search(line).groups()[:3]
        assert int(major) >= MIN_MAJOR.get(name, 0), f"{path.name}: {name} v{major} roda em Node 20"


def test_same_action_uses_the_same_sha_everywhere():
    seen = {}
    for path in WORKFLOWS:
        for line in _action_uses(path.read_text(encoding="utf-8")):
            name, sha = _PINNED.search(line).groups()[:2]
            assert seen.setdefault(name, sha) == sha, f"{name} com SHAs diferentes"


def test_artifact_majors_are_compatible_pair():
    # download v8 so descompacta o que chega como zip (Content-Type); o upload v7 continua
    # zipando por padrao, desde que `archive: false` nao seja usado. Assim o lint.md do job
    # lint chega extraido no job review. Major novo de qualquer um dos dois exige rever o par.
    data = load(ROOT / ".github" / "workflows" / "db-pr.yml")
    text = (ROOT / ".github" / "workflows" / "db-pr.yml").read_text(encoding="utf-8")
    majors = {m.group(1): m.group(3) for m in map(_PINNED.search, _action_uses(text)) if m}
    assert majors["actions/upload-artifact"] == "7" and majors["actions/download-artifact"] == "8"
    upload = next(s for s in data["jobs"]["lint"]["steps"] if "upload-artifact" in s.get("uses", ""))
    download = next(s for s in data["jobs"]["review"]["steps"] if "download-artifact" in s.get("uses", ""))
    assert upload["with"].get("archive", True) is not False
    assert upload["with"]["name"] == download["with"]["name"] and upload["with"]["path"] == "lint.md"


def test_dependabot_updates_actions_and_python_dependencies():
    cfg = load(ROOT / ".github" / "dependabot.yml")
    assert {u["package-ecosystem"] for u in cfg["updates"]} == {"github-actions", "pip"}
    # so minor/patch em grupo: cada major chega num PR proprio, para ser avaliado sozinho
    for update in cfg["updates"]:
        for group in update["groups"].values():
            assert sorted(group["update-types"]) == ["minor", "patch"]


def _declared_secrets(name):
    return set(triggers(load(ROOT / ".github" / "workflows" / name))["workflow_call"].get("secrets") or {})


@pytest.mark.parametrize("name", REUSABLE)
def test_reusable_workflows_declare_exactly_the_secrets_they_read(name):
    # Sem `secrets: inherit`: o chamador so passa o que e declarado (segredo nao declarado e erro).
    text = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    used = set(re.findall(r"secrets\.([A-Z0-9_]+)", text)) - {"GITHUB_TOKEN"}
    assert used == _declared_secrets(name)
    assert all(not spec.get("required") for spec in
               triggers(load(ROOT / ".github" / "workflows" / name))["workflow_call"]["secrets"].values())


@pytest.mark.parametrize(("example", "called"), [("caller-pr.yml", "db-pr.yml"), ("caller-drift.yml", "db-drift.yml")])
def test_examples_pass_only_declared_new_secrets(example, called):
    secrets = load(ROOT / "examples" / example)["jobs"]["inguard"]["secrets"]
    assert isinstance(secrets, dict), "exemplo usa secrets: inherit (vaza todos os segredos do repo)"
    assert set(secrets) <= _declared_secrets(called)
    for key, value in secrets.items():
        assert key.startswith("INGUARD_") and value == f"${{{{ secrets.{key} }}}}"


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
    assert "environment" not in job["with"] and set(job["secrets"]) == {"INGUARD_TARGET_URL"}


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


def test_ci_runs_actionlint_with_pinned_versions():
    steps = load(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["actionlint"]["steps"]
    runs = " ".join(s.get("run", "") for s in steps)
    assert re.search(r"actionlint-py==[\d.]+", runs) and re.search(r"shellcheck-py==[\d.]+", runs)
    assert "actionlint" in [s.get("run") for s in steps]


def test_e2e_detects_docker_commands_without_digest():
    log = "\n".join([
        "$ docker network create inguard-net",
        "$ docker pull postgres@sha256:" + "a" * 64,
        "$ docker run -d --name inguard-db postgres@sha256:" + "a" * 64,
        "$ docker run --rm flyway/flyway:10 migrate",
        "$ docker pull flyway/flyway:10",
    ])
    assert _e2e().unpinned_docker_commands(log) == [
        "$ docker run --rm flyway/flyway:10 migrate",
        "$ docker pull flyway/flyway:10",
    ]


def test_e2e_check_reads_the_levels_and_sources_the_package_writes():
    # o e2e compara strings do JSON; se effects mudar nivel ou fonte, isto quebra antes do CI com Docker
    from inguard.effects import WARN, Finding, Report, to_dict

    report = to_dict(Report(
        [Finding("drop-column", "t.a", "", "catalog"), Finding("set-not-null", "t.b", "", "catalog"),
         Finding("squawk:x", "PR statements", "", "squawk", level=WARN)],
        [], 3,
    ))
    expected = {"blocking": ["drop-column:t.a"], "warnings": ["set-not-null:t.b"], "squawk": True}
    assert _e2e().check(expected, 1, report) == []


def test_release_publishes_only_version_tags_through_trusted_publishing():
    # PyPI confia exatamente em release.yml + environment pypi (publisher configurado no PyPI)
    path = ROOT / ".github" / "workflows" / "release.yml"
    wf, text = load(path), path.read_text(encoding="utf-8")
    assert triggers(wf) == {"push": {"tags": ["v*"]}}
    assert wf["permissions"] == {"contents": "read"}
    build, publish = wf["jobs"]["build"], wf["jobs"]["publish"]
    assert "permissions" not in build  # o job que roda codigo do projeto nunca recebe o token OIDC
    assert publish["needs"] == "build" and publish["environment"]["name"] == "pypi"
    assert publish["permissions"] == {"id-token": "write"}
    assert any("pypa/gh-action-pypi-publish@" in s.get("uses", "") for s in publish["steps"])
    assert "secrets." not in text and "password" not in text  # nenhum token guardado
    runs = "\n".join(s.get("run", "") for s in build["steps"])
    assert 'GITHUB_REF_NAME' in runs and "pytest" in runs and "twine check --strict" in runs
    assert runs.index("pytest") < runs.index("python -m build")
