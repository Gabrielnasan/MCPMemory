# Implantação do Servidor Remoto com Docker Compose e Caddy HTTPS

Este guia descreve a stack remota Linux do **MCPMemory**, calibrada inicialmente para caber em uma **VPS de 1 vCPU e 1 GB de RAM** (meta a ser validada sob carga em `F14`). O **cliente local** não exige Docker nem PostgreSQL.

## Arquitetura da stack (`compose.yaml`)

| Serviço | Imagem | Limite RAM | Limite CPU | Reinício | Função |
|---|---|---:|---:|---|---|
| `db` | `postgres:17-alpine` | `320m` | `0.50` | `unless-stopped` | Banco compartilhado com tuning enxuto (`shared_buffers=64MB`, `max_connections=25`) e papéis `mem_owner`/`mem_app` |
| `migrate` | `mcpmemory` (multi-stage) | `192m` | `0.50` | `no` | Executa `alembic upgrade head` como `mem_owner` e encerra |
| `api` | `mcpmemory` (multi-stage) | `256m` | `0.40` | `unless-stopped` | FastAPI + 1 worker Uvicorn (`--limit-concurrency 64`), usuário não-root (`10001`), sem porta exposta no host |
| `caddy` | `caddy:2-alpine` | `96m` | `0.15` | `unless-stopped` | Proxy reverso com HTTPS automático, `encode zstd gzip`, cabeçalhos de segurança e `admin off` |
| `backup` *(perfil)* | `postgres:17-alpine` | `128m` | `0.25` | `no` | Backup sob demanda/agendado (`pg_dump -Fc` + `pg_restore --list` + SHA-256 + retenção configurável) |

Orçamento concorrente permanente (`db` + `api` + `caddy`): **`672m` (< 1 GB RAM)**, preservando margem para kernel Linux, Docker Engine e cache de arquivos.

## Uso local (smoke test HTTPS)

1. Copie `.env.example` para `.env` e ajuste as senhas (somente caracteres seguros para URL):

```bash
cp .env.example .env
```

2. Valide a configuração do Compose e do `Caddyfile`:

```bash
docker compose config --quiet
docker run --rm -v "${PWD}/docker/caddy/Caddyfile:/etc/caddy/Caddyfile:ro" \
  caddy:2-alpine caddy validate --config /etc/caddy/Caddyfile
```

3. Suba a stack completa:

```bash
docker compose up -d --build --wait
```

4. Teste via HTTPS (o Caddy gera TLS interno automático para `localhost`):

```bash
curl -fsSk --resolve localhost:8443:127.0.0.1 https://localhost:8443/healthz
curl -fsSk --resolve localhost:8443:127.0.0.1 https://localhost:8443/readyz
```

Resposta esperada em ambos: `{"status":"ok"}`.

## Provisionamento inicial de usuário e token (F01)

Com a stack em execução, utilize a CLI administrativa `mem-server-admin` (requer acesso às variáveis de `mem_owner`, nunca expostas ao agente):

```bash
docker compose exec -e MEM_MIGRATION_DATABASE_URL="postgresql+psycopg://mem_owner:<senha>@db:5432/mem" \
  api mem-server-admin bootstrap-user \
  --username gabriel \
  --display-name "Gabriel" \
  --workspace leds \
  --workspace-role owner
```

O token (`mem_pat_...`) é exibido **uma única vez**. Na máquina local, autentique-se em um terminal interativo (nunca informe o token no prompt do agente):

```bash
mem login --server https://memoria.seudominio.com
mem projects list
mem project create meu-projeto --name "Meu Projeto"
```

## Produção em VPS Linux

No arquivo `.env` da VPS:

```env
MEM_CADDY_SITE_ADDRESS=memoria.seudominio.com
MEM_BIND_ADDRESS=0.0.0.0
MEM_HTTP_PORT=80
MEM_HTTPS_PORT=443
MEM_ENVIRONMENT=production
```

Com o DNS apontando para a VPS e as portas `80`/`443` liberadas no firewall, o Caddy emite e renova automaticamente o certificado TLS público via Let's Encrypt.

## Execução de backup

O serviço `backup` usa o perfil `backup` para não consumir memória continuamente:

```bash
docker compose --profile backup run --rm backup
```

O script [docker/backup/backup.sh](../../docker/backup/backup.sh) grava `/backups/mem_<UTC>.dump`, valida a leitura com `pg_restore --list`, gera o arquivo `.sha256` com permissão `600` e remove backups mais antigos que `MEM_BACKUP_RETENTION_DAYS` (padrão `14`). Em VPS Linux, agende o comando via `cron` ou *systemd timer* e copie os dumps para armazenamento externo seguro.

## Restauração isolada e reaplicação de exclusões (F12)

Antes de servir tráfego após restaurar um backup antigo, exporte o ledger de limpezas, exclusões de projeto e memórias removidas da base ativa (ou do último registro preservado fora dos dumps):

```bash
mem-server-admin export-tombstones --output /backups/lifecycle-ledger.json
```

Execute a restauração em um banco **isolado** usando [docker/backup/restore.sh](../../docker/backup/restore.sh):

```bash
MEM_CONFIRM_ISOLATED_RESTORE=1 \
MEM_LIFECYCLE_LEDGER=/backups/lifecycle-ledger.json \
PGHOST=db PGUSER=mem_owner PGDATABASE=mem_restored \
sh docker/backup/restore.sh /backups/mem_20261229T120000Z.dump
```

O procedimento:
1. Verifica o checksum com `sha256sum -c` e a integridade estrutural com `pg_restore --list`.
2. Restaura o dump no banco alvo isolado (exigindo `MEM_CONFIRM_ISOLATED_RESTORE=1`).
3. Reaplica de forma idempotente todas as exclusões de projeto, limpezas de geração e tombstones individuais via `mem-server-admin reapply-lifecycle`.
4. Valida ausência de conteúdo, evidências ou jobs residuais via `mem-server-admin verify-purged` (encerra com código `1` se encontrar qualquer violação).

## Perfil opcional com `pgvector` (F13)

A stack padrão (`compose.yaml`) funciona integralmente em `postgres:17-alpine` **sem** `pgvector`. Caso deseje habilitar a extensão `vector` no PostgreSQL:

```bash
docker compose -f compose.yaml -f compose.pgvector.yaml up -d --build --wait
```

O overlay [compose.pgvector.yaml](../../compose.pgvector.yaml) troca apenas a imagem do serviço `db` para `pgvector/pgvector:pg17` e monta [docker/postgres/enable-pgvector.sql](../../docker/postgres/enable-pgvector.sql).

## Uso de imagem pré-compilada (GHCR) e publicação da release (F14)

Em uma VPS de 1 vCPU / 1 GB RAM, prefira baixar a imagem publicada pelo workflow `.github/workflows/release.yml` em vez de compilar localmente:

```bash
docker compose pull
docker compose up -d --wait
```

A tag padrão usada por [compose.yaml](../../compose.yaml) é `ghcr.io/gabrielnasan/mcpmemory:1.0.0` (customizável via `MEM_API_IMAGE`).

### Configuração de publicação (mantenedores)

1. No PyPI, crie o projeto `mcpmemory` (ou configure um *Pending Publisher*) em *Publishing → Add a new pending publisher*:
   - Owner: `Gabrielnasan`
   - Repository: `MCPMemory`
   - Workflow: `release.yml`
   - Environment: `pypi`
2. No GitHub, garanta que o ambiente `pypi` existe em *Settings → Environments* (opcionalmente com aprovação manual).
3. Após o merge de `release/v1.0` em `main`, crie e envie a tag:
   ```bash
   git tag -a v1.0.0 -m "MCPMemory v1.0.0"
   git push origin v1.0.0
   ```
   O workflow publica automaticamente `wheel`/`sdist` no PyPI, imagem Docker no GHCR e a GitHub Release com `SHA256SUMS.txt`.

## Encerramento

```bash
# Mantendo volumes persistentes (pgdata, caddy_data, caddy_config, backups)
docker compose down

# Removendo também os volumes (DESTRUTIVO para dados locais)
docker compose down -v
```

## Ambiente descartável de testes (`compose.test.yaml`)

Sobe apenas um PostgreSQL 17 em `tmpfs` em `127.0.0.1:${MEM_TEST_POSTGRES_PORT:-15432}`:

```bash
docker compose -f compose.test.yaml up -d --wait
docker compose -f compose.test.yaml down -v
```
