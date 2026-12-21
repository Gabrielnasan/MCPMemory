# Roadmap — MCPMemory v1.0

Este documento organiza todas as funcionalidades necessárias para entregar a versão **1.0** do sistema especificado em [spec.md](spec.md), respeitando as regras de [AGENTS.md](AGENTS.md), ordenadas por dependências técnicas e prioridade.

> **Nota sobre cenários T20–T25:** [spec.md](spec.md) define oficialmente os cenários **T01–T19**. Os cenários **T20–T25** listados abaixo são propostas complementares para cobrir requisitos operacionais e de segurança mencionados no plano de engenharia (exportação/importação, restauração de backup, RLS, fotografia inicial, migrações e proteção de credenciais), sujeitos à aprovação do mantenedor antes de qualquer alteração em `spec.md`. Consulte [docs/architecture/spec-analysis.md](docs/architecture/spec-analysis.md).

## Visão geral

| ID | Funcionalidade | Prioridade | Dependências | Cenários | Status | Branch / PR |
|---|---|---|---|---|---|---|
| F00 | Fundação técnica do projeto | P0 | — | T24 (proposto, parcial) | Em revisão | `infra/project-foundation` (PR pendente de remoto) |
| F01 | Identidade, projetos, papéis e RLS | P0 | F00 | T22 (proposto) | Pendente | `feat/identity-projects` |
| F02 | Log de operações aditivas e paginação | P0 | F01 | T01 (servidor), T02, T03 | Pendente | `feat/operation-log` |
| F03 | Cliente SQLite, CLI e sincronização incremental | P0 | F02 | T01 (E2E), T05, T06, T10, T25 (proposto) | Pendente | `feat/client-sync` |
| F04 | Versionamento, revisões, remoções e conflitos | P1 | F03 | T04, T03 (variações), T15 (parcial) | Pendente | `feat/conflict-resolution` |
| F05 | Proteção contra contexto atrasado e modo offline | P1 | F03 | T06, T08, T09, T16 | Pendente | `feat/stale-context-guard` |
| F06 | Adaptadores de hooks (Claude Code e Codex) | P1 | F05 | T07, T16 | Pendente | `feat/agent-hooks` |
| F07 | Servidor MCP local via stdio | P1 | F05 (F08/F09) | T07, T08, T17 (MCP) | Pendente | `feat/mcp-server` |
| F08 | Busca textual padrão (PostgreSQL + SQLite FTS5) | P1 | F04 | T14, T15 | Pendente | `feat/text-search` |
| F09 | Grafo explícito de conhecimento e impacto | P1 | F04 | T17, T18, T19 | Pendente | `feat/knowledge-graph` |
| F10 | Alternância segura entre projetos | P1 | F05 | T12 (troca) | Pendente | `feat/project-switching` |
| F11 | Ciclo de vida, moderação, revogação e exportação | P1 | F09, F10 | T11, T12, T13, T20 (proposto) | Pendente | `feat/project-lifecycle` |
| F12 | Trabalhador de tarefas, SSE e caixa de entrada | P1 | F02, F11 | T11 (streaming) | Pendente | `feat/notifications` |
| F13 | Recuperação por fotografia consistente | P2 | F09 | T05 (variações), T23 (proposto) | Pendente | `feat/snapshot-recovery` |
| F14 | Backup com retenção e restauração testada | P2 | F11 | T21 (proposto) | Pendente | `infra/backup-restore` |
| F15 | Busca híbrida opcional (embeddings locais + RRF) | P2 | F08 | T14 (vetor ausente) | Pendente | `feat/hybrid-search` |
| F16 | Painel web de revisão, conflitos e administração | P3 (pós-MVP) | F11, F12 | Fluxos humanos E2E | Pendente | `feat/web-dashboard` |
| F17 | Visualização interativa do grafo (opcional) | P4 (condicional) | F09, F16 | Navegação read-only | Pendente | `feat/graph-visualization` |
| F18 | Endurecimento, clone limpo e release v1.0 | P1 (final) | F00–F16 | Regressão completa | Pendente | `release/v1.0` |

---

## Fase 0 — Fundação técnica

### F00 — Fundação técnica do projeto

- **Identificador único:** `F00`
- **Descrição:** Estrutura do monólito modular Python (`src/mcpmemory/`), gerenciamento reproduzível com `uv`, configuração de qualidade (`ruff`, `mypy --strict`, `pytest`, `pytest-cov`, `pip-audit`, `pre-commit`), factory FastAPI com `/healthz` e `/readyz`, ponto de entrada inicial `mem`, migração Alembic baseline de menor privilégio, stacks Docker Compose (`compose.yaml` e `compose.test.yaml`), pipeline de CI no GitHub Actions, ROADMAP e ADRs iniciais.
- **Dependências:** Nenhuma.
- **Critérios de aceitação:**
  - `uv sync --frozen --all-groups`, `ruff check`, `ruff format --check` e `mypy` executam sem erros.
  - `/healthz` responde `200` sem depender do banco; `/readyz` valida `SELECT 1` e responde `503` sem vazar credenciais em caso de falha.
  - `mem --version` exibe a versão do pacote e `mem` sem argumentos imprime ajuda com código de saída `2`.
  - Migração `0001_least_privilege_baseline` valida `NOSUPERUSER` e `NOBYPASSRLS` do papel de runtime, revoga `CREATE` de `PUBLIC` e aplica privilégios padrão; ciclo `upgrade head` → `downgrade base` → `upgrade head` passa em PostgreSQL real.
  - `docker compose config --quiet` e build da imagem multi-stage não-root passam.
- **Testes necessários:** Testes unitários de configuração, probes e CLI; testes de integração em PostgreSQL descartável para ciclo de migrações, rejeição de papel privilegiado/inexistente, negação de DDL pelo papel de runtime e `/readyz`; smoke E2E com `compose.yaml`.
- **Status de implementação:** Em revisão (aguardando criação do repositório remoto e aprovação para merge).
- **Branch / PR:** `infra/project-foundation` / PR pendente de repositório remoto.

---

## Fase 1 — Fatia vertical (demonstração do cenário T01: 40 → 41 → 42)

### F01 — Identidade, espaços de trabalho, projetos, papéis e RLS

- **Identificador único:** `F01`
- **Descrição:** Modelagem e persistência de usuários, espaços de trabalho, projetos (`uuid`, estado, `generation`, `head_rev`), associações (`reader`, `collaborator`, `owner`), tokens de acesso pessoal com hash SHA-256, autenticação na API, políticas de *Row-Level Security* (RLS) no PostgreSQL vinculadas à transação (`SET LOCAL app.user_id`), CLI administrativa de bootstrap do servidor e comandos `mem project list` e `mem project create`.
- **Dependências:** `F00`.
- **Critérios de aceitação:**
  - Autor é sempre derivado do token autenticado, nunca do corpo da requisição.
  - Endpoints exigem associação ativa a cada leitura ou escrita; leitor não pode publicar; apenas proprietário executa ações administrativas.
  - Políticas RLS bloqueiam leitura/escrita cruzada mesmo em consultas diretas com o papel `mem_app` (`NOBYPASSRLS`).
  - UUID de projeto é único e nunca reutilizado.
  - Tokens em texto puro não são persistidos nem registrados em logs.
- **Testes necessários:** Testes unitários de domínio de papéis/permissões; testes de integração em PostgreSQL provando RLS com `mem_app` (T22 proposto); testes de contrato HTTP para `GET/POST /v1/projects` e rejeição de tokens inválidos/revogados.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/identity-projects` (ainda não criada).

### F02 — Log de operações aditivas e paginação ordenada

- **Identificador único:** `F02`
- **Descrição:** Tabelas `memories`, `memory_versions`, `events`, `receipts` e `jobs`; endpoint `POST /v1/projects/{id}/operations` para criação aditiva (`kind="create"`) serializada por projeto com `SELECT ... FOR UPDATE`, incremento transacional `rev = head + 1`, idempotência por `(project_id, generation, actor, operation_id)` com impressão canônica do corpo, recusa de `base_rev > head` e `409 idempotency_mismatch` / `409 item_exists`; endpoints `GET /v1/projects/{id}/status` e `GET /v1/projects/{id}/events?generation=&after=&until=&limit=` com `next_after` e `has_more`, incluindo eventos do próprio autor.
- **Dependências:** `F01`.
- **Critérios de aceitação:**
  - Contador, evento, versão, projeção, recibo e job são gravados atomicamente na mesma transação.
  - Duas criações concorrentes sobre a mesma `base_rev` (ex.: 40) recebem revisões contíguas distintas (41 e 42) sem lacunas e com `behind_at_submit`/`sync_required` corretos.
  - Repetição da mesma operação devolve o recibo original mesmo após a base avançar; mesma chave com corpo diferente retorna `409 idempotency_mismatch`.
  - Paginação devolve faixa `(after, until]` em ordem estritamente crescente sem filtrar o próprio autor.
- **Testes necessários:** **T02** (duas ordens e concorrência real com `threading.Barrier` em duas conexões PostgreSQL), **T03** (perda de recibo e divergência de corpo), parte servidor de **T01**, validação de `base_rev > head` e `item_exists`.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/operation-log` (ainda não criada).

### F03 — Cliente SQLite, CLI e sincronização incremental

- **Identificador único:** `F03`
- **Descrição:** Armazenamento local em SQLite separado por conta e projeto (notas privadas, rascunhos, fila aprovada, espelho da equipe, eventos, cursores `applied`, recibos e confirmações por sessão); configuração local confiável de vínculos diretório ↔ servidor/projeto; comandos `mem project use`, `mem status`, `mem save`, `mem publish <id>`, `mem sync`, `mem inbox` e `mem review`; prévia humana antes de publicar com detecção de possíveis credenciais; conciliação de itens próprios por ID de operação/item (nunca por título); mensagens claras dos passos 4 e 5 da seção 1 de `spec.md`.
- **Dependências:** `F02`.
- **Critérios de aceitação:**
  - `mem save` é estritamente local; editar nota privada após publicação não altera a cópia publicada.
  - Recibo de publicação nunca avança `applied`; apenas a persistência transacional de eventos contíguos no SQLite avança `applied`.
  - Download interrompido entre páginas, página repetida ou evento fora de ordem não avança sobre lacunas nem duplica registros.
  - Cenário completo da seção 1 (Gabriel + parceiro em 40 → 41 → 42) funciona ponta a ponta com dois clientes SQLite independentes e PostgreSQL real.
- **Testes necessários:** **T01 completo** (2 conexões PostgreSQL + 2 bases SQLite independentes, nas duas ordens), **T05** (lacuna, repetição e queda entre páginas), **T06** (chegada de revisão 43 durante ciclo limitado a 42), **T10** (publicação seletiva de 1 entre 3 notas privadas + edição local posterior), **T25 (proposto)** (alerta de credenciais na prévia e ausência de texto privado em logs).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/client-sync` (ainda não criada).

---

## Fase 2 — MVP utilizável

### F04 — Versionamento, revisões, remoções e resolução de conflitos

- **Identificador único:** `F04`
- **Descrição:** Operações de revisão (`update`) e remoção (`delete`) exigindo base corrente e `expected_version`, suporte a chaves exclusivas (`409 key_conflict`), `409 stale_base`, `409 version_conflict`, marcadores de remoção sem conteúdo (`tombstones`) com expurgo do texto antigo e impedimento de reuso do ID na mesma geração, quarentena local para base inválida/geração antiga e fluxo de resolução explícita exibindo base, versão local e versão vigente.
- **Dependências:** `F03`.
- **Critérios de aceitação:**
  - Alteração ou remoção sobre base antiga ou versão divergente é recusada com preservação integral do rascunho local.
  - Remoção expurga texto de versões/eventos mantendo marcador mínimo na mesma posição do log.
  - Resolução gera nova `operation_id`, `expected_version` atualizada e referência às fontes.
  - Dois relatos distintos sobre o mesmo componente são preservados com aviso de possível sobreposição, sem fusão automática.
- **Testes necessários:** **T04** (revisão concorrente e conflito de chave exclusiva com barreira), variações de **T03**, verificação parcial de **T15** (remoção e tombstone).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/conflict-resolution` (ainda não criada).

### F05 — Proteção contra contexto atrasado, sessões e modo offline

- **Identificador único:** `F05`
- **Descrição:** Controle de sessão vinculando servidor, usuário, dispositivo, projeto e diretório de trabalho; marcador `reviewed` por sessão; comando `mem check` com código de saída diferente de zero quando a base não puder ser validada; confirmação humana em TTY interativo com código de desafio (nunca confirmável pela IA); modo estrito bloqueando escritas offline com exceção explícita por sessão quando o projeto permitir e reconciliação obrigatória na reconexão; integração Git somente leitura para exibir branch, commit e estado de integração.
- **Dependências:** `F03`.
- **Critérios de aceitação:**
  - Escrita só é liberada com acesso de escrita, projeto ativo, mesma geração, `reviewed = applied = head` e sem conflito pendente da sessão.
  - Dois terminais do mesmo usuário mantêm confirmações independentes.
  - Em nova revisão durante a leitura, o sistema exige revisão do novo intervalo.
  - Commit Git ausente ou divergente é sinalizado explicitamente sem executar checkout/merge/pull/push.
- **Testes necessários:** **T06** (confirmar 42 não libera quando head é 43), **T08** (dois terminais do mesmo usuário), **T09** (offline estrito, preservação de rascunhos, exceção offline e reconexão), **T16** (commit Git ausente).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/stale-context-guard` (ainda não criada).

### F06 — Adaptadores de hooks (Claude Code e Codex)

- **Identificador único:** `F06`
- **Descrição:** Adaptadores de início de sessão e pré-execução para Claude Code e Codex utilizando os mecanismos nativos de negação; classificação conservadora de comandos de shell potencialmente mutantes; declaração explícita de matriz de caminhos testados e modo “somente aviso” em clientes sem interceptação confiável.
- **Dependências:** `F05`.
- **Critérios de aceitação:**
  - Sessão desatualizada tem edição de arquivo e comandos de shell mutantes/não classificáveis bloqueados antes da execução.
  - Leitura, consulta de estado, salvamento local e recuperação continuam disponíveis durante o bloqueio.
  - Hooks bloqueiam invocação autônoma de comandos de aprovação/publicação/exclusão e leitura do arquivo de credenciais pelo agente, documentando os limites reais.
  - Clientes sem suporte reportam explicitamente “somente aviso”.
- **Testes necessários:** **T07** (bloqueio real em edição e shell mutante), **T16** (cliente sem hook compatível), testes de contrato dos adaptadores.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/agent-hooks` (ainda não criada).

### F07 — Servidor MCP local via stdio

- **Identificador único:** `F07`
- **Descrição:** Servidor MCP local via `stdio` expondo exclusivamente `project_status`, `list_updates`, `sync_context`, `search_memory`, `get_memory`, `get_relations`, `get_impact`, `save_draft` e `prepare_share`, vinculados à sessão local. Não expõe aprovação humana, exclusão de projetos ou credenciais administrativas. Encapsula memórias recuperadas como dados não confiáveis.
- **Dependências:** `F05` (e integra consultas de `F08` e `F09` conforme disponibilizadas).
- **Critérios de aceitação:**
  - Todas as 9 ferramentas respeitam projeto, geração e sessão local.
  - Nenhuma ferramenta MCP avança `reviewed`, aprova publicações ou apaga projetos.
  - Texto de memórias contendo pseudo-instruções não altera comportamento do servidor MCP.
- **Testes necessários:** Testes de contrato MCP para todas as ferramentas, testes de fronteira de confiança, cobertura integrada de **T07**, **T08** e parte MCP de **T17**.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/mcp-server` (ainda não criada).

### F08 — Busca textual padrão (PostgreSQL + SQLite FTS5)

- **Identificador único:** `F08`
- **Descrição:** Busca textual sem dependências de IA ou serviços pagos, utilizando `tsvector` atualizado na mesma transação no PostgreSQL e FTS5 no SQLite local; prioridade para correspondência exata de IDs e símbolos (ex.: `validateEdge`); filtros por componente, tarefa, autor, tipo e período; desempate estável por revisão mais recente e ID; indicação clara de origem, visibilidade e revisão aplicada; invalidação imediata ao editar ou remover itens.
- **Dependências:** `F04`.
- **Critérios de aceitação:**
  - Busca funciona com busca vetorial/LLMs ausentes ou desativadas.
  - Memórias com títulos parecidos e IDs distintos nunca são mescladas ou deduplicadas incorretamente.
  - Texto anterior desaparece dos resultados após edição; item removido desaparece de índices e caches apenas no projeto afetado.
  - Busca nunca altera `applied` nem `reviewed`.
- **Testes necessários:** **T14** (nomes parecidos, IDs distintos, índice vetorial indisponível), **T15** (dois projetos, edição e remoção com invalidação de índices/caches).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/text-search` (ainda não criada).

### F09 — Grafo explícito de conhecimento e análise de impacto

- **Identificador único:** `F09`
- **Descrição:** Vínculos explícitos e versionados do tipo `relation` (`DEPENDE_DE`, `TESTA`, `IMPLEMENTA`, `SUBSTITUI`, `CONTRADIZ`) armazenados no PostgreSQL e espelhados no SQLite pelo mesmo cursor de eventos; validação das duas pontas (projeto, geração, existência, visibilidade compartilhada, versão vigente, ausência de autorreferência e unicidade de vínculo ativo por origem/tipo/destino); marcação de revalidação pendente ao editar ponta e expurgo ao excluir ponta; consultas SQL parametrizadas `get_relations` e `get_impact` (inverso de `DEPENDE_DE` e `TESTA`, até 2 saltos, limite de 30 vizinhos/nó, proteção contra ciclos, encerramento em nós de teste, agrupamento por ID mantendo caminhos distintos e aviso de truncamento); comandos `mem link` e `mem impact`. Sem GraphRAG nem inferência por similaridade.
- **Dependências:** `F04`.
- **Critérios de aceitação:**
  - Publicar nós A e B continua independente de publicar vínculos entre eles.
  - Exemplo da seção 5.2 (Arestas, Pilastras, Paredes, Teste de encaixe) retorna Paredes uma única vez com os dois caminhos inspecionáveis em CLI e MCP.
  - Ciclos, duplicatas ativas, terceiro salto e ligações entre projetos são bloqueados ou encerrados corretamente.
  - Alteração de ponta invalida impacto até revalidação; exclusão de ponta expurga vínculos incidentes no servidor e no espelho local.
- **Testes necessários:** **T17**, **T18** e **T19** executados com busca vetorial e LLMs desativadas, em PostgreSQL e SQLite.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/knowledge-graph` (ainda não criada).

### F10 — Alternância segura entre projetos

- **Identificador único:** `F10`
- **Descrição:** Vínculo confiável por diretório de trabalho sem projeto ativo global; exigência de sessão limpa ao trocar de projeto; interrupção de assinaturas do projeto anterior; preservação isolada das filas de saída e cursores por projeto; suporte simultâneo a dois terminais em projetos distintos.
- **Dependências:** `F05`.
- **Critérios de aceitação:**
  - Fila pendente do projeto A nunca é enviada ao projeto B após alternância.
  - Dois terminais operando em projetos distintos não interferem entre si.
  - Arquivo do repositório pode sugerir um UUID, mas nunca trocar servidor nem publicar autonomamente.
- **Testes necessários:** Parte de troca de projeto de **T12** e testes de isolamento de diretórios/terminais simultâneos.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/project-switching` (ainda não criada).

### F11 — Ciclo de vida de projetos, revogação, exportação e importação

- **Identificador único:** `F11`
- **Descrição:** Operações administrativas (`mem project archive`, `restore`, `clear`, `delete`) com confirmação explícita por nome e identificador, prévia de alcance e opção de exportação; troca de geração e reinício de revisão em `0` na limpeza dentro de transação; revogação imediata de membros e invalidação de espelho/sessão no cliente no próximo contato; auditoria administrativa sem texto privado; exportação e importação JSONL versionada com remapeamento das pontas de relações e relato de vínculos órfãos.
- **Dependências:** `F09`, `F10`.
- **Critérios de aceitação:**
  - Escritas são bloqueadas em projeto arquivado; limpeza invalida geração anterior sem permitir ressurreição por filas ou jobs antigos; exclusão revoga acesso e impede reuso do UUID.
  - Membro removido tem acesso negado imediatamente na próxima requisição ou página.
  - Exportação JSONL inclui esquema, visibilidade, autoria, fontes e relações autorizadas; importação remapeia relações e mantém vínculos sem destino válido fora do grafo ativo.
- **Testes necessários:** **T11** (remoção durante paginação), **T12** (limpeza e reconexão de cliente antigo), **T13** (arquivar, restaurar, exportar, excluir), **T20 (proposto)** (exportação/importação com remapeamento de relações).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/project-lifecycle` (ainda não criada).

### F12 — Trabalhador de tarefas, notificações SSE e caixa de entrada

- **Identificador único:** `F12`
- **Descrição:** Trabalhador leve consumindo a fila transacional `jobs` de forma idempotente (revalidando geração, estado e versão antes de gravar derivados); endpoint SSE de avisos leves (apenas `project_id` e revisão para destinatário autorizado) com encerramento imediato em revogação de acesso; reconexão automática no cliente com fallback por polling periódico; caixa de entrada persistente (`mem inbox`) para usuários offline.
- **Dependências:** `F02`, `F11`.
- **Critérios de aceitação:**
  - Notificações SSE nunca carregam conteúdo privado nem avançam `applied`/`reviewed`.
  - Revogação de membro encerra stream SSE ativo e invalida cache local.
  - Jobs antigos de versões substituídas ou gerações limpas são descartados sem ressuscitar dados.
- **Testes necessários:** **T11** (remoção durante streaming SSE), testes de idempotência do worker e fallback de polling.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/notifications` (ainda não criada).

---

## Fase 3 — Recuperação, busca híbrida opcional e pós-MVP

### F13 — Recuperação por fotografia consistente (snapshot)

- **Identificador único:** `F13`
- **Descrição:** Endpoint e fluxo de cliente para instalação inicial ou recuperação de cursor expirado obtendo uma fotografia consistente na revisão `S` da geração vigente; construção em projeção temporária validada no SQLite e troca atômica apenas da cópia compartilhada (preservando rascunhos e notas privadas), seguida de download incremental após `S` e exigência de nova revisão.
- **Dependências:** `F09`.
- **Critérios de aceitação:**
  - Servidor nunca aceita fotografia enviada pelo cliente como estado oficial.
  - Rascunhos, notas privadas e bases locais permanecem intactos após a troca atômica.
  - Falha durante a montagem descarta a projeção temporária sem corromper o espelho existente.
- **Testes necessários:** Variações de **T05** e **T23 (proposto)** (fotografia consistente + troca atômica + continuação após `S`).
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/snapshot-recovery` (ainda não criada).

### F14 — Política de backup e restauração isolada testada

- **Identificador único:** `F14`
- **Descrição:** Scripts, procedimentos e testes automatizados para backup do PostgreSQL com retenção configurável e visível ao administrador, registro de exclusões/tombstones para reaplicação pós-restauração, confirmação separada de expurgo de derivados e validação de restauração em ambiente isolado antes de servir dados.
- **Dependências:** `F11`.
- **Critérios de aceitação:**
  - Restauração em banco isolado reaplica exclusões/limpezas registradas antes de liberar o serviço.
  - Retenção e procedimento de recuperação estão documentados e validados por teste automatizado.
- **Testes necessários:** **T21 (proposto)** (backup + exclusão + restauração isolada sem ressuscitar item/projeto excluído).
- **Status de implementação:** Pendente.
- **Branch / PR:** `infra/backup-restore` (ainda não criada).

### F15 — Busca híbrida opcional (embeddings locais + pgvector + RRF)

- **Identificador único:** `F15`
- **Descrição:** Suporte opcional a embeddings gerados localmente no dispositivo (sem APIs pagas), tabela `embeddings` vinculada a projeto/geração/item/versão/modelo, perfil opcional de Docker Compose com `pgvector`, combinação textual + vetorial por *Reciprocal Rank Fusion* (RRF) com fallback imediato para busca textual quando o modelo ou índice estiver ausente/atrasado, e suíte de avaliação comparativa (fontes corretas no top-5, latência e consumo de memória).
- **Dependências:** `F08`.
- **Critérios de aceitação:**
  - Instalação padrão continua funcionando 100% sem embeddings nem `pgvector`.
  - Vetores privados permanecem apenas no dispositivo.
  - Indexação ocorre fora da transação de publicação e descarta tarefas obsoletas.
  - Relatório de avaliação reproduzível compara busca textual pura vs híbrida.
- **Testes necessários:** **T14** com vetor indisponível, testes de RRF/invalidação por versão e geração, benchmark de avaliação.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/hybrid-search` (ainda não criada).

### F16 — Painel web (pós-MVP)

- **Identificador único:** `F16`
- **Descrição:** Interface web leve servida como superfície humana dedicada para revisão de novidades, publicação seletiva com edição por item, resolução de conflitos e operações administrativas de ciclo de vida, reforçando a fronteira entre agente e aprovação humana.
- **Dependências:** `F11`, `F12`.
- **Critérios de aceitação:**
  - Toda aprovação vincula conta, destino, conteúdo, base e operação.
  - Reutiliza exatamente as mesmas regras de domínio e API da CLI, sem duplicação de lógica.
- **Testes necessários:** Testes de integração HTTP/auth/CSRF e testes end-to-end dos fluxos de revisão e conflito.
- **Status de implementação:** Pendente.
- **Branch / PR:** `feat/web-dashboard` (ainda não criada).

### F17 — Visualização interativa do grafo (opcional)

- **Identificador único:** `F17`
- **Descrição:** Visualização navegável somente leitura dos vínculos confirmados e caminhos de impacto no painel web, condicionada à conclusão de todas as funcionalidades obrigatórias.
- **Dependências:** `F09`, `F16`.
- **Critérios de aceitação:**
  - Consome `get_relations` e `get_impact` sem alterar cursores ou confirmações.
  - Exibe evidências, revisões e caminhos distintos sem duplicação.
- **Testes necessários:** Testes de contrato da visualização e isolamento por projeto.
- **Status de implementação:** Pendente (opcional).
- **Branch / PR:** `feat/graph-visualization` (ainda não criada).

### F18 — Endurecimento, validação em clone limpo e release v1.0

- **Identificador único:** `F18`
- **Descrição:** Validação completa de instalação a partir de um clone limpo com Docker Compose, revisão de segurança ponta a ponta, testes de desempenho de sincronização/busca/grafo, documentação finalizada e publicação da tag `v1.0.0`.
- **Dependências:** `F00`–`F16`.
- **Critérios de aceitação:**
  - Todos os cenários obrigatórios (T01–T19 e cenários complementares aprovados) passam em CI com PostgreSQL real.
  - Cobertura geral ≥ 85% e cobertura do domínio crítico ≥ 95%.
  - Instalação limpa documentada e reproduzida do zero.
- **Testes necessários:** Regressão completa, testes de desempenho e auditoria de segurança/dependências.
- **Status de implementação:** Pendente.
- **Branch / PR:** `release/v1.0` (ainda não criada).
