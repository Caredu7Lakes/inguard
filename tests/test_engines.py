import pytest

from inguard.engines import image_for, parse_url, target_from_url


def test_parse_asyncpg_url_keeps_query_and_decodes_password():
    engine, conn = parse_url("postgresql+asyncpg://app:p%40ss@db.neon.tech/neondb?ssl=require")
    assert engine == "postgres"
    assert (conn.host, conn.port, conn.user, conn.password, conn.database) == (
        "db.neon.tech", 5432, "app", "p@ss", "neondb",
    )
    assert conn.query == {"ssl": "require"}


def test_parse_mysql_default_port():
    engine, conn = parse_url("mysql+pymysql://root:x@localhost/shop")
    assert engine == "mysql" and conn.port == 3306 and conn.database == "shop"


def test_parse_sqlserver_database_in_query():
    engine, conn = parse_url("sqlserver://sa:Pw_1@host:1433?database=DB1&encrypt=true")
    assert engine == "sqlserver"
    assert conn.database == "DB1"
    assert conn.query == {"encrypt": "true"}


@pytest.mark.parametrize("url", ["postgres://host", "oracle://u:p@h/db", "not-a-url"])
def test_parse_invalid(url):
    with pytest.raises(ValueError):
        parse_url(url)


def test_target_from_url_has_no_docker_network():
    target = target_from_url("postgres://u:p@h:5432/db")
    assert target.docker_view.network is None
    assert target.ephemeral is False


def test_image_for_default_and_override():
    assert image_for("postgres", None) == "postgres:16"
    assert image_for("sqlserver", "2025-latest") == "mcr.microsoft.com/mssql/server:2025-latest"
