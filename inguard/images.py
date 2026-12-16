"""Imagens Docker que o inguard usa para uma config, e o digest de cada uma.

Tag e mutavel: `postgres:15` aponta para outro conteudo a cada patch publicado. Fixar
por digest (images.digests no inguard.yml) faz o CI rodar sempre os mesmos bytes; o
`inguard images --resolve` busca os digests atuais para colar na config.
"""

from __future__ import annotations

import json
import re

from inguard.config import Config
from inguard.engines import image_for
from inguard.runner import Runner, repository

_PULL_DIGEST = re.compile(r"^Digest:\s*(sha256:[0-9a-f]{64})\s*$", re.MULTILINE)
_DOCKER_HUB = ("docker.io/library/", "docker.io/", "index.docker.io/library/", "index.docker.io/", "library/")


class ResolveError(RuntimeError):
    """Nao foi possivel descobrir o digest de uma imagem."""


def images_for(cfg: Config) -> list[str]:
    """Imagens que os comandos podem baixar, na ordem de uso, sem repeticao.

    Banco efemero (engine_image ou a oficial), clientes nativos do motor (psql, pg_dump,
    mysqldump, sqlcmd: usados contra o banco efemero e contra o alvo real no drift/migrate)
    e as ferramentas de migracao com runtime docker.
    """
    found: list[str] = []
    official = image_for(cfg.engine, cfg.engine_version)
    candidates = [cfg.engine_image or official, official]
    candidates += [step.image or step.tool.image for step in cfg.steps if step.tool.runtime == "docker"]
    for image in candidates:
        if image and image not in found:
            found.append(image)
    return found


def missing_digests(cfg: Config) -> list[str]:
    return [i for i in images_for(cfg) if "@sha256:" not in i and i not in cfg.image_digests]


def _normalize(repo: str) -> str:
    for prefix in _DOCKER_HUB:
        if repo.startswith(prefix):
            return repo[len(prefix):]
    return repo


def resolve_digest(runner: Runner, image: str) -> str:
    """Faz o pull da tag (com novas tentativas) e devolve o digest que o registro entregou.

    O `docker pull` imprime `Digest: sha256:...` do que baixou (o indice multi-arquitetura,
    valido em qualquer maquina). Sem essa linha, usa o RepoDigests da imagem, desde que
    haja um unico digest para o repositorio.
    """
    pulled = runner._pull_with_retry(image)
    found = _PULL_DIGEST.findall(f"{pulled.stdout}\n{pulled.stderr}")
    if found:
        return found[-1]
    out = runner.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image], capture=True
    ).stdout.strip()
    repo = _normalize(repository(image))
    digests = {
        entry.split("@", 1)[1]
        for entry in (json.loads(out or "null") or [])
        if "@" in entry and _normalize(entry.split("@", 1)[0]) == repo
    }
    if len(digests) != 1:
        raise ResolveError(f"{image}: could not determine a single digest (RepoDigests: {out or 'empty'})")
    return digests.pop()


def digests_block(digests: dict[str, str], require_digest: bool = True) -> str:
    """Bloco YAML pronto para o inguard.yml."""
    lines = ["images:", f"  require_digest: {'true' if require_digest else 'false'}", "  digests:"]
    lines += [f'    "{image}": "{digest}"' for image, digest in digests.items()]
    return "\n".join(lines) + "\n"
