# Estratégia de Testes

A estratégia de testes do **MCPMemory** segue a seção 8 de [spec.md](../../spec.md) e o ciclo de verificação de [AGENTS.md](../../AGENTS.md).

## Camadas de teste

1. **Testes unitários (`tests/unit/`):** validam regras de domínio puras, configuração (incluindo limites de pool), probes, CLI e isolamento de imports do cliente base (garantindo que `fastapi`, `sqlalchemy`, `psycopg` e `alembic` não sejam carregados).
2. **Testes de integração (`tests/integration/`):** marcados com `@pytest.mark.postgres`, validam transações reais, bloqueios de linha (`SELECT ... FOR UPDATE`), migrações Alembic, privilégios de papéis e políticas RLS em bancos PostgreSQL descartáveis (`mem_test_<uuid8>`).
3. **Testes de concorrência (a partir de F02):** utilizam duas conexões PostgreSQL simultâneas e `threading.Barrier` para ordem determinística sem `time.sleep` arbitrários.
4. **Testes end-to-end e de agentes (a partir de F03 / F06–F07):** dois clientes SQLite independentes + PostgreSQL real, contratos JSON-RPC `stdio` do MCP e testes de integração dedicados para **Claude Code** e **Codex** (Skills, Hooks, detecção/instalação/desinstalação limpa e invariante do comando `off`).
5. **Testes de desempenho (F14):** validam a meta do servidor remoto em **VPS de 1 vCPU e 1 GB de RAM** (Docker Compose com `db` + `api` + `caddy` sem OOM kill).

## Isolamento e segurança do banco de testes

- Cada sessão/caso cria bancos descartáveis com prefixo obrigatório `mem_test_<uuid8>`, pertencentes a `mem_test_owner` (`NOSUPERUSER`), enquanto o runtime usa `mem_test_app` (`NOSUPERUSER NOBYPASSRLS`).
- O teardown verifica explicitamente o prefixo `mem_test_` antes de executar `DROP DATABASE ... WITH (FORCE)`.
- Quando `MEM_TEST_ADMIN_DATABASE_URL` está ausente:
  - Localmente sem PostgreSQL, testes `@pytest.mark.postgres` são marcados como `skipped` com motivo claro em português.
  - Com `MEM_REQUIRE_POSTGRES=1` (obrigatório na CI), a ausência da URL falha imediatamente (`pytest.fail`).

## Metas de cobertura

- **Cobertura geral mínima:** 85% (`branch = true` em `pyproject.toml`).
- **Regras críticas do domínio (sincronização, conflitos, permissões, grafo):** meta mínima de 95% conforme forem introduzidas a partir de F01.

## Mapeamento dos cenários oficiais (`T01`–`T19`)

| Cenário | Funcionalidade alvo | Foco principal |
|---|---|---|
| T01 | F02 (servidor) + F03 (E2E) | Duas criações independentes sobre 40 → 41 e 42; recibo não move `applied`; convergência em ambas as ordens |
| T02 | F02 | Publicação nas duas ordens e simultaneamente com barreira; sem lacunas; autoria correta |
| T03 | F02, F04 | Perda de resposta após commit; idempotência; `409 idempotency_mismatch` |
| T04 | F04 | Revisão concorrente da mesma versão ou chave exclusiva; preservação de rascunho |
| T05 | F03, F12 | Evento fora de ordem, página repetida e queda entre páginas |
| T06 | F03, F05 | Revisão 43 durante ciclo limitado a 42; confirmar 42 não libera escrita |
| T07 | F06, F07 | Bloqueio pré-execução em sessão desatualizada (arquivo e shell mutante) |
| T08 | F05, F06 | Dois terminais do mesmo usuário com confirmações independentes |
| T09 | F05 | Sem rede (bloqueio estrito), rascunhos intactos e exceção offline reconciliada |
| T10 | F03 | Publicação seletiva de 1 entre 3 notas privadas e edição posterior da nota local |
| T11 | F11 | Remoção de membro durante paginação ou streaming SSE |
| T12 | F10, F11 | Troca de projeto com fila pendente e limpeza de projeto com reconexão antiga |
| T13 | F11 | Arquivar, restaurar, exportar e excluir projeto |
| T14 | F08, F13 | Nomes parecidos com IDs distintos; busca textual com índice vetorial indisponível |
| T15 | F04, F08 | Busca em dois projetos; edição e remoção invalidando índices apenas no primeiro |
| T16 | F05, F07 | Ausência de hook compatível (“somente aviso”) ou commit Git indisponível |
| T17 | F06, F09 | Vínculos do exemplo da seção 5.2; Paredes listado uma vez com dois caminhos (CLI e MCP) |
| T18 | F09 | Ciclo, duplicata ativa, terceiro salto e ligação cruzada entre projetos |
| T19 | F09 | Alteração de ponta antes do vínculo, revalidação e exclusão sem IA/vetores |

## Como executar localmente

```bash
# 1. Subir PostgreSQL descartável em memória (tmpfs)
docker compose -f compose.test.yaml up -d --wait

# 2. Executar suíte completa exigindo PostgreSQL
MEM_TEST_ADMIN_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres \
MEM_REQUIRE_POSTGRES=1 \
uv run --frozen pytest --cov --cov-report=term-missing

# 3. Encerrar PostgreSQL descartável
docker compose -f compose.test.yaml down -v
```
