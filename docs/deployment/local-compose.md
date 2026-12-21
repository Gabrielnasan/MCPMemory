# Implantação Local com Docker Compose

Este guia descreve como executar a stack de desenvolvimento do **MCPMemory** usando Docker Compose sem depender de serviços externos ou APIs pagas.

## Arquitetura da stack (`compose.yaml`)

1. **`db` (`postgres:17-alpine`):** inicializa o banco com o script [docker/postgres/initdb/10-create-roles.sh](../../docker/postgres/initdb/10-create-roles.sh), criando:
   - `mem_owner` (`LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE`): proprietário do banco `mem`, usado apenas para aplicar migrações Alembic.
   - `mem_app` (`LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`): usado em runtime pela API.
   - O banco não expõe porta no host por padrão, reduzindo a superfície de exposição.
2. **`migrate`:** executa `alembic upgrade head` conectado como `mem_owner` após `db` ficar saudável e encerra com código `0`.
3. **`api`:** inicia o servidor FastAPI com usuário não-root (`uid 10001`), conectado como `mem_app`, somente após `migrate` concluir com sucesso. Publica a porta em `127.0.0.1:${MEM_API_PORT:-8000}`.

## Passo a passo

1. Crie o arquivo `.env` a partir do exemplo:

```bash
cp .env.example .env
```

2. Edite `.env` e substitua todas as senhas `change-me-...` por valores fortes contendo apenas caracteres seguros para URL (`A-Z`, `a-z`, `0-9`, `-`, `_`).

3. Valide a configuração do Compose:

```bash
docker compose config --quiet
```

4. Construa e inicie os serviços:

```bash
docker compose up -d --build --wait
```

5. Verifique os probes de saúde:

```bash
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

Resposta esperada em ambos:

```json
{"status":"ok"}
```

6. Encerramento:

```bash
# Mantendo o volume de dados
docker compose down

# Removendo também o volume local do banco (DESTRUTIVO para dados locais)
docker compose down -v
```

## Ambiente descartável de testes (`compose.test.yaml`)

Para testes automatizados, utilize `compose.test.yaml`, que sobe apenas um PostgreSQL em `tmpfs` na porta `127.0.0.1:15432` (configurável via `MEM_TEST_POSTGRES_PORT`) sem tocar nos dados da stack de desenvolvimento:

```bash
docker compose -f compose.test.yaml up -d --wait
docker compose -f compose.test.yaml down -v
```
