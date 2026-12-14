"""Compatibilidade com o nome antigo do projeto (dbguard), ate a 0.4.0.

O projeto se chamava dbguard ate a 0.2.x. A 0.3.x ainda aceita o arquivo
dbguard.yml e as variaveis DBGUARD_*, sempre com aviso no stderr; o nome novo
tem precedencia quando os dois existem. A 0.4.0 remove este modulo.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

CONFIG_NAME = "inguard.yml"
LEGACY_CONFIG_NAME = "dbguard.yml"
ENV_PREFIX = "INGUARD_"
LEGACY_ENV_PREFIX = "DBGUARD_"
REMOVAL = "0.4.0"


def _warn(old: str, new: str) -> None:
    print(f"[inguard] aviso: usando {old}; renomeie para {new} (o nome antigo sai na {REMOVAL})", file=sys.stderr)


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
