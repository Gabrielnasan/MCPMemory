# MCPMemory

Memória colaborativa para agentes de IA, implementando a especificação em [spec.md](spec.md) sob as regras de engenharia de [AGENTS.md](AGENTS.md).

- **Repositório:** https://github.com/Gabrielnasan/MCPMemory
- **Cliente local nativo:** Python 3.12+ e `uv`, SQLite local, MCP via `stdio`, Skills nativas e Hooks para **Claude Code** e **Codex**, sem exigir Docker, PostgreSQL ou serviços externos para uso individual.
- **Servidor remoto Linux:** Docker Engine + Docker Compose com **Caddy (HTTPS)**, **FastAPI** e **PostgreSQL 17** (RLS + menor privilégio), backups e limites de recursos visando VPS de **1 vCPU e 1 GB de RAM**.
- **Sem painel web na v1.0:** gerenciamento cotidiano diretamente no chat do agente (19 subcomandos e linguagem natural) ou pela CLI `mem`.

## Estado atual

O projeto concluiu as fases **F00** ([PR #1](https://github.com/Gabrielnasan/MCPMemory/pull/1)), **F01** ([PR #5](https://github.com/Gabrielnasan/MCPMemory/pull/5)), **F02** ([PR #6](https://github.com/Gabrielnasan/MCPMemory/pull/6)), **F03** ([PR #7](https://github.com/Gabrielnasan/MCPMemory/pull/7)), **F04** ([PR #8](https://github.com/Gabrielnasan/MCPMemory/pull/8)), **F05** ([PR #9](https://github.com/Gabrielnasan/MCPMemory/pull/9)) e **F06** ([PR #10](https://github.com/Gabrielnasan/MCPMemory/pull/10)), e encontra-se na fase **F07 — Skills nativas, Hooks e instalador assistido (Claude Code e Codex)** (`feat/agent-integrations`):

- Pacote base leve do cliente (`mcpmemory`) desacoplado do extra opcional de servidor (`mcpmemory[server]`).
- Camada de domínio pura (`src/mcpmemory/domain/`) para identidade, papéis (`reader`, `collaborator`, `owner`), projetos, tokens pessoais (`mem_pat_...` com hash SHA-256), operações (`create`/`update`/`delete`), chaves exclusivas e `source_refs`.
- Migrações Alembic `0001_least_privilege_baseline` até `0004_versioning_and_tombstones` com **Row-Level Security (RLS)**, índice único parcial para `exclusive_key` ativa e tombstones com expurgo retroativo.
- API FastAPI com `/healthz`, `/readyz`, `/v1/me`, `/v1/projects`, `/v1/projects/{id}`, `/v1/projects/{id}/members`, `/v1/projects/{id}/status`, `/v1/projects/{id}/operations`, `/v1/projects/{id}/memories/{memory_id}` e `/v1/projects/{id}/events`.
- Cliente local SQLite nativo (`mem`, esquema `v3` com migração automática), busca textual/símbolo local sem IA, servidor MCP local via `stdio` (`mem mcp`, 14 ferramentas seguras), Skills nativas e Hooks determinísticos para Claude Code e Codex (`mem init --install-agents/--uninstall/--detect`, `mem hook`), leitura Git somente leitura, `check`, `offline`, `off` (sem contornar proteção), `handoff`, `diff`, `resolve`, `delete`, `share`, `pull` e `sync`.
- Stack remota Docker Compose (`db`, `migrate`, `api`, `caddy` HTTPS e perfil `backup`) calibrada para orçamento agregado de `672m` (< 1 GB RAM), além de `compose.test.yaml` para testes com PostgreSQL descartável.
- Pipeline de CI no GitHub Actions (lint, tipos, cliente standalone, testes em Python 3.12/3.14 com PostgreSQL 17, ciclo de migrações, auditoria, validação do Caddyfile, smoke HTTPS e backup).

> **Aviso de proteção:** `mem check`, o servidor MCP local (`mem mcp`), as Skills nativas e os Hooks determinísticos (`SessionStart`, `PreToolUse`, `UserPromptSubmit`, `Stop`) estão disponíveis para Claude Code e Codex via `mem init --install-agents auto`. Em clientes sem suporte a hooks, a proteção opera em modo **somente aviso** (conforme item 4 de [AGENTS.md](AGENTS.md)).

### Uso rápido da CLI `mem`

```bash
# Modo local individual (SQLite, sem Docker ou servidor remoto)
mem init
mem save --title "Decisão inicial" --body "Contexto salvo localmente."
mem private list
mem status

# Modo equipe (servidor remoto HTTPS)
mem login --server https://memoria.exemplo.com
mem projects create leds --name "Projeto LEDS"
mem connect leds
mem save --title "Sistema de pilastras" --body "Implementei pilastras."
mem share <note_id> --preview
mem share <note_id> --confirm <codigo>
mem sync --confirm <rev>
mem history
```

Consulte [ROADMAP.md](ROADMAP.md) para o plano completo até a versão 1.0.

## Requisitos

- **Cliente local:** Python 3.12+ e [uv](https://docs.astral.sh/uv/) (não exige Docker nem PostgreSQL).
- **Desenvolvimento completo / servidor remoto:** Docker Engine e Docker Compose.

## Instalação

### Somente cliente local (sem Docker/PostgreSQL)

```bash
uv sync --frozen --no-dev
uv run --frozen --no-dev mem --version
```

### Ambiente de desenvolvimento completo (inclui extra `[server]`)

```bash
uv sync --all-groups --extra server
uv run --frozen mem --version
uv run --frozen pre-commit install
```

## Execução dos testes

### Somente testes unitários (sem PostgreSQL)

```bash
uv run --frozen pytest tests/unit
```

### Suíte completa com PostgreSQL descartável

```powershell
# PowerShell
docker compose -f compose.test.yaml up -d --wait
$env:MEM_TEST_ADMIN_DATABASE_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres"
$env:MEM_REQUIRE_POSTGRES = "1"
uv run --frozen pytest --cov --cov-report=term-missing
docker compose -f compose.test.yaml down -v
```

```bash
# Linux / macOS
docker compose -f compose.test.yaml up -d --wait
MEM_TEST_ADMIN_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres \
MEM_REQUIRE_POSTGRES=1 \
uv run --frozen pytest --cov --cov-report=term-missing
docker compose -f compose.test.yaml down -v
```

### Lint e verificação de tipos

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy
```

## Stack remota com Docker Compose e Caddy HTTPS

1. Copie `.env.example` para `.env` e ajuste as senhas.
2. Suba banco, migrações, API e proxy Caddy:

```bash
docker compose up -d --build --wait
```

3. Teste os probes via HTTPS:

```bash
curl -fsSk --resolve localhost:8443:127.0.0.1 https://localhost:8443/healthz
curl -fsSk --resolve localhost:8443:127.0.0.1 https://localhost:8443/readyz
```

4. Execute um backup validado sob demanda:

```bash
docker compose --profile backup run --rm backup
```

5. Encerre:

```bash
docker compose down
```

Consulte [docs/deployment/local-compose.md](docs/deployment/local-compose.md) para detalhes de configuração em VPS Linux.

## Documentação

- [Especificação do produto (v0.4)](spec.md)
- [Instruções para agentes](AGENTS.md)
- [Roadmap para v1.0](ROADMAP.md)
- [Visão geral da arquitetura](docs/architecture/overview.md)
- [Análise técnica da especificação e riscos](docs/architecture/spec-analysis.md)
- [ADRs (`0001`–`0008`)](docs/adr/0001-record-architecture-decisions.md)
- [Documentação da API](docs/api/README.md)
- [Estratégia de testes](docs/testing/strategy.md)
- [Implantação com Docker Compose e Caddy HTTPS](docs/deployment/local-compose.md)
- [Guia de contribuição](CONTRIBUTING.md)
- [Política de segurança](SECURITY.md)
- [Histórico de alterações](CHANGELOG.md)

## Licença

Distribuído sob a licença [Apache License 2.0](LICENSE).
