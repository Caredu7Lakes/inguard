"""Motores de banco suportados, conexoes e parse de URL."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from urllib.parse import parse_qsl, unquote, urlsplit

SUPPORTED_ENGINES = ("postgres", "mysql", "sqlserver")


@dataclass(frozen=True)
class Connection:
    host: str
    port: int
    user: str
    password: str
    database: str
    query: dict[str, str] = field(default_factory=dict)
    network: str | None = None  # rede docker usada por ferramentas em container


@dataclass(frozen=True)
class Target:
    """Um banco visto de dois lugares: do host (CLI/ferramentas nativas) e de containers."""

    engine: str
    host_view: Connection
    docker_view: Connection
    ephemeral: bool = False


@dataclass(frozen=True)
class EngineSpec:
    name: str
    image: str
    default_version: str
    internal_port: int
    default_user: str
    url_schemes: tuple[str, ...]


ENGINES: dict[str, EngineSpec] = {
    "postgres": EngineSpec(
        "postgres", "postgres", "16", 5432, "postgres", ("postgres", "postgresql")
    ),
    "mysql": EngineSpec("mysql", "mysql", "8.4", 3306, "root", ("mysql", "mariadb")),
    "sqlserver": EngineSpec(
        "sqlserver",
        "mcr.microsoft.com/mssql/server",
        "2022-latest",
        1433,
        "sa",
        ("sqlserver", "mssql"),
    ),
}


def get_engine(name: str) -> EngineSpec:
    try:
        return ENGINES[name]
    except KeyError:
        raise ValueError(
            f"unsupported engine '{name}'; use one of: {', '.join(SUPPORTED_ENGINES)}"
        ) from None


def image_for(engine: str, version: str | None) -> str:
    spec = get_engine(engine)
    return f"{spec.image}:{version or spec.default_version}"


def engine_from_scheme(scheme: str) -> str:
    base = scheme.split("+", 1)[0].lower()
    for spec in ENGINES.values():
        if base in spec.url_schemes:
            return spec.name
    raise ValueError(f"unrecognized URL scheme '{scheme}'")


def parse_url(url: str) -> tuple[str, Connection]:
    """Converte uma URL de banco (qualquer driver SQLAlchemy/Go/Node) em Connection.

    Aceita, por exemplo: postgresql+asyncpg://u:p@h:5432/db?ssl=require,
    mysql://u:p@h/db e sqlserver://u:p@h:1433?database=db.
    """
    parts = urlsplit(url)
    if not parts.scheme or not parts.hostname:
        raise ValueError("invalid database URL: it needs a scheme, host and database")
    engine = engine_from_scheme(parts.scheme)
    spec = get_engine(engine)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    database = unquote(parts.path.lstrip("/")) or query.pop("database", "")
    if not database:
        raise ValueError("database URL without a database name (path or ?database=)")
    conn = Connection(
        host=parts.hostname,
        port=parts.port or spec.internal_port,
        user=unquote(parts.username or spec.default_user),
        password=unquote(parts.password or ""),
        database=database,
        query=query,
    )
    return engine, conn


def target_from_url(url: str) -> Target:
    engine, conn = parse_url(url)
    return Target(engine=engine, host_view=conn, docker_view=replace(conn, network=None))
