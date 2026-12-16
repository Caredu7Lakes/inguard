"""Revisao por IA das migracoes do PR (consultiva: comenta, nao bloqueia).

Qualquer endpoint compativel com a API de chat da OpenAI serve (OpenAI, Azure
OpenAI v1, servidores locais). Configuracao por variaveis de ambiente:
  INGUARD_LLM_BASE_URL  ex.: https://api.openai.com/v1
  INGUARD_LLM_API_KEY
  INGUARD_LLM_MODEL
  INGUARD_LLM_AUTH      bearer (padrao) ou api-key (Azure com chave)
The old DBGUARD_LLM_* names still work until 0.4.0 (with a warning).
"""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable

from inguard.compat import getenv

SYSTEM_PROMPT = """You review database migrations in a pull request.
Assess only the diff you receive and answer in {language}, in short Markdown, covering:
1. Data loss risk (DROP, TRUNCATE, type changes, DELETE).
2. Operational risk: long locks, rewriting a large table, an index created without
   online/concurrent mode, a NOT NULL column without DEFAULT on a table with data.
3. Compatibility with the running version of the application (expand/contract).
4. Gaps: FK without an index, missing rollback/down, secrets or broad GRANTs.
Cite the file and the excerpt. If there is no problem, say so in one line.
Do not invent anything that is not in the diff."""

PostFn = Callable[[str, dict[str, str], bytes], dict]


def _post(url: str, headers: dict[str, str], body: bytes) -> dict:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 - URL vem da config
        return json.loads(resp.read().decode("utf-8"))


def llm_settings(environ: dict[str, str] | None = None) -> dict[str, str] | None:
    env = os.environ if environ is None else environ
    base = getenv("INGUARD_LLM_BASE_URL", env).rstrip("/")
    key = getenv("INGUARD_LLM_API_KEY", env)
    model = getenv("INGUARD_LLM_MODEL", env)
    if not (base and key and model):
        return None
    return {"base": base, "key": key, "model": model, "auth": getenv("INGUARD_LLM_AUTH", env) or "bearer"}


def review_diff(
    diff: str,
    lint_markdown: str,
    *,
    language: str = "pt-BR",
    max_chars: int = 60000,
    environ: dict[str, str] | None = None,
    post: PostFn = _post,
) -> str:
    settings = llm_settings(environ)
    if settings is None:
        return "### inguard review\nAI review disabled (set INGUARD_LLM_BASE_URL, _API_KEY and _MODEL)."
    if not diff.strip():
        return "### inguard review\nNo migrations changed in this PR."
    truncated = diff[:max_chars]
    note = "\n\n[diff truncated]" if len(diff) > max_chars else ""
    headers = {"Content-Type": "application/json"}
    if settings["auth"] == "api-key":
        headers["api-key"] = settings["key"]
    else:
        headers["Authorization"] = f"Bearer {settings['key']}"
    payload = {
        "model": settings["model"],
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT.format(language=language)},
            {
                "role": "user",
                "content": f"Deterministic lint findings:\n{lint_markdown}\n\nDiff:\n{truncated}{note}",
            },
        ],
    }
    data = post(f"{settings['base']}/chat/completions", headers, json.dumps(payload).encode("utf-8"))
    try:
        content = data["choices"][0]["message"]["content"].strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        raise RuntimeError(f"unexpected response from the AI endpoint: {str(data)[:300]}") from None
    return f"### inguard review (IA, consultiva)\n{content}"
