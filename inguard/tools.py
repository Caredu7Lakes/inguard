"""Garante o pacote de cada ferramenta e aplica um passo de migracao num Target."""

from __future__ import annotations

import re
import shlex
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode

from inguard.clients import mount_args, run_sql_file
from inguard.config import Step
from inguard.engines import Connection, Target
from inguard.runner import Runner

_DOWN_FILE = re.compile(r"(\.down\.sql$)|(^U\d+__.*\.sql$)", re.IGNORECASE)


class ToolError(RuntimeError):
    pass


# ------------------------------------------------------------------ renderizacao
def _jdbc(engine: str, conn: Connection, query: dict[str, str]) -> str:
    if engine == "sqlserver":
        props = {"encrypt": "true", "trustServerCertificate": "true", **query}
        tail = "".join(f";{k}={v}" for k, v in props.items())
        return f"jdbc:sqlserver://{conn.host}:{conn.port};databaseName={conn.database}{tail}"
    scheme = "postgresql" if engine == "postgres" else "mysql"
    qs = f"?{urlencode(query)}" if query else ""
    return f"jdbc:{scheme}://{conn.host}:{conn.port}/{conn.database}{qs}"


def _view(step: Step, target: Target) -> Connection:
    return target.docker_view if step.tool.runtime in ("docker", "builtin") else target.host_view


def _location(step: Step, root: Path, rel: str) -> str:
    if step.tool.runtime in ("docker", "builtin"):
        return str(PurePosixPath("/work") / PurePosixPath(Path(rel).as_posix()))
    return str((root / rel).resolve())


def render_context(step: Step, target: Target, root: Path) -> dict[str, str]:
    engine = target.engine
    conn = _view(step, target)
    query: dict[str, str] = {}
    if target.ephemeral:
        query.update(step.tool.ephemeral_query.get(engine, {}))
    query.update(conn.query)
    jdbc_query = dict(query)
    if target.ephemeral and engine == "mysql":
        # MySQL 8 com caching_sha2_password: o driver JDBC precisa buscar a chave publica
        jdbc_query.setdefault("allowPublicKeyRetrieval", "true")
    ctx: dict[str, str] = {
        **step.tool.options,
        **step.options,
        "host": conn.host,
        "port": str(conn.port),
        "user": conn.user,
        "password": conn.password,
        "user_q": quote(conn.user, safe=""),
        "password_q": quote(conn.password, safe=""),
        "database": conn.database,
        "query": f"?{urlencode(query)}" if query else "",
        "query_amp": f"&{urlencode(query)}" if query else "",
        "path": _location(step, root, step.path),
        "workdir": _location(step, root, step.workdir),
    }
    ctx["jdbc"] = _jdbc(engine, conn, jdbc_query)
    template = step.url_template or step.tool.url.get(engine)
    ctx["url"] = _fmt(template, ctx, step) if template else ""
    return ctx


def _fmt(template: str, ctx: dict[str, str], step: Step) -> str:
    try:
        return template.format_map(ctx)
    except KeyError as exc:
        raise ToolError(
            f"ferramenta '{step.tool.name}': placeholder {exc} sem valor em '{template}'"
        ) from None


def render_command(step: Step, ctx: dict[str, str]) -> list[str]:
    if "{url}" in " ".join(step.tool.command + tuple(step.tool.env.values())) and not ctx["url"]:
        raise ToolError(
            f"ferramenta '{step.tool.name}' precisa de URL e nao ha modelo para o motor; "
            "informe 'url_template' no passo"
        )
    return [_fmt(part, ctx, step) for part in (*step.tool.command, *step.args)]


def render_env(step: Step, ctx: dict[str, str], engine: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for key, value in {**step.tool.env, **step.env}.items():
        env[_fmt(key, ctx, step)] = _fmt(value, ctx, step)
    env.update(step.tool.engine_env.get(engine, {}))
    return env


# ---------------------------------------------------------------------- pacotes
def resolve_binary(runner: Runner, name: str) -> str | None:
    found = runner.which(name)
    if found:
        return found
    dotnet_tool = Path.home() / ".dotnet" / "tools" / name
    for candidate in (dotnet_tool, dotnet_tool.with_suffix(".exe")):
        if candidate.is_file():
            return str(candidate)
    return None


def ensure_package(step: Step, runner: Runner) -> str | None:
    """Traz o pacote da ferramenta. Devolve o caminho do binario (runtime host)."""
    tool = step.tool
    if tool.runtime == "docker":
        runner.ensure_image(step.image or tool.image)
        return None
    if tool.runtime == "host" and tool.binary:
        found = resolve_binary(runner, tool.binary)
        if found:
            return found
        if not tool.install:
            raise ToolError(
                f"'{tool.binary}' nao encontrado no PATH e '{tool.name}' nao tem instalacao "
                "automatica; instale-o ou use 'setup' no passo"
            )
        for cmd in tool.install:
            runner.run(list(cmd))
        found = resolve_binary(runner, tool.binary)
        if not found:
            raise ToolError(f"instalei '{tool.name}' mas '{tool.binary}' segue fora do PATH")
        return found
    return None


# ------------------------------------------------------------------------ apply
def _natural_key(name: str) -> list[object]:
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def sql_files(root: Path, rel_dir: str) -> list[str]:
    base = root / rel_dir
    if not base.is_dir():
        raise ToolError(f"diretorio de scripts nao existe: {base}")
    files = [p for p in base.rglob("*.sql") if not _DOWN_FILE.search(p.name)]
    files.sort(key=lambda p: _natural_key(p.relative_to(base).as_posix()))
    return [p.relative_to(root).as_posix() for p in files]


def unchanged_since_base(root: Path, base_root: Path | None, rel: str) -> bool:
    """True quando o arquivo existe identico na base (ja aplicado na fase A)."""
    if base_root is None:
        return False
    base_file = base_root / rel
    return base_file.is_file() and base_file.read_bytes() == (root / rel).read_bytes()


def apply_step(
    step: Step,
    target: Target,
    runner: Runner,
    root: Path,
    engine_version: str | None,
    base_root: Path | None = None,
) -> None:
    """Aplica um passo. `base_root` (fase B do lint): no sql-scripts, arquivos identicos
    aos da base ja foram aplicados na fase A e nao sao reexecutados; so os novos ou
    alterados pelo PR rodam, como num deploy incremental."""
    tool = step.tool
    host_workdir = root / step.workdir
    for cmd in step.setup:
        runner.run(shlex.split(cmd), cwd=str(host_workdir))

    if tool.runtime == "builtin":
        conn = target.docker_view
        files = sql_files(root, step.path)
        if not files:
            print(f"[inguard] nenhum .sql em {step.path}; passo ignorado")
        pending = [rel for rel in files if not unchanged_since_base(root, base_root, rel)]
        if len(pending) < len(files):
            print(f"[inguard] {len(files) - len(pending)} arquivo(s) sem mudanca desde a base: ja aplicados na fase A")
        for rel in pending:
            run_sql_file(runner, target.engine, engine_version, conn, root, rel)
        return

    binary = ensure_package(step, runner)
    ctx = render_context(step, target, root)
    command = render_command(step, ctx)
    env = render_env(step, ctx, target.engine)
    runner.add_secret(ctx["password"])

    if tool.runtime == "docker":
        conn = target.docker_view
        args = ["docker", "run", "--rm"]
        if conn.network:
            args += ["--network", conn.network]
        args += [*mount_args(root), "-w", ctx["workdir"]]
        for key in env:
            args += ["-e", key]
        args += [runner.ensure_image(step.image or tool.image), *command]  # com digest, se houver
        runner.run(args, env=env)
        return

    if binary:
        command[0] = binary
    runner.run(command, cwd=str(host_workdir), env=env)
