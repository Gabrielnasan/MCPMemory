# Changelog

Todas as alterações relevantes deste projeto serão documentadas neste arquivo.

O formato baseia-se em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [Unreleased]

### Adicionado

- **F02 (`feat/operation-log`):**
  - Domínio de operações aditivas (`src/mcpmemory/domain/operations.py`) com validação de payloads e fingerprint SHA-256 canônico para idempotência estrita.
  - Migração Alembic `0003_operation_log_schema` criando `memories`, `memory_versions`, `events`, `receipts` e `jobs` com RLS habilitado.
  - Endpoints `GET /v1/projects/{id}/status`, `POST /v1/projects/{id}/operations` (serializado com `SELECT ... FOR UPDATE`, recibo idempotente, `behind_at_submit`/`sync_required`) e `GET /v1/projects/{id}/events` (faixa `(after, until]` crescente incluindo o próprio autor).
  - Testes de integração e concorrência real com `threading.Barrier` cobrindo **T01 (servidor)**, **T02**, **T03**, paginação e isolamento RLS.
- **F01 (`feat/identity-projects`):**
  - Camada de domínio pura (`src/mcpmemory/domain/`) com papéis (`reader`, `collaborator`, `owner`), estados de usuário/projeto, validação de `slug`/`username` e geração/hash SHA-256 de tokens pessoais (`mem_pat_...`) com mascaramento em `repr`.
  - Migração Alembic `0002_identity_projects_rls` criando `users`, `personal_access_tokens`, `workspaces`, `workspace_memberships`, `project_id_registry`, `projects`, `project_memberships`, funções `SECURITY DEFINER`, triggers de imutabilidade de UUID/metadados e políticas RLS para `mem_app` (`NOBYPASSRLS`).
  - Autenticação Bearer (`app_authenticate_token`), contexto RLS transacional (`user_transaction`), endpoints `/v1/me`, `/v1/projects`, `/v1/projects/{id}` e `/v1/projects/{id}/members`.
  - CLI administrativa do servidor (`mem-server-admin bootstrap-user`, `issue-token`, `revoke-token`).
  - Comandos cliente `mem login` (exige TTY interativo ou `--token-stdin`, HTTPS obrigatório fora de loopback explícito) e `mem projects` / `mem project` (`list`, `create`).
  - Testes unitários de domínio/CLI e testes de integração em PostgreSQL 17 comprovando RLS, ausência de vazamento entre conexões do pool, imutabilidade de UUID excluído e fluxo E2E CLI → API → PostgreSQL.
- **F00 (`infra/project-foundation`, PR #1):**

- Fundação do repositório Git, licença Apache-2.0, `.gitignore`, `.gitattributes` e `.editorconfig`.
- Projeto Python 3.12+ gerenciado por `uv` (`pyproject.toml` e `uv.lock`) com `ruff`, `mypy --strict`, `pytest`, `pytest-cov`, `pip-audit` e `pre-commit`.
- Separação entre dependências leves do cliente local (`httpx`, `pydantic`, `pydantic-settings`) e extra opcional de servidor (`mcpmemory[server]`: `fastapi`, `uvicorn`, `sqlalchemy`, `psycopg[binary]`, `alembic`).
- Factory da aplicação FastAPI (`mcpmemory.server.app.create_app`) com `ServerSettings` (incluindo limites de pool `db_pool_size`/`db_max_overflow`) e endpoints `/healthz` e `/readyz`.
- Ponto de entrada inicial da CLI `mem` (`mem --version`) com teste comprovando ausência de dependências de servidor no import.
- Configuração do Alembic e migração baseline `0001_least_privilege_baseline` que valida `NOSUPERUSER`/`NOBYPASSRLS` do papel de runtime e aplica privilégios mínimos no schema `public`.
- Fixtures de teste com PostgreSQL descartável (`mem_test_*`) e proteção via `MEM_REQUIRE_POSTGRES=1`.
- Imagem Docker multi-stage não-root, `compose.yaml` com PostgreSQL 17 enxuto, migração, API, proxy reverso **Caddy HTTPS**, perfil **`backup`** (`pg_dump -Fc` + `pg_restore --list` + SHA-256 + retenção) e limites de recursos visando VPS de **1 vCPU / 1 GB RAM**.
- Workflow de CI no GitHub Actions (lint, mypy, cliente standalone, testes em Python 3.12/3.14 com PostgreSQL 17, ciclo de migrações, auditoria de dependências, validação do Caddyfile, smoke HTTPS e backup) e configuração do Dependabot.
- `spec.md` v0.4 e `AGENTS.md` atualizados incorporando cliente local nativo, servidor remoto enxuto, camada MCP + Skills nativas (Claude Code e Codex) + Hooks com os 19 subcomandos, invariante do comando `off` e remoção do painel web da v1.0.
- `ROADMAP.md`, análise técnica, ADRs `0001`–`0008` e documentação de arquitetura, API, testes e implantação remota.
