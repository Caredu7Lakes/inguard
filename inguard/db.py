"""Banco efemero em container Docker, igual para os tres motores."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable

from inguard.engines import Connection, Target, get_engine, image_for
from inguard.runner import CommandError, Runner

NETWORK = "inguard-net"
DATABASE = "inguard"
SQLCMD = "/opt/mssql-tools18/bin/sqlcmd"


def _password() -> str:
    # Atende a politica de complexidade do SQL Server (maiuscula, minuscula, digito, simbolo)
    # sem caracteres que exijam escape em URL ou shell.
    return f"Dbg_{secrets.token_hex(12)}9x"


class EphemeralDatabase:
    """Sobe um banco descartavel, espera ficar pronto e devolve um Target."""

    def __init__(
        self,
        engine: str,
        version: str | None,
        runner: Runner,
        *,
        name: str = "inguard-db",
        timeout: float = 180.0,
        sleep: Callable[[float], None] = time.sleep,
        server_args: tuple[str, ...] = (),
        image: str | None = None,
    ) -> None:
        self.spec = get_engine(engine)
        # imagem derivada da oficial (ex.: pgvector/pgvector:pg16, postgis/postgis:16-3.5)
        self.image = image or image_for(engine, version)
        self.runner = runner
        self.name = name
        self.timeout = timeout
        self.sleep = sleep
        self.server_args = tuple(server_args)  # repassados ao servidor (ex.: -c log_statement=all)
        self.password = _password()
        runner.add_secret(self.password)

    # ----------------------------------------------------------------- docker
    def _container_env(self) -> dict[str, str]:
        e = self.spec.name
        if e == "postgres":
            return {"POSTGRES_PASSWORD": self.password, "POSTGRES_DB": DATABASE}
        if e == "mysql":
            return {"MYSQL_ROOT_PASSWORD": self.password, "MYSQL_DATABASE": DATABASE}
        return {"ACCEPT_EULA": "Y", "MSSQL_SA_PASSWORD": self.password}

    @property
    def engine(self) -> str:
        return self.spec.name

    def _secret_env(self) -> dict[str, str]:
        name = {"postgres": "PGPASSWORD", "mysql": "MYSQL_PWD", "sqlserver": "SQLCMDPASSWORD"}
        return {name[self.spec.name]: self.password}

    def _exec(self, command: list[str], *, check: bool = True, capture: bool = True):
        """docker exec no container do banco; a senha vai por variavel (-e NOME), nunca no argv."""
        env = self._secret_env()
        args = ["docker", "exec"]
        for key in env:
            args += ["-e", key]
        return self.runner.run([*args, self.name, *command], env=env, check=check, capture=capture)

    def _client(self, sql: str, database: str = DATABASE) -> list[str]:
        e = self.spec.name
        user = self.spec.default_user
        if e == "postgres":
            # -h 127.0.0.1 evita o servidor temporario de init (so ouve socket unix)
            return [
                "psql", "-h", "127.0.0.1", "-U", user, "-d", database,
                "-X", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-c", sql,
            ]
        if e == "mysql":
            return ["mysql", "-h", "127.0.0.1", "-u", user, "-N", "-B", "-r", "-e", sql, database]
        return [
            SQLCMD, "-S", "localhost", "-U", user, "-d", database,
            "-C", "-b", "-I", "-y", "0", "-Q", sql,  # -I: metodos XML exigem QUOTED_IDENTIFIER ON
        ]

    def _probe_cmd(self) -> list[str]:
        if self.spec.name == "postgres":
            return ["pg_isready", "-h", "127.0.0.1", "-U", self.spec.default_user, "-d", DATABASE]
        database = DATABASE if self.spec.name == "mysql" else "master"
        return self._client("SELECT 1", database)

    def exec_sql(self, sql: str) -> str:
        """Executa SQL no banco efemero com o cliente nativo da propria imagem."""
        return self._exec(self._client(sql)).stdout

    def read_file(self, path: str) -> str:
        return self._exec(["cat", path]).stdout

    def _ensure_network(self) -> None:
        exists = self.runner.run(
            ["docker", "network", "inspect", NETWORK], check=False, capture=True
        )
        if exists.returncode != 0:
            self.runner.run(["docker", "network", "create", NETWORK])

    def _published_port(self) -> int:
        out = self.runner.run(
            ["docker", "port", self.name, f"{self.spec.internal_port}/tcp"], capture=True
        ).stdout.strip().splitlines()[0]
        return int(out.rsplit(":", 1)[1])

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + self.timeout
        while True:
            probe = self._exec(self._probe_cmd(), check=False)
            if probe.returncode == 0:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{self.spec.name} database was not ready after {self.timeout:.0f}s"
                )
            self.sleep(2)

    # ------------------------------------------------------------- ciclo de vida
    def start(self) -> Target:
        self.stop()
        self._ensure_network()
        env = self._container_env()
        env_flags = [flag for key in env for flag in ("-e", key)]  # valores pelo ambiente
        image = self.runner.ensure_image(self.image)  # referencia com digest, se houver
        self.runner.run(
            [
                "docker", "run", "-d", "--name", self.name, "--network", NETWORK,
                "-p", f"127.0.0.1::{self.spec.internal_port}",
                *env_flags, image, *self.server_args,
            ],
            env=env,
        )
        self._wait_ready()
        if self.spec.name == "sqlserver":
            self._exec(self._client(f"CREATE DATABASE [{DATABASE}]", "master"))
        host_view = Connection(
            host="127.0.0.1",
            port=self._published_port(),
            user=self.spec.default_user,
            password=self.password,
            database=DATABASE,
        )
        docker_view = Connection(
            host=self.name,
            port=self.spec.internal_port,
            user=self.spec.default_user,
            password=self.password,
            database=DATABASE,
            network=NETWORK,
        )
        return Target(self.spec.name, host_view, docker_view, ephemeral=True)

    def stop(self) -> None:
        try:
            self.runner.run(["docker", "rm", "-f", self.name], check=False, capture=True)
        except CommandError:  # pragma: no cover - check=False nunca levanta
            pass

    def __enter__(self) -> Target:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
