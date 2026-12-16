"""Mensagens, ajuda e relatorios do inguard sao em ingles (docstrings e comentarios ficam de fora)."""

import ast
import re
from pathlib import Path

from inguard import compat

PACKAGE = Path(__file__).resolve().parents[1] / "inguard"
# palavras portuguesas que nao existem como palavra inglesa (evita falso positivo com "no", "a", "do")
_PORTUGUESE = re.compile(
    r"\b(nao|sem|para|falhou|banco|arquivo|ferramenta|migrac\w*|efemero|achados?|aviso|bloqueia|"
    r"revisao|informe|deve|segredo|imagens?|tabela|coluna|relatorio|saida|vazi[oa]|usando|"
    r"renomeie|rode|cole|consegui|esperado|invalid[oa]|desconhecid\w|alvo|passo|comandos?|"
    r"diretorio|caminho|catalogo|linhas|tentativa|ocorrencias|verificacao|mantido|fase)\b",
    re.IGNORECASE,
)
_ALLOWED = set(compat.LEGACY_RULES)  # ids antigos aceitos em lint.allow ate a 0.4.0


def _user_facing_strings():
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                yield f"{path.name}:{node.lineno}", node.value


def test_user_facing_strings_are_english():
    found = [
        f"{where}: {text[:80]!r}"
        for where, text in _user_facing_strings()
        if text not in _ALLOWED and _PORTUGUESE.search(text)
    ]
    assert not found, "\n".join(found)


def test_the_detector_still_catches_portuguese():
    assert _PORTUGUESE.search("migracoes aplicadas no banco efemero")
    assert not _PORTUGUESE.search("no digest found in the database catalog")
