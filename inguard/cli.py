"""Linha de comando do inguard."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from inguard import __version__, compat, effects, snapshot, trace
from inguard.catalog import ToolSpec, load_catalog
from inguard.config import CONFIG_NAME, Config, ConfigError, Step, load_config, make_step
from inguard.db import EphemeralDatabase
from inguard.drift import diff_schemas, dump_schema, normalize
from inguard.drift import to_markdown as drift_markdown
from inguard.engines import Target, target_from_url
from inguard.images import ResolveError, digests_block, images_for, missing_digests, resolve_digest
from inguard.review import review_diff
from inguard.runner import CommandError, Runner
from inguard.squawk import SquawkError, run_squawk
from inguard.tools import ToolError, apply_step, render_context

EXIT_OK, EXIT_FINDINGS, EXIT_ERROR, EXIT_FAILED = 0, 1, 2, 3

_TEST_URLS = {
    "postgres": "postgresql://{user_q}:{password_q}@{host}:{port}/{database}{query}",
    "mysql": "mysql://{user_q}:{password_q}@{host}:{port}/{database}{query}",
    "sqlserver": "mssql://{user_q}:{password_q}@{host}:{port}/{database}{query}",
}


# ------------------------------------------------------------------- utilidades
def _write_report(path: str | None, content: str) -> None:
    print(content)
    if path:
        Path(path).write_text(content + "\n", encoding="utf-8")


def _target_from_env(var: str, runner: Runner) -> Target:
    url = compat.getenv(var, os.environ)
    if not url:
        raise ConfigError(f"environment variable {var} is empty: set it to the target database URL")
    target = target_from_url(url)
    runner.add_secret(target.host_view.password)
    return target


def _git_lines(runner: Runner, root: Path, args: list[str]) -> str:
    return runner.run(["git", *args], cwd=str(root), capture=True).stdout


@contextmanager
def _base_tree(runner: Runner, root: Path, base: str | None) -> Iterator[Path | None]:
    """Checkout descartavel (git worktree) da ref base; devolve o equivalente de `root` nele."""
    if not base:
        yield None
        return
    top = Path(_git_lines(runner, root, ["rev-parse", "--show-toplevel"]).strip()).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="inguard-base-"))
    tree = tmp / "tree"
    runner.run(["git", "worktree", "add", "--detach", str(tree), base], cwd=str(root), capture=True)
    try:
        yield tree / root.resolve().relative_to(top)
    finally:
        runner.run(
            ["git", "worktree", "remove", "--force", str(tree)], cwd=str(root), check=False, capture=True
        )
        shutil.rmtree(tmp, ignore_errors=True)


def _meta_tables(cfg: Config) -> set[str]:
    names = {t for step in cfg.steps for t in step.tool.meta_tables}
    return {n.lower() for n in names | set(cfg.lint_ignore_tables)}


def _pg_version(engine_version: str | None) -> str | None:
    match = re.match(r"(\d+(?:\.\d+)?)", engine_version or "")
    return match.group(1) if match else None


def _apply_all(
    cfg: Config, target: Target, runner: Runner, steps: tuple[Step, ...], base_root: Path | None = None
) -> None:
    for i, step in enumerate(steps, 1):
        print(f"[inguard] step {i}/{len(steps)}: {step.tool.name} ({step.path})", file=sys.stderr)
        apply_step(step, target, runner, cfg.root, cfg.engine_version, base_root=base_root)


def _run_tests(cfg: Config, target: Target, runner: Runner) -> None:
    tests = cfg.tests
    if tests is None:
        return
    pseudo = Step(
        tool=ToolSpec(
            name="tests", description="", engines=(cfg.engine,), runtime="host",
            command=("tests",), url={cfg.engine: tests.url_template or _TEST_URLS[cfg.engine]},
        ),
        path=".",
        workdir=tests.workdir,
    )
    ctx = render_context(pseudo, target, cfg.root)
    env = {**tests.env, tests.env_var: ctx["url"]}
    runner.run(shlex.split(tests.command), cwd=str(cfg.root / tests.workdir), env=env)


# --------------------------------------------------------------------- comandos
def cmd_tools(args: argparse.Namespace, runner: Runner) -> int:
    catalog = load_config(args.config).catalog if Path(args.config).is_file() else load_catalog()
    for name, spec in sorted(catalog.items()):
        print(f"{name:16} {spec.runtime:8} {','.join(spec.engines):28} {spec.description}")
    return EXIT_OK


def _use_image_pins(cfg: Config, runner: Runner) -> Config:
    """Aplica images.digests ao Runner; com require_digest, falha antes de subir qualquer container."""
    runner.image_digests = dict(cfg.image_digests)
    runner.require_digest = cfg.require_digest
    missing = missing_digests(cfg) if cfg.require_digest else []
    if missing:
        raise ConfigError(
            "images.require_digest: images without a digest: " + ", ".join(missing)
            + ". Run `inguard images --resolve` and paste the block into images.digests"
        )
    return cfg


def cmd_images(args: argparse.Namespace, runner: Runner) -> int:
    cfg = load_config(args.config)
    if not args.resolve:
        for image in images_for(cfg):
            pin = image.split("@", 1)[1] if "@sha256:" in image else cfg.image_digests.get(image, "(no digest)")
            print(f"{image}  {pin}")
        return EXIT_FINDINGS if cfg.require_digest and missing_digests(cfg) else EXIT_OK
    resolved = {
        image: resolve_digest(runner, image) for image in images_for(cfg) if "@sha256:" not in image
    }
    print(digests_block(resolved), end="")
    return EXIT_OK


def _adhoc_config(args: argparse.Namespace) -> Config:
    base = load_config(args.config) if Path(args.config).is_file() else None
    engine = args.engine or (base.engine if base else None)
    if not engine:
        raise ConfigError("no inguard.yml: pass --engine")
    catalog = base.catalog if base else load_catalog()
    step = make_step(
        catalog, engine,
        {"tool": args.tool, "path": args.path, "workdir": args.workdir},
        where="--tool",
    )
    root = base.root if base else Path.cwd().resolve()
    version = args.engine_version or (base.engine_version if base else None)
    return Config(
        root=root, engine=engine, engine_version=version, engine_image=None,
        steps=(step,), catalog=catalog,
        image_digests=base.image_digests if base else {},
        require_digest=base.require_digest if base else False,
    )


def cmd_migrate(args: argparse.Namespace, runner: Runner) -> int:
    cfg = _use_image_pins(_adhoc_config(args) if args.tool else load_config(args.config), runner)
    if args.target_env:
        target = _target_from_env(args.target_env, runner)
        if target.engine != cfg.engine:
            raise ConfigError(f"the target is {target.engine}, but the config uses {cfg.engine}")
        _apply_all(cfg, target, runner, cfg.steps)
        return EXIT_OK
    db = EphemeralDatabase(cfg.engine, cfg.engine_version, runner, image=cfg.engine_image)
    target = db.start()
    try:
        _apply_all(cfg, target, runner, cfg.steps)
        print("[inguard] migrations applied to the ephemeral database successfully", file=sys.stderr)
    finally:
        if args.keep:
            print(f"[inguard] database kept running: {target.host_view.host}:{target.host_view.port}", file=sys.stderr)
        else:
            db.stop()
    return EXIT_OK


def cmd_verify(args: argparse.Namespace, runner: Runner) -> int:
    cfg = _use_image_pins(load_config(args.config), runner)
    db = EphemeralDatabase(cfg.engine, cfg.engine_version, runner, image=cfg.engine_image)
    target = db.start()
    try:
        _apply_all(cfg, target, runner, cfg.steps)
        _run_tests(cfg, target, runner)
    except CommandError as exc:
        print(f"[inguard] verification failed: {exc}", file=sys.stderr)
        return EXIT_FINDINGS
    finally:
        if not args.keep:
            db.stop()
    print("[inguard] verification complete: migrations and tests ok", file=sys.stderr)
    return EXIT_OK


def cmd_lint(args: argparse.Namespace, runner: Runner) -> int:
    """Aplica a base (fase A) e o PR (fase B) num banco efemero e analisa o efeito da fase B."""
    cfg = _use_image_pins(load_config(args.config), runner)
    meta = _meta_tables(cfg)
    nonce = secrets.token_hex(8)
    with _base_tree(runner, cfg.root, args.base) as base_root:
        db = EphemeralDatabase(
            cfg.engine, cfg.engine_version, runner,
            server_args=trace.SERVER_ARGS[cfg.engine], image=cfg.engine_image,
        )
        target = db.start()
        try:
            trace.prepare(db)
            db.exec_sql(trace.marker(nonce, "begin-a"))
            if base_root is not None:
                steps_a = tuple(
                    s for s in cfg.steps
                    if (base_root / s.path).exists() and (base_root / s.workdir).is_dir()
                )
                print("[inguard] phase A: base state", file=sys.stderr)
                _apply_all(replace(cfg, root=base_root), target, runner, steps_a)
            db.exec_sql(trace.marker(nonce, "end-a"))
            before = snapshot.take(db)
            db.exec_sql(trace.marker(nonce, "begin-b"))
            print("[inguard] phase B: PR migrations", file=sys.stderr)
            _apply_all(cfg, target, runner, cfg.steps, base_root=base_root)
            db.exec_sql(trace.marker(nonce, "end-b"))
            after = snapshot.take(db)
            windows = trace.collect(db, nonce)
        finally:
            if args.keep:
                print(f"[inguard] database kept running: {target.host_view.host}:{target.host_view.port}", file=sys.stderr)
            else:
                db.stop()

    report = effects.analyze(
        cfg.engine, before, after, windows.base, windows.change,
        meta_tables=meta, allow=cfg.lint_allow,
    )
    extra: list[effects.Finding] = []
    if cfg.engine == "postgres" and cfg.squawk_enabled:
        extra = run_squawk(
            runner,
            effects.new_statements(windows.base, windows.change),
            meta_tables=meta,
            exclude=cfg.squawk_exclude,
            pg_version=_pg_version(cfg.engine_version),
        )
    _write_report(args.report, effects.to_markdown(report, extra))
    if args.json_report:
        Path(args.json_report).write_text(
            json.dumps(effects.to_dict(report, extra), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return EXIT_FINDINGS if report.blocking else EXIT_OK


def cmd_drift(args: argparse.Namespace, runner: Runner) -> int:
    cfg = _use_image_pins(load_config(args.config), runner)
    target = _target_from_env(args.target_env, runner)
    if target.engine != cfg.engine:
        raise ConfigError(f"the target is {target.engine}, but the config uses {cfg.engine}")
    db = EphemeralDatabase(cfg.engine, cfg.engine_version, runner, image=cfg.engine_image)
    baseline = db.start()
    try:
        _apply_all(cfg, baseline, runner, cfg.steps)
        expected = normalize(
            cfg.engine, dump_schema(runner, cfg.engine, cfg.engine_version, baseline.docker_view),
            cfg.drift_ignore,
        )
    finally:
        db.stop()
    actual = normalize(
        cfg.engine, dump_schema(runner, cfg.engine, cfg.engine_version, target.docker_view),
        cfg.drift_ignore,
    )
    label = f"{target.host_view.host}/{target.host_view.database}"
    diff = diff_schemas(expected, actual, label)
    _write_report(args.report, drift_markdown(diff, label))
    return EXIT_FINDINGS if diff else EXIT_OK


def cmd_review(args: argparse.Namespace, runner: Runner) -> int:
    cfg = load_config(args.config)
    diff = _git_lines(runner, cfg.root, ["diff", f"{args.base}...HEAD", "--", *cfg.lint_paths])
    if args.lint_report and Path(args.lint_report).is_file():
        lint_md = Path(args.lint_report).read_text(encoding="utf-8")
    else:
        lint_md = "(no lint report provided)"
    content = review_diff(
        diff, lint_md, language=cfg.review_language, max_chars=cfg.review_max_chars
    )
    _write_report(args.report, content)
    return EXIT_OK


# ------------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="inguard", description="Database migration guardrails for CI.")
    p.add_argument("--version", action="version", version=f"inguard {__version__}")
    p.add_argument(
        "-c", "--config", default=None,
        help=f"config path (default: {CONFIG_NAME}; dbguard.yml is accepted until {compat.REMOVAL})",
    )
    p.add_argument("-q", "--quiet", action="store_true", help="do not echo the commands being run")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("tools", help="list the available migration tools").set_defaults(func=cmd_tools)

    im = sub.add_parser("images", help="Docker images used by the config and their digests")
    im.add_argument(
        "--resolve", action="store_true",
        help="pull each image and print the images: block with the current digests",
    )
    im.set_defaults(func=cmd_images)

    m = sub.add_parser("migrate", help="apply migrations (to an ephemeral database by default)")
    m.add_argument("--target-env", help="environment variable with the URL of the real database to migrate")
    m.add_argument("--tool", help="run a single tool ad hoc, without the steps in inguard.yml")
    m.add_argument("--path", help="migrations directory/file for the ad-hoc tool")
    m.add_argument("--workdir", default=".", help="working directory for the ad-hoc tool")
    m.add_argument("--engine", choices=["postgres", "mysql", "sqlserver"])
    m.add_argument("--engine-version", help="engine image tag (e.g. 16, 8.4, 2022-latest)")
    m.add_argument("--keep", action="store_true", help="keep the ephemeral database running")
    m.set_defaults(func=cmd_migrate)

    v = sub.add_parser("verify", help="ephemeral database + migrations + tests")
    v.add_argument("--keep", action="store_true")
    v.set_defaults(func=cmd_verify)

    lt = sub.add_parser("lint", help="effect of the PR's migrations, measured on an ephemeral database")
    lt.add_argument(
        "--base", help="git ref of the current state (e.g. origin/main); without it, starts from an empty database"
    )
    lt.add_argument("--report", help="write the Markdown report to this file")
    lt.add_argument("--json-report", help="write the structured (JSON) report to this file")
    lt.add_argument("--keep", action="store_true", help="keep the ephemeral database running")
    lt.set_defaults(func=cmd_lint)

    d = sub.add_parser("drift", help="compare the real database with the schema the migrations produce")
    d.add_argument("--target-env", default="INGUARD_TARGET_URL")
    d.add_argument("--report")
    d.set_defaults(func=cmd_drift)

    r = sub.add_parser("review", help="advisory AI review of the migrations")
    r.add_argument("--base", required=True)
    r.add_argument("--lint-report", help="`inguard lint` report, given to the AI as context")
    r.add_argument("--report")
    r.set_defaults(func=cmd_review)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.config = compat.resolve_config_path(args.config)
    runner = Runner(verbose=not args.quiet)
    try:
        return args.func(args, runner)
    except (ConfigError, ToolError, ValueError, TimeoutError) as exc:
        print(f"[inguard] error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except (CommandError, trace.TraceError, snapshot.SnapshotError, SquawkError, ResolveError) as exc:
        print(f"[inguard] {exc}", file=sys.stderr)
        return EXIT_FAILED
