from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from inguard.runner import CommandError, Result, Runner


@dataclass
class Call:
    args: list[str]
    cwd: str | None
    env: dict[str, str]


@dataclass
class FakeRunner(Runner):
    """Runner que nao executa nada: registra chamadas e devolve respostas programadas."""

    calls: list[Call] = field(default_factory=list)
    responses: list[tuple[Callable[[list[str]], bool], Result]] = field(default_factory=list)
    binaries: dict[str, str] = field(default_factory=dict)
    images: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.verbose = False

    def ensure_image(self, image: str) -> str:
        # o pull com novas tentativas e testado em test_runner.py; aqui so registra
        if image not in self.images:  # o Runner real confere cada imagem uma vez por execucao
            self.images.append(image)
        return self.pinned(image)

    def on(self, predicate: Callable[[list[str]], bool], result: Result) -> None:
        self.responses.append((predicate, result))

    def which(self, program: str) -> str | None:
        return self.binaries.get(program)

    def run(self, args, *, cwd=None, env=None, check=True, capture=False, input_text=None):
        self.calls.append(Call(list(args), cwd, dict(env or {})))
        result = Result(0, "", "")
        for predicate, res in self.responses:
            if predicate(list(args)):
                result = res
                break
        if check and result.returncode != 0:
            raise CommandError(" ".join(args), result.returncode, result.stderr)
        return result


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()
