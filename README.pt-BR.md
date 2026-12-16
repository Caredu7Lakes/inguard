# inguard

[English](https://github.com/Caredu7Lakes/inguard/blob/main/README.md) | Portugues

Pipeline universal de banco de dados para qualquer projeto: aplica as migracoes num
banco descartavel, roda os testes, mede o efeito real das migracoes do PR (e barra o que
destroi dados ou quebra a aplicacao), detecta drift de schema em producao e pede uma
revisao consultiva por IA no pull request.

- **Motores:** PostgreSQL, MySQL, SQL Server.
- **Ferramentas de migracao (catalogo):** `sql-scripts`, `alembic`, `django`, `prisma`,
  `ef-core`, `flyway`, `liquibase`, `dbmate`, `golang-migrate`, `atlas` (recursos open
  source) e `dacpac` (sqlpackage). Qualquer outra entra por `custom_tools`, sem codigo.
- **Unico pre-requisito local:** Docker. Bancos, clientes (`psql`, `mysqldump`, `sqlcmd`)
  e as ferramentas em container vem das imagens oficiais.

## Instalacao

```
pipx install inguard
```

(ou `pip install inguard`). Requer Python 3.11+ e Docker. As versoes sao publicadas pelo
GitHub Actions com Trusted Publishing do PyPI e trazem atestados PEP 740.

## Comandos

| Comando | O que faz | Saida |
|---|---|---|
| `inguard tools` | Lista o catalogo (embutidas + customizadas) | 0 |
| `inguard images [--resolve]` | Imagens Docker que a config usa e seus digests; `--resolve` faz o pull e imprime o bloco `images:` | 0 / 1 / 3 |
| `inguard migrate` | Aplica os passos do `inguard.yml` num banco efemero | 0 / 3 |
| `inguard migrate --tool flyway --engine postgres --path sql` | Ferramenta avulsa: o inguard traz o pacote e executa | 0 / 3 |
| `inguard migrate --target-env DATABASE_URL` | Aplica num banco real | 0 / 3 |
| `inguard verify` | Banco efemero + migracoes + testes | 0 / 1 |
| `inguard lint --base origin/main [--json-report lint.json]` | Efeito das migracoes do PR, medido num banco efemero | 0 / 1 / 3 |
| `inguard drift` | Producao (`INGUARD_TARGET_URL`) vs schema das migracoes | 0 / 1 |
| `inguard review --base origin/main --lint-report lint.md` | Revisao por IA do diff das migracoes | 0 |

Codigos de saida: `0` ok, `1` achado (lint, drift, teste), `2` erro de configuracao,
`3` falha de execucao (Docker, rede, ferramenta).

## Arquitetura

```
inguard.yml -> config -> catalogo declarativo (ToolSpec) -> tools.apply_step
                                   |                             |
                                   |            +----------------+--------------+
                                   v            v                v              v
                           custom_tools     runtime docker   runtime host   builtin
                                            (imagem oficial) (binario +     (cliente do
                                                              instalador)    motor)
EphemeralDatabase -> Target (visao host + visao container na rede inguard-net)
drift: dump_schema -> normalize -> unified diff                review: endpoint OpenAI-compativel

lint (por efeito):
  git worktree da base -> fase A (migracoes da base) -> snapshot do catalogo (JSON)
  fase B (migracoes do PR) -> snapshot -> diff estrutural (ids estaveis: oid/attnum, object_id/column_id)
  log do banco (csvlog | general_log | Extended Events) -> comandos novos de B -> AST sqlglot
  Postgres: comandos novos -> Squawk (regras de lock, consultivo)
```

Decisoes tecnicas:

- **Catalogo por dados, nao por codigo.** Cada ferramenta descreve imagem/binario,
  instalador, comando e modelo de URL por motor com placeholders (`{url}`, `{jdbc}`,
  `{path}`, ...). Adicionar ferramenta = adicionar dados; cada passo ainda aceita `args` extras.
- **Duas visoes do mesmo banco.** Ferramentas em container falam com o banco efemero
  pela rede Docker (`inguard-db:5432`); ferramentas nativas usam a porta publicada em
  `127.0.0.1`. O mesmo passo roda no CI e na maquina do desenvolvedor.
- **Segredos fora da linha de comando.** Senhas vao para containers por variavel de
  ambiente (`-e NOME`, sem valor no argv) e sao mascaradas no log.
- **Extensoes do banco.** `engine_image` troca a imagem do banco efemero por uma derivada
  da oficial (ex.: `pgvector/pgvector:pg16`, `postgis/postgis:16-3.5`), mantendo variaveis,
  entrypoint e clientes; sem ela, a imagem e `postgres|mysql|mssql:<engine_version>`.
- **SQL Server com `QUOTED_IDENTIFIER ON`.** Todo `sqlcmd` roda com `-I`, como os drivers
  ODBC/JDBC das aplicacoes (o `sqlcmd` ODBC liga `OFF` por padrao); metodos XML, indices
  filtrados e indices em coluna computada exigem `ON`.
- **Drift sem dependencia paga.** `pg_dump --schema-only`, `mysqldump --no-data` e
  catalogo `sys.*` do SQL Server, normalizados (remocao de `SET`, `\restrict`,
  `AUTO_INCREMENT`, `DEFINER` e nomes autogerados `PK__...__HASH`).
- **Lint por efeito, nao por texto.** O inguard aplica a branch base (fase A) e o PR
  (fase B) no mesmo banco efemero e compara duas fontes estruturadas: (1) o catalogo
  antes/depois de B, lido como JSON gerado pelo proprio banco; (2) os comandos que o banco
  executou em B, capturados no log do motor e convertidos em AST pelo `sqlglot`.
  Vale para qualquer ferramenta (Alembic, Prisma, EF, Flyway...), porque o banco registra
  o que recebeu. Comandos que ja rodavam na base sao descontados (multiconjunto), e DML
  nas tabelas de controle de cada ferramenta (`meta_tables` no catalogo) e ignorado.
- **Rename vs drop sem adivinhar.** Postgres e SQL Server expoem identificadores estaveis
  (oid/attnum, object_id/column_id): rename mantem o id, drop+add gera outro. No MySQL o
  rename vem do log (`RENAME COLUMN`, `CHANGE`, `RENAME TABLE`).
- **Niveis e regras** (os ids usados no relatorio, no JSON e no `lint.allow`).
  `blocking`: `drop-table`, `drop-column`, `rename-table`, `rename-column`, `alter-type`
  (que nao e ampliacao), `truncate`, `delete-without-where`, `update-without-where`.
  `warning` (depende dos dados de producao): `set-not-null`, `add-not-null-without-default`,
  `add-unique`, `alter-type-widening`, `table-recreated`. Achados do Squawk sao `warning`
  com o nome `squawk:<regra>`. Aceite consciente em `lint.allow` (`regra:objeto`, com `*`).
- **Squawk no Postgres.** Os comandos capturados alimentam o Squawk (regras de lock e
  zero-downtime), inclusive para ORMs que nao geram `.sql`. Achados consultivos.
- **IA consultiva:** comenta o PR, nunca bloqueia; os portoes sao deterministicos.

## Uso num projeto

1. Crie `inguard.yml` na raiz (veja `examples/inguard.yml`).
2. Copie `examples/caller-pr.yml` e `examples/caller-drift.yml` para `.github/workflows/`.
   O input `inguard-ref` e obrigatorio e deve ser o mesmo ref do `uses:` (ex.: `v0.3.1`):
   assim o codigo instalado e o mesmo que voce fixou, nunca o `main` em movimento.
   Tag pode ser movida; para a garantia mais forte, use o SHA completo do commit da tag
   nos dois lugares (`@<sha> # v0.3.1` e `inguard-ref: <sha>`).
3. Passe os segredos explicitamente, como nos exemplos (`secrets:` so com os nomes
   declarados), e nao `secrets: inherit`, que entrega todos os segredos do repositorio
   ao workflow chamado. Segredos no repositorio do projeto:
   - Revisao por IA: `INGUARD_LLM_BASE_URL`, `INGUARD_LLM_API_KEY`, `INGUARD_LLM_MODEL`
     e, para Azure OpenAI com chave, `INGUARD_LLM_AUTH=api-key`.
   - Drift: `INGUARD_TARGET_URL` (usuario somente leitura) como segredo do repositorio,
     que funciona em qualquer plano; ou num environment, passando `environment:` no
     workflow (em repositorio privado, environments exigem GitHub Pro, Team ou Enterprise).
4. Torne os jobs `lint` e `verify` obrigatorios na protecao da branch `main`.

Os workflows do proprio inguard fixam toda Action pelo SHA completo do commit (com a
versao em comentario); o Dependabot mantem esses pins e as dependencias Python em dia,
e o `actionlint` (com `shellcheck`) valida todos os workflows no CI.

Imagens Docker sao baixadas antes do uso com ate 4 tentativas (pausas de 5, 15 e 30 s),
para que falhas passageiras do registro (ex.: 500/504 em auth.docker.io) nao derrubem o
pipeline; erros permanentes (imagem ou tag inexistente) falham na hora.

### Imagens Docker fixadas por digest

Tag e mutavel: `postgres:15` aponta para outro conteudo a cada patch publicado. Para o
CI rodar sempre os mesmos bytes, fixe toda imagem que o inguard usa (o banco efemero,
os clientes do motor como `psql`/`pg_dump` e as ferramentas em container):

```
inguard images --resolve
```

Ele faz o pull de cada imagem e imprime um bloco para colar no `inguard.yml`:

```yaml
images:
  require_digest: true
  digests:
    "postgres:15": "sha256:..."
    "flyway/flyway:10": "sha256:..."
```

A partir dai o inguard roda `repositorio@sha256:...` no lugar da tag. Com
`require_digest: true`, imagem sem digest e erro de configuracao antes de subir qualquer
container. `inguard images` (sem `--resolve`) lista cada imagem e seu pin e sai com 1
quando `require_digest` esta ligado e falta algum. Digests nao se atualizam sozinhos:
rode `--resolve` de novo para adotar versoes novas das imagens, num PR como qualquer
outra mudanca. Digest escrito direto no `engine_image` ou no `image` de um passo e usado
como esta.

Limitacoes conhecidas: DML dentro de blocos `DO`, funcoes ou procedures nao aparece no
log de comandos de nivel superior (o comando e listado como "nao estruturado", sem
bloquear); riscos que dependem de dados (ex.: SET NOT NULL) sao avisos, porque o banco
efemero esta vazio; `sql-scripts` aplica todos os arquivos num banco novo (verify e
drift); no lint, a fase B so roda os arquivos novos ou alterados pelo PR (os identicos
a base ja rodaram na fase A), entao scripts antigos nao precisam ser idempotentes; a captura no SQL Server exige
2017+; CodeQL em repositorio privado exige GitHub Advanced Security; a versao do
`pg_dump` (`engine_version`) precisa ser igual ou maior que a do servidor de producao.

## Migrando do dbguard

O projeto se chamava **dbguard** ate a 0.2.x; o repositorio agora e `Caredu7Lakes/inguard`.

| Antes (dbguard) | Agora (inguard) | Ate a 0.4.0 |
|---|---|---|
| comando `dbguard` | comando `inguard` | so o novo |
| `dbguard.yml` | `inguard.yml` | `dbguard.yml` ainda e lido (com aviso) se `inguard.yml` nao existir |
| segredos `DBGUARD_TARGET_URL`, `DBGUARD_LLM_*` | `INGUARD_TARGET_URL`, `INGUARD_LLM_*` | os nomes antigos ainda valem (com aviso); o novo tem precedencia. Com `secrets:` explicito, mapeie o antigo para o nome novo: `INGUARD_TARGET_URL: ${{ secrets.DBGUARD_TARGET_URL }}` |
| `uses: Caredu7Lakes/dbguard/...` | `uses: Caredu7Lakes/inguard/...` | o GitHub Actions nao segue redirect de repo renomeado: troque ja |
| inputs `dbguard-ref` / `dbguard-repo` | `inguard-ref` / `inguard-repo` | so os novos (a partir da v0.3.0) |

### Mudou na 0.3.3: mensagens e ids de regra em ingles

Mensagens da CLI, `--help`, relatorios, o prompt da revisao por IA (padrao
`review.language: en`; para respostas em portugues, use `pt-BR`) e os nomes dos checks
dos workflows reutilizaveis agora sao em ingles. No JSON, `level` e `blocking` /
`warning` / `info` (era `bloqueia` / `aviso`) e `source` e `catalog` / `statement` /
`squawk` (era `catalogo` / `comando`). Os ids de regra que estavam em portugues mudaram;
os antigos continuam valendo no `lint.allow` ate a 0.4.0, com aviso:

| Id antigo | Id novo |
|---|---|
| `delete-sem-where` | `delete-without-where` |
| `update-sem-where` | `update-without-where` |
| `alter-type-ampliacao` | `alter-type-widening` |
| `recriacao-de-tabela` | `table-recreated` |
| `add-not-null-sem-default` | `add-not-null-without-default` |
| `nao-analisado` | `unparsed` |

A issue de drift agora se chama `inguard - schema drift`; uma issue ainda aberta com o
titulo antigo nao e atualizada, entao feche-a quando a nova aparecer.

## Desenvolvimento

```
python -m pip install -e ".[dev]"
python -m pytest -q
```

Validacao ponta a ponta (`.github/workflows/e2e.yml`): matriz Postgres, MySQL e SQL Server
x `sql-scripts` e Flyway, com Docker real. `e2e/run.py` monta um repositorio git com base e
PR (`e2e/<motor>/base.sql` e `pr.sql`), roda `inguard lint --base main --json-report` e
exige igualdade exata com `e2e/<motor>/expected.json`: um falso positivo ou negativo
reprova o build. As fixtures trazem armadilhas (texto literal com DROP, CHECK IS NOT NULL,
tabela temporaria, DELETE com WHERE) que nao podem virar achado.

```
python e2e/run.py --engine postgres --tool sql-scripts   # requer Docker
```
