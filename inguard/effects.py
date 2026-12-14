"""Lint por efeito: o que as migracoes do PR fizeram de fato no banco efemero.

Duas fontes, nenhuma baseada em padrao de texto:
  1. catalogo: fotografia antes/depois da fase do PR (tabelas, colunas, tipos);
  2. comandos executados: log do proprio banco, convertido em arvore pelo sqlglot.

O catalogo mostra o efeito estrutural (DROP, RENAME, mudanca de tipo). Os
comandos mostram o que nao deixa rastro no catalogo (DELETE/UPDATE sem WHERE,
TRUNCATE). Comandos que ja rodavam na branch base sao descontados.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections import Counter
from dataclasses import dataclass, field, replace

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from inguard.snapshot import Column, Snapshot, Table

logging.getLogger("sqlglot").setLevel(logging.ERROR)  # avisos de fallback poluem o CI

DIALECTS = {"postgres": "postgres", "mysql": "mysql", "sqlserver": "tsql"}
BLOCK, WARN, INFO = "bloqueia", "aviso", "info"

RULES: dict[str, tuple[str, str]] = {
    "drop-table": (BLOCK, "tabela removida: os dados dela se perdem"),
    "drop-column": (BLOCK, "coluna removida: os dados dela se perdem"),
    "rename-table": (BLOCK, "tabela renomeada: quebra a versao da aplicacao em execucao"),
    "rename-column": (BLOCK, "coluna renomeada: quebra a versao da aplicacao em execucao"),
    "alter-type": (BLOCK, "tipo alterado sem ser ampliacao: pode truncar ou falhar"),
    "truncate": (BLOCK, "TRUNCATE em tabela existente"),
    "delete-sem-where": (BLOCK, "DELETE sem WHERE"),
    "update-sem-where": (BLOCK, "UPDATE sem WHERE"),
    "alter-type-ampliacao": (WARN, "tipo ampliado (sem perda), pode reescrever a tabela"),
    "recriacao-de-tabela": (WARN, "tabela recriada com o mesmo nome: confirme a copia dos dados"),
    "set-not-null": (WARN, "coluna passou a NOT NULL: falha se houver NULL em producao"),
    "add-not-null-sem-default": (WARN, "coluna NOT NULL sem DEFAULT em tabela existente: falha se houver linhas"),
    "add-unique": (WARN, "indice/constraint UNIQUE novo em tabela existente: falha se houver duplicatas"),
    "nao-analisado": (INFO, "comando que o parser nao estrutura (ex.: bloco DO, procedure)"),
}

# Comandos sem efeito de dados que nao precisam aparecer como "nao analisado"
_QUIET = {
    "SELECT", "SET", "SHOW", "BEGIN", "COMMIT", "ROLLBACK", "START", "SAVEPOINT",
    "RELEASE", "DECLARE", "DEALLOCATE", "DISCARD", "RESET", "USE", "LOCK", "PREPARE",
    "EXPLAIN", "WITH", "VALUES",
}


@dataclass(frozen=True)
class Finding:
    rule: str
    obj: str
    detail: str
    source: str  # catalogo | comando | squawk
    level: str = ""
    allowed: bool = False

    def __post_init__(self) -> None:
        if not self.level:
            object.__setattr__(self, "level", RULES.get(self.rule, (WARN, ""))[0])

    @property
    def key(self) -> str:
        return f"{self.rule}:{self.obj}"


@dataclass
class StatementFacts:
    findings: list[Finding] = field(default_factory=list)
    table_renames: dict[str, str] = field(default_factory=dict)  # nome antigo -> novo
    column_renames: dict[tuple[str, str], str] = field(default_factory=dict)  # (tabela, antiga) -> nova
    dropped_tables: set[str] = field(default_factory=set)
    unparsed: list[str] = field(default_factory=list)


# --------------------------------------------------------------------- nomes
def bare(name: str) -> str:
    return name.rsplit(".", 1)[-1].strip('"`[]').lower()


def _ident(node: exp.Expression | None) -> str:
    if node is None:
        return ""
    if isinstance(node, (exp.Table, exp.Column)):
        return node.name.lower()
    if isinstance(node, exp.Identifier):
        return node.this.lower()
    return node.name.lower() if hasattr(node, "name") else ""


def _first_table(node: exp.Expression | None) -> exp.Table | None:
    if node is None:
        return None
    if isinstance(node, exp.Table):
        return node
    return node.find(exp.Table)


def _label(table: exp.Table) -> str:
    """Nome qualificado sem alias/joins (a .sql() do no carrega o JOIN junto)."""
    return ".".join(part for part in (table.catalog, table.db, table.name) if part)


def _is_temp(table: exp.Table, temp_names: set[str]) -> bool:
    ident = table.this
    if isinstance(ident, exp.Identifier) and ident.args.get("temporary"):
        return True  # #tabela no SQL Server
    return table.name.startswith("#") or table.name.lower() in temp_names


# ------------------------------------------------------------------ comandos
def normalize(statement: str) -> str:
    return " ".join(statement.split())


def new_statements(base: list[str], change: list[str]) -> list[str]:
    """Comandos da fase B que nao ocorreram na fase A (multiconjunto)."""
    seen = Counter(normalize(s) for s in base)
    result: list[str] = []
    for stmt in change:
        key = normalize(stmt)
        if seen[key] > 0:
            seen[key] -= 1
        else:
            result.append(stmt)
    return result


def _unwrap_executesql(tree: exp.Expression, dialect: str) -> list[exp.Expression]:
    """sp_executesql N'...' (RPC de drivers .NET/JDBC): analisa o SQL interno."""
    if isinstance(tree, exp.ExecuteSql) and tree.expressions:
        first = tree.expressions[0]
        if isinstance(first, (exp.National, exp.Literal)):
            try:
                return [t for t in sqlglot.parse(str(first.this), read=dialect) if t is not None]
            except SqlglotError:
                return [tree]
    return [tree]


def _first_word(statement: str) -> str:
    words = statement.lstrip("( \t\r\n").split(None, 1)
    return words[0].upper() if words else ""


def _snippet(statement: str, size: int = 140) -> str:
    flat = normalize(statement)
    return flat if len(flat) <= size else flat[: size - 3] + "..."


def classify_statements(engine: str, statements: list[str], meta_tables: set[str]) -> StatementFacts:
    dialect = DIALECTS[engine]
    meta = {m.lower() for m in meta_tables}
    facts = StatementFacts()
    temp_names: set[str] = set()

    for stmt in statements:
        try:
            trees = [t for t in sqlglot.parse(stmt, read=dialect) if t is not None]
        except SqlglotError:
            if _first_word(stmt) not in _QUIET:
                facts.unparsed.append(stmt)
            continue
        expanded: list[exp.Expression] = []
        for tree in trees:
            expanded += _unwrap_executesql(tree, dialect)
        for tree in expanded:
            _classify_tree(tree, stmt, engine, meta, temp_names, facts)
    return facts


def _classify_tree(
    tree: exp.Expression,
    stmt: str,
    engine: str,
    meta: set[str],
    temp_names: set[str],
    facts: StatementFacts,
) -> None:
    if isinstance(tree, exp.Create) and tree.find(exp.TemporaryProperty):
        table = _first_table(tree.this)
        if table is not None:
            temp_names.add(table.name.lower())
        return

    if isinstance(tree, (exp.Delete, exp.Update)):
        table = _first_table(tree.this)
        if table is None or _is_temp(table, temp_names) or table.name.lower() in meta:
            return
        if tree.args.get("where") is None:
            rule = "delete-sem-where" if isinstance(tree, exp.Delete) else "update-sem-where"
            facts.findings.append(Finding(rule, _label(table), _snippet(stmt), "comando"))
        return

    if isinstance(tree, exp.TruncateTable):
        for table in tree.expressions:
            if isinstance(table, exp.Table) and not _is_temp(table, temp_names) and table.name.lower() not in meta:
                facts.findings.append(Finding("truncate", _label(table), _snippet(stmt), "comando"))
        return

    if isinstance(tree, exp.Drop) and (tree.args.get("kind") or "").upper() == "TABLE":
        for table in tree.args.get("tables") or []:
            if isinstance(table, exp.Table) and not _is_temp(table, temp_names):
                facts.dropped_tables.add(table.name.lower())
        return

    if isinstance(tree, exp.Alter):
        table = _first_table(tree.this)
        if table is None:
            return
        tname = table.name.lower()
        for action in tree.args.get("actions") or []:
            if isinstance(action, exp.RenameColumn):
                facts.column_renames[(tname, _ident(action.this))] = _ident(action.args.get("to"))
            elif isinstance(action, exp.ModifyColumn) and action.args.get("rename_from") is not None:
                new = _ident(action.this.this if isinstance(action.this, exp.ColumnDef) else action.this)
                facts.column_renames[(tname, _ident(action.args["rename_from"]))] = new
            elif isinstance(action, exp.AlterRename):
                facts.table_renames[tname] = _ident(action.this)
        return

    if isinstance(tree, exp.Command):
        if str(tree.this).upper() == "RENAME":
            rest = tree.expression
            _mysql_rename_table(str(rest.this) if isinstance(rest, exp.Literal) else str(rest or ""), facts)
            return
        if _first_word(stmt) not in _QUIET:
            facts.unparsed.append(stmt)


def _mysql_rename_table(rest: str, facts: StatementFacts) -> None:
    """RENAME TABLE a TO b[, c TO d]: o sqlglot devolve como Command; tokeniza os nomes."""
    tokens = [t.text for t in sqlglot.tokenize(rest, read="mysql")]
    if tokens and tokens[0].upper() == "TABLE":
        tokens = tokens[1:]
    pair: list[str] = []
    expect_to = False
    for tok in tokens:
        if tok == ",":
            pair, expect_to = [], False
        elif tok.upper() == "TO":
            expect_to = True
        elif tok != ".":
            if expect_to:
                if pair:
                    facts.table_renames[pair[-1].lower()] = tok.lower()
                pair, expect_to = [], False
            else:
                pair.append(tok)


# ------------------------------------------------------------------- tipos
_INT_RANK = {
    "tinyint": 1, "smallint": 2, "int2": 2, "mediumint": 3, "integer": 4, "int": 4,
    "int4": 4, "bigint": 5, "int8": 5,
}
_TEXT_RANK = {"tinytext": 1, "text": 2, "mediumtext": 3, "longtext": 4}
_VAR = {"varchar", "character varying", "nvarchar", "char", "character", "nchar", "varbinary", "binary", "bit varying"}
_TYPE = re.compile(r"^\s*([a-z][a-z ]*?)\s*(?:\(([^)]*)\))?\s*(unsigned)?\s*$")


def _parse_type(text: str) -> tuple[str, list[str], bool] | None:
    m = _TYPE.match(text.lower())
    if not m:
        return None
    args = [a.strip() for a in (m.group(2) or "").split(",") if a.strip()]
    return m.group(1), args, bool(m.group(3))


def is_widening(old: str, new: str) -> bool:
    """True so quando a mudanca de tipo comprovadamente nao perde dado."""
    a, b = _parse_type(old), _parse_type(new)
    if a is None or b is None:
        return False
    (ta, xa, ua), (tb, xb, ub) = a, b
    if ta in _INT_RANK and tb in _INT_RANK:
        return ua == ub and _INT_RANK[tb] >= _INT_RANK[ta]
    if ta in ("numeric", "decimal") and tb in ("numeric", "decimal") and len(xa) == len(xb) == 2:
        try:
            pa, sa, pb, sb = int(xa[0]), int(xa[1]), int(xb[0]), int(xb[1])
        except ValueError:
            return False
        return pb >= pa and sb >= sa and (pb - sb) >= (pa - sa)
    if ta in _VAR:
        if tb == "text" and ta in ("varchar", "character varying", "char", "character"):
            return True  # Postgres/MySQL: text comporta qualquer varchar
        if tb in _TEXT_RANK and ta in ("varchar", "char"):
            return _TEXT_RANK[tb] >= 2
        compatible = {ta, tb} <= {"varchar", "nvarchar"} or {ta, tb} <= {"char", "nchar"} or ta == tb
        if compatible:
            if not xb:
                return tb in ("character varying", "varchar")  # PG: varchar sem limite
            if xb == ["max"]:
                return True
            if not xa or xa == ["max"]:
                return False
            try:
                return int(xb[0]) >= int(xa[0])
            except ValueError:
                return False
    if ta in _TEXT_RANK and tb in _TEXT_RANK:
        return _TEXT_RANK[tb] >= _TEXT_RANK[ta]
    return False


# ----------------------------------------------------------------- catalogo
def _find_by_bare(snapshot: Snapshot, name: str) -> Table | None:
    for table in snapshot.tables.values():
        if bare(table.name) == name:
            return table
    return None


def _match_tables(before: Snapshot, after: Snapshot, facts: StatementFacts):
    """Pareia tabelas: identificador estavel quando existe; senao nome + renames do log."""
    by_id = {t.ident: t for t in after.tables.values() if t.ident}
    pairs: list[tuple[Table, Table, bool]] = []  # (antes, depois, pareada por id)
    findings: list[Finding] = []
    for a in before.tables.values():
        b = by_id.get(a.ident) if a.ident else None
        if b is not None:
            if b.name != a.name:
                findings.append(Finding("rename-table", a.name, f"{a.name} -> {b.name}", "catalogo"))
            pairs.append((a, b, True))
            continue
        renamed_to = facts.table_renames.get(bare(a.name))
        target = _find_by_bare(after, renamed_to) if renamed_to else None
        if target is not None and not a.ident:
            findings.append(Finding("rename-table", a.name, f"{a.name} -> {target.name}", "catalogo"))
            pairs.append((a, target, False))
            continue
        same_name = after.tables.get(a.name)
        recreated = same_name is not None and (bool(a.ident) or bare(a.name) in facts.dropped_tables)
        if same_name is not None and recreated:
            findings.append(Finding(
                "recriacao-de-tabela", a.name, "a tabela foi removida e criada de novo", "catalogo"
            ))
            pairs.append((a, same_name, False))
        elif same_name is not None:
            pairs.append((a, same_name, False))
        else:
            findings.append(Finding("drop-table", a.name, f"{len(a.columns)} coluna(s)", "catalogo"))
    return pairs, findings


def _compare_columns(a: Table, b: Table, by_id: bool, facts: StatementFacts) -> list[Finding]:
    findings: list[Finding] = []
    after_by_id = {c.ident: c for c in b.columns.values() if c.ident} if by_id else {}
    matched: set[str] = set()
    for col in a.columns.values():
        other: Column | None = None
        if by_id and col.ident:
            other = after_by_id.get(col.ident)
        else:
            other = b.columns.get(col.name)
            if other is None:
                new_name = facts.column_renames.get((bare(a.name), col.name.lower()))
                other = next((c for c in b.columns.values() if c.name.lower() == new_name), None)
        obj = f"{a.name}.{col.name}"
        if other is None:
            findings.append(Finding("drop-column", obj, col.type, "catalogo"))
            continue
        matched.add(other.name)
        if other.name != col.name:
            findings.append(Finding("rename-column", obj, f"{col.name} -> {other.name}", "catalogo"))
        if other.type != col.type:
            rule = "alter-type-ampliacao" if is_widening(col.type, other.type) else "alter-type"
            findings.append(Finding(rule, obj, f"{col.type} -> {other.type}", "catalogo"))
        if col.nullable and not other.nullable:
            findings.append(Finding("set-not-null", obj, other.type, "catalogo"))
    for col in b.columns.values():
        if col.name in matched:
            continue
        if not col.nullable and col.default is None and not col.identity:
            findings.append(Finding("add-not-null-sem-default", f"{b.name}.{col.name}", col.type, "catalogo"))
    return findings


def diff_catalog(before: Snapshot, after: Snapshot, facts: StatementFacts) -> list[Finding]:
    pairs, findings = _match_tables(before, after, facts)
    for a, b, by_id in pairs:
        findings += _compare_columns(a, b, by_id, facts)
        old = {name for (table, name) in before.uniques if table == a.name}
        for (table, name), definition in after.uniques.items():
            if table == b.name and name not in old:
                findings.append(Finding("add-unique", f"{b.name}.{name}", definition, "catalogo"))
    return findings


# ---------------------------------------------------------------- resultado
@dataclass
class Report:
    findings: list[Finding]
    unparsed: list[str]
    statements: int

    @property
    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.level == BLOCK and not f.allowed]


def apply_allow(findings: list[Finding], allow: tuple[str, ...]) -> list[Finding]:
    """`lint.allow` no inguard.yml: padroes regra:objeto (fnmatch), revisaveis no PR."""
    return [
        replace(f, allowed=True) if any(fnmatch.fnmatchcase(f.key.lower(), p.lower()) for p in allow) else f
        for f in findings
    ]


def analyze(
    engine: str,
    before: Snapshot,
    after: Snapshot,
    base_statements: list[str],
    change_statements: list[str],
    *,
    meta_tables: set[str],
    allow: tuple[str, ...] = (),
) -> Report:
    fresh = new_statements(base_statements, change_statements)
    facts = classify_statements(engine, fresh, meta_tables)
    findings = diff_catalog(before, after, facts) + facts.findings
    unique: dict[tuple[str, str, str], Finding] = {}
    for f in findings:
        unique.setdefault((f.rule, f.obj.lower(), f.source), f)
    ordered = sorted(unique.values(), key=lambda f: ({BLOCK: 0, WARN: 1, INFO: 2}[f.level], f.rule, f.obj))
    return Report(apply_allow(ordered, allow), facts.unparsed, len(fresh))


def to_dict(report: Report, extra: list[Finding] | None = None) -> dict:
    """Relatorio estruturado (--json-report) para automacoes e para a validacao e2e."""
    findings = report.findings + (extra or [])
    return {
        "statements": report.statements,
        "blocking": len(report.blocking),
        "findings": [
            {
                "rule": f.rule, "obj": f.obj, "detail": f.detail,
                "source": f.source, "level": f.level, "allowed": f.allowed,
            }
            for f in findings
        ],
        "unparsed": list(report.unparsed),
    }


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def to_markdown(report: Report, extra: list[Finding] | None = None) -> str:
    rows = ["### inguard lint (por efeito)", ""]
    rows.append(f"Comandos novos executados pelas migracoes do PR: {report.statements}.")
    findings = report.findings + (extra or [])
    if not findings and not report.unparsed:
        rows += ["", "Nenhum efeito destrutivo ou de risco encontrado."]
        return "\n".join(rows)
    if findings:
        rows += ["", "| Nivel | Regra | Objeto | Detalhe | Fonte | Liberado |", "|---|---|---|---|---|---|"]
        for f in findings:
            rows.append(
                f"| {f.level} | {f.rule} | `{_cell(f.obj)}` | {_cell(f.detail)} | {f.source} | "
                f"{'sim' if f.allowed else 'nao'} |"
            )
    if report.unparsed:
        rows += ["", "<details><summary>Comandos nao estruturados pelo parser (nao bloqueiam)</summary>", ""]
        rows += [f"- `{_cell(_snippet(s))}`" for s in report.unparsed]
        rows += ["", "</details>"]
    if report.blocking:
        rows += [
            "",
            "Para aceitar conscientemente, registre em `lint.allow` do inguard.yml "
            "(formato `regra:objeto`, aceita `*`).",
        ]
    return "\n".join(rows)
