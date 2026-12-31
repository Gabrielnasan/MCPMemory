# ADR 0009 — Busca híbrida opcional com embeddings locais sob demanda, *idle unload* e RRF

- **Status:** Aceito (F13)
- **Data:** 2026-12-31

## Contexto

A busca textual padrão (`tsvector` no PostgreSQL e `FTS5` no SQLite) resolve identificadores exatos e termos literais com latência mínima e zero custo externo. Porém, consultas com variação de vocabulário ou morfologia podem se beneficiar de busca semântica combinada por *Reciprocal Rank Fusion* (RRF), desde que:

1. Não adicione dependências obrigatórias de ML nem exija `pgvector` ou APIs pagas na instalação padrão.
2. Preserve o orçamento de **1 vCPU e 1 GB de RAM** da VPS remota (o servidor nunca carrega modelos de IA).
3. Mantenha vetores de notas privadas estritamente no dispositivo local.
4. Libere recursos de memória do modelo local automaticamente após período de ociosidade (*idle unload*).

## Decisão

1. **Camada pura Python (`src/mcpmemory/retrieval/embeddings.py`):** backend padrão determinístico `HashingLocalEmbeddingBackend` (zero dependências externas, hash assinado de tokens/radicais/n-gramas em vetor L2-normalizado) encapsulado por `IdleManagedEmbedder` (carregamento preguiçoso, *thread-safe*, timer daemon de *idle unload* e contadores observáveis). Prefixos externos (`fastembed:`, `st:`) são carregados apenas se instalados manualmente — nunca há fallback para API paga.
2. **Fusão RRF (`src/mcpmemory/retrieval/hybrid.py`):** `reciprocal_rank_fusion` combina listas textual e vetorial preservando prioridade absoluta de `exact_id` e `exact_symbol` (`tier >= 2`), com fallback textual imediato quando o índice vetorial está vazio ou indisponível (**T14**).
3. **Armazenamento opcional e invalidação:**
   - SQLite local (`v5 → v6`): tabela `memory_embeddings` separada por `scope_kind` (`shared` | `private`), `model_name`, `model_revision`, `dimensions` e `content_hash`. Edição/exclusão/revogação invalida o vetor imediatamente.
   - PostgreSQL (`0008_optional_embeddings`): tabela `memory_embeddings` usando `DOUBLE PRECISION[]` padrão com RLS, sem exigir `pgvector`. O overlay opcional `compose.pgvector.yaml` ativa `pgvector` para instalações que desejarem a extensão.
   - Worker fora da transação de publicação (`process_pending_jobs` com `kind = 'index_embedding'`) revalida geração/estado/versão e descarta tarefas obsoletas. `verify_purged_derivatives` audita `stale_embeddings == 0`.
4. **Fronteira de privacidade:** `POST /v1/projects/{id}/search/hybrid` recebe apenas o vetor da consulta do cliente (ou nenhum, para fallback textual imediato). Vetores privados nunca saem do SQLite.

## Consequências

- Instalação padrão do cliente (`uv sync --no-dev`) e do servidor (`compose.yaml`) permanecem 100% leves e funcionais sem modelos de IA ou `pgvector`.
- Trocar o backend local por um modelo denso neural opcional futuro exige apenas implementar `LocalEmbeddingBackend`.
- Métricas medidas de qualidade, latência e memória são registradas em `docs/testing/hybrid-search-eval.md`.
