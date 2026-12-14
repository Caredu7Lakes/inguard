"""Validacao ponta a ponta do inguard com Docker real.

Monta um repositorio git temporario (branch main = base, branch pr = base + PR),
roda `inguard lint --base main` contra o banco efemero de verdade e compara o
relatorio JSON com e2e/<motor>/expected.json. Falha se faltar um achado esperado
(falso negativo) ou se aparecer um achado nao esperado (falso positivo).

Uso: python e2e/run.py --engine postgres --tool sql-scripts
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINES = ("postgres", "mysql", "sqlserver")
# ferramenta -> (pasta, arquivo da base, arquivo do PR)
LAYOUT = {
    "sql-scripts": ("migrations", "001_base.sql", "002_pr.sql"),
    "flyway": ("sql", "V1__base.sql", "V2__pr.sql"),
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def build_repo(engine: str, tool: str, root: Path) -> None:
    folder, base_name, pr_name = LAYOUT[tool]
    fixtures = HERE / engine
    (root / folder).mkdir(parents=True)
    (root / "inguard.yml").write_text(
        f"engine: {engine}\nmigrations:\n  - tool: {tool}\n    path: {folder}\n", encoding="utf-8"
    )
    shutil.copyfile(fixtures / "base.sql", root / folder / base_name)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "e2e@inguard.local")
    _git(root, "config", "user.name", "inguard-e2e")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    _git(root, "checkout", "-qb", "pr")
    shutil.copyfile(fixtures / "pr.sql", root / folder / pr_name)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "pr")


def check(expected: dict, code: int, report: dict) -> list[str]:
    """Compara o relatorio com o esperado; devolve a lista de divergencias."""
    errors: list[str] = []
    found = report.get("findings") or []
    blocking = {f"{f['rule']}:{f['obj']}" for f in found if f["level"] == "bloqueia" and not f["allowed"]}
    warnings = {f"{f['rule']}:{f['obj']}" for f in found if f["level"] == "aviso" and f["source"] != "squawk"}
    squawk = [f for f in found if f["source"] == "squawk"]
    if code != 1:
        errors.append(f"codigo de saida {code}; esperado 1 (achados bloqueantes)")
    for label, got, want in (
        ("bloqueia", blocking, set(expected["blocking"])),
        ("aviso", warnings, set(expected["warnings"])),
    ):
        for item in sorted(want - got):
            errors.append(f"falso negativo ({label}): {item}")
        for item in sorted(got - want):
            errors.append(f"falso positivo ({label}): {item}")
    if expected.get("squawk") and not squawk:
        errors.append("squawk nao produziu nenhum achado (esperado no Postgres)")
    if not expected.get("squawk") and squawk:
        errors.append("squawk produziu achados num motor que nao e Postgres")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--engine", required=True, choices=ENGINES)
    parser.add_argument("--tool", required=True, choices=sorted(LAYOUT))
    args = parser.parse_args(argv)

    expected = json.loads((HERE / args.engine / "expected.json").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="inguard-e2e-") as tmp:
        root = Path(tmp)
        # TemporaryDirectory nasce com 0700; um checkout real (CI, git clone) tem 0755.
        # Sem isso, imagens que rodam sem root (SQL Server) nao leem a pasta montada.
        root.chmod(0o755)
        build_repo(args.engine, args.tool, root)
        proc = subprocess.run(
            [sys.executable, "-m", "inguard", "lint", "--base", "main",
             "--report", "lint.md", "--json-report", "lint.json"],
            cwd=root,
        )
        markdown = (root / "lint.md").read_text(encoding="utf-8") if (root / "lint.md").exists() else ""
        if not (root / "lint.json").exists():
            print(f"[e2e] inguard lint nao gerou relatorio (saida {proc.returncode})", file=sys.stderr)
            return 1
        report = json.loads((root / "lint.json").read_text(encoding="utf-8"))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"## e2e {args.engine} / {args.tool}\n\n{markdown}\n\n")
    errors = check(expected, proc.returncode, report)
    for line in errors:
        print(f"[e2e] {line}", file=sys.stderr)
    if errors:
        return 1
    print(f"[e2e] ok: {args.engine} / {args.tool} - {len(report['findings'])} achado(s) conferidos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
