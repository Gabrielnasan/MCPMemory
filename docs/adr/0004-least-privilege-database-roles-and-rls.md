# ADR 0004 — Papéis PostgreSQL de Menor Privilégio e Row-Level Security (RLS)

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

A seção 4 de [spec.md](../../spec.md) exige isolamento rigoroso entre projetos e usuários, incluindo defesa em profundidade via *Row-Level Security* (RLS) no PostgreSQL com um papel de execução sem privilégios de proprietário ou `BYPASSRLS`, além de contexto de usuário restrito à transação.

Se a aplicação rodar com o mesmo papel proprietário das tabelas ou com superusuário, qualquer bug em uma cláusula `WHERE` contornaria o RLS silenciosamente (pois donos de tabela e superusuários ignoram RLS por padrão no PostgreSQL).

## Alternativas consideradas

1. **Papel único para migrações e runtime:** simples inicialmente, mas anula a garantia do RLS (a menos que se aplique `FORCE ROW LEVEL SECURITY` em toda tabela e ainda mantendo privilégios de DDL em runtime).
2. **Isolamento apenas na camada de aplicação (FastAPI):** frágil contra esquecimentos em consultas SQL novas, buscas, exportações ou jobs assíncronos.
3. **Separação estrita entre `mem_owner` (migrações) e `mem_app` (runtime `NOSUPERUSER NOBYPASSRLS`) + RLS com `SET LOCAL`:** impede DDL em runtime e garante que o próprio PostgreSQL imponha políticas de isolamento em cada transação.

## Decisão

Separar os papéis do PostgreSQL desde a fundação (F00):

- `postgres`: superusuário usado apenas no bootstrap inicial do contêiner/servidor.
- `mem_owner`: `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE`, proprietário do banco `mem`, usado exclusivamente pelo Alembic para executar migrações DDL.
- `mem_app`: `LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`, usado pela API em runtime com apenas `USAGE` no schema `public` e privilégios padrão de DML (`SELECT, INSERT, UPDATE, DELETE`) em tabelas e `USAGE, SELECT` em sequências.

A migração `0001_least_privilege_baseline` valida explicitamente em `pg_roles` que o papel de runtime existe e não possui `SUPERUSER` nem `BYPASSRLS`, e revoga `CREATE ON SCHEMA public FROM PUBLIC`. Em F01, as tabelas de domínio habilitarão RLS vinculado ao contexto transacional (`SET LOCAL app.user_id`).

## Consequências

- **Positivas:** defesa em profundidade real, impossibilidade de DDL acidental ou malicioso pela API, e detecção precoce de má configuração de papéis durante a migração.
- **Negativas:** exige provisionar dois papéis e duas variáveis de ambiente (`MEM_MIGRATION_DATABASE_URL` e `MEM_DATABASE_URL`) tanto em desenvolvimento quanto em CI e produção.
