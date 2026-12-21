# Estratégia de Testes

A estratégia de testes do **MCPMemory** segue a seção 8 de [spec.md](../../spec.md) e o ciclo de verificação de [AGENTS.md](../../AGENTS.md), combinando testes rápidos de unidade com testes reais contra PostgreSQL descartável e duas cópias SQLite independentes.

## Camadas de teste

1. **Testes unitários (`tests/unit/`):** validam regras de domínio puras, configuração, validações de fronteira, CLI e comportamento de falha sem depender de rede ou PostgreSQL.
2. **Testes de integração (`tests/integration/`):** marcados com `@pytest.mark.postgres`, validam transações reais, bloqueios de linha (`SELECT ... FOR UPDATE`), migrações Alembic, privilégios de papéis e políticas RLS em bancos PostgreSQL descartáveis.
3. **Testes de concorrência (a partir de F02):** utilizam duas conexões PostgreSQL simultâneas e `threading.Barrier` para provar ordem determinística sem depender de `time.sleep` arbitrários.
4. **Testes end-to-end (a partir de F03):** exercitam o fluxo completo entre dois usuários, duas bases SQLite independentes, CLI/MCP e API com PostgreSQL real.

## Isolamento e segurança do banco de testes

- Os testes de integração **nunca** operam sobre a base de desenvolvimento compartilhada.
- Cada sessão/caso cria bancos descartáveis com prefixo obrigatório `mem_test_<uuid8>`, pertencentes ao papel `mem_test_owner` (`NOSUPERUSER`), enquanto o runtime usa `mem_test_app` (`NOSUPERUSER NOBYPASSRLS`).
- O teardown verifica explicitamente o prefixo `mem_test_` antes de executar `DROP DATABASE ... WITH (FORCE)`.
- Quando `MEM_TEST_ADMIN_DATABASE_URL` não está definida:
  - Em desenvolvimento local sem PostgreSQL, testes `@pytest.mark.postgres` são marcados como `skipped` com motivo claro em português.
  - Quando `MEM_REQUIRE_POSTGRES=1` (obrigatório na CI e recomendado localmente), a ausência da URL causa **falha imediata (`pytest.fail`)**, eliminando falsos positivos.

## Metas de cobertura

- **Cobertura geral mínima:** 85% (com `branch = true` habilitado em `pyproject.toml`).
- **Regras críticas do domínio (sincronização, conflitos, permissões, grafo):** meta mínima de 95% conforme forem introduzidas em F01+.
- Nenhum teste artificial deve ser adicionado apenas para inflar métricas; toda asserção deve verificar comportamento observável ou invariante de segurança.

## Mapeamento dos cenários T01–T19 (e propostas T20–T25)

| Cenário | Funcionalidade alvo | Foco principal |
|---|---|---|
| T01 | F02 (servidor) + F03 (E2E) | Duas criações independentes sobre 40 → 41 e 42; recibo não move `applied`; convergência em ambas as ordens |
| T02 | F02 | Publicação nas duas ordens e simultaneamente com barreira; sem lacunas; autoria correta |
| T03 | F02, F04 | Perda de resposta após commit; idempotência; `409 idempotency_mismatch` |
| T04 | F04 | Revisão concorrente da mesma versão ou chave exclusiva; preservação de rascunho |
| T05 | F03, F13 | Evento fora de ordem, página repetida e queda entre páginas |
| T06 | F03, F05 | Revisão 43 durante ciclo limitado a 42; confirmar 42 não libera escrita |
| T07 | F06, F07 | Bloqueio pré-execução em sessão desatualizada (arquivo e shell mutante) |
| T08 | F05, F07 | Dois terminais do mesmo usuário com confirmações independentes |
| T09 | F05 | Sem rede (bloqueio estrito), rascunhos intactos e exceção offline reconciliada |
| T10 | F03 | Publicação seletiva de 1 entre 3 notas privadas e edição posterior da nota local |
| T11 | F11, F12 | Remoção de membro durante paginação ou streaming SSE |
| T12 | F10, F11 | Troca de projeto com fila pendente e limpeza de projeto com reconexão antiga |
| T13 | F11 | Arquivar, restaurar, exportar e excluir projeto |
| T14 | F08, F15 | Nomes parecidos com IDs distintos; busca textual com índice vetorial indisponível |
| T15 | F04, F08 | Busca em dois projetos; edição e remoção invalidando índices apenas no primeiro |
| T16 | F05, F06 | Ausência de hook compatível (“somente aviso”) ou commit Git indisponível |
| T17 | F07, F09 | Vínculos do exemplo da seção 5.2; Paredes listado uma vez com dois caminhos (CLI e MCP) |
| T18 | F09 | Ciclo, duplicata ativa, terceiro salto e ligação cruzada entre projetos |
| T19 | F09 | Alteração de ponta antes do vínculo, revalidação e exclusão sem IA/vetores |
| T20–T25 (propostos) | F00, F01, F03, F11, F13, F14 | Exportação/importação de relações, restore de backup, RLS, snapshots, migrações e privacidade em logs |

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
