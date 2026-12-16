import json

import pytest

from inguard.runner import Result, Runner
from inguard.squawk import SquawkError, build_input, parse_output, run_squawk, squawk_binary


def test_build_input_maps_lines_and_skips_meta_tables():
    content, starts, kept = build_input(
        ["CREATE TABLE a (\n id int\n);", "UPDATE alembic_version SET v = 'x'", "DROP TABLE b"],
        {"alembic_version"},
    )
    assert kept == ["CREATE TABLE a (\n id int\n);", "DROP TABLE b"]
    assert starts == [0, 4]
    assert content.splitlines()[4] == "DROP TABLE b;"


def test_parse_output_groups_by_rule_and_points_to_statement():
    kept = ["CREATE TABLE a (id int);", "ALTER TABLE a DROP COLUMN x;"]
    out = json.dumps(
        [
            {"line": 2, "rule_name": "ban-drop-column", "message": "dropping", "help": None},
            {"line": 0, "rule_name": "prefer-bigint-over-int", "message": "m", "help": "h"},
            {"line": 2, "rule_name": "prefer-robust-stmts", "message": "r", "help": None},
            {"line": 0, "rule_name": "prefer-robust-stmts", "message": "r", "help": None},
        ]
    )
    findings = {f.rule: f for f in parse_output(out, [0, 2], kept)}
    assert set(findings) == {"squawk:ban-drop-column", "squawk:prefer-bigint-over-int", "squawk:prefer-robust-stmts"}
    assert "ALTER TABLE a DROP COLUMN x" in findings["squawk:ban-drop-column"].detail
    assert "occurrences: 2" in findings["squawk:prefer-robust-stmts"].detail
    assert all(f.level == "warning" and f.source == "squawk" for f in findings.values())


def test_parse_output_rejects_non_json():
    with pytest.raises(SquawkError):
        parse_output("panic", [], [])


class StubRunner(Runner):
    def __init__(self, result):
        super().__init__(verbose=False)
        self.result = result
        self.args = None

    def run(self, args, **kwargs):
        self.args = args
        return self.result


def test_run_squawk_builds_command():
    runner = StubRunner(Result(1, "[]", ""))
    out = run_squawk(
        runner, ["DROP TABLE a"], meta_tables=set(), exclude=("prefer-robust-stmts",),
        pg_version="16", binary="squawk",
    )
    assert out == []
    assert runner.args[:3] == ["squawk", "--reporter", "json"]
    assert "--exclude=prefer-robust-stmts" in runner.args and "--pg-version=16.0" in runner.args


def test_run_squawk_skips_when_nothing_to_check():
    runner = StubRunner(Result(0, "[]", ""))
    assert run_squawk(runner, ["DELETE FROM alembic_version"], meta_tables={"alembic_version"}, binary="squawk") == []
    assert runner.args is None


def test_run_squawk_crash_is_error():
    with pytest.raises(SquawkError):
        run_squawk(StubRunner(Result(2, "", "boom")), ["DROP TABLE a"], meta_tables=set(), binary="squawk")


def _has_squawk() -> bool:
    try:
        squawk_binary()
    except SquawkError:
        return False
    return True


@pytest.mark.skipif(not _has_squawk(), reason="squawk-cli nao instalado")
def test_real_squawk_binary_finds_drop_column():
    findings = run_squawk(
        Runner(verbose=False), ["ALTER TABLE cliente DROP COLUMN legado"], meta_tables=set(),
        binary=squawk_binary(),
    )
    assert any(f.rule == "squawk:ban-drop-column" for f in findings)
