# ADR 0002 — Monólito Modular em Python e Stack Base

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O sistema precisa entregar servidor HTTP, CLI local, persistência em PostgreSQL e SQLite, adaptadores MCP/hooks e consultas de busca e grafo explícito, mantendo operação simples em uma VPS pequena ou Docker Compose local, sem dependências pagas ou infraestrutura complexa.

Além disso, [AGENTS.md](../../AGENTS.md) sugere módulos como `src/domain/`, `src/server/` e `src/client/`, o que precisa ser compatível com empacotamento Python moderno sem risco de colisão de nomes no `sys.path`.

## Alternativas consideradas

1. **Microsserviços separados (API, sync, grafo, busca, notificações):** adiciona latência de rede, complexidade operacional, filas distribuídas e dificulta a transação única no PostgreSQL exigida pela seção 3.3 de `spec.md`.
2. **FastAPI totalmente assíncrono com `asyncpg` e Typer/Click na CLI:** acrescenta complexidade no gerenciamento de transações/locks para testes determinísticos síncronos e dependências extras desnecessárias na CLI.
3. **Monólito modular em `src/mcpmemory/` com FastAPI síncrono + SQLAlchemy 2 Core + `psycopg` 3 + Alembic + `pydantic-settings` + `argparse` + `httpx` + `uv`/`hatchling`:** mantém fronteiras claras entre camadas, zero dependências desnecessárias na CLI e execução previsível de transações.

## Decisão

Adotar um monólito modular sob o pacote instalável `src/mcpmemory/` com subpacotes criados conforme a necessidade (`domain/`, `server/`, `client/`, `adapters/`, `graph/`, `retrieval/`):

- **Cliente base (`mcpmemory`):** `sqlite3` da biblioteca padrão, `httpx` para chamadas HTTP/HTTPS, `pydantic`/`pydantic-settings` e `argparse` para a CLI `mem` (sem exigir Docker, PostgreSQL, FastAPI ou SQLAlchemy).
- **Servidor remoto (`mcpmemory[server]`):** FastAPI com endpoints síncronos (executados no threadpool do Starlette; streaming SSE futuro será um endpoint assíncrono isolado), SQLAlchemy 2 Core, `psycopg[binary]` v3, Alembic e Uvicorn.
- **Empacotamento e qualidade:** `uv` com `uv.lock`, backend `hatchling`, `ruff`, `mypy --strict`, `pytest`, `pytest-cov`, `pip-audit` e `pre-commit`.

Veja também o [ADR 0007](0007-local-native-client-and-lean-remote-server.md) para a separação de dependências e o orçamento da VPS Linux (1 vCPU / 1 GB RAM).

## Consequências

- **Positivas:** instalação simples e reproduzível, código de domínio independente de framework, compartilhamento direto de regras entre API, CLI e MCP, e facilidade para testar transações PostgreSQL com `threading.Barrier`.
- **Negativas:** o layout `src/mcpmemory/...` difere levemente do exemplo literal `src/domain/` em `AGENTS.md` (diferença documentada); endpoints de streaming de longa duração (SSE em F12) exigirão atenção específica para não ocupar o threadpool síncrono.
