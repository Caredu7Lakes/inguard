"""Execucao de processos externos com mascaramento de segredos no log."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field

# Pausas entre tentativas de `docker pull` (4 tentativas no total). O registro (Docker Hub)
# tem falhas passageiras de autenticacao (500/504 em auth.docker.io) que somem em segundos.
PULL_DELAYS = (5, 15, 30)
# Falhas permanentes: repetir nao adianta, falha na hora.
_PULL_PERMANENT = ("manifest unknown", "pull access denied", "repository does not exist", "invalid reference format")


class UnpinnedImageError(ValueError):
    """Imagem sem digest com `images.require_digest: true` (erro de configuracao)."""

    def __init__(self, image: str) -> None:
        super().__init__(
            f"image without a digest: {image}. Run `inguard images --resolve` and paste the block into "
            "images.digests in inguard.yml (or turn off images.require_digest)"
        )
        self.image = image


def repository(image: str) -> str:
    """Repositorio da referencia, sem tag nem digest (ex.: localhost:5000/app:1 -> localhost:5000/app)."""
    ref = image.split("@", 1)[0]
    colon, slash = ref.rfind(":"), ref.rfind("/")
    return ref[:colon] if colon > slash else ref


class CommandError(RuntimeError):
    """Comando externo terminou com codigo diferente de zero."""

    def __init__(self, display: str, returncode: int, output: str = "") -> None:
        super().__init__(f"command failed ({returncode}): {display}\n{output}".rstrip())
        self.returncode = returncode
        self.output = output


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class Runner:
    """Executa comandos sem shell (lista de argumentos) e mascara segredos no log."""

    secrets: set[str] = field(default_factory=set)
    verbose: bool = True
    pull_delays: tuple[float, ...] = PULL_DELAYS
    sleep: Callable[[float], None] = time.sleep
    images_ready: set[str] = field(default_factory=set)
    # images.digests do inguard.yml: referencia usada pelo inguard -> sha256:<64 hex>
    image_digests: dict[str, str] = field(default_factory=dict)
    require_digest: bool = False

    def add_secret(self, value: str | None) -> None:
        if value and len(value) >= 4:
            self.secrets.add(value)

    def mask(self, text: str) -> str:
        for secret in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def which(self, program: str) -> str | None:
        return shutil.which(program)

    def run(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        check: bool = True,
        capture: bool = False,
        input_text: str | None = None,
    ) -> Result:
        display = self.mask(" ".join(args))
        if self.verbose:
            print(f"$ {display}", file=sys.stderr, flush=True)
        full_env = {**os.environ, **(env or {})}
        proc = subprocess.run(
            args,
            cwd=cwd,
            env=full_env,
            text=True,
            encoding="utf-8",  # independe da pagina de codigo do Windows (cp1252)
            errors="replace",
            input=input_text,
            capture_output=capture,
            check=False,
        )
        result = Result(proc.returncode, proc.stdout or "", proc.stderr or "")
        if check and proc.returncode != 0:
            raise CommandError(display, proc.returncode, self.mask(result.stderr or result.stdout))
        return result

    def pinned(self, image: str) -> str:
        """Referencia a usar no docker: `repositorio@sha256:...` quando ha digest.

        Tag e mutavel (o mesmo `postgres:15` muda de conteudo a cada patch); o digest nao.
        Uma referencia que ja traz digest e usada como esta.
        """
        if "@sha256:" in image:
            return image
        digest = self.image_digests.get(image)
        if digest:
            return f"{repository(image)}@{digest}"
        if self.require_digest:
            raise UnpinnedImageError(image)
        return image

    def ensure_image(self, image: str) -> str:
        """Garante a imagem local antes de um `docker run` e devolve a referencia a usar nele.

        Aplica o digest de images.digests (ver `pinned`). Faz o pull com novas tentativas:
        sem isso o `docker run` faz o pull sozinho, sem repetir, e uma falha passageira do
        registro derruba o pipeline. Cada imagem e conferida uma vez por execucao.
        """
        ref = self.pinned(image)
        if ref in self.images_ready:
            return ref
        present = self.run(["docker", "image", "inspect", ref], check=False, capture=True)
        if present.returncode != 0:
            self._pull_with_retry(ref)
        self.images_ready.add(ref)
        return ref

    def _pull_with_retry(self, image: str) -> Result:
        attempts = len(self.pull_delays) + 1
        for attempt in range(1, attempts + 1):
            result = self.run(["docker", "pull", image], check=False, capture=True)
            if result.returncode == 0:
                return result
            output = self.mask((result.stderr or result.stdout).strip())
            permanent = any(marker in output.lower() for marker in _PULL_PERMANENT)
            if permanent or attempt == attempts:
                raise CommandError(f"docker pull {image}", result.returncode, output)
            delay = self.pull_delays[attempt - 1]
            last = output.splitlines()[-1] if output else "no output"
            print(
                f"[inguard] docker pull {image} failed (attempt {attempt}/{attempts}); "
                f"retrying in {delay:g}s: {last}",
                file=sys.stderr,
                flush=True,
            )
            self.sleep(delay)
