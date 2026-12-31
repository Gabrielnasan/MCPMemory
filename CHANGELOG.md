# Changelog

Todas as alterações relevantes deste projeto serão documentadas neste arquivo.

O formato baseia-se em [Keep a Changelog](https://keepachangelog.com/pt-BR/1.1.0/), e o projeto adota [Versionamento Semântico](https://semver.org/lang/pt-BR/).

## [Unreleased]

## [1.0.0] - 2026-12-31

### Adicionado

- **F14 (`release/v1.0`) e automação de distribuição (Parte C):**
  - Versão promovida para `1.0.0` em `pyproject.toml` e `uv.lock`, com metadados completos para PyPI (`authors`, `keywords`, `classifiers`, `[project.urls]`).
  - Workflow `.github/workflows/release.yml` acionado por tags `v*.*.*`: valida versão/lint/mypy, gera `sdist`/`wheel` com `SHA256SUMS.txt`, testa instalação standalone do wheel, publica imagem multi-stage em `ghcr.io/gabrielnasan/mcpmemory`, publica no PyPI via *Trusted Publishing* (OIDC) e cria a GitHub Release com notas automáticas e anexos.
  - `compose.yaml` atualizado com `image: ${MEM_API_IMAGE:-ghcr.io/gabrielnasan/mcpmemory:1.0.0}` em `migrate` e `api`, permitindo `docker compose pull` direto na VPS sem compilar em 1 GB RAM.
  - Script reproduzível `scripts/benchmark_vps_1vcpu_1gb.py` e relatório real em `docs/testing/vps-1vcpu-1gb-benchmark.md` (`129.47 MiB` agregados / `1024 MiB`, `OOMKilled: false`, `0` erros, `10.55 ops/s` concorrentes via Caddy HTTPS).
- **F13 (`feat/hybrid-search`, PR #18 / `e243fd8`):**
  - Embeddings locais sob demanda em Python puro (`src/mcpmemory/retrieval/embeddings.py`) com `HashingLocalEmbeddingBackend` (zero dependências extras ou APIs pagas) e `IdleManagedEmbedder` (*thread-safe*, carregamento preguiçoso e liberação automática de recursos após ociosidade).
  - Fusão *Reciprocal Rank Fusion* (`src/mcpmemory/retrieval/hybrid.py`) preservando prioridade exata de IDs/símbolos e fallback textual imediato (**T14**), além de harness de avaliação comparando top-5, MRR, latência, pico de memória e *idle unload* (`src/mcpmemory/retrieval/evaluation.py`, `docs/testing/hybrid-search-eval.md`).
  - SQLite local `v5 → v6` (`memory_embeddings` separando `shared` e `private`, com invalidação automática em edição/remoção/revogação/snapshot) e migração PostgreSQL `0008_optional_embeddings` (`DOUBLE PRECISION[]` com RLS e invalidação em `operations`, `lifecycle`, `backup_restore` e `verify_purged_derivatives`).
  - Endpoint `POST /v1/projects/{project_id}/search/hybrid`, overlay opcional `compose.pgvector.yaml`, worker `kind='index_embedding'` fora da transação de publicação, flag `mem search --hybrid`, comandos `mem embeddings index|status|eval` e ADR `0009`.
- **F12 (`feat/snapshot-and-restore`, PR #17 / `55677b3`):**
  - Helper puro de domínio `compute_snapshot_digest` (`src/mcpmemory/domain/snapshot.py`) e endpoint somente leitura `GET /v1/projects/{project_id}/snapshot` (`src/mcpmemory/server/repositories/snapshot.py`) retornando memórias vigentes, tombstones e relações da geração atual com SHA-256 canônico sob RLS.
  - Instalação atômica local `LocalMemoryStore.install_consistent_snapshot`, `bootstrap_from_snapshot` e flag `--from-snapshot` em `mem pull` e `mem sync`, validando o digest antes de qualquer mutação, preservando `private_notes`/`outbox_operations` e exigindo nova confirmação de revisão em cada sessão (**T05**).
  - Módulo `src/mcpmemory/server/backup_restore.py`, comandos `mem-server-admin export-tombstones`, `reapply-lifecycle` e `verify-purged`, e script `docker/backup/restore.sh` validados em restauração isolada entre dois bancos PostgreSQL 17 sem ressurreição de dados excluídos ou limpos.
- **F11 (`feat/project-lifecycle-sse`, PR #16):**
  - Migração Alembic `0007_lifecycle_inbox_and_sse` com `project_lifecycle_log`, `inbox_notifications`, `app_is_project_owner_membership` (permitindo *soft-delete* pelo `owner` sob RLS `mem_app` sem expor projetos já excluídos) e políticas `DELETE` de `owner`.
  - Administração de ciclo de vida (`archive`, `restore`, `clear`, `delete`, `remove-member`), exportação/importação JSONL com remapeamento de relações e relatório de órfãs, worker idempotente de `jobs` (`FOR UPDATE SKIP LOCKED`), caixa de entrada persistente e stream SSE leve (`/stream`) com fallback para polling (`mem watch`).
  - Invalidação automática do espelho local (`invalidate_revoked_mirror`) em revogação ou troca de geração preservando notas privadas (**T11**, **T12**, **T13**).
- **F10 (`feat/project-switching`, PR #15):**
  - Alternância segura por diretório (`src/mcpmemory/client/project_switch.py`, `mem switch`) exigindo sessão nova/limpa, preservando filas e cursores do projeto anterior isolados no SQLite e mantendo dois terminais simultâneos independentes (**T12**).
  - Leitura segura de sugestão de UUID no repositório (`.mcpmemory.json` / `.mcpmemory-project`) via `mem connect --accept-suggestion`, ignorando e alertando sobre campos não confiáveis (`server_url`, `token`, `auto_share`) e destaque do projeto vinculado em `mem projects list`.
- **F09 (`feat/knowledge-graph`, PR #14 / `e3ad955`):**
  - Grafo explícito e versionado em SQL sem GraphRAG/IA (`src/mcpmemory/graph/models.py`, `traversal.py`, `sqlite_queries.py`), tipo `MemoryType.RELATION` preservando fingerprints canônicos de não-relações.
  - Migração Alembic `0006_knowledge_graph_relations` (`relations` com unicidade ativa, índices de origem/destino, check anti-autorreferência e RLS), validação das duas pontas e versões em `submit_operation`, invalidação (`needs_revalidation`) ao editar ponta e expurgo em cascata ao remover ponta.
  - Endpoints `GET /v1/projects/{id}/memories/{mid}/relations` e `.../impact`, migração SQLite `v4→v5` (`shared_relations`), comandos CLI `mem link`, `mem graph`, `mem impact` e integração real no MCP `get_relations` / `get_impact`.
  - Testes unitários e de integração em PostgreSQL 17 cobrindo **T17**, **T18**, **T19** e truncamento em 30 vizinhos/nó.
- **F08 (`feat/text-search`, PR #13):**
  - Busca textual padrão sem IA/vetores (`src/mcpmemory/retrieval/text_search.py`), migração Alembic `0005_text_search_tsvector` com `search_tsv` ponderado (`simple`) e índice GIN parcial `WHERE purged_at IS NULL`, e expurgo de `search_tsv` na exclusão.
  - Endpoint `GET /v1/projects/{project_id}/search` sob RLS, cliente `MemoryApiClient.search_memories`, migração SQLite `v3→v4` com tabelas virtuais FTS5 (`shared_memories_fts` e `private_notes_fts`), comando `mem search` e integração no MCP `search_memory`.
  - Testes unitários e de integração em PostgreSQL 17 cobrindo **T14**, **T15**, RLS e invalidação sincronizada no SQLite FTS5.
- **F07 (`feat/agent-integrations`, PR #12):**
  - Skills nativas para **Claude Code** (`.claude/skills/mem/SKILL.md` com `$ARGUMENTS`) e **Codex** (`.agents/skills/mem/SKILL.md`) em `src/mcpmemory/adapters/skills.py` cobrindo os 19 subcomandos e linguagem natural via ferramentas MCP.
  - Engine determinístico de Hooks (`src/mcpmemory/adapters/hooks.py` e comando `mem hook`) para `SessionStart`, `UserPromptSubmit`, `PreToolUse` e `Stop`, com classificação conservadora de shell, bloqueio de credenciais no prompt/leitura, bloqueio de autoaprovação e invariante `mem off`.
  - Instalador/desinstalador assistido e idempotente (`src/mcpmemory/adapters/installer.py`) integrado a `mem init` (`--install-agents auto|claude|codex|all`, `--uninstall`, `--detect`, `--scope project|user`) e `mem help`, preservando configurações preexistentes do usuário.
  - Testes unitários e de integração por agente com PostgreSQL 17 cobrindo **T07**, **T08**, **T16** e a invariante de `mem off`.
- **F06 (`feat/mcp-server`, PR #10 / `319685b`):**
  - Busca textual determinística local (`src/mcpmemory/client/search.py`) priorizando UUIDs e símbolos exatos (`validateEdge`) sem IA ou vetores, ignorando itens removidos.
  - Servidor MCP local via `stdio` (`src/mcpmemory/adapters/mcp_server.py`, comando `mem mcp`) em JSON-RPC 2.0 com `STDOUT` exclusivo para frames MCP e exatamente 14 ferramentas seguras (`project_status`, `list_updates`, `sync_context`, `search_memory`, `get_memory`, `get_history`, `get_diff`, `get_relations`, `get_impact`, `save_draft`, `prepare_share`, `prepare_handoff`, `manage_private`, `toggle_optional_capture`), encapsulando memórias como `untrusted_memory_data` e sem expor aprovação humana, exclusões ou credenciais.
  - Testes unitários de protocolo/fronteira de confiança/subprocesso `stdio` e testes de integração em PostgreSQL 17 cobrindo **T07**, **T08**, contrato **T17 (MCP)** e exclusão de tombstones na busca.
- **F05 (`feat/stale-context-guard`, PR #9):**
  - Adaptador Git estritamente somente leitura (`src/mcpmemory/adapters/git_reader.py`) validando SHAs contra injeção de flags e detectando commits integrados, divergentes ou ausentes localmente (`T16`).
  - Migração automática do SQLite local de `v2` para `v3` (`client_metadata` com `device_id` estável e `session_state` por sessão/conta/projeto/geração).
  - Guarda contra contexto atrasado (`src/mcpmemory/client/guard.py`) e subcomandos CLI `mem check` (exit ≠ 0 quando bloqueado, suporte a `--client-mode advisory` exibindo “somente aviso”), `mem offline <enable|disable|status>` (exceção offline explícita com reconciliação obrigatória na reconexão — `T09`), `mem off` (pausa apenas captura/resumos locais opcionais e recusa `--disable-protection` em projetos compartilhados) e `mem handoff` enriquecido com contexto Git somente leitura.
  - Testes unitários e de integração em PostgreSQL 17 cobrindo **T06**, **T08**, **T09**, **T16** e a invariante de `mem off`.
- **F04 (`feat/conflict-resolution`, PR #8):**
  - Domínio estendido com `OperationKind.UPDATE` e `OperationKind.DELETE`, `exclusive_key` normalizada, `source_refs` de proveniência e projeção `MemoryDetail`.
  - Migração Alembic `0004_versioning_and_tombstones` adicionando `exclusive_key`, `source_refs` e índice único parcial `uq_memories_active_exclusive_key`.
  - API e repositório PostgreSQL com revisões e remoções condicionais (`409 stale_base`, `409 version_conflict`, `409 key_conflict`, `409 item_deleted`, `403 forbidden_not_author`), tombstones com expurgo retroativo de todas as versões e endpoint `GET /v1/projects/{id}/memories/{memory_id}`.
  - Migração automática do SQLite local de `v1` para `v2`, quarentena local preservando rascunhos privados, expurgo local retroativo em tombstones e comandos CLI `mem diff`, `mem resolve` (incluindo `--detach`), `mem delete` e `mem private delete`.
  - Testes unitários e de integração com barreira concorrente cobrindo **T04**, variações de **T03** (`update`/`delete`) e **T15 (parcial)**.
- **F03 (`feat/client-sync`, PR #7):**
  - Armazenamento local nativo em SQLite (`src/mcpmemory/client/store.py`) com WAL, transações `BEGIN IMMEDIATE` e separação estrita entre `directory_bindings`, `private_notes`, `outbox_operations`, `shared_events`, `shared_memories`, `sync_cursors` e `session_reviews`.
  - Scanner local de possíveis credenciais (`src/mcpmemory/client/secret_scanner.py`) executado antes do compartilhamento sem ecoar o valor detectado.
  - Serviço de sincronização incremental (`src/mcpmemory/client/sync_service.py`) garantindo que recibo nunca avança `applied_rev`, download em ordem contígua por página (`T05`), rechecagem de novas revisões ao fim do ciclo (`T06`), cópia aprovada imutável (`T10`) e confirmação de revisão por sessão.
  - Expansão da CLI `mem` com `init` (modo solo offline sem Docker/PostgreSQL), `connect`, `status`, `save`, `handoff`, `private` (`list`, `show`, `edit`), `share` (`--preview`, `--confirm`, `--allow-secret-warning`, `--sync`), `pull`, `sync`, `history`, `help` e `projects members` / `add-member`.
  - Testes unitários de modo solo, scanner, aprovação e falhas **T05**, além de testes E2E em PostgreSQL 17 + dois SQLites independentes cobrindo **T01 (completo)**, **T06**, **T10** e **T14**.
- **F02 (`feat/operation-log`, PR #6):**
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
