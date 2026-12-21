# Visão Geral da Arquitetura

O **MCPMemory** é estruturado como um **monólito modular em Python**, seguindo os componentes definidos na seção 4 de [spec.md](../../spec.md) e as fronteiras de responsabilidade sugeridas em [AGENTS.md](../../AGENTS.md).

## Princípios arquiteturais

1. **Regras de negócio independentes de framework:** a lógica de operações, versões, conflitos, permissões e análise de impacto deve permanecer testável sem depender de FastAPI, CLI ou MCP.
2. **Fonte única de regras:** CLI, servidor MCP local e API HTTP compartilham os mesmos contratos e regras de validação, evitando divergências comportamentais.
3. **Log append-only por projeto:** clientes nunca enviam o estado inteiro para sobrescrever o servidor; toda publicação acrescenta uma operação ordenada transacionalmente no PostgreSQL.
4. **Privacidade local por padrão:** dados privados residem exclusivamente no SQLite do usuário; somente cópias explicitamente revisadas e aprovadas são transmitidas ao servidor.
5. **Independência de IA paga:** sincronização, busca textual e grafo explícito funcionam integralmente sem LLMs, APIs externas ou `pgvector`.

## Componentes e fronteiras

```mermaid
flowchart LR
    subgraph Local["Máquina do desenvolvedor"]
        CLI["CLI mem"]
        MCP["Servidor MCP (stdio)"]
        Hooks["Adaptadores de Hooks"]
        SQLite[("SQLite local")]
    end

    subgraph Server["Servidor compartilhado"]
        API["API FastAPI"]
        Worker["Trabalhador de jobs"]
        PG[("PostgreSQL (mem_app + RLS)")]
    end

    CLI --> SQLite
    MCP --> SQLite
    Hooks --> CLI
    CLI -->|"HTTPS + Token"| API
    MCP -->|"HTTPS + Token"| API
    API --> PG
    Worker --> PG
```

## Estrutura de pacotes

O pacote instalável reside em `src/mcpmemory/` (veja [ADR 0002](../adr/0002-modular-monolith-python-stack.md)). Os subpacotes são criados progressivamente conforme cada funcionalidade do [ROADMAP.md](../../ROADMAP.md) entra em desenvolvimento, evitando diretórios vazios prematuros:

| Caminho | Estado atual | Responsabilidade prevista |
|---|---|---|
| `src/mcpmemory/config.py` | Implementado (F00) | Configurações tipadas e validação segura de ambiente |
| `src/mcpmemory/server/` | Implementado (F00) | FastAPI, conexão PostgreSQL, transações, SSE e worker |
| `src/mcpmemory/client/` | Implementado (F00) | CLI `mem`, SQLite local, fila de saída, sincronização e revisão |
| `src/mcpmemory/domain/` | Planejado (F01+) | Operações, versões, regras de conflito e matriz de permissões |
| `src/mcpmemory/adapters/` | Planejado (F06–F07) | Servidor MCP local, hooks Claude Code/Codex e Git somente leitura |
| `src/mcpmemory/graph/` | Planejado (F09) | Vínculos explícitos, validação das pontas e percursos SQL |
| `src/mcpmemory/retrieval/` | Planejado (F08, F15) | Busca textual exata/FTS e busca híbrida opcional (RRF) |
| `migrations/` | Implementado (F00) | Migrações Alembic versionadas executadas sob `mem_owner` |
| `tests/` | Implementado (F00) | Testes unitários, integração com PostgreSQL real e concorrência |

## Fluxo de publicação e sincronização (alvo de F02–F03)

1. O usuário salva um rascunho no SQLite local (`mem save`), preservando ID estável e `base_rev`.
2. Ao publicar (`mem publish`), uma revisão humana exibe destino, público, texto e alertas de credenciais.
3. A API autentica o usuário, abre transação, bloqueia a linha do projeto (`SELECT ... FOR UPDATE`), valida geração/papel/idempotência/conflitos e atribui `rev = head + 1`.
4. O recibo retornado ao cliente registra o evento aceito, mas **nunca** avança o cursor `applied`.
5. O cliente executa sincronização paginada `(after, until]` em ordem crescente, aplica eventos contíguos no SQLite (incluindo eventos próprios) e só então avança `applied`.
6. A sessão de IA recebe o resumo do intervalo e aguarda confirmação humana para avançar `reviewed`.
