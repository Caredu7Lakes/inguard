"""Compatibilidade com o nome antigo do projeto (dbguard), ate a 0.4.0.

O projeto se chamava dbguard ate a 0.2.x. A 0.3.x ainda aceita o arquivo
dbguard.yml e as variaveis DBGUARD_*, sempre com aviso no stderr; o nome novo
tem precedencia quando os dois existem. A 0.3.3 passou os ids de regra para ingles;
os ids antigos continuam valendo em lint.allow, com aviso. A 0.4.0 remove este modulo.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

CONFIG_NAME = "inguard.yml"
LEGACY_CONFIG_NAME = "dbguard.yml"
ENV_PREFIX = "INGUARD_"
LEGACY_ENV_PREFIX = "DBGUARD_"
REMOVAL = "0.4.0"
# ids de regra do lint ate a 0.3.2 -> ids atuais (aceitos em lint.allow ate a 0.4.0)
LEGACY_RULES = {
    "delete-sem-where": "delete-without-where",
    "update-sem-where": "update-without-where",
    "alter-type-ampliacao": "alter-type-widening",
    "recriacao-de-tabela": "table-recreated",
    "add-not-null-sem-default": "add-not-null-without-default",
    "nao-analisado": "unparsed",
}


def _warn(old: str, new: str) -> None:
    print(f"[inguard] warning: using {old}; rename it to {new} (the old name is removed in {REMOVAL})", file=sys.stderr)


def resolve_config_path(explicit: str | None) -> str:
    """Caminho da config: o informado em -c; senao inguard.yml; senao dbguard.yml (legado)."""
    if explicit:
        return explicit
    if not Path(CONFIG_NAME).is_file() and Path(LEGACY_CONFIG_NAME).is_file():
        _warn(LEGACY_CONFIG_NAME, CONFIG_NAME)
        return LEGACY_CONFIG_NAME
    return CONFIG_NAME


def getenv(name: str, environ: Mapping[str, str]) -> str:
    """Valor de INGUARD_X; vazio, cai para DBGUARD_X (legado) com aviso."""
    value = environ.get(name, "")
    if value or not name.startswith(ENV_PREFIX):
        return value
    legacy = LEGACY_ENV_PREFIX + name[len(ENV_PREFIX):]
    value = environ.get(legacy, "")
    if value:
        _warn(legacy, name)
    return value


def translate_allow(patterns: Iterable[str]) -> tuple[str, ...]:
    """lint.allow com ids de regra antigos (`delete-sem-where:pedido`) passa a usar os atuais, com aviso."""
    translated = []
    for pattern in patterns:
        rule, sep, rest = pattern.partition(":")
        if rule in LEGACY_RULES:
            new = f"{LEGACY_RULES[rule]}{sep}{rest}"
            _warn(f"lint.allow '{pattern}'", f"'{new}'")
            pattern = new
        translated.append(pattern)
    return tuple(translated)
