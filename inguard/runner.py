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


class CommandError(RuntimeError):
    """Comando externo terminou com codigo diferente de zero."""

    def __init__(self, display: str, returncode: int, output: str = "") -> None:
        super().__init__(f"comando falhou ({returncode}): {display}\n{output}".rstrip())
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

    def ensure_image(self, image: str) -> None:
        """Garante a imagem local antes de um `docker run`, com novas tentativas no pull.

        Sem isso o `docker run` faz o pull sozinho, sem repetir, e uma falha passageira do
        registro derruba o pipeline. Cada imagem e conferida uma vez por execucao.
        """
        if image in self.images_ready:
            return
        present = self.run(["docker", "image", "inspect", image], check=False, capture=True)
        if present.returncode != 0:
            self._pull_with_retry(image)
        self.images_ready.add(image)

    def _pull_with_retry(self, image: str) -> None:
        attempts = len(self.pull_delays) + 1
        for attempt in range(1, attempts + 1):
            result = self.run(["docker", "pull", image], check=False, capture=True)
            if result.returncode == 0:
                return
            output = self.mask((result.stderr or result.stdout).strip())
            permanent = any(marker in output.lower() for marker in _PULL_PERMANENT)
            if permanent or attempt == attempts:
                raise CommandError(f"docker pull {image}", result.returncode, output)
            delay = self.pull_delays[attempt - 1]
            last = output.splitlines()[-1] if output else "sem saida"
            print(
                f"[inguard] docker pull {image} falhou (tentativa {attempt}/{attempts}); "
                f"nova tentativa em {delay:g}s: {last}",
                file=sys.stderr,
                flush=True,
            )
            self.sleep(delay)
