# Changelog

Todas as alterações relevantes deste projeto serão documentadas neste arquivo.

O formato baseia-se em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [Unreleased]

### Adicionado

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
