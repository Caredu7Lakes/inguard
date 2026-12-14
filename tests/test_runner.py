import sys

import pytest

from inguard.runner import CommandError, Result, Runner


def test_output_is_decoded_as_utf8_on_any_platform():
    code = "import sys; sys.stdout.buffer.write('a\\u00e7\\u00e3o \\u2713'.encode('utf-8'))"
    out = Runner(verbose=False).run([sys.executable, "-c", code], capture=True).stdout
    assert out == "a\u00e7\u00e3o \u2713"


def test_secret_masking():
    runner = Runner(verbose=False)
    runner.add_secret("s3nh4-forte")
    assert runner.mask("url=postgres://u:s3nh4-forte@h") == "url=postgres://u:***@h"


class ScriptedRunner(Runner):
    """Runner real (ensure_image de verdade) com respostas programadas para o docker."""

    def __init__(self, pulls, present=False):
        super().__init__(verbose=False, sleep=self._sleep)
        self.pulls = list(pulls)
        self.present = present
        self.calls = []
        self.slept = []

    def _sleep(self, seconds):
        self.slept.append(seconds)

    def run(self, args, **kwargs):
        self.calls.append(args[:2] if args[1] == "pull" else args[:3])
        if args[:3] == ["docker", "image", "inspect"]:
            return Result(0 if self.present else 1)
        code, err = self.pulls.pop(0)
        return Result(code, "", err)


_AUTH_504 = "failed to fetch oauth token: unexpected status from POST request to https://auth.docker.io/token: 504 Gateway Timeout"


def test_ensure_image_skips_pull_when_present_and_caches():
    r = ScriptedRunner([], present=True)
    r.ensure_image("postgres:15")
    r.ensure_image("postgres:15")
    assert r.calls == [["docker", "image", "inspect"]]


def test_ensure_image_retries_transient_registry_errors():
    r = ScriptedRunner([(1, _AUTH_504), (1, _AUTH_504.replace("504 Gateway Timeout", "500 Internal Server Error")), (0, "")])
    r.ensure_image("pgvector/pgvector:0.8.0-pg15")
    assert r.calls.count(["docker", "pull"]) == 3
    assert r.slept == [5, 15]


def test_ensure_image_gives_up_after_last_attempt():
    r = ScriptedRunner([(1, _AUTH_504)] * 4)
    with pytest.raises(CommandError, match="504 Gateway Timeout"):
        r.ensure_image("postgres:15")
    assert r.calls.count(["docker", "pull"]) == 4
    assert r.slept == [5, 15, 30]


def test_ensure_image_fails_fast_on_permanent_error():
    r = ScriptedRunner([(1, "manifest for postgres:99 not found: manifest unknown")])
    with pytest.raises(CommandError, match="manifest unknown"):
        r.ensure_image("postgres:99")
    assert r.slept == []
