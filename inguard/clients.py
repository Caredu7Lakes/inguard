"""Clientes nativos de cada motor (psql, mysql, sqlcmd) rodando dentro da imagem do motor.

Assim o usuario nao precisa instalar cliente nenhum: so o Docker.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from inguard.engines import Connection, image_for
from inguard.runner import Result, Runner

SQLCMD = "/opt/mssql-tools18/bin/sqlcmd"


_WARNED: set[str] = set()


def mount_args(root: Path) -> list[str]:
    """Monta `root` em /work. Avisa (sem bloquear) se a pasta nao e legivel por outros usuarios.

    Imagens que rodam sem root (SQL Server = usuario mssql, Liquibase...) so leem a pasta
    montada se ela tiver o+rx; sem isso o cliente falha com mensagem obscura
    (ex.: sqlcmd "Invalid filename"). Imagens que rodam como root leem de qualquer forma.
    """
    path = str(root)
    if os.name == "posix" and path not in _WARNED:
        try:
            mode = stat.S_IMODE(Path(root).stat().st_mode)
        except OSError:
            mode = 0o755
        if mode & 0o005 != 0o005:
            _WARNED.add(path)
            print(
                f"[inguard] aviso: {path} tem permissao {oct(mode)}; imagens que rodam sem root "
                "(SQL Server, Liquibase) nao conseguem ler a pasta. Use chmod o+rx se o passo falhar.",
                file=sys.stderr,
            )
    return ["-v", f"{path}:/work"]


def _docker_prefix(conn: Connection, mount_root: Path | None) -> list[str]:
    args = ["docker", "run", "--rm", "-i"]
    if conn.network:
        args += ["--network", conn.network]
    if mount_root is not None:
        args += mount_args(mount_root)
    return args


def run_client(
    runner: Runner,
    engine: str,
    version: str | None,
    conn: Connection,
    client_args: list[str],
    *,
    mount_root: Path | None = None,
    capture: bool = False,
    entrypoint: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> Result:
    """Executa um binario cliente do motor contra `conn`, dentro da imagem do motor."""
    args = _docker_prefix(conn, mount_root)
    env = dict(extra_env or {})
    if engine == "postgres":
        env["PGPASSWORD"] = conn.password
        if "sslmode" in conn.query:
            env["PGSSLMODE"] = conn.query["sslmode"]
    elif engine == "mysql":
        env["MYSQL_PWD"] = conn.password
    else:
        env["SQLCMDPASSWORD"] = conn.password
    for key in env:
        args += ["-e", key]  # valor vem do ambiente do processo: segredo fora da linha de comando
    if entrypoint:
        args += ["--entrypoint", entrypoint]
    image = runner.ensure_image(image_for(engine, version))  # referencia com digest, se houver
    args += [image, *client_args]
    return runner.run(args, env=env, capture=capture)


def psql_args(conn: Connection, file: str) -> list[str]:
    return [
        "psql", "-v", "ON_ERROR_STOP=1", "-h", conn.host, "-p", str(conn.port),
        "-U", conn.user, "-d", conn.database, "-f", file,
    ]


def mysql_args(conn: Connection, file: str) -> list[str]:
    return [
        "mysql", "-h", conn.host, "-P", str(conn.port), "-u", conn.user,
        conn.database, "-e", f"source {file}",
    ]


def sqlcmd_args(conn: Connection, *, file: str | None = None, query: str | None = None) -> list[str]:
    args = [
        "-S", f"{conn.host},{conn.port}", "-U", conn.user,
        "-d", conn.database, "-C", "-b",
        "-I",  # QUOTED_IDENTIFIER ON, como os drivers ODBC/JDBC; o sqlcmd ODBC liga OFF por padrao
    ]
    if file:
        args += ["-i", file]
    if query:
        args += ["-h", "-1", "-W", "-s", "|", "-Q", query]
    return args


def run_sql_file(
    runner: Runner, engine: str, version: str | None, conn: Connection, root: Path, rel_file: str
) -> None:
    container_file = f"/work/{rel_file}"
    if engine == "postgres":
        run_client(runner, engine, version, conn, psql_args(conn, container_file), mount_root=root)
    elif engine == "mysql":
        run_client(runner, engine, version, conn, mysql_args(conn, container_file), mount_root=root)
    else:
        run_client(
            runner, engine, version, conn, sqlcmd_args(conn, file=container_file),
            mount_root=root, entrypoint=SQLCMD,
        )
