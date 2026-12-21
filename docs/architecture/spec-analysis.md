# Análise Técnica da Especificação, Decisões e Riscos

Este documento registra a revisão crítica de [spec.md](../../spec.md) e [AGENTS.md](../../AGENTS.md), os trade-offs arquiteturais assumidos e os riscos a monitorar ao longo do desenvolvimento até a v1.0.

## 1. Cenários de aceitação (`T01`–`T19`)

- **Decisão confirmada:** manter exatamente os cenários oficiais **`T01`–`T19`** em [spec.md](../../spec.md), sem criar numeração adicional (`T20`–`T25`).
- Requisitos transversais adicionais (RLS com papel `NOBYPASSRLS`, ciclo de migrações Alembic, backup/restore isolado, testes de integração dedicados para Claude Code e Codex e benchmark de 1 vCPU / 1 GB RAM) são validados diretamente nos respectivos marcos do [ROADMAP.md](../../ROADMAP.md).

## 2. Organização de pacotes e separação Cliente vs Servidor

- `AGENTS.md` foi atualizado para refletir o layout `src/mcpmemory/{domain,server,client,adapters,graph,retrieval}/`, eliminando risco de colisão de nomes no `sys.path`.
- As dependências de servidor (`fastapi`, `uvicorn`, `sqlalchemy`, `psycopg`, `alembic`) foram movidas para o extra opcional `mcpmemory[server]`, garantindo instalação local leve e independente de Docker/PostgreSQL (veja [ADR 0007](../adr/0007-local-native-client-and-lean-remote-server.md)).

## 3. Fronteira de aprovação humana sem painel web na v1.0

- **Decisão confirmada:** a v1.0 **não** terá painel web; a experiência cotidiana ocorre pela CLI `mem` e diretamente no chat do agente via MCP, Skills e Hooks (veja [ADR 0008](../adr/0008-agent-integration-mcp-skills-hooks.md)).
- **Risco conhecido e aceito:** como o agente e o usuário executam sob o mesmo usuário do sistema operacional, um processo com shell irrestrito poderia teoricamente invocar subcomandos privilegiados da CLI ou ler arquivos de credenciais.
- **Mitigações:**
  1. Nenhuma ferramenta MCP expõe aprovação humana, exclusão/limpeza de projeto ou leitura/escrita de tokens.
  2. Hooks `PreToolUse` bloqueiam execução de subcomandos privilegiados e acesso aos arquivos de credenciais locais pelo agente.
  3. Hooks `UserPromptSubmit` vinculam confirmações humanas explícitas à operação/resumo pendente; `login` nunca recebe credenciais no prompt do LLM.
  4. Suporte opcional a keyring do sistema operacional e declaração transparente dos limites na documentação.

## 4. Limite técnico dos hooks e invariante do comando `off`

- Adaptadores de hooks (Claude Code e Codex) protegem apenas ferramentas interceptadas; editores externos, terminais separados ou hooks desativados ficam fora de alcance.
- Clientes sem bloqueio confiável são declarados explicitamente como **“somente aviso”**.
- O subcomando `off` pausa apenas captura e resumos automáticos locais opcionais, **jamais** contornando as proteções obrigatórias de sincronização (`reviewed = applied = head`) em projetos compartilhados.

## 5. Orçamento da VPS remota (1 vCPU / 1 GB de RAM)

- **Orçamento inicial em `compose.yaml`:** `db` (`320m`, `0.50` CPU) + `api` (`256m`, `0.40` CPU) + `caddy` (`96m`, `0.15` CPU) = **`672m`**, mantendo ~350 MB livres para kernel Linux, Docker Engine e cache de arquivos.
- **Risco:** picos simultâneos de backup (`128m`), `pg_dump`, SSE ou consultas concorrentes podem pressionar memória em uma VPS real de 1 GB.
- **Mitigação:** validar empiricamente em `F14` com testes de carga reproduzíveis sob limite real de 1 vCPU e 1 GB RAM antes de publicar a v1.0, ajustando `shared_buffers`, `work_mem`, pool e limites de concorrência com base em medições reais.

## 6. Concorrência de I/O no FastAPI com SSE futuro

- Endpoints REST síncronos sobre `psycopg` 3 síncrono executam no threadpool do Starlette e simplificam transações e testes determinísticos.
- Conexões SSE de longa duração (`F11`) devem ser implementadas como endpoint **assíncrono isolado** para não esgotar o threadpool da API (especialmente com apenas 1 worker na VPS de 1 vCPU).

## 7. Configuração linguística da busca textual no PostgreSQL

- Questão em aberto para `F08`: equilibrar termos em português (*arestas*, *pilastras*) e identificadores de código em inglês (`validateEdge`). Direção recomendada: priorizar correspondência exata em identificadores preservados + índice textual configurável (`simple` + opcional `portuguese` com `unaccent`).

## 8. `pgvector` e embeddings locais sob demanda

- A imagem padrão `postgres:17-alpine` não inclui `pgvector`, mantendo o servidor enxuto. Na funcionalidade `F13`, um perfil opcional de Docker Compose fornecerá `pgvector/pgvector:pg17`.
- Os embeddings são gerados no dispositivo local sob demanda e com **liberação automática de recursos ociosos** (*idle unload*) para não competir com IDEs e agentes por RAM.

## 9. Risco operacional de workspace dentro do OneDrive

- O diretório local deste repositório reside sob `OneDrive\Documents\MCPMemory`, o que pode causar contenção de locks em `.git/`, `.venv/` e arquivos SQLite temporários no Windows. Recomenda-se mover o clone de trabalho diário para fora do OneDrive ou pausar a sincronização dessa pasta.

## 10. Compatibilidade de versões Python (3.12, 3.13 e 3.14)

- O `pyproject.toml` exige `>=3.12`. O ambiente local usa CPython 3.12.13, a imagem Docker usa `python:3.13-slim` e a CI valida a matriz `["3.12", "3.14"]`.
