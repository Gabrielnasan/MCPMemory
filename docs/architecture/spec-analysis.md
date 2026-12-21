# Análise Técnica da Especificação, Inconsistências e Riscos

Este documento registra a revisão crítica de [spec.md](../../spec.md) e [AGENTS.md](../../AGENTS.md) realizada antes do início da implementação, destacando inconsistências encontradas, trade-offs técnicos e riscos a monitorar ao longo da entrega até a v1.0.

> Nenhuma alteração foi feita em `spec.md` ou `AGENTS.md`. Os pontos que exigem decisão de produto estão sinalizados para aprovação do mantenedor.

## 1. Inconsistência na numeração dos cenários de teste (T01–T19 vs T01–T25)

- **Achado:** tanto `spec.md` (seção 8) quanto `AGENTS.md` definem exatamente **19 cenários de aceitação (`T01`–`T19`)**. A solicitação do projeto mencionou `T01`–`T25`.
- **Análise:** não há cenários `T20`–`T25` definidos na especificação atual, embora existam requisitos explícitos nas seções 3.4, 4, 7 e na seção de segurança que merecem cobertura dedicada.
- **Proposta para aprovação (sem alterar `spec.md` ainda):**
  - **T20:** Exportação e importação JSONL com remapeamento de pontas de relações e relato de vínculos órfãos (seção 7).
  - **T21:** Backup com retenção e restauração isolada reaplicando exclusões antes de servir dados (seção 7).
  - **T22:** Isolamento entre projetos por RLS no PostgreSQL usando papel de runtime sem `SUPERUSER` e sem `BYPASSRLS` (seção 4).
  - **T23:** Recuperação por fotografia consistente na revisão `S` com troca atômica preservando rascunhos locais (seção 3.4).
  - **T24:** Ciclo de migrações Alembic (`upgrade` → `downgrade` → `upgrade`) e recuperação de atualização interrompida (AGENTS.md).
  - **T25:** Alerta de possíveis credenciais na prévia de publicação e ausência de texto privado/tokens em logs e telemetria (seções 2.1 e 4).

## 2. Organização de pacotes (`src/mcpmemory/` vs `src/domain/`)

- **Achado:** `AGENTS.md` sugere caminhos como `src/domain/`, `src/server/` e `src/client/` diretamente sob `src/`.
- **Análise:** colocar vários pacotes de topo genéricos (`domain`, `server`, `client`) diretamente em `src/` cria risco de colisão de nomes no ambiente Python ao instalar o pacote e dificulta o empacotamento padrão com `hatchling`.
- **Decisão:** adotar o layout `src/mcpmemory/{domain,server,client,adapters,graph,retrieval}/`, preservando exatamente a divisão de responsabilidades proposta em `AGENTS.md` (registrado no [ADR 0002](../adr/0002-modular-monolith-python-stack.md)).

## 3. Fronteira de aprovação humana quando a superfície é uma CLI local

- **Risco crítico:** na fase MVP (antes do painel web F16), um agente de programação com acesso a terminal/shell no mesmo usuário do sistema operacional poderia teoricamente invocar `mem review` ou `mem publish` diretamente, ou ler arquivos de credenciais no disco do usuário.
- **Mitigações planejadas (F03–F06):**
  1. Exigir TTY interativo real e digitação de um código de desafio aleatório de uso único para confirmar revisões e publicações na CLI.
  2. Configurar os hooks (F06) para negar execução de subcomandos privilegiados da CLI (`mem review --confirm`, `mem publish`, `mem project delete/clear`) e leitura do arquivo de credenciais locais.
  3. Oferecer armazenamento opcional de token no keyring do sistema operacional.
- **Transparência:** mesmo com essas camadas, a CLI no mesmo usuário do SO não é uma fronteira criptográfica absoluta contra um processo com shell irrestrito. Essa limitação será declarada explicitamente na documentação; o painel web pós-MVP (F16) com sessão autenticada separada oferecerá uma superfície humana mais forte.

## 4. Latência e disponibilidade na checagem `reviewed = applied = head`

- **Risco:** consultar o servidor antes de cada operação de escrita coberta adiciona latência de rede por escrita e bloqueia o modo estrito quando há queda de conectividade.
- **Decisão:** manter a exigência estrita conforme `spec.md` seção 2.3 (integridade acima de conveniência), configurando timeouts curtos no cliente HTTP, feedback claro em caso de erro de rede e suporte à exceção offline explícita por sessão quando autorizada pelo projeto (F05).

## 5. Limite técnico dos hooks em clientes de IA

- **Risco:** adaptadores de hooks (Claude Code / Codex) protegem apenas ferramentas interceptadas; um editor externo, terminal separado ou hook desativado continua fora de alcance, e existe uma pequena janela temporal entre a checagem e a escrita.
- **Mitigação:** validar cobertura real de ferramentas na versão instalada do cliente, declarar explicitamente “somente aviso” onde não houver bloqueio confiável e manter a validação transacional obrigatória no servidor como última linha de defesa.

## 6. Concorrência de I/O no FastAPI com SSE futuro

- **Análise:** endpoints REST síncronos sobre `psycopg` 3 síncrono executam no threadpool do Starlette/FastAPI e simplificam drasticamente transações e testes determinísticos. Entretanto, conexões SSE de longa duração (F12) esgotariam o threadpool se implementadas de forma síncrona.
- **Decisão:** manter o núcleo HTTP/DB síncrono e isolar o streaming SSE em F12 como endpoint assíncrono dedicado (usando `psycopg` async ou `LISTEN/NOTIFY` com conexão assíncrona separada).

## 7. Configuração linguística da busca textual no PostgreSQL

- **Questão em aberto para F08:** o projeto mistura termos em português (ex.: *arestas*, *pilastras*) e identificadores de código em inglês (`validateEdge`). Usar apenas o dicionário `portuguese` pode distorcer identificadores técnicos; usar apenas `simple` perde radicalização em português.
- **Direção recomendada:** combinar busca exata em identificadores/símbolos preservados com índice textual configurável (`simple` + opcional `portuguese` com `unaccent`), a ser validado em F08.

## 8. `pgvector` exige imagem PostgreSQL distinta

- **Análise:** a imagem oficial `postgres:17-alpine` não inclui a extensão `pgvector`.
- **Decisão:** manter `postgres:17-alpine` na instalação padrão (sem dependência de IA/vetores) e introduzir um perfil opcional de Docker Compose (`pgvector/pgvector:pg17`) somente na funcionalidade F15.

## 9. Serialização por projeto (`SELECT ... FOR UPDATE`)

- **Análise:** serializar publicações por projeto garante sequência contígua sem lacunas, mas limita a taxa de escrita simultânea dentro de um único projeto.
- **Avaliação:** totalmente adequado para a escala inicial (duplas e equipes de engenharia onde publicações são humanas/seletivas). Projetos distintos continuam avançando em paralelo e tarefas pesadas (notificações, indexação) ocorrem fora da transação.

## 10. Risco operacional de workspace dentro do OneDrive

- **Observação ambiental:** o diretório atual do repositório reside sob `OneDrive\Documents\MCPMemory`. A sincronização em nuvem do OneDrive sobre `.git/`, `.venv/` e arquivos SQLite temporários pode causar contenção de locks de arquivo no Windows e tráfego desnecessário.
- **Recomendação:** considerar mover o clone de desenvolvimento para um diretório local fora do OneDrive (ex.: `C:\dev\MCPMemory`) ou pausar a sincronização dessa pasta para evitar falhas intermitentes de arquivo em uso.

## 11. Compatibilidade de versões Python (3.12, 3.13 e 3.14)

- **Observação ambiental:** o ambiente local possui Python 3.14 instalado no sistema, o `uv` resolveu o ambiente virtual com CPython 3.12.13, e a imagem Docker usa `python:3.13-slim`.
- **Mitigação:** o `pyproject.toml` declara `requires-python = ">=3.12"`, e a CI executa a suíte de testes em matriz abrangendo Python `3.12` e `3.14` para detectar quebras de compatibilidade antecipadamente.
