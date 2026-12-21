# ADR 0006 — Armazenamento Local em SQLite e Estratégia de Busca Textual

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O cliente local precisa operar offline, manter notas privadas e rascunhos separados do espelho da equipe, garantir transações atômicas ao aplicar páginas de eventos e suportar busca textual rápida e grafo explícito sem exigir serviços externos ou modelos de IA.

## Alternativas consideradas

1. **Arquivos JSON/Markdown soltos em disco:** vulnerável a corrupção em quedas no meio da escrita, sem transações ACID para atualizar projeção + eventos + cursor `applied` juntos, e lento para busca textual e percursos de grafo.
2. **SQLAlchemy + Alembic também no cliente SQLite:** aumenta sobrecarga de empacotamento e manutenção de dois conjuntos distintos de migrações Alembic para bancos de finalidades diferentes.
3. **Biblioteca padrão `sqlite3` (modo WAL, chaves estrangeiras ativadas, migrações por `PRAGMA user_version`) + FTS5 local e `tsvector` no PostgreSQL:** zero dependências extras, transações atômicas por página e busca textual nativa nos dois lados.

## Decisão

Utilizar `sqlite3` da biblioteca padrão no cliente (F03+), com:

- Separação física ou lógica estrita por conta e projeto, mantendo tabelas distintas para notas privadas, rascunhos, fila de saída aprovada, espelho compartilhado, eventos, cursores (`applied`) e confirmações por sessão (`reviewed`).
- Evolução de esquema local controlada por `PRAGMA user_version` e migrações transacionais versionadas no próprio cliente.
- Busca textual padrão (F08) implementada com coluna `tsvector` gerada/atualizada na própria transação no PostgreSQL e índice FTS5 no SQLite, priorizando correspondência exata de identificadores e símbolos antes do ranqueamento textual.

## Consequências

- **Positivas:** cliente leve e autônomo, atualizações de página estritamente atômicas (impedindo avanço de `applied` sobre páginas incompletas — T05), funcionamento offline integral e busca textual 100% independente de embeddings ou LLMs.
- **Negativas:** exige manter disciplina na paridade das consultas SQL entre PostgreSQL e SQLite (especialmente em F08 busca textual e F09 percursos de grafo), mitigada por testes que exercitam ambos os backends.
