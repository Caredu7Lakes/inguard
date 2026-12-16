"""Catalogo declarativo das ferramentas de migracao.

Cada ferramenta e descrita por dados (nao por codigo). Uma ferramenta nova entra
de duas formas: adicionando uma entrada aqui ou declarando-a em `custom_tools`
no inguard.yml do projeto, com o mesmo formato.

`meta_tables` lista as tabelas de controle da ferramenta (ignoradas pelo lint).

Placeholders aceitos em command, env e url:
  {url} {jdbc} {host} {port} {user} {password} {user_q} {password_q}
  {database} {query} {query_amp} {path} {workdir} + qualquer chave de `options`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

RUNTIMES = ("docker", "host", "builtin")

_PG = "postgres://{user_q}:{password_q}@{host}:{port}/{database}{query}"
_PG_SQLA = "postgresql://{user_q}:{password_q}@{host}:{port}/{database}{query}"
_MY = "mysql://{user_q}:{password_q}@{host}:{port}/{database}{query}"

BUILTIN_TOOLS: dict[str, dict] = {
    "sql-scripts": {
        "description": ".sql files applied in natural order by the engine's native client.",
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "builtin",
        "default_path": "migrations",
    },
    "alembic": {
        "description": "Alembic (SQLAlchemy). Runs `alembic upgrade head` in the alembic.ini workdir.",
        "meta_tables": ["alembic_version"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "host",
        "binary": "alembic",
        "install": [["python", "-m", "pip", "install", "alembic"]],
        "command": ["alembic", "upgrade", "head"],
        "env": {"{env_var}": "{url}"},
        "url": {
            "postgres": _PG_SQLA,
            "mysql": "mysql+pymysql://{user_q}:{password_q}@{host}:{port}/{database}{query}",
            "sqlserver": (
                "mssql+pyodbc://{user_q}:{password_q}@{host}:{port}/{database}"
                "?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes{query_amp}"
            ),
        },
        "default_path": "alembic/versions",
        "options": {"env_var": "DATABASE_URL"},
    },
    "django": {
        "description": "Django. Runs `python manage.py migrate`; settings must read the URL from the variable.",
        "meta_tables": ["django_migrations"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "host",
        "binary": "python",
        "command": ["python", "manage.py", "migrate", "--noinput"],
        "env": {"{env_var}": "{url}"},
        "url": {
            "postgres": _PG_SQLA,
            "mysql": _MY,
            "sqlserver": "mssql://{user_q}:{password_q}@{host}:{port}/{database}{query}",
        },
        "default_path": ".",
        "options": {"env_var": "DATABASE_URL"},
    },
    "prisma": {
        "description": "Prisma Migrate (`prisma migrate deploy`); schema.prisma reads the URL from the variable.",
        "meta_tables": ["_prisma_migrations"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "host",
        "binary": "npx",
        "command": ["npx", "--yes", "prisma", "migrate", "deploy"],
        "env": {"{env_var}": "{url}"},
        "url": {
            "postgres": _PG_SQLA,
            "mysql": _MY,
            "sqlserver": (
                "sqlserver://{host}:{port};database={database};user={user};"
                "password={password};trustServerCertificate=true"
            ),
        },
        "default_path": "prisma/migrations",
        "options": {"env_var": "DATABASE_URL"},
    },
    "ef-core": {
        "description": "Entity Framework Core (`dotnet ef database update`).",
        "meta_tables": ["__EFMigrationsHistory"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "host",
        "binary": "dotnet-ef",
        "install": [["dotnet", "tool", "install", "--global", "dotnet-ef"]],
        "command": ["dotnet-ef", "database", "update", "--connection", "{url}"],
        "url": {
            "postgres": (
                "Host={host};Port={port};Database={database};Username={user};Password={password}"
            ),
            "mysql": "Server={host};Port={port};Database={database};User={user};Password={password}",
            "sqlserver": (
                "Server={host},{port};Database={database};User Id={user};"
                "Password={password};TrustServerCertificate=True"
            ),
        },
        "default_path": "Migrations",
    },
    "flyway": {
        "description": "Flyway (official image, JDBC drivers included).",
        "meta_tables": ["flyway_schema_history"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "docker",
        "image": "flyway/flyway:10",
        "command": [
            "-url={jdbc}", "-user={user}", "-password={password}",
            "-locations=filesystem:{path}", "migrate",
        ],
        "default_path": "sql",
    },
    "liquibase": {
        "description": "Liquibase 4.x (drivers included; MySQL driver installed at runtime).",
        "meta_tables": ["databasechangelog", "databasechangeloglock"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "docker",
        "image": "liquibase/liquibase:4.33",
        "command": [
            "--url={jdbc}", "--username={user}", "--password={password}",
            "--search-path={path}", "--changelog-file={changelog}", "update",
        ],
        "engine_env": {"mysql": {"INSTALL_MYSQL": "true"}},
        "default_path": "db/changelog",
        "options": {"changelog": "changelog.xml"},
    },
    "dbmate": {
        "description": "dbmate (plain SQL with migrate:up/down blocks).",
        "meta_tables": ["schema_migrations"],
        "engines": ["postgres", "mysql"],
        "runtime": "docker",
        "image": "ghcr.io/amacneil/dbmate:2",
        "command": ["--url", "{url}", "--migrations-dir", "{path}", "--no-dump-schema", "up"],
        "url": {"postgres": _PG, "mysql": _MY},
        "ephemeral_query": {"postgres": {"sslmode": "disable"}},
        "default_path": "db/migrations",
    },
    "golang-migrate": {
        "description": "golang-migrate (pares NNN_nome.up.sql / .down.sql).",
        "meta_tables": ["schema_migrations"],
        "engines": ["postgres", "mysql", "sqlserver"],
        "runtime": "docker",
        "image": "migrate/migrate:v4.17.1",
        "command": ["-path", "{path}", "-database", "{url}", "up"],
        "url": {
            "postgres": _PG,
            "mysql": "mysql://{user_q}:{password_q}@tcp({host}:{port})/{database}{query}",
            "sqlserver": "sqlserver://{user_q}:{password_q}@{host}:{port}?database={database}{query_amp}",
        },
        "ephemeral_query": {"postgres": {"sslmode": "disable"}},
        "default_path": "migrations",
    },
    "atlas": {
        "description": "Atlas Community Edition (Apache 2.0): migrate apply on Postgres and MySQL.",
        "meta_tables": ["atlas_schema_revisions"],
        "engines": ["postgres", "mysql"],
        "runtime": "docker",
        # Community Edition: build Apache 2.0 do repositorio publico. A imagem padrao
        # (sem sufixo -community) e distribuida sob a licenca comercial da Ariga.
        "image": "arigaio/atlas:1.4.4-community",
        "command": ["migrate", "apply", "--dir", "file://{path}", "--url", "{url}"],
        "url": {"postgres": _PG, "mysql": _MY},
        "ephemeral_query": {"postgres": {"sslmode": "disable"}},
        "default_path": "migrations",
    },
    "dacpac": {
        "description": "SQL Database Project: publishes the .dacpac with sqlpackage.",
        "meta_tables": ["__RefactorLog"],
        "engines": ["sqlserver"],
        "runtime": "host",
        "binary": "sqlpackage",
        "install": [["dotnet", "tool", "install", "--global", "microsoft.sqlpackage"]],
        "command": [
            "sqlpackage", "/Action:Publish", "/SourceFile:{path}",
            "/TargetConnectionString:{url}", "/p:BlockOnPossibleDataLoss=true",
        ],
        "url": {
            "sqlserver": (
                "Server={host},{port};Database={database};User ID={user};"
                "Password={password};Encrypt=True;TrustServerCertificate=True"
            ),
        },
        "default_path": "bin/Release/Project.dacpac",
    },
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    engines: tuple[str, ...]
    runtime: str
    command: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    url: dict[str, str] = field(default_factory=dict)
    image: str | None = None
    binary: str | None = None
    install: tuple[tuple[str, ...], ...] = ()
    engine_env: dict[str, dict[str, str]] = field(default_factory=dict)
    ephemeral_query: dict[str, dict[str, str]] = field(default_factory=dict)
    default_path: str = "."
    options: dict[str, str] = field(default_factory=dict)
    # tabelas de controle da propria ferramenta (historico de versoes, locks):
    # o lint ignora DML nelas, ex.: golang-migrate faz TRUNCATE em schema_migrations
    meta_tables: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, name: str, data: dict) -> ToolSpec:
        runtime = data.get("runtime")
        if runtime not in RUNTIMES:
            raise ValueError(f"tool '{name}': runtime must be one of {RUNTIMES}")
        if runtime == "docker" and not data.get("image"):
            raise ValueError(f"tool '{name}': the docker runtime requires 'image'")
        if runtime != "builtin" and not data.get("command"):
            raise ValueError(f"tool '{name}': 'command' is required")
        engines = tuple(data.get("engines") or ())
        if not engines:
            raise ValueError(f"tool '{name}': 'engines' is required")
        return cls(
            name=name,
            description=data.get("description", ""),
            engines=engines,
            runtime=runtime,
            command=tuple(data.get("command") or ()),
            env=dict(data.get("env") or {}),
            url=dict(data.get("url") or {}),
            image=data.get("image"),
            binary=data.get("binary"),
            install=tuple(tuple(c) for c in data.get("install") or ()),
            engine_env={k: dict(v) for k, v in (data.get("engine_env") or {}).items()},
            ephemeral_query={k: dict(v) for k, v in (data.get("ephemeral_query") or {}).items()},
            default_path=data.get("default_path", "."),
            options={k: str(v) for k, v in (data.get("options") or {}).items()},
            meta_tables=tuple(str(t) for t in data.get("meta_tables") or ()),
        )


def load_catalog(custom: dict[str, dict] | None = None) -> dict[str, ToolSpec]:
    """Catalogo final: embutidas + customizadas (customizada sobrescreve embutida)."""
    merged = {**BUILTIN_TOOLS, **(custom or {})}
    return {name: ToolSpec.from_dict(name, data) for name, data in merged.items()}
