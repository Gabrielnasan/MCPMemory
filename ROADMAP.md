# Roadmap — MCPMemory v1.0

Este documento organiza todas as funcionalidades necessárias para entregar a versão **1.0** do sistema especificado em [spec.md](spec.md), respeitando as regras de [AGENTS.md](AGENTS.md), ordenadas por dependências técnicas e prioridade.

- **Repositório oficial:** https://github.com/Gabrielnasan/MCPMemory
- **Licença:** Apache-2.0
- **Cenários de aceitação:** `T01`–`T19` conforme seção 8 de [spec.md](spec.md)
- **Decisões de escopo v1.0:** cliente local nativo (Python + `uv` + SQLite + MCP `stdio` + Skills/Hooks para Claude Code e Codex), servidor remoto Linux (Docker Compose + Caddy HTTPS + FastAPI + PostgreSQL visando VPS de **1 vCPU e 1 GB de RAM**), embeddings locais sob demanda com liberação automática de ociosidade e **sem painel web**.

## Visão geral

| ID | Funcionalidade | Prioridade | Dependências | Cenários / Validação | Status | Branch / PR |
|---|---|---|---|---|---|---|
| F00 | Fundação técnica, separação cliente/servidor e stack Caddy HTTPS | P0 | — | Ciclo Alembic, isolamento do cliente base, smoke HTTPS + backup | Concluído | `infra/project-foundation` ([PR #1](https://github.com/Gabrielnasan/MCPMemory/pull/1)) |
| F01 | Identidade, projetos, papéis e RLS | P0 | F00 | Authz, RLS com `mem_app` (`NOBYPASSRLS`), `login` seguro e `projects` | Concluído | `feat/identity-projects` ([PR #5](https://github.com/Gabrielnasan/MCPMemory/pull/5)) |
| F02 | Log de operações aditivas e paginação | P0 | F01 | T01 (servidor), T02, T03 | Concluído | `feat/operation-log` ([PR #6](https://github.com/Gabrielnasan/MCPMemory/pull/6)) |
| F03 | Cliente SQLite, CLI base e sincronização incremental | P0 | F02 | T01 (E2E), T05, T06, T10 | Concluído | `feat/client-sync` ([PR #7](https://github.com/Gabrielnasan/MCPMemory/pull/7)) |
| F04 | Versionamento, revisões, remoções e conflitos | P1 | F03 | T04, T03 (variações), T15 (parcial) | Concluído | `feat/conflict-resolution` ([PR #8](https://github.com/Gabrielnasan/MCPMemory/pull/8)) |
| F05 | Proteção contra contexto atrasado, sessões e modo offline | P1 | F03 | T06, T08, T09, T16 | Concluído | `feat/stale-context-guard` ([PR #9](https://github.com/Gabrielnasan/MCPMemory/pull/9)) |
| F06 | Servidor MCP local (`stdio`) e subcomandos unificados | P1 | F05 (integra F08/F09) | Contratos MCP, T07, T08, T17 (MCP) | Concluído | `feat/mcp-server` ([PR #10](https://github.com/Gabrielnasan/MCPMemory/pull/10)) |
| F07 | Skills nativas, Hooks e instalador (Claude Code e Codex) | P1 | F06 | T07, T16, testes de integração por agente, invariante `off` | Em revisão | `feat/agent-integrations` ([PR #12](https://github.com/Gabrielnasan/MCPMemory/pull/12)) |
| F08 | Busca textual padrão (PostgreSQL + SQLite FTS5) | P1 | F04 | T14, T15 | Em revisão | `feat/text-search` ([PR #13](https://github.com/Gabrielnasan/MCPMemory/pull/13)) |
| F09 | Grafo explícito de conhecimento e análise de impacto | P1 | F04 | T17, T18, T19 | Concluído | `feat/knowledge-graph` ([PR #14](https://github.com/Gabrielnasan/MCPMemory/pull/14)) |
| F10 | Alternância segura entre projetos (`switch`, `connect`) | P1 | F05 | T12 (troca) | Em revisão | `feat/project-switching` ([PR #15](https://github.com/Gabrielnasan/MCPMemory/pull/15)) |
| F11 | Ciclo de vida, revogação, exportação e notificações SSE | P1 | F09, F10 | T11, T12, T13 | Em revisão | `feat/project-lifecycle-sse` |
| F12 | Recuperação por fotografia consistente e restore testado | P2 | F09, F11 | T05 (variações), restore isolado de backup | Pendente | `feat/snapshot-and-restore` |
| F13 | Busca híbrida opcional (embeddings locais + *idle unload* + RRF) | P2 | F08 | T14 (vetor ausente), liberação de memória, benchmark | Pendente | `feat/hybrid-search` |
| F14 | Benchmark VPS 1 vCPU / 1 GB RAM, endurecimento e release v1.0 | P1 (final) | F00–F12 (F13 opcional) | T01–T19, testes por agente, carga 1 vCPU / 1 GB RAM | Pendente | `release/v1.0` |

---

## Fase 0 — Fundação técnica

### F00 — Fundação técnica, separação cliente/servidor e stack Caddy HTTPS

- **Identificador único:** `F00`
- **Descrição:** Monólito modular em `src/mcpmemory/` com separação entre pacote base leve do cliente (`httpx`, `pydantic`, `pydantic-settings`) e extra opcional `[server]` (`fastapi`, `uvicorn`, `sqlalchemy`, `psycopg[binary]`, `alembic`); factory FastAPI com `/healthz`, `/readyz` e pool SQLAlchemy configurável; ponto de entrada inicial `mem`; migração Alembic baseline de menor privilégio; Dockerfile multi-stage não-root; `compose.yaml` com `db` (PostgreSQL 17 enxuto), `migrate`, `api`, `caddy` (HTTPS automático) e perfil `backup` com limites de recursos visando VPS de **1 vCPU / 1 GB RAM** (`672m` agregado concorrente); CI no GitHub Actions validando cliente isolado, lint, tipos, testes com PostgreSQL 17 em Python 3.12 e 3.14, ciclo de migrações, auditoria, Caddyfile, smoke HTTPS e backup; documentação, `spec.md` v0.4, `AGENTS.md` e ADRs `0001`–`0008`.
- **Dependências:** Nenhuma.
- **Critérios de aceitação:**
  - `mem` instala e executa em ambiente sem `--extra server` sem carregar `fastapi`, `sqlalchemy`, `psycopg` ou `alembic`.
  - `ruff check`, `ruff format --check`, `mypy --strict`, `pip-audit` e hooks `pre-commit` passam sem erros.
  - Migração `0001_least_privilege_baseline` valida `NOSUPERUSER` e `NOBYPASSRLS`, revoga `CREATE` de `PUBLIC` e passa no ciclo `upgrade` → `downgrade` → `upgrade`.
  - Stack `compose.yaml` sobe `db` → `migrate` → `api` → `caddy` e responde `200 {"status":"ok"}` via **HTTPS** em `/healthz` e `/readyz`; serviço `backup` gera dump validado por `pg_restore --list` com `.sha256`.
  - Todos os checks obrigatórios da CI passam no GitHub Actions.
- **Testes necessários:** Testes unitários de configuração (incluindo limites de pool), probes `/healthz` e `/readyz`, CLI e isolamento de imports; testes de integração em PostgreSQL descartável para migrações, privilégios e `/readyz`; smoke HTTPS e backup no Compose.
- **Status de implementação:** Concluído (merged via Squash and Merge em `ca7d6b1`).
- **Branch / PR:** `infra/project-foundation` / [PR #1](https://github.com/Gabrielnasan/MCPMemory/pull/1).

---

## Fase 1 — Fatia vertical (demonstração do cenário T01: 40 → 41 → 42)

### F01 — Identidade, espaços de trabalho, projetos, papéis e RLS

- **Identificador único:** `F01`
- **Descrição:** Modelagem e persistência de usuários, espaços de trabalho, projetos (`uuid`, estado, `generation`, `head_rev`), associações (`reader`, `collaborator`, `owner`), tokens de acesso pessoal com hash SHA-256, autenticação na API, políticas RLS no PostgreSQL vinculadas à transação (`SET LOCAL app.user_id`), CLI administrativa de bootstrap do servidor e comandos `mem login` (nunca trafegando token pelo prompt do LLM) e `mem projects` / `mem project create`.
- **Dependências:** `F00`.
- **Critérios de aceitação:**
  - Autor sempre derivado do token autenticado, nunca do corpo da requisição.
  - Leitores não publicam; apenas proprietários executam ações administrativas.
  - Políticas RLS bloqueiam leitura/escrita cruzada mesmo em consultas diretas com `mem_app` (`NOBYPASSRLS`).
  - UUID de projeto nunca é reutilizado; tokens em texto puro nunca são persistidos ou logados.
- **Testes necessários:** Testes unitários de papéis/permissões; testes de integração PostgreSQL validando RLS com `mem_app`; contratos HTTP de `GET/POST /v1/projects` e rejeição de tokens inválidos/revogados.
- **Status de implementação:** Concluído (merged em `f2d97e0`).
- **Branch / PR:** `feat/identity-projects` / [PR #5](https://github.com/Gabrielnasan/MCPMemory/pull/5).

### F02 — Log de operações aditivas e paginação ordenada

- **Identificador único:** `F02`
- **Descrição:** Tabelas `memories`, `memory_versions`, `events`, `receipts` e `jobs`; endpoint `POST /v1/projects/{id}/operations` para criação aditiva (`kind="create"`) serializada por projeto com `SELECT ... FOR UPDATE`, incremento transacional `rev = head + 1`, idempotência por `(project_id, generation, actor, operation_id)` com impressão canônica do corpo, recusa de `base_rev > head`, `409 idempotency_mismatch` e `409 item_exists`; endpoints `GET /v1/projects/{id}/status` e `GET /v1/projects/{id}/events?generation=&after=&until=&limit=` com `next_after` e `has_more`, incluindo eventos do próprio autor.
- **Dependências:** `F01`.
- **Critérios de aceitação:**
  - Contador, evento, versão, projeção, recibo e job gravados atomicamente na mesma transação.
  - Duas criações concorrentes sobre a mesma `base_rev` recebem revisões contíguas sem lacunas e com `behind_at_submit`/`sync_required` corretos.
  - Repetição da mesma operação devolve o recibo original mesmo após avanço da base; corpo diferente retorna `409 idempotency_mismatch`.
- **Testes necessários:** **T02** (duas ordens e concorrência real com `threading.Barrier` em duas conexões PostgreSQL), **T03** (perda de recibo e divergência de corpo) e parte servidor de **T01**.
- **Status de implementação:** Concluído (merged via Squash and Merge em `08f29cf`).
- **Branch / PR:** `feat/operation-log` / [PR #6](https://github.com/Gabrielnasan/MCPMemory/pull/6).

### F03 — Cliente SQLite, CLI base e sincronização incremental

- **Identificador único:** `F03`
- **Descrição:** Armazenamento local nativo em SQLite separado por conta e projeto (notas privadas, rascunhos, fila aprovada, espelho da equipe, eventos, cursores `applied`, recibos e confirmações por sessão); uso individual sem Docker/PostgreSQL/conta remota; sincronização via HTTPS; comandos `mem connect`, `mem status`, `mem save`, `mem share`, `mem pull`, `mem sync`, `mem history`, `mem private` e `mem help`; prévia humana antes de compartilhar com alerta de credenciais; conciliação por ID de operação/item; mensagens claras dos passos 4 e 5 da seção 1 de `spec.md`.
- **Dependências:** `F02`.
- **Critérios de aceitação:**
  - `mem save` e `mem private` são estritamente locais; editar nota privada após compartilhar não altera a cópia publicada.
  - Recibo de publicação nunca avança `applied`; somente eventos contíguos persistidos no SQLite avançam `applied`.
  - Queda entre páginas, página repetida ou evento fora de ordem não avança sobre lacunas nem duplica registros.
  - Fluxo completo 40 → 41 → 42 funciona com dois clientes SQLite independentes e PostgreSQL real.
- **Testes necessários:** **T01 completo** (2 conexões PostgreSQL + 2 bases SQLite independentes nas duas ordens), **T05**, **T06** e **T10** (incluindo alerta de credenciais na prévia e ausência de texto privado em logs).
- **Status de implementação:** Concluído (merged via Squash and Merge em `676155d`).
- **Branch / PR:** `feat/client-sync` / [PR #7](https://github.com/Gabrielnasan/MCPMemory/pull/7).

---

## Fase 2 — MVP utilizável e integração nativa com agentes

### F04 — Versionamento, revisões, remoções e resolução de conflitos

- **Identificador único:** `F04`
- **Descrição:** Operações de revisão (`update`) e remoção (`delete`) exigindo base corrente e `expected_version`, chaves exclusivas (`409 key_conflict`), `409 stale_base`, `409 version_conflict`, marcadores de remoção sem conteúdo (`tombstones`) com expurgo do texto antigo, impedimento de reuso do ID na mesma geração, quarentena local e subcomando `mem diff` para comparar base, rascunho local e versão vigente.
- **Dependências:** `F03`.
- **Critérios de aceitação:**
  - Conflitos preservam integralmente o rascunho local e exigem resolução com nova `operation_id`, `expected_version` atualizada e fontes.
  - Remoção expurga texto antigo mantendo marcador mínimo na mesma posição do log.
  - Dois relatos distintos sobre o mesmo componente são preservados sem fusão automática.
- **Testes necessários:** **T04** (com barreira em PostgreSQL), variações de **T03** e verificação parcial de **T15**.
- **Status de implementação:** Concluído (merged via Squash and Merge em `e53b0da`).
- **Branch / PR:** `feat/conflict-resolution` / [PR #8](https://github.com/Gabrielnasan/MCPMemory/pull/8).

### F05 — Proteção contra contexto atrasado, sessões, `handoff` e `off`

- **Identificador único:** `F05`
- **Descrição:** Controle de sessão vinculando servidor, usuário, dispositivo, projeto e diretório/raiz Git; marcador `reviewed` por sessão; `mem check` (exit ≠ 0 quando inválido); modo estrito com exceção offline explícita por sessão e reconciliação na reconexão; integração Git somente leitura; geração local de rascunhos privados de continuidade (`mem handoff`); subcomando `mem off` pausando apenas captura/resumos locais opcionais sem nunca contornar a proteção de sincronização obrigatória em projetos compartilhados.
- **Dependências:** `F03`.
- **Critérios de aceitação:**
  - Escrita só é liberada com acesso de escrita, projeto ativo, mesma geração, `reviewed = applied = head` e sem conflito pendente da sessão.
  - Dois terminais do mesmo usuário mantêm confirmações independentes.
  - `mem off` falha/recusa desativar a checagem obrigatória em projetos compartilhados.
  - Commit Git ausente ou divergente é sinalizado explicitamente sem executar checkout/merge/pull/push.
- **Testes necessários:** **T06**, **T08**, **T09**, **T16** e testes explícitos garantindo que `mem off` nunca contorna proteção em projeto compartilhado.
- **Status de implementação:** Concluído (merged via Squash and Merge em `593a178`).
- **Branch / PR:** `feat/stale-context-guard` / [PR #9](https://github.com/Gabrielnasan/MCPMemory/pull/9).

### F06 — Servidor MCP local (`stdio`)

- **Identificador único:** `F06`
- **Descrição:** Servidor MCP local via `stdio` (com `STDOUT` reservado exclusivamente a JSON-RPC 2.0) reutilizando os serviços de domínio e cliente para expor operações seguras vinculadas à sessão e ao projeto atual detectado automaticamente (`project_status`, `list_updates`, `sync_context`, `search_memory`, `get_memory`, `get_history`, `get_diff`, `get_relations`, `get_impact`, `save_draft`, `prepare_share`, `prepare_handoff`, `manage_private`, `toggle_optional_capture`). Nunca expõe aprovação humana autônoma, exclusão/limpeza de projetos ou credenciais.
- **Dependências:** `F05` (integra consultas de `F08` e `F09` conforme entregues).
- **Critérios de aceitação:**
  - Todas as ferramentas respeitam projeto atual, geração e sessão local.
  - Nenhuma ferramenta MCP avança `reviewed`, aprova compartilhamento ou manipula credenciais/exclusões.
  - Conteúdo de memórias é encapsulado como dado não confiável contra *prompt injection*.
- **Testes necessários:** Testes de contrato MCP (`stdio` JSON-RPC real), fronteira de confiança, **T07**, **T08** e parte MCP de **T17**.
- **Status de implementação:** Concluído (merged via Squash and Merge em `319685b`).
- **Branch / PR:** `feat/mcp-server` / [PR #10](https://github.com/Gabrielnasan/MCPMemory/pull/10).

### F07 — Skills nativas, Hooks e instalador assistido (Claude Code e Codex)

- **Identificador único:** `F07`
- **Descrição:** Camada completa de integração no chat para **Claude Code** (`.claude/skills/mem/SKILL.md` com frontmatter YAML e `$ARGUMENTS`, `.mcp.json` / settings hooks) e **Codex** (`.agents/skills/mem/SKILL.md` / `.codex/skills/mem/SKILL.md`, `config.toml` / `hooks.json`), cobrindo os **19 subcomandos** (`init, login, connect, projects, switch, status, save, share, pull, sync, search, history, diff, graph, impact, handoff, private, off, help`) e linguagem natural, reutilizando exclusivamente as ferramentas MCP e regras existentes. Inclui `mem init` (detecção dos agentes instalados, instalação/configuração assistida e idempotente), desinstalação limpa (`mem init --uninstall`) preservando configs do usuário, hooks `SessionStart`, `UserPromptSubmit` (confirmação humana vinculada ao resumo/operação, nunca permitindo credenciais no prompt), `PreToolUse` (bloqueio efetivo de edição e shell mutante/não classificável) e `Stop` (rascunho privado automático de resumo de atividades).
- **Dependências:** `F06`.
- **Critérios de aceitação:**
  - Usuário consegue executar todas as rotinas de memória diretamente no chat de Claude Code e Codex (por subcomando ou linguagem natural).
  - Detecção de agentes instalados, instalação assistida e desinstalação limpa funcionam preservando configurações alheias.
  - `PreToolUse` bloqueia edições e comandos mutantes em sessão desatualizada e impede leitura de credenciais ou autoaprovação pelo agente.
  - `off` nunca desativa a proteção obrigatória de projetos compartilhados.
  - Clientes sem suporte completo declaram explicitamente “somente aviso”.
- **Testes necessários:** Testes de integração dedicados para **Claude Code** e **Codex** (sintaxe/carregamento de Skills, execução real de payloads JSON de `SessionStart`/`UserPromptSubmit`/`PreToolUse`/`Stop`, detecção/instalação/desinstalação idempotente), **T07** e **T16**.
- **Status de implementação:** Em revisão.
- **Branch / PR:** `feat/agent-integrations` / [PR #12](https://github.com/Gabrielnasan/MCPMemory/pull/12).

### F08 — Busca textual padrão (PostgreSQL + SQLite FTS5)

- **Identificador único:** `F08`
- **Descrição:** Busca textual sem dependências de IA ou serviços pagos (`tsvector` atualizado na mesma transação no PostgreSQL e FTS5 no SQLite local), priorizando IDs e símbolos exatos, com filtros, ordenação estável, indicação de origem/visibilidade/revisão aplicada e invalidação imediata ao editar ou remover itens, integrada a `mem search` e `search_memory`.
- **Dependências:** `F04`.
- **Critérios de aceitação:**
  - Funciona integralmente sem modelos de IA, embeddings ou `pgvector`.
  - Memórias parecidas com IDs distintos permanecem separadas.
  - Edição ou remoção invalida conteúdo antigo apenas no projeto afetado; busca nunca altera `applied` ou `reviewed`.
- **Testes necessários:** **T14** e **T15**.
- **Status de implementação:** Em revisão.
- **Branch / PR:** `feat/text-search` / [PR #13](https://github.com/Gabrielnasan/MCPMemory/pull/13).

### F09 — Grafo explícito de conhecimento e análise de impacto

- **Identificador único:** `F09`
- **Descrição:** Vínculos explícitos e versionados do tipo `relation` (`DEPENDE_DE`, `TESTA`, `IMPLEMENTA`, `SUBSTITUI`, `CONTRADIZ`) no PostgreSQL e no espelho SQLite pelo mesmo cursor de eventos; validação das duas pontas e unicidade de vínculo ativo por origem/tipo/destino; revalidação pendente ao editar ponta e expurgo ao excluir ponta; consultas SQL parametrizadas `get_relations` e `get_impact` (inverso de `DEPENDE_DE`/`TESTA`, até 2 saltos, limite de 30 vizinhos/nó, proteção contra ciclos, parada em nós de teste, caminhos distintos sem duplicar resultados e aviso de truncamento); comandos `mem graph`, `mem impact` e `mem link`. Sem GraphRAG.
- **Dependências:** `F04`.
- **Critérios de aceitação:**
  - Exemplo da seção 5.2 retorna Paredes uma única vez com dois caminhos em CLI, MCP e Skills.
  - Ciclos, duplicatas ativas, terceiro salto e ligações cruzadas entre projetos são bloqueados ou encerrados corretamente.
  - Alteração ou exclusão de ponta invalida/expurga vínculos incidentes no servidor e no espelho local.
- **Testes necessários:** **T17**, **T18** e **T19** com busca vetorial e LLMs desativadas, em PostgreSQL e SQLite.
- **Status de implementação:** Concluído (merged via Squash and Merge em `e3ad955`).
- **Branch / PR:** `feat/knowledge-graph` / [PR #14](https://github.com/Gabrielnasan/MCPMemory/pull/14).

### F10 — Alternância segura entre projetos (`connect` e `switch`)

- **Identificador único:** `F10`
- **Descrição:** Vínculo confiável por diretório/raiz Git sem projeto ativo global; exigência de sessão limpa ao trocar de projeto (`mem switch`); interrupção de assinaturas do projeto anterior; preservação isolada das filas de saída e cursores por projeto; suporte simultâneo a dois terminais em projetos distintos.
- **Dependências:** `F05`.
- **Critérios de aceitação:**
  - Fila pendente do projeto A nunca é enviada ao projeto B após alternância.
  - Dois terminais operando em projetos distintos não interferem entre si.
  - Arquivo do repositório pode sugerir um UUID, mas nunca trocar servidor nem enviar dados autonomamente.
- **Testes necessários:** Parte de troca de projeto de **T12** e testes com dois terminais simultâneos.
- **Status de implementação:** Em revisão.
- **Branch / PR:** `feat/project-switching` / [PR #15](https://github.com/Gabrielnasan/MCPMemory/pull/15).

### F11 — Ciclo de vida, revogação, exportação JSONL e notificações SSE

- **Identificador único:** `F11`
- **Descrição:** Operações administrativas (`mem project archive`, `restore`, `clear`, `delete`) com confirmação explícita por nome e ID; troca de geração e reinício de revisão em `0` na limpeza; revogação imediata de membros e invalidação de espelho/sessão; exportação e importação JSONL versionada com remapeamento de pontas de relações; trabalhador de tarefas idempotente consumindo `jobs`, endpoint SSE assíncrono leve (apenas projeto e revisão) com encerramento imediato em revogação, reconexão com fallback por polling e caixa de entrada persistente.
- **Dependências:** `F09`, `F10`.
- **Critérios de aceitação:**
  - Escritas bloqueadas no arquivo; limpeza impede ressurreição por filas/jobs antigos; exclusão impede reuso de UUID.
  - Remoção de membro encerra paginação e streaming SSE imediatamente.
  - Exportação/importação JSONL remapeia relações e mantém vínculos órfãos fora do grafo ativo.
- **Testes necessários:** **T11**, **T12**, **T13** e testes de idempotência do worker e fallback de polling.
- **Status de implementação:** Em revisão.
- **Branch / PR:** `feat/project-lifecycle-sse` / [PR #16](https://github.com/Gabrielnasan/MCPMemory/pull/16).

---

## Fase 3 — Recuperação, embeddings locais sob demanda e validação v1.0

### F12 — Fotografia consistente e restauração de backup verificada

- **Identificador único:** `F12`
- **Descrição:** Recuperação de instalação inicial ou cursor expirado via fotografia consistente na revisão `S` com troca atômica apenas da cópia compartilhada (preservando rascunhos e notas privadas); procedimento automatizado de restauração isolada a partir dos dumps do serviço `backup` (`pg_dump -Fc` + SHA-256), reaplicando exclusões/limpezas registradas antes de servir dados e confirmando expurgo de derivados separadamente da retenção.
- **Dependências:** `F09`, `F11`.
- **Critérios de aceitação:**
  - Servidor nunca aceita fotografia enviada pelo cliente como estado oficial.
  - Falha na montagem da fotografia descarta a cópia temporária sem corromper o espelho local.
  - Restauração em PostgreSQL isolado valida integridade e não ressuscita dados excluídos.
- **Testes necessários:** Variações de **T05** (recuperação por snapshot) e teste automatizado de backup + exclusão + restauração isolada.
- **Status de implementação:** Concluída (`55677b3`).
- **Branch / PR:** `feat/snapshot-and-restore` / [PR #17](https://github.com/Gabrielnasan/MCPMemory/pull/17).

### F13 — Busca híbrida opcional (embeddings locais sob demanda + *idle unload* + RRF)

- **Identificador único:** `F13`
- **Descrição:** Embeddings gerados **localmente no dispositivo e sob demanda** (sem APIs pagas), com **liberação automática de memória/recursos após período de ociosidade** (*idle unload*); tabela `embeddings` opcional vinculada a projeto/geração/item/versão/modelo; perfil opcional no Docker Compose com `pgvector`; combinação textual + vetorial por *Reciprocal Rank Fusion* (RRF) com fallback textual imediato; harness de avaliação comparando top-5, latência e uso de memória.
- **Dependências:** `F08`.
- **Critérios de aceitação:**
  - Instalação padrão do cliente e do servidor continua 100% funcional sem embeddings nem `pgvector`.
  - Recursos do modelo local são descarregados automaticamente após o tempo limite de ociosidade.
  - Vetores privados nunca saem do dispositivo; indexação ocorre fora da transação de publicação e descarta tarefas obsoletas.
- **Testes necessários:** **T14** com índice vetorial indisponível, testes de RRF, invalidação por versão/geração, teste de *idle unload* e benchmark de avaliação.
- **Status de implementação:** Concluída (`e243fd8`).
- **Branch / PR:** `feat/hybrid-search` / [PR #18](https://github.com/Gabrielnasan/MCPMemory/pull/18).

### F14 — Benchmark VPS 1 vCPU / 1 GB RAM, endurecimento e release v1.0

- **Identificador único:** `F14`
- **Descrição:** Suite de testes de desempenho validando a meta da stack remota Docker Compose (`db` + `api` + `caddy`) sob limite real de **1 vCPU e 1 GB de RAM** (concorrência de sincronização, SSE, busca textual e grafo); validação de instalação do cliente a partir de clone/ambiente limpo sem Docker/PostgreSQL; validação da stack remota Linux limpa via Caddy HTTPS; revisão final de segurança e publicação da tag `v1.0.0`.
- **Dependências:** `F00`–`F12` (`F13` opcional).
- **Critérios de aceitação:**
  - Todos os cenários obrigatórios (**T01**–**T19**) e testes de integração de Claude Code e Codex passam em CI.
  - Stack remota opera de forma estável sob limite real de 1 vCPU / 1 GB RAM sem OOM kill, com métricas registradas em `docs/testing/`.
  - Cobertura geral ≥ 85% e cobertura do domínio crítico ≥ 95%.
- **Testes necessários:** Regressão completa, testes de desempenho 1 vCPU / 1 GB RAM, auditoria de dependências/segurança e smoke de clone limpo.
- **Status de implementação:** Em revisão.
- **Branch / PR:** `release/v1.0`.
