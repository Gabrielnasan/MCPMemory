# Documentação da API HTTP

A API do **MCPMemory** é implementada com FastAPI e expõe documentação OpenAPI interativa em `/docs` e esquema JSON em `/openapi.json` quando executada localmente.

## Endpoints disponíveis (F00 — Fundação)

| Método | Caminho | Descrição | Respostas |
|---|---|---|---|
| `GET` | `/healthz` | Probe de vivacidade (*liveness*). Não acessa o banco de dados. | `200 {"status": "ok"}` |
| `GET` | `/readyz` | Probe de prontidão (*readiness*). Executa `SELECT 1` usando o papel de runtime (`mem_app`). | `200 {"status": "ok"}` ou `503 {"status": "unavailable"}` |

### Comportamento de logs em falha

Quando `/readyz` falha ao conectar ao PostgreSQL, a API registra apenas o nome da classe de exceção SQLAlchemy em nível `WARNING`, sem registrar strings de conexão, senhas ou detalhes sensíveis.

## Contratos planejados (`v1`)

Os endpoints de negócio serão adicionados nas próximas entregas do [ROADMAP.md](../../ROADMAP.md):

- **F01:** `GET /v1/projects`, `POST /v1/projects` (autenticação por token pessoal + RLS).
- **F02:** `POST /v1/projects/{id}/operations`, `GET /v1/projects/{id}/status`, `GET /v1/projects/{id}/events`.
- **F08–F13:** busca textual, grafo (`relations`/`impact`), administração de projetos, exportação JSONL, SSE e fotografias consistentes.
