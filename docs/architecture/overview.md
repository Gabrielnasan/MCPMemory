# Visão Geral da Arquitetura

O **MCPMemory** é estruturado como um **monólito modular em Python**, com separação explícita entre o **cliente local nativo** (leve, sem Docker ou PostgreSQL) e o **servidor remoto Linux** (containerizado via Docker Compose com Caddy HTTPS e limites de recursos visando VPS de **1 vCPU e 1 GB de RAM**).

Não há painel web na versão 1.0: toda a operação cotidiana ocorre pela CLI `mem` e diretamente no chat de **Claude Code** e **Codex** por meio de **MCP (`stdio`)**, **Skills nativas** e **Hooks**.

## Princípios arquiteturais

1. **Local-first e cliente leve:** o cliente executa nativamente com Python 3.12+ e `uv`, armazena dados em SQLite e não exige Docker, PostgreSQL ou serviços externos no uso individual.
2. **Servidor remoto enxuto:** roda em Linux com Docker Engine + Docker Compose (`db` PostgreSQL, `migrate` Alembic, `api` FastAPI, `caddy` HTTPS e perfil `backup`), com orçamento agregado de memória inferior a 1 GB RAM.
3. **Regras de negócio únicas:** CLI, MCP, Skills e API compartilham as mesmas regras de domínio e validação, sem duplicação de lógica.
4. **Log append-only por projeto:** clientes nunca substituem o estado inteiro do servidor; cada publicação acrescenta uma operação ordenada transacionalmente no PostgreSQL.
5. **Privacidade e fronteira de confiança:** dados privados ficam no SQLite local; aprovação humana é obrigatória antes de compartilhar; credenciais nunca transitam no prompt do LLM; `off` nunca contorna a proteção obrigatória de projetos compartilhados.

## Componentes e fronteiras

```mermaid
flowchart LR
    subgraph Local["Máquina do desenvolvedor (Python + uv, sem Docker)"]
        Agent["Claude Code / Codex"]
        Skills["Skills nativas + Hooks"]
        CLI["CLI mem (19 subcomandos)"]
        MCP["Servidor MCP (stdio)"]
        SQLite[("SQLite local")]
        Emb["Embeddings locais (sob demanda)"]
    end

    subgraph Remote["Servidor remoto Linux (Docker Compose · meta 1 vCPU / 1 GB RAM)"]
        Caddy["Caddy (HTTPS / TLS · 96 MB)"]
        API["FastAPI + worker leve (256 MB)"]
        PG[("PostgreSQL 17 + RLS (320 MB)")]
        Backup["Backup pg_dump (perfil sob demanda)"]
    end

    Agent --> Skills
    Skills --> MCP
    Skills --> CLI
    MCP --> SQLite
    CLI --> SQLite
    MCP -.->|"sob demanda / idle unload"| Emb
    CLI -->|"HTTPS + Token"| Caddy
    MCP -->|"HTTPS + Token"| Caddy
    Caddy --> API
    API --> PG
    Backup --> PG
```

## Estrutura de pacotes

O pacote instalável reside em `src/mcpmemory/` (veja [ADR 0002](../adr/0002-modular-monolith-python-stack.md) e [ADR 0007](../adr/0007-local-native-client-and-lean-remote-server.md)). As dependências de servidor ficam isoladas no extra opcional `mcpmemory[server]`.

| Caminho | Estado atual | Responsabilidade |
|---|---|---|
| `src/mcpmemory/config.py` | Implementado (F00) | Configurações tipadas (`ServerSettings` com limites de pool) |
| `src/mcpmemory/server/` | Implementado (F00) | FastAPI, conexão PostgreSQL, transações, SSE e worker leve |
| `src/mcpmemory/client/` | Implementado (F00) | CLI `mem`, SQLite local, fila de saída, sincronização e revisão |
| `src/mcpmemory/domain/` | Planejado (F01+) | Operações, versões, regras de conflito e permissões |
| `src/mcpmemory/adapters/` | Planejado (F06–F07) | MCP (`stdio`), Skills nativas, Hooks (Claude Code/Codex) e Git de leitura |
| `src/mcpmemory/graph/` | Planejado (F09) | Vínculos explícitos, validação das pontas e percursos SQL |
| `src/mcpmemory/retrieval/` | Planejado (F08, F13) | Busca textual padrão e busca híbrida opcional com *idle unload* |
| `migrations/` | Implementado (F00) | Migrações Alembic executadas sob `mem_owner` |
| `docker/` | Implementado (F00) | `Dockerfile` multi-stage, `Caddyfile`, `initdb` e `backup.sh` |
| `tests/` | Implementado (F00) | Testes unitários, PostgreSQL real, concorrência, agentes e desempenho |

## Fluxo de publicação e sincronização (alvo de F02–F03)

1. O usuário salva um rascunho no SQLite local (`save`), preservando ID estável e `base_rev`.
2. Ao compartilhar (`share`), uma prévia humana exibe destino, público, texto e alertas de credenciais.
3. A API autentica o usuário, abre transação, bloqueia a linha do projeto (`SELECT ... FOR UPDATE`), valida geração/papel/idempotência/conflitos e atribui `rev = head + 1`.
4. O recibo retornado ao cliente registra o evento aceito, mas **nunca** avança o cursor `applied`.
5. O cliente executa `pull`/`sync` paginado `(after, until]` em ordem crescente, aplica eventos contíguos no SQLite (incluindo eventos próprios) e só então avança `applied`.
6. A sessão de IA recebe o resumo do intervalo e aguarda confirmação humana para avançar `reviewed`.
