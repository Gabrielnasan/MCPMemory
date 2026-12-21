# ADR 0001 — Registro de Decisões Arquiteturais (ADRs)

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O desenvolvimento do **MCPMemory** envolve escolhas estruturais sensíveis em concorrência, isolamento de dados, persistência local/remota, autenticação e empacotamento. Sem um registro explícito das motivações e trade-offs, futuras contribuições podem reintroduzir decisões já descartadas ou quebrar invariantes de [spec.md](../../spec.md).

## Alternativas consideradas

1. **Documentar decisões apenas em comentários de Pull Request ou mensagens de commit:** perde-se facilmente com o crescimento do histórico e dificulta a leitura para novos colaboradores.
2. **Consolidar tudo em um único documento gigante de arquitetura:** dificulta rastrear o histórico de mudanças e o porquê de cada escolha isolada.
3. **Adotar ADRs versionados em `docs/adr/`:** arquivos curtos, imutáveis após aceitação (substituídos por novos ADRs quando necessário), próximos ao código.

## Decisão

Registrar todas as decisões arquiteturais relevantes em `docs/adr/NNNN-titulo-curto.md`, utilizando a estrutura padronizada: **Status**, **Contexto / Problema**, **Alternativas consideradas**, **Decisão** e **Consequências**.

## Consequências

- **Positivas:** rastreabilidade histórica clara, onboarding mais rápido e revisão técnica fundamentada em cada PR.
- **Negativas:** exige disciplina para criar ou atualizar ADRs sempre que uma escolha estrutural for tomada ou revista.
