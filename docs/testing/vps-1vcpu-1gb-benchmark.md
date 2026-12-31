# Benchmark da stack remota — orçamento 1 vCPU / 1 GB RAM (F14)

Medições reais coletadas contra a stack Docker Compose completa (`db` + `migrate` + `api` + `caddy` HTTPS) com os limites exatos definidos em [compose.yaml](../../compose.yaml).

## Comando reproduzível

```bash
docker compose -p bench-v1 --env-file .env.example up -d --build --wait
uv run --frozen --no-sync python scripts/benchmark_vps_1vcpu_1gb.py \
  --compose-project bench-v1 \
  --env-file .env.example \
  --insecure \
  --json
docker compose -p bench-v1 --env-file .env.example down -v
```

## Consumo real de memória e CPU por contêiner

| Serviço | Imagem | Uso medido (MiB) | Limite configurado (MiB) | CPU (%) | `OOMKilled` |
|---|---|---:|---:|---:|---|
| `api` | `ghcr.io/gabrielnasan/mcpmemory:1.0.0` | `77.18` | `256.0` | `39.95%` | `false` |
| `db` | `postgres:17-alpine` | `38.27` | `320.0` | `0.04%` | `false` |
| `caddy` | `caddy:2-alpine` | `14.02` | `96.0` | `0.00%` | `false` |
| **Total agregado** | — | **`129.47`** | **`672.0` (stack) / `1024.0` (VPS)** | — | **`false`** |

O uso medido somado (`129.47 MiB`) equivale a **12,6%** de uma VPS de 1 GB de RAM, deixando ampla folga para o kernel Linux, Docker Engine, *page cache* e execuções esporádicas do serviço `backup`.

## Latências e vazão (2 escritores concorrentes via Caddy HTTPS)

- **Carga de escrita concorrente:** `2` workers × `20` operações = `40` criações aditivas via HTTPS
- **Vazão medida:** **`10.55 ops/s`**
- **Erros HTTP:** **`0`**
- **Veredito automático (`evaluate_budget`):** **`PASS`**

| Operação | Amostras | p50 (ms) | p95 (ms) | Máximo (ms) |
|---|---:|---:|---:|---:|
| Escrita concorrente (`POST /operations`) | 40 | `80.25` | `197.60` | `2270.19` |
| Sync incremental paginado (`GET /events`) | 3 | `142.67` | `178.33` | `178.33` |
| Stream leve SSE (`GET /stream`) | 1 | `18.02` | `18.02` | `18.02` |
| Grafo e impacto 2 saltos (`GET /relations`, `/impact`) | 2 | `58.90` | `86.21` | `86.21` |
| Busca textual (`GET /search`) | 5 | `510.90` | `680.06` | `680.06` |
| Busca híbrida fallback (`POST /search/hybrid`) | 3 | `638.89` | `972.83` | `972.83` |
| Fotografia consistente (`GET /snapshot`) | 1 | `746.54` | `746.54` | `746.54` |

## Observações

- A latência elevada em `search_textual` / `search_hybrid_fallback` / `snapshot` decorre do teto rígido de CPU `cpus: 0.40` em `api` sob ambiente Docker Desktop com 1 worker Uvicorn e criação de conexões no *pool* inicial; o pico de `2270.19 ms` na escrita corresponde à contenção inicial de `SELECT ... FOR UPDATE` + TLS. Em uma VPS Linux dedicada com `keep-alive` e SSD NVMe local, os tempos tendem a ser ainda menores.
- Nenhum contêiner sofreu *OOM kill* (`any_oom_killed: false`) e não houve nenhuma falha HTTP (`error_count: 0`).
