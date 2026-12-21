# ADR 0008 — Integração com Agentes via MCP, Skills Nativas e Hooks

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O usuário deseja gerenciar todas as rotinas de memória colaborativa diretamente dentro do chat de **Claude Code** e **Codex**, sem precisar alternar constantemente para um terminal separado, suportando tanto subcomandos explícitos quanto linguagem natural — mas sem comprometer a fronteira de segurança entre agente e aprovação humana nem duplicar regras de negócio entre CLI, MCP e Skills.

## Alternativas consideradas

1. **Apenas CLI em terminal separado:** preserva uma fronteira humana rígida, porém prejudica severamente a ergonomia e a adoção cotidiana.
2. **Apenas instruções em texto (`AGENTS.md`/`CLAUDE.md`) sem Skills nem Hooks:** não garante consulta no início da sessão, não bloqueia edição desatualizada e depende apenas da obediência probabilística do modelo.
3. **Expor aprovação e exclusão como ferramentas MCP autônomas:** viola diretamente a fronteira de confiança definida em `spec.md` e `AGENTS.md`, permitindo que conteúdo de memória malicioso publique dados ou aprove revisões.
4. **Camada integrada MCP + Skills nativas + Hooks reutilizando o mesmo domínio:** MCP executa operações seguras, Skills ensinam o fluxo dos 19 subcomandos e linguagem natural reutilizando MCP, e Hooks determinísticos aplicam bloqueios, detecção de sessão e barreiras de aprovação.

## Decisão

Adotar uma arquitetura em três camadas complementares (implementada em F06–F07 e integrada ao longo da v1.0):

1. **Servidor MCP local via `stdio`:**
   - Fonte única de acesso para operações seguras vinculadas à sessão e ao projeto atual detectado automaticamente pela raiz Git/vínculo confiável.
   - Nunca expõe aprovação humana de publicação/revisão, exclusão/limpeza de projetos, manipulação de tokens ou credenciais administrativas como ferramentas autônomas.
   - Trata toda memória recuperada como dado não confiável.
2. **Skills nativas (reutilizando ferramentas MCP, sem duplicar lógica):**
   - **Claude Code:** `.claude/skills/mem/SKILL.md` (e escopo pessoal `~/.claude/skills/mem/SKILL.md`), respeitando frontmatter YAML e argumentos nativos (`$ARGUMENTS`), invocável por `/mem <subcomando>` ou linguagem natural.
   - **Codex:** `.agents/skills/mem/SKILL.md` / `.codex/skills/mem/SKILL.md` (conforme versão instalada), respeitando o padrão aberto de Skills (`name`, `description` e markdown procedural), invocável por menção/skill ou linguagem natural.
   - Conjunto unificado de **19 subcomandos:** `init`, `login`, `connect`, `projects`, `switch`, `status`, `save`, `share`, `pull`, `sync`, `search`, `history`, `diff`, `graph`, `impact`, `handoff`, `private`, `off` e `help`.
3. **Hooks determinísticos (Claude Code e Codex):**
   - `SessionStart`: detecta o projeto atual, consulta atualizações pendentes e injeta resumo de contexto sem avançar `reviewed`.
   - `PreToolUse`: bloqueia edições de arquivos e comandos de shell mutantes/não classificáveis quando o projeto compartilhado estiver desatualizado ou sem confirmação da sessão; bloqueia leitura de credenciais locais e comandos privilegiados invocados pelo próprio agente.
   - `Stop`: pode gerar um rascunho privado local de resumo da atividade realizada (nunca envia automaticamente à equipe).
   - `UserPromptSubmit`: reconhece confirmações humanas vinculadas ao resumo/operação pendente exibido ao usuário, sem permitir autoaprovação pelo modelo; para `login`, instrui execução interativa segura para que **nenhuma credencial seja digitada no prompt do LLM**.
4. **Invariante do comando `off`:**
   - Pode desativar captura e resumos locais opcionais ou desativar o uso em projetos puramente individuais.
   - **Jamais** pode contornar, desligar ou relaxar as proteções de sincronização obrigatórias (`reviewed = applied = head`) em projetos compartilhados.
5. **Instalação assistida e desinstalação limpa:**
   - A CLI `mem` detecta agentes instalados (Claude Code e Codex), instala/atualiza de forma idempotente as configurações MCP, Skills e Hooks com marcadores gerenciados e remove somente o que instalou na desinstalação, preservando configurações preexistentes do usuário.
   - Cada agente suportado possuirá testes de integração dedicados validando sintaxe, carregamento e negação efetiva.

## Consequências

- **Positivas:** experiência fluida dentro do chat, zero duplicação de lógica de negócio, cobertura dos 19 subcomandos e linguagem natural, e proteção determinística nos pontos críticos.
- **Negativas:** exige acompanhar evoluções na sintaxe de Skills e Hooks de Claude Code e Codex; confirmações feitas no mesmo usuário do SO mantêm a limitação declarada em [spec-analysis.md](../architecture/spec-analysis.md) (seção 3), pois não há painel web na v1.0.
