# Guia de Contribuição

Obrigado pelo interesse em contribuir com o **MCPMemory**. Este documento define o fluxo de trabalho, os padrões de código e as verificações obrigatórias do projeto.

## Antes de começar

1. Leia [spec.md](spec.md) e [AGENTS.md](AGENTS.md).
2. Consulte [ROADMAP.md](ROADMAP.md) para verificar dependências e evitar trabalho duplicado.
3. Confirme em `git status` e nas branches/PRs abertos se a funcionalidade já está em andamento.

## Estratégia de versionamento (GitHub Flow)

- A branch `main` permanece estável, funcional e protegida.
- **Nunca** desenvolva funcionalidades diretamente na `main`.
- Crie uma branch coesa a partir da `main` mais recente usando um dos prefixos:
  - `feat/<nome-da-funcionalidade>`
  - `fix/<nome-do-problema>`
  - `refactor/<nome-da-reestruturacao>`
  - `perf/<nome-da-otimizacao>`
  - `infra/<nome-da-infraestrutura>`
  - `security/<nome-da-correcao>`
- Agrupe ajustes de revisão, documentação e testes complementares na mesma branch enquanto o Pull Request estiver aberto.
- O merge exige aprovação explícita do mantenedor e todas as verificações obrigatórias aprovadas (preferencialmente via *Squash and Merge*).

## Convenção de commits

Utilizamos [Conventional Commits](https://www.conventionalcommits.org/) com mensagens em inglês, concisas e descritivas:

- `feat(sync): implement incremental event synchronization`
- `fix(memory): prevent concurrent updates from overwriting records`
- `test(sync): cover out-of-order event delivery`
- `refactor(storage): isolate persistence from domain logic`
- `docs(setup): document local installation`
- `perf(search): optimize memory retrieval`
- `ci: configure integration tests with PostgreSQL`
- `build(docker): add API image and Compose stacks`
- `chore: add pre-commit hooks`

## Padrões de idioma e código

- **Inglês:** nomes de variáveis, funções, classes, módulos, branches e mensagens de commit.
- **Português:** documentação para usuários, guias, ADRs, ROADMAP e explicações de desenvolvimento.
- **Python 3.12+:** type hints completos (`mypy --strict`), formatação e lint com `ruff`, validação nas fronteiras com `pydantic`, SQL parametrizado via SQLAlchemy 2 Core e migrações via Alembic.
- Não adicione dependências sem justificativa técnica clara.

## Checklist obrigatório antes de abrir um PR

Execute e confirme todas as verificações abaixo antes de submeter sua branch:

```bash
uv run --frozen ruff check .
uv run --frozen ruff format --check .
uv run --frozen mypy
docker compose --env-file .env.example config --quiet
docker compose -f compose.test.yaml config --quiet
git diff --check main...HEAD
```

Execute os testes com PostgreSQL descartável real (com `uv sync --all-groups --extra server`):

```bash
docker compose -f compose.test.yaml up -d --wait
MEM_TEST_ADMIN_DATABASE_URL=postgresql+psycopg://postgres:postgres@127.0.0.1:15432/postgres \
MEM_REQUIRE_POSTGRES=1 \
uv run --frozen pytest --cov --cov-report=term-missing
docker compose -f compose.test.yaml down -v
```

Verifique também:

- Cobertura geral mínima de **85%** (e **95%** para regras críticas de domínio).
- Nenhum segredo, token ou arquivo `.env` real no diff.
- Logs sem texto privado de memórias, senhas ou credenciais.
- Atualização de `ROADMAP.md`, `CHANGELOG.md` e documentação pertinente na mesma entrega.
- Alterações de requisitos fundamentais de [spec.md](spec.md) exigem justificativa e aprovação prévia do mantenedor.
