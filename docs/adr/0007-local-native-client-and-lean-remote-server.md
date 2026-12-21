# ADR 0007 — Cliente Local Nativo e Servidor Remoto Enxuto (VPS 1 vCPU / 1 GB RAM)

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O produto precisa atender dois perfis muito diferentes sem exigir infraestrutura pesada:

1. **Desenvolvedor individual / estação local:** deve instalar e usar a memória local sem Docker, PostgreSQL ou serviços externos, executando o servidor MCP localmente via `stdio` e processando embeddings localmente apenas sob demanda.
2. **Equipe pequena / servidor remoto Linux:** precisa sincronizar clientes por HTTPS com persistência confiável em PostgreSQL, proxy reverso TLS automático, backups, healthchecks, políticas de reinicialização e limites de recursos compatíveis com uma **VPS de 1 vCPU e 1 GB de RAM**.

Além disso, não haverá painel web na v1.0: toda a experiência interativa cotidiana ocorrerá pela CLI `mem` e diretamente no chat do agente via MCP, Skills e Hooks.

## Alternativas consideradas

1. **Exigir Docker Compose também na máquina do cliente:** cria barreira alta para uso individual e consome memória desnecessária em paralelo aos IDEs e agentes de IA.
2. **Empacotar FastAPI, SQLAlchemy, psycopg e Alembic como dependências obrigatórias do cliente:** infla a instalação local do cliente nativo e carrega dependências de servidor desnecessárias.
3. **Adicionar Nginx/Traefik + Redis + Celery + painel web no servidor:** inviabiliza a meta de 1 vCPU / 1 GB RAM e contraria o princípio KISS.
4. **Pacote base leve (`mcpmemory`) para o cliente + extra opcional `[server]` + stack remota enxuta com Caddy + FastAPI + PostgreSQL:** separa claramente os dois perfis mantendo um único monólito modular.

## Decisão

1. **Cliente local nativo:**
   - Executado nativamente com Python 3.12+ e `uv`, armazenando dados em SQLite local.
   - As dependências obrigatórias de `[project]` em `pyproject.toml` ficam restritas ao cliente (`httpx`, `pydantic`, `pydantic-settings`).
   - Dependências de servidor (`alembic`, `fastapi`, `psycopg[binary]`, `sqlalchemy`, `uvicorn`) ficam isoladas no extra opcional `mcpmemory[server]`.
   - O servidor MCP roda localmente via `stdio`.
   - Embeddings locais (F13) serão carregados apenas sob demanda e descarregados automaticamente após período de ociosidade (*idle unload*) para liberar RAM/CPU.
   - Não há necessidade de Docker, PostgreSQL ou serviços externos para uso individual.
2. **Servidor remoto Linux (Docker Engine + Docker Compose):**
   - Serviços containerizados com multi-stage builds otimizados: `postgres:17-alpine` (`db`), job `migrate` (`alembic upgrade head`), `api` FastAPI (1 worker Uvicorn, pool enxuto `pool_size=5`/`max_overflow=5`, `limit-concurrency=64`), `caddy:2-alpine` (HTTPS automático, cabeçalhos de segurança, `encode zstd gzip`, `admin off`) e serviço `backup` sob perfil dedicado (`pg_dump -Fc` + validação `pg_restore --list` + SHA-256 + retenção configurável).
   - Orçamento concorrente máximo definido em `compose.yaml`: `db` (`320m`, `0.50` CPU) + `api` (`256m`, `0.40` CPU) + `caddy` (`96m`, `0.15` CPU) = **`672m`** (< 1 GB RAM, reservando folga ao kernel Linux e ao cache de disco).
   - A API não expõe porta direta no host; todo tráfego externo passa pelo Caddy via HTTPS.
   - A meta de 1 vCPU / 1 GB RAM será validada empiricamente por testes de desempenho dedicados antes da release v1.0.
3. **Sem painel web na v1.0:** o painel web e a visualização interativa do grafo ficam fora do escopo da versão 1.0.

## Consequências

- **Positivas:** instalação local mínima e rápida via `uv`, isolamento verificado em CI (`client-standalone`), HTTPS automático sem certbot separado, menor consumo de RAM no servidor e zero serviços supérfluos.
- **Negativas:** instalações de servidor/desenvolvimento precisam especificar `--extra server`; o benchmark real sob carga em ambiente limitado a 1 vCPU / 1 GB RAM precisa ser executado e mantido em F14.
