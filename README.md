# MCPMemory

Memória colaborativa para agentes de IA, implementando a especificação em [spec.md](spec.md) sob as regras de engenharia de [AGENTS.md](AGENTS.md).

O objetivo do projeto é conectar agentes de programação de pessoas diferentes a uma memória compartilhada por projeto, com privacidade local por padrão, compartilhamento seletivo com revisão humana, sincronização incremental sem perda de contribuições concorrentes, busca textual independente de LLMs e grafo explícito de dependências.

## Estado atual

Este repositório encontra-se na fase **F00 — Fundação técnica do projeto** (`infra/project-foundation`):

- Estrutura de pacote Python (`src/mcpmemory/`) com `uv`, `ruff`, `mypy` (strict) e `pytest`.
- Aplicação FastAPI inicial com probes `GET /healthz` e `GET /readyz`.
- Ponto de entrada inicial da CLI `mem` (`mem --version`).
- Migração baseline do Alembic (`0001_least_privilege_baseline`) exigindo papéis PostgreSQL de menor privilégio (`NOSUPERUSER` e `NOBYPASSRLS`).
- Stack Docker Compose para desenvolvimento (`compose.yaml`) e PostgreSQL descartável para testes (`compose.test.yaml`).
- Pipeline de CI no GitHub Actions, Dependabot e `pre-commit`.

> **Aviso de proteção:** o cliente de memória (`mem status`, `mem check`, `mem sync`) ainda não está implementado nesta etapa; portanto, não há proteção ativa contra contexto desatualizado no repositório (conforme item 4 de [AGENTS.md](AGENTS.md)).

Consulte [ROADMAP.md](ROADMAP.md) para o plano completo até a versão 1.0.

## Requisitos

- Python 3.12 ou superior
- [uv](https://docs.astral.sh/uv/) (gerenciamento de ambiente e `uv.lock`)
- Docker e Docker Compose (para PostgreSQL descartável nos testes de integração e para o ambiente completo)

## Instalação para desenvolvimento

```bash
uv sync --all-groups
uv run --frozen mem --version
```

Para ativar as verificações locais de commit:

```bash
uv run --frozen pre-commit install
```

## Execução dos testes

### Somente testes unitários (sem PostgreSQL)

```bash
uv run --frozen pytest tests/unit
```

### Suíte completa com PostgreSQL descartável

Suba o PostgreSQL de testes (dados em `tmpfs`, porta `127.0.0.1:15432`, configurável via `MEM_TEST_POSTGRES_PORT`):

```bash
docker compose -f compose.test.yaml up -d --wait
```

Execute a suíte exigindo PostgreSQL real (no PowerShell):

```powershell
$env:MEM_TEST_ADMIN_DATABASE_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres"
$env:MEM_REQUIRE_POSTGRES = "1"
uv run --frozen pytest --cov --cov-report=term-missing
```

No Linux/macOS:

```bash
MEM_TEST_ADMIN_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres \
MEM_REQUIRE_POSTGRES=1 \
uv run --frozen pytest --cov --cov-report=term-missing
```

Ao terminar, derrube o contêiner de testes:

```bash
docker compose -f compose.test.yaml down -v
```

### Lint e verificação de tipos

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy
```

## Execução com Docker Compose

1. Copie `.env.example` para `.env` e ajuste as senhas (use caracteres seguros para URL).
2. Suba o banco, as migrações automáticas e a API:

```bash
docker compose up -d --build --wait
```

3. Verifique a saúde da API:

```bash
curl -fsS http://127.0.0.1:8000/healthz
curl -fsS http://127.0.0.1:8000/readyz
```

4. Para encerrar:

```bash
docker compose down
```

## Documentação

- [Especificação do produto](spec.md)
- [Instruções para agentes](AGENTS.md)
- [Roadmap para v1.0](ROADMAP.md)
- [Visão geral da arquitetura](docs/architecture/overview.md)
- [Análise crítica da especificação e riscos](docs/architecture/spec-analysis.md)
- [Registros de decisões arquiteturais (ADRs)](docs/adr/0001-record-architecture-decisions.md)
- [Documentação da API](docs/api/README.md)
- [Estratégia de testes](docs/testing/strategy.md)
- [Guia de implantação local com Compose](docs/deployment/local-compose.md)
- [Guia de contribuição](CONTRIBUTING.md)
- [Política de segurança](SECURITY.md)
- [Histórico de alterações](CHANGELOG.md)

## Licença

Licenciado sob a [Apache License 2.0](LICENSE) (provisória na fase de fundação; sujeita à confirmação do mantenedor).
