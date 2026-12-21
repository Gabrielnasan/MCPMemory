# Changelog

Todas as alterações relevantes deste projeto serão documentadas neste arquivo.

O formato baseia-se em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [Unreleased]

### Adicionado

- Fundação do repositório Git, licença Apache-2.0 provisória, `.gitignore`, `.gitattributes` e `.editorconfig`.
- Projeto Python 3.12+ gerenciado por `uv` (`pyproject.toml` e `uv.lock`) com `ruff`, `mypy --strict`, `pytest`, `pytest-cov`, `pip-audit` e `pre-commit`.
- Factory da aplicação FastAPI (`mcpmemory.server.app.create_app`) com configurações tipadas (`ServerSettings`) e endpoints `/healthz` e `/readyz`.
- Ponto de entrada inicial da CLI `mem` (`mem --version`).
- Configuração do Alembic e migração baseline `0001_least_privilege_baseline` que valida `NOSUPERUSER`/`NOBYPASSRLS` do papel de runtime e aplica privilégios mínimos no schema `public`.
- Fixtures de teste com PostgreSQL descartável (`mem_test_*`) e proteção via `MEM_REQUIRE_POSTGRES=1`.
- Imagem Docker multi-stage não-root, `compose.yaml` (banco, migração e API), `compose.test.yaml` e `.env.example`.
- Workflow de CI no GitHub Actions (lint, mypy, testes em Python 3.12/3.14 com PostgreSQL 17, ciclo de migrações, auditoria de dependências e validação Docker) e configuração do Dependabot.
- `ROADMAP.md`, análise técnica de `spec.md`, ADRs `0001`–`0006` e documentação de arquitetura, API, testes e implantação local.
