"""Squawk (Postgres): regras de lock/zero-downtime sobre os comandos capturados.

O Squawk le SQL; aqui ele recebe o SQL que o banco executou, entao vale para
qualquer ferramenta (inclusive Alembic/Django/Prisma, que nao geram .sql).
Os achados sao consultivos (nivel aviso): nao bloqueiam o PR.
"""

from __future__ import annotations

import bisect
import json
import shutil
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from inguard.effects import WARN, Finding, bare
from inguard.runner import Runner


class SquawkError(RuntimeError):
    pass


def squawk_binary() -> str:
    """Binario instalado pelo pacote squawk-cli no mesmo ambiente do inguard."""
    scripts = Path(sys.executable).parent
    for name in ("squawk", "squawk.exe"):
        candidate = scripts / name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("squawk")
    if not found:
        raise SquawkError("squawk nao encontrado; reinstale o inguard (dependencia squawk-cli)")
    return found


def _touches_only_meta(statement: str, meta: set[str]) -> bool:
    try:
        trees = [t for t in sqlglot.parse(statement, read="postgres") if t is not None]
    except SqlglotError:
        return False
    names = {bare(t.name) for tree in trees for t in tree.find_all(exp.Table)}
    return bool(names) and names <= meta


def build_input(statements: list[str], meta_tables: set[str]) -> tuple[str, list[int], list[str]]:
    """Monta o arquivo SQL e a linha inicial (base 0) de cada comando."""
    meta = {m.lower() for m in meta_tables}
    kept = [s for s in statements if not _touches_only_meta(s, meta)]
    lines: list[int] = []
    parts: list[str] = []
    current = 0
    for stmt in kept:
        body = stmt.strip().rstrip(";").rstrip() + ";"
        lines.append(current)
        parts.append(body)
        current += body.count("\n") + 2  # comando + linha em branco
    return "\n\n".join(parts) + ("\n" if parts else ""), lines, kept


def parse_output(output: str, starts: list[int], kept: list[str]) -> list[Finding]:
    try:
        items = json.loads(output or "[]")
    except json.JSONDecodeError as exc:
        raise SquawkError(f"saida do squawk nao e JSON: {output[:200]!r}") from exc
    grouped: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        grouped[item.get("rule_name") or "squawk"].append(item)
    findings: list[Finding] = []
    for rule, hits in sorted(grouped.items()):
        first = hits[0]
        idx = max(0, bisect.bisect_right(starts, int(first.get("line") or 0)) - 1)
        example = " ".join(kept[idx].split())[:100] if kept else ""
        message = first.get("message") or ""
        help_text = first.get("help") or ""
        detail = f"{message}. {help_text}".strip(". ") + f" (ocorrencias: {len(hits)}; ex.: `{example}`)"
        findings.append(Finding(f"squawk:{rule}", "comandos do PR", detail, "squawk", level=WARN))
    return findings


def run_squawk(
    runner: Runner,
    statements: list[str],
    *,
    meta_tables: set[str],
    exclude: tuple[str, ...] = (),
    pg_version: str | None = None,
    binary: str | None = None,
) -> list[Finding]:
    content, starts, kept = build_input(statements, meta_tables)
    if not kept:
        return []
    with tempfile.TemporaryDirectory(prefix="inguard-squawk-") as tmp:
        sql_file = Path(tmp) / "migracoes_do_pr.sql"
        sql_file.write_text(content, encoding="utf-8")
        args = [binary or squawk_binary(), "--reporter", "json"]
        args += [f"--exclude={rule}" for rule in exclude]
        if pg_version:
            version = pg_version if "." in pg_version else f"{pg_version}.0"
            args.append(f"--pg-version={version}")
        args.append(str(sql_file))
        result = runner.run(args, check=False, capture=True)
    if result.returncode not in (0, 1):  # 1 = encontrou violacoes
        raise SquawkError(f"squawk falhou ({result.returncode}): {result.stderr[:300]}")
    return parse_output(result.stdout, starts, kept)
