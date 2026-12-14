"""Leitura e validacao do inguard.yml."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from inguard.catalog import ToolSpec, load_catalog
from inguard.compat import CONFIG_NAME  # noqa: F401 - reexportado para a CLI
from inguard.engines import SUPPORTED_ENGINES


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Step:
    tool: ToolSpec
    path: str
    workdir: str = "."
    setup: tuple[str, ...] = ()
    url_template: str | None = None
    image: str | None = None
    options: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    args: tuple[str, ...] = ()  # argumentos extras anexados ao comando da ferramenta


@dataclass(frozen=True)
class TestsConfig:
    command: str
    workdir: str = "."
    env_var: str = "DATABASE_URL"
    url_template: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Config:
    root: Path
    engine: str
    engine_version: str | None
    engine_image: str | None
    steps: tuple[Step, ...]
    catalog: dict[str, ToolSpec]
    tests: TestsConfig | None = None
    lint_paths: tuple[str, ...] = ()
    lint_allow: tuple[str, ...] = ()  # regra:objeto aceitos conscientemente (fnmatch)
    lint_ignore_tables: tuple[str, ...] = ()  # tabelas de controle extras
    squawk_enabled: bool = True  # so Postgres
    squawk_exclude: tuple[str, ...] = ()
    drift_ignore: tuple[str, ...] = ()
    review_language: str = "pt-BR"
    review_max_chars: int = 60000


def make_step(
    catalog: dict[str, ToolSpec], engine: str, raw: dict, *, where: str = "migrations"
) -> Step:
    tool_name = raw.get("tool")
    if not tool_name:
        raise ConfigError(f"{where}: cada passo precisa de 'tool'")
    if tool_name not in catalog:
        raise ConfigError(
            f"{where}: ferramenta '{tool_name}' desconhecida. Disponiveis: "
            + ", ".join(sorted(catalog))
            + " (ou declare em custom_tools)"
        )
    tool = catalog[tool_name]
    if engine not in tool.engines:
        raise ConfigError(
            f"{where}: '{tool_name}' nao suporta o motor '{engine}' "
            f"(suporta: {', '.join(tool.engines)})"
        )
    setup = raw.get("setup") or []
    if isinstance(setup, str):
        setup = [setup]
    return Step(
        tool=tool,
        path=str(raw.get("path") or tool.default_path),
        workdir=str(raw.get("workdir") or "."),
        setup=tuple(str(s) for s in setup),
        url_template=raw.get("url_template"),
        image=raw.get("image"),
        options={k: str(v) for k, v in (raw.get("options") or {}).items()},
        env={k: str(v) for k, v in (raw.get("env") or {}).items()},
        args=tuple(str(a) for a in raw.get("args") or ()),
    )


def parse_config(data: dict, root: Path) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("inguard.yml deve ser um mapa YAML")
    engine = data.get("engine")
    if engine not in SUPPORTED_ENGINES:
        raise ConfigError(f"'engine' deve ser um de: {', '.join(SUPPORTED_ENGINES)}")
    try:
        catalog = load_catalog(data.get("custom_tools"))
    except ValueError as exc:
        raise ConfigError(f"custom_tools: {exc}") from None

    raw_steps = data.get("migrations")
    if not raw_steps or not isinstance(raw_steps, list):
        raise ConfigError("'migrations' deve ser uma lista com ao menos um passo")
    steps = tuple(
        make_step(catalog, engine, raw, where=f"migrations[{i}]")
        for i, raw in enumerate(raw_steps)
    )

    tests = None
    if data.get("tests"):
        t = data["tests"]
        if not t.get("command"):
            raise ConfigError("tests: informe 'command'")
        tests = TestsConfig(
            command=str(t["command"]),
            workdir=str(t.get("workdir") or "."),
            env_var=str(t.get("env_var") or "DATABASE_URL"),
            url_template=t.get("url_template"),
            env={k: str(v) for k, v in (t.get("env") or {}).items()},
        )

    lint = data.get("lint") or {}
    lint_paths = tuple(lint.get("paths") or [s.path for s in steps])
    squawk = lint.get("squawk") or {}
    if not isinstance(squawk, dict):
        raise ConfigError("lint.squawk deve ser um mapa (enabled, exclude)")
    for key in ("allow", "ignore_tables"):
        if not isinstance(lint.get(key) or [], list):
            raise ConfigError(f"lint.{key} deve ser uma lista")
    drift = data.get("drift") or {}
    review = data.get("review") or {}
    version = data.get("engine_version")
    image = data.get("engine_image")
    if image is not None and (not isinstance(image, str) or not image.strip() or any(c.isspace() for c in image)):
        raise ConfigError("engine_image deve ser uma referencia de imagem Docker, ex. pgvector/pgvector:pg16")
    return Config(
        root=root,
        engine=engine,
        engine_version=str(version) if version is not None else None,
        engine_image=image,
        steps=steps,
        catalog=catalog,
        tests=tests,
        lint_paths=lint_paths,
        lint_allow=tuple(str(a) for a in lint.get("allow") or ()),
        lint_ignore_tables=tuple(str(t) for t in lint.get("ignore_tables") or ()),
        squawk_enabled=bool(squawk.get("enabled", True)),
        squawk_exclude=tuple(str(r) for r in squawk.get("exclude") or ()),
        drift_ignore=tuple(drift.get("ignore") or ()),
        review_language=str(review.get("language") or "pt-BR"),
        review_max_chars=int(review.get("max_diff_chars") or 60000),
    )


def load_config(path: str | Path = CONFIG_NAME) -> Config:
    file = Path(path).resolve()
    if not file.is_file():
        raise ConfigError(f"arquivo de configuracao nao encontrado: {file}")
    with file.open(encoding="utf-8-sig") as fh:  # tolera BOM gravado pelo PowerShell 5.1
        data = yaml.safe_load(fh) or {}
    return parse_config(data, file.parent)
