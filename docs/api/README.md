# Documentação da API HTTP

A API do **MCPMemory** é implementada com FastAPI e expõe documentação OpenAPI interativa em `/docs` e esquema JSON em `/openapi.json` quando executada localmente.

## Autenticação (`v1`)

Os endpoints sob `/v1/*` exigem token de acesso pessoal opaco no cabeçalho HTTP:

```http
Authorization: Bearer mem_pat_<segredo>
```

- Tokens são armazenados no PostgreSQL exclusivamente como hash **SHA-256** (`personal_access_tokens`).
- Emissão e revogação acontecem pela CLI administrativa do servidor (`mem-server-admin`), nunca pelo prompt do LLM.
- Tokens ausentes, malformados, expirados, revogados ou pertencentes a usuários desativados retornam `401` com `WWW-Authenticate: Bearer`.
- Em toda transação autenticada, a API define `set_config('app.user_id', <user_id>, true)` para que as políticas **RLS** do PostgreSQL imponham o isolamento mesmo sob pool de conexões.

## Formato padrão de erro

```json
{
  "error": {
    "code": "project_exists",
    "message": "An active project with this slug already exists in the workspace."
  }
}
```

## Endpoints disponíveis

| Método | Caminho | Autenticação | Descrição | Respostas principais |
|---|---|---|---|---|
| `GET` | `/healthz` | Não | Probe de vivacidade (*liveness*). Não acessa o banco. | `200 {"status": "ok"}` |
| `GET` | `/readyz` | Não | Probe de prontidão (*readiness*). Executa `SELECT 1` sob `mem_app`. | `200 {"status": "ok"}` ou `503` |
| `GET` | `/v1/me` | Bearer | Retorna identidade autenticada e workspaces visíveis. | `200`, `401` |
| `GET` | `/v1/projects` | Bearer | Lista projetos não excluídos visíveis ao usuário (filtro opcional `workspace_id`). | `200`, `401` |
| `POST` | `/v1/projects` | Bearer | Cria projeto com UUID gerado no servidor (`generation=1`, `head_rev=0`) e define o criador como `owner`. Exige `collaborator`/`owner` no workspace. | `201`, `400`, `401`, `403`, `409` |
| `GET` | `/v1/projects/{project_id}` | Bearer | Consulta metadados de um projeto visível ao usuário. | `200`, `401`, `404` |
| `GET` | `/v1/projects/{project_id}/members` | Bearer | Lista membros do projeto. | `200`, `401`, `404` |
| `PUT` | `/v1/projects/{project_id}/members/{username}` | Bearer | Adiciona ou altera o papel de um membro ativo do mesmo workspace no projeto. Apenas `owner`. Protege contra rebaixar o último `owner` (`409 last_owner`). | `200`, `401`, `403`, `404`, `409` |
| `GET` | `/v1/projects/{project_id}/status` | Bearer | Retorna `generation`, `head_rev`, `state` e `role` para o ciclo de sincronização. | `200`, `401`, `404` |
| `POST` | `/v1/projects/{project_id}/operations` | Bearer | Acrescenta operação (`create`, `update`, `delete`) serializada com `SELECT ... FOR UPDATE`. Suporta `exclusive_key`, `source_refs`, `expected_version` condicional e tombstones com expurgo retroativo de conteúdo. Repetição idêntica devolve `200`; conflitos retornam `409` (`version_conflict`, `stale_base`, `key_conflict`, `item_exists`, `item_deleted`, `idempotency_mismatch`). | `201`, `200`, `400`, `401`, `403`, `404`, `409` |
| `GET` | `/v1/projects/{project_id}/memories/{memory_id}` | Bearer | Consulta a projeção vigente (ou tombstone sem conteúdo) de uma memória visível ao membro. | `200`, `401`, `404` |
| `GET` | `/v1/projects/{project_id}/events` | Bearer | Lista eventos ordenados no intervalo `(after, until]` (`generation`, `after`, `until`, `limit`), incluindo eventos do próprio autor e tombstones sem texto, com `next_after` e `has_more`. | `200`, `400`, `401`, `404`, `409` |
| `GET` | `/v1/projects/{project_id}/search` | Bearer | Busca textual padrão (`tsvector` ponderado `'simple'` + prioridade para UUID, tarefa e símbolo exato) com filtros `component`, `task`, `author`, `type`, `since`, `until` e `limit`, sem IA ou vetores. | `200`, `400`, `401`, `404` |
| `GET` | `/v1/projects/{project_id}/memories/{memory_id}/relations` | Bearer | Lista vínculos explícitos confirmados (`in`, `out`, `both`, filtro opcional `type`) validando as duas pontas ativas na mesma geração sob RLS. | `200`, `400`, `401`, `404` |
| `GET` | `/v1/projects/{project_id}/memories/{memory_id}/impact` | Bearer | Análise de impacto inversa (`DEPENDE_DE`/`TESTA`), limite de 2 saltos e 30 vizinhos por nó, proteção contra ciclos, parada em nós de teste e deduplicação por ID mantendo caminhos distintos. | `200`, `401`, `404` |
| `DELETE` | `/v1/projects/{project_id}/members/{username}` | Bearer | Revoga imediatamente o acesso de um membro (`owner`, protege último `owner`) e remove notificações não lidas. | `200`, `403`, `404`, `409` |
| `POST` | `/v1/projects/{project_id}/archive` · `/restore` · `/clear` · `/delete` | Bearer | Administração de ciclo de vida (`owner`, confirmação dupla por nome e ID). `clear` eleva geração e zera revisão; `delete` expurga conteúdo preservando UUID reservado. | `200`, `400`, `403`, `404` |
| `GET` · `POST` | `/v1/projects/{project_id}/export` · `/import` | Bearer | Exportação/importação JSONL com remapeamento das duas pontas de relações e relatório de vínculos órfãos. | `200`, `400`, `404` |
| `GET` · `POST` | `/v1/inbox` · `/v1/inbox/ack` | Bearer | Caixa de entrada persistente com avisos leves (`project_id`, `generation`, `rev`). | `200`, `401` |
| `GET` | `/v1/projects/{project_id}/stream` | Bearer | Stream SSE leve (`event: revision` / `event: revoked`) com revalidação de acesso e geração a cada tick. | `200`, `401`, `404` |

## Contratos planejados

### `GET /v1/projects/{project_id}/snapshot` (F12 — somente leitura)

Retorna uma fotografia consistente da geração atual do projeto na revisão `snapshot_rev = head_rev`, em transação única protegida por RLS:

- Inclui `project_id`, `generation`, `snapshot_rev`, `project_state`, `memories` (versões vigentes e tombstones sem conteúdo), `relations` e `snapshot_digest` (SHA-256 canônico).
- O servidor **nunca** aceita envio de fotografia pelo cliente (`POST`/`PUT` retornam `405 Method Not Allowed`).
- O cliente (`mem pull --from-snapshot` / `mem sync --from-snapshot`) valida o digest antes de substituir atomicamente apenas o espelho compartilhado, preservando notas privadas e `outbox_operations` e exigindo nova confirmação de revisão em cada sessão.

### `POST /v1/projects/{project_id}/search/hybrid` (F13 — opcional)

Executa busca textual no PostgreSQL e, quando o cliente envia um vetor de consulta local (`query_vector`, `model_name`, `model_revision`, `dimensions`), funde com os resultados vetoriais autorizados da geração atual via *Reciprocal Rank Fusion* (RRF):

- O servidor **nunca** carrega modelos de IA nem chama APIs externas/pagas.
- Sem `query_vector` (`fallback_reason="vector_disabled"`) ou sem embeddings indexados (`fallback_reason="vector_index_empty"`), devolve imediatamente os resultados textuais (**T14**).
- Vetores de notas privadas nunca são enviados a este endpoint.
