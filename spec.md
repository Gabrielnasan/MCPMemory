# Memória colaborativa para agentes de IA

**Especificação de produto e engenharia · v0.4 · base de implementação**

O produto conecta agentes de programação de contas diferentes a uma memória comum por projeto. Cada pessoa decide o que publicar. Uma sessão consegue retomar uma tarefa, descobrir o que mudou e identificar o código que sustenta uma decisão. O primeiro uso é a dupla do LEDS. O mesmo cliente deve funcionar em projetos pessoais, acadêmicos e de outras equipes.

**Regra central** — cada publicação descreve apenas a contribuição do autor. O servidor ordena as contribuições. Cada cliente reconstrói a visão do projeto a partir das mudanças que ainda não aplicou. Uma cópia antiga nunca substitui o projeto.

## 1. O caso que define a primeira entrega

Gabriel e o parceiro abriram o mesmo projeto na revisão 40. O parceiro trabalhou enquanto a atualização de Gabriel ainda não havia chegado, por exemplo em um editor externo. Os números abaixo são revisões do projeto, independentes de commits Git.

| Passo | Ação | Servidor | Cópia do parceiro |
|---|---|---|---|
| 1 | Ambos sincronizam | 40 | Aplicada até 40 |
| 2 | Gabriel publica “Implementei o sistema de arestas” | 41, item A | Continua em 40 |
| 3 | O parceiro salva “Implementei o sistema de pilastras” | 41 | Rascunho B privado, criado sobre 40 |
| 4 | Ele revisa e publica somente B | 42, itens A e B | Recibo de B em 42, cópia ainda em 40 |
| 5 | O cliente busca tudo após 40 até 42 | 42 | Aplica A e B, associa B ao rascunho pelo ID |
| 6 | A sessão recebe o resumo e confirma a revisão | 42 | A e B aparecem uma vez cada. Edição liberada se o servidor ainda estiver em 42 |

**Mensagem após o passo 4**

> Pilastras foi publicado na revisão 42. Sua cópia está na 40. Há duas mudanças para sincronizar, incluindo uma de Gabriel. Seu trabalho está salvo.

**Mensagem após o passo 5**

> Gabriel implementou arestas. Você implementou pilastras. A compatibilidade entre os dois sistemas ainda precisa ser verificada. Revise as mudanças para continuar.

O cliente de Gabriel também recebe B no próximo ciclo. Uma revisão recebida como resposta de publicação nunca avança o cursor de leitura. Pular de 40 para 42 com base no recibo perderia A. Uma busca semântica também pode omitir A e por isso não participa da sincronização.

## 2. Experiência e limites

### 2.1 Identidade, projeto e privacidade

- Cada pessoa entra com sua própria identidade. Cada projeto pertence a um espaço de trabalho e tem membros com papel de leitor, colaborador ou proprietário. Uma pessoa pode participar de vários espaços.
- O vínculo local associa um diretório de trabalho verificado ao servidor e ao UUID de projeto. Usar configuração local do usuário para credenciais e vínculos confiáveis. Um arquivo do repositório pode sugerir um ID, mas nunca trocar o servidor ou enviar dados por conta própria.
- Cada sessão fixa servidor, usuário, dispositivo, projeto e diretório de trabalho. Trocar de projeto exige nova sessão de IA ou contexto comprovadamente limpo. Interromper assinaturas antigas e preservar filas no projeto de origem. Dois terminais podem usar projetos distintos simultaneamente.
- **Privado por padrão.** Notas, conversas e rascunhos privados ficam em SQLite local, separados por conta e projeto. O cliente local roda nativamente com Python e `uv` sem exigir Docker, PostgreSQL ou serviços externos no uso individual. Uma pessoa com acesso administrativo à máquina pode acessar dados locais conforme as permissões do sistema. Não prometer sigilo contra o administrador do dispositivo.
- **Publicação seletiva.** Mostrar destino, público, texto, referências e anexos antes de publicar. Oferecer seleção e edição por item, com alerta para possíveis credenciais. Enviar uma cópia aprovada. Editar o original privado depois não altera a cópia da equipe. Transcrições completas ficam fora do fluxo padrão.
- **Visibilidade da equipe.** Todos os eventos do projeto são visíveis aos membros atuais, inclusive o histórico disponível ao ingressar. Não misturar eventos privados nesse fluxo. Para separar públicos, criar outro projeto. Resultados privados não podem entrar em resumos, sugestões, eventos ou índices remotos sem aprovação específica.
- No modo individual, o mesmo cliente funciona sem conta remota. Em um projeto de equipe, desativar a captura privada não desativa a proteção contra contexto atrasado.

### 2.2 Comandos e integração no chat dos agentes

O executável é `mem`, com instalação simplificada via `uv`/CLI. O usuário também deve conseguir operar todas as rotinas diretamente dentro do chat do agente (**Claude Code** e **Codex**) por meio de **MCP local (`stdio`)**, **Skills nativas** e **Hooks**, inclusive em linguagem natural, evitando abrir um terminal separado para operações rotineiras. As Skills reutilizam as ferramentas MCP e as regras de negócio existentes, sem duplicar lógica.

| Subcomando | Efeito observável |
|---|---|
| `init` | Detecta agentes instalados (Claude Code e Codex), inicializa o SQLite local e instala/configura MCP, Skills e Hooks de forma assistida e reversível (com desinstalação limpa) |
| `login` | Configura a identidade/token pessoal do servidor via HTTPS de forma segura, sem nunca trafegar credenciais no prompt do LLM |
| `connect` | Vincula automaticamente o diretório/raiz Git atual ao servidor HTTPS e ao UUID do projeto remoto |
| `projects` | Lista projetos autorizados e exibe o projeto associado ao diretório atual |
| `switch` | Troca o projeto do vínculo local exigindo sessão limpa e preservando filas do projeto anterior |
| `status` | Mostra projeto atual, conectividade, revisão do servidor (`head`), `applied` e `reviewed` na sessão |
| `save` | Registra rascunho ou nota localmente no SQLite com ID estável e `base_rev` (nunca envia à equipe) |
| `share` | Abre prévia de compartilhamento com alerta de credenciais e envia apenas o item aprovado após confirmação humana |
| `pull` | Baixa novidades em ordem crescente sem sobrescrever rascunhos locais |
| `sync` | Executa `pull` em ordem, concilia recibos, prepara resumo e orienta a revisão da sessão |
| `search` | Busca textual (e híbrida opcional) no projeto atual, distinguindo origem, visibilidade e revisão aplicada |
| `history` | Lista o histórico ordenado de eventos e revisões do projeto ou de uma memória específica |
| `diff` | Compara versões de uma memória, ou base local vs revisão remota, evidenciando conflitos |
| `graph` | Consulta os vínculos explícitos confirmados (`get_relations`) de entrada ou saída |
| `impact` | Lista dependentes e testes afetados em até dois saltos (`get_impact`), com caminhos e fontes |
| `handoff` | Gera rascunho privado de resumo de continuidade da sessão (tarefa, mudanças, testes e pendências) para revisão antes de compartilhar |
| `private` | Gerencia notas e rascunhos estritamente privados, garantindo que permaneçam fora de índices remotos |
| `off` | Pausa captura e resumos automáticos locais opcionais. **Nunca** contorna ou desliga as proteções de sincronização obrigatórias (`reviewed = applied = head`) em projetos compartilhados |
| `help` | Exibe ajuda contextual dos subcomandos, exemplos em linguagem natural e estado das integrações instaladas |

Operações equivalentes de administração de projetos (`mem project create/list/archive/clear/delete`) e vínculos (`mem link`) permanecem acessíveis pela CLI confiável seguindo as confirmações da seção 7. As Skills devem respeitar a sintaxe nativa de cada ferramenta (Claude Code: `.claude/skills/` com frontmatter YAML e `$ARGUMENTS`; Codex: `.agents/skills/` / `.codex/skills/` no padrão Agent Skills) e suportar identificação automática do projeto atual pelo diretório/raiz Git.

### 2.3 Proteção contra contexto atrasado

Padrão de equipe **estrito**. O cliente separa três marcadores.

| Marcador | Escopo | Quando avança |
|---|---|---|
| `head` | Projeto no servidor | Transação de publicação confirmada |
| `applied` | Cópia local por servidor, conta, dispositivo e projeto | Eventos contíguos e projeção gravados juntos no SQLite |
| `reviewed` | Sessão de IA e projeto | Resumo entregue à sessão e revisão confirmada por uma pessoa |

Uma sessão nova começa sem `reviewed`. Na primeira entrada, apresentar um resumo do estado vigente e das tarefas abertas. Depois, apresentar as mudanças posteriores à revisão confirmada naquela sessão, mesmo se outro terminal já tiver atualizado o SQLite. Para sessões novas, uma marca pessoal de leitura pode destacar novidades. Essa marca nunca autoriza edição.

1. Ao abrir ou retomar a sessão, consultar o servidor e tentar sincronizar automaticamente. Se nada mudou em uma sessão já confirmada, não pedir confirmação novamente. Uma compactação que perde o contexto exige reinjeção do resumo.
2. Antes de cada operação de escrita coberta, consultar a revisão corrente e as permissões. Liberar somente com acesso de escrita, projeto ativo, mesma geração, `reviewed = applied = head` e sem conflito pendente da sessão na tarefa. Bloquear também comandos de shell potencialmente mutantes se não for possível classificá-los com segurança.
3. Em caso de atraso, impedir a ferramenta de executar, exibir autor, itens e ação para sincronizar. Permitir leitura, consulta de estado, preservação de rascunhos e recuperação de trabalho já realizado. Confirmar pelo painel ou CLI confiável, nunca por uma afirmação da IA. Verificar novamente antes de liberar. Se a revisão mudou durante a leitura, apresentar o novo intervalo.
4. Sem rede, manter leitura e salvamento local. Bloquear escrita assistida no modo estrito. Um usuário pode habilitar trabalho offline explicitamente por sessão quando o projeto permitir. Marcar a base antiga e exigir reconciliação na reconexão. Nenhum envio automático de material privado.
5. Se o resumo for grande, paginar com contagem, autores e títulos de todas as mudanças. A confirmação cobre as páginas apresentadas. Uma busca top-k não substitui esse resumo. A confirmação registra entrega e ciência, sem presumir compreensão da IA ou da pessoa.

**Alcance da garantia.** Adaptadores de Codex e Claude Code devem usar os ganchos de início (`SessionStart`), submissão do usuário (`UserPromptSubmit`), pré-execução (`PreToolUse`) e encerramento (`Stop`, gerando apenas rascunhos privados locais de atividade). A CLI oferece `mem check` com código de saída diferente de zero se não puder validar a base. O comando `off` nunca desativa a checagem obrigatória em projetos compartilhados. Expor quais caminhos de edição foram testados. Sem interceptação confiável, indicar “somente aviso” e nunca afirmar proteção integral. Um servidor MCP isolado não controla um editor externo, um hook desativado ou uma escrita já iniciada. Existe uma janela entre a checagem e a ação. A validação transacional da publicação continua obrigatória em todos os clientes.

**Git.** Sincronizar memórias não executa checkout, merge, pull ou push. Mostrar branch, commit e estado de integração quando disponíveis. Sinalizar commit ausente, divergente ou trabalho sem commit. A compatibilidade do código depende dos testes e da revisão do repositório.

## 3. Contrato de sincronização

### 3.1 Unidade de publicação

Cada operação trata um item. Selecionar vários itens gera várias operações e uma lista de resultados individuais. A API não aceita substituição do projeto inteiro. O autor vem da autenticação. A geração identifica a versão da coleção após uma limpeza. Exemplo de criação independente do item B, com IDs ilustrativos.

```json
{
  "operation_id": "018f0000-0000-7000-8000-000000000042",
  "generation": 1,
  "base_rev": 40,
  "kind": "create",
  "memory_id": "018f0000-0000-7000-8000-000000000002",
  "expected_version": null,
  "payload": {
    "type": "handoff",
    "title": "Sistema de pilastras",
    "body": "Implementei pilastras. Falta testar a conexão com as arestas.",
    "components": ["pilastras"],
    "task": "LEDS-18",
    "branch": "feature/pilastras",
    "commit": null
  }
}
```

Resposta para o passo 4. O servidor não assume que o cliente já incorporou as mudanças.

```json
{
  "operation_id": "018f0000-0000-7000-8000-000000000042",
  "generation": 1,
  "event_rev": 42,
  "item_version": 1,
  "head_at_commit": 42,
  "previous_head": 41,
  "behind_at_submit": true,
  "sync_required": true
}
```

O autor pode registrar que implementou pilastras sem declarar a integração aprovada. Uma mudança de contrato que invalida arestas exige revisão específica. Preservar a base original do trabalho mesmo depois de uma sincronização local.

### 3.2 Concorrência e conflitos

| Situação | Resultado do servidor | Ação do cliente |
|---|---|---|
| Novo ID independente, base antiga | Acrescenta o evento, informa atraso | Mantém cursor e busca o intervalo completo |
| Mesmo `operation_id`, mesmo autor, projeto, geração e corpo | Devolve recibo original, sem duplicar | Reaproveita o resultado e sincroniza |
| Mesma chave de operação com corpo diferente | `409 idempotency_mismatch` | Exibe erro e exige nova aprovação para novo conteúdo |
| Novo envio com ID de item já ocupado | `409 item_exists` | Preserva o rascunho e compara as versões |
| Alteração ou remoção de item | Exige base corrente e `expected_version` igual à versão ativa | Em divergência, `409 stale_base` ou `409 version_conflict` e revisão manual |
| Criação com chave exclusiva já ocupada, por exemplo uma decisão vigente sobre a mesma interface | `409 key_conflict` | Mostra a decisão existente e oferece proposta de revisão |
| Dois relatos distintos sobre o mesmo componente | Mantém ambos e sinaliza possível sobreposição | Revisar fontes. Sem fusão ou descarte por similaridade |
| Geração antiga, base futura, projeto arquivado ou apagado | Recusa a alteração | Quarentena local e instrução explícita de recuperação |

Para resolver conflitos, exibir a base conhecida, o texto local e o texto vigente, com autor e versão. Oferecer manter a versão remota, publicar relato separado quando permitido ou preparar uma nova revisão aprovada. Uma resolução usa nova chave de operação, versão esperada atualizada e referência às fontes. Nunca sobrescrever por horário de chegada. Semelhança por IA é apenas uma pista. Dois relatos preservados ainda podem discordar tecnicamente.

### 3.3 Transação no servidor

Para a escala inicial, serializar gravações por projeto no PostgreSQL. Projetos diferentes podem avançar em paralelo.

1. Autenticar, validar formato e limites, iniciar transação e bloquear a linha do projeto com `SELECT ... FOR UPDATE`. Mudanças de membro, arquivamento e limpeza obedecem à mesma ordem de bloqueio.
2. Revalidar associação, papel, estado, geração e aprovação vinculada ao conteúdo. Em repetição de operação já aceita, verificar autorização atual e devolver o recibo correspondente antes de reavaliar a base. A aprovação original consumida não impede a repetição idempotente do mesmo envio.
3. Recusar `base_rev > head`. Aplicar a matriz de conflitos. Criação independente atrasada é permitida somente para registros aditivos. Validar referências obrigatórias e impedir reutilização de IDs removidos.
4. Atribuir `rev = head + 1` dentro da transação. Gravar revisão do item, projeção atual, evento, novo contador, recibo e trabalho de notificação/indexação juntos. Uma falha desfaz o conjunto. Evitar sequências globais ou relógios como cursor contíguo.
5. Depois do commit, entregar notificações e atualizar índices derivados de modo idempotente. Não aguardar uma LLM ou um serviço de embeddings enquanto houver bloqueio. Em timeout após envio, repetir os mesmos bytes lógicos com o mesmo ID. Não criar uma segunda operação.

### 3.4 Baixar sem perder mudanças

- Consultar `GET /v1/projects/{id}/status`. Fixar `until = head` para o ciclo. Solicitar `GET /v1/projects/{id}/events?generation=1&after=40&until=42&limit=100`. A faixa é aberta à esquerda e fechada à direita. Resposta crescente com eventos, `next_after` e `has_more`.
- Incluir eventos do próprio usuário e marcadores de remoção. Não filtrar a sequência por autor, tipo ou relevância. Uma notificação pode ser perdida, repetida ou chegar fora de ordem. Ela apenas dispara a consulta.
- Validar conta, projeto, geração e continuidade. Dentro de uma transação SQLite por página, aplicar por ID e versão, guardar o evento, reconciliar recibos e atualizar `applied` até a última revisão contígua. Ignorar duplicatas idênticas. Parar diante de lacuna ou duplicata divergente. Nunca avançar o cursor por uma página incompleta.
- Manter rascunhos e fila de saída em tabelas distintas da projeção recebida. Enquanto houver confirmação de envio sem sincronização, mostrar “publicado, aguardando atualização”. Conciliar o item próprio pelo ID e pela operação. Não deduplicar por título.
- Ao fim, verificar o servidor novamente. Se outra publicação ocorreu, continuar a partir do limite anterior. Permitir cancelar e retomar sem liberar a escrita antecipadamente. Uma única rotina por cópia local aplica páginas por vez.
- Na primeira instalação ou com cursor expirado, obter uma fotografia consistente da geração na revisão S. Construir uma projeção temporária validada e trocar apenas a cópia compartilhada, atomicamente. Preservar rascunhos e bases locais, buscar eventos após S e exigir nova revisão. Nunca aceitar uma fotografia enviada pelo cliente como estado oficial.
- Notificar pelo painel ou cliente local via SSE, com reconexão e consulta no início de sessão. Quando SSE falhar, consultar periodicamente enquanto o projeto estiver aberto. Eventos de aviso levam somente projeto e revisão ao destinatário autorizado. Usar a caixa de entrada persistente para quem estava offline.

## 4. Componentes e armazenamento

| Componente | Responsabilidade |
|---|---|
| Cliente local nativo (Python + `uv`) | CLI `mem`, SQLite local, fila de saída, sincronização HTTPS, MCP local via `stdio`, Skills e Hooks para Claude Code e Codex. Uso individual sem Docker, PostgreSQL ou serviços externos |
| Proxy reverso Caddy (servidor remoto) | Terminação HTTPS automática (TLS), cabeçalhos de segurança, compressão e proxy reverso para a API |
| API FastAPI + trabalhador leve (servidor remoto) | Autorização, histórico ordenado, conflitos, avisos SSE, fila transacional de tarefas e endpoints de administração |
| PostgreSQL (servidor remoto) | Fonte compartilhada de eventos, versões, membros, relações e projeções, com isolamento por papéis de menor privilégio e RLS |

O **servidor remoto** executa em ambiente **Linux** usando **Docker Engine e Docker Compose**, com imagens otimizadas por *multi-stage builds*, volumes persistentes, healthchecks, políticas de reinicialização, backups verificáveis e limites de recursos visando compatibilidade com uma **VPS de 1 vCPU e 1 GB de RAM** (meta validada por testes de desempenho). A comunicação entre clientes e servidor ocorre exclusivamente via **HTTPS**, preservando funcionamento offline e sincronização posterior. Não exigir GPU, cadastro em provedor de LLM, Redis, painel web ou API paga na v1.0. O cliente usa a chave de acesso da pessoa, nunca as credenciais do banco. A dupla pode trabalhar em horários diferentes.

### Dados mínimos

| Tabela | Invariante |
|---|---|
| `projects` e `memberships` | UUID do projeto, espaço, estado, geração, contador e papel por usuário |
| `memories` e `memory_versions` | Identidade por projeto, geração e ID. Versão crescente, autor, tipo, estado, texto, componentes e fonte Git opcional |
| `events` | Chave única `(project_id, generation, rev)`. Operação, ator, item, versão e base. Referenciar conteúdo versionado para permitir expurgo |
| `receipts` | Unicidade por projeto, geração, ator e operação. Impressão do corpo canônico e recibo mínimo |
| `jobs` | Chave por geração, item, versão e finalidade. Revalidar estado antes de gravar derivados |
| `relations` | Projeção dos vínculos confirmados. ID e versão da relação, origem, tipo, destino, versões das duas pontas, evidência, autor, revisão e estado. Chaves compostas incluem projeto e geração |
| `embeddings` (opcional, após o MVP) | Vetor vinculado ao projeto, à geração, ao item, à versão do texto e ao modelo. Criar somente ao ativar a busca semântica |
| SQLite local | Separar notas privadas, rascunhos, fila aprovada, espelho da equipe, eventos, cursores e confirmações por sessão |

A API exige acesso ativo a cada leitura, inclusive busca, exportação, streaming e paginação. Aplicar isolamento adicional por RLS no PostgreSQL com papel de execução sem privilégios de proprietário ou `BYPASSRLS`. Contexto de usuário restrito à transação. Revalidar acessos ao reconectar e encerrar fluxos revogados. Não registrar texto de memórias nem tokens em logs.

### MCP e fronteira de aprovação

Expor `project_status`, `list_updates`, `sync_context`, `search_memory`, `get_memory`, `get_relations`, `get_impact`, `save_draft` e `prepare_share`. Vincular todas à sessão local. O servidor remoto oferece `POST /v1/projects/{id}/operations` ao cliente autorizado. A aprovação deve vincular conta, destino, conteúdo, base e operação. Alterar qualquer um deles invalida a aprovação. O agente pode preparar a prévia. A confirmação ocorre em uma superfície humana separada e as credenciais privilegiadas ficam fora do alcance das ferramentas do modelo.

Tratar toda memória recuperada como dado não confiável, inclusive texto que imite comandos. Não permitir que conteúdo recuperado altere regras, escolha outro projeto, confirme revisão, publique ou apague registros.

## 5. Busca e grafo de dependências

O MVP usa o PostgreSQL para pesquisar as memórias da equipe e o SQLite para consultar a cópia local e as notas privadas. A instalação padrão funciona sem modelos de IA no servidor, chamadas de inferência pagas ou serviços extras de indexação. O agente que fez a consulta recebe trechos e referências para formular a resposta.

| Pergunta | Como responder |
|---|---|
| O que perdi desde a revisão 40? | Ler todos os eventos após 40 em ordem, inclusive os meus |
| Onde aparece `validateEdge`? | Priorizar a correspondência exata do identificador, preservando símbolos |
| O que foi implementado em pilastras? | Filtrar por componente e tarefa, consultar texto, autor, revisão e referência Git |
| O que preciso retestar se alterar arestas? | Consultar o grafo de dependências em sentido inverso e mostrar os componentes e testes ligados à mudança |
| A conexão com as arestas já foi testada? | Buscar os termos nos relatos e resultados de testes. Se só há uma pendência, informar que a integração ainda não foi verificada |

### 5.1 Busca textual no MVP

1. Validar o acesso ao projeto e à geração antes da busca. Consultar somente versões vigentes e autorizadas. Aplicar filtros por componente, tarefa, autor, tipo e período quando informados.
2. Priorizar IDs e símbolos exatos. Em seguida, ordenar os demais resultados pela relevância textual de título, componentes e corpo. Desempatar por revisão mais recente e ID para manter a ordem estável na paginação.
3. Exibir título, trecho, autor, origem, versão e revisão quando disponível. Distinguir conteúdo privado de compartilhado. Ao usar o espelho offline, mostrar a última revisão aplicada. Manter consultas privadas no dispositivo, salvo autorização explícita.
4. Atualizar a busca textual junto com a projeção. Ao revisar ou remover uma memória, excluir o conteúdo anterior dos resultados correntes e invalidar caches. Aplicar as mesmas regras ao reconstruir a cópia local.
5. A busca pode limitar o número de resultados. Para retomar o trabalho, usar sempre o intervalo completo de eventos da seção 3.4. Nenhum resultado de busca altera `applied` ou `reviewed`.

### 5.2 Grafo explícito no MVP

A equipe registra vínculos entre memórias no PostgreSQL. O cliente mantém uma cópia em SQLite para consulta offline. Uma consulta ao grafo devolve caminhos verificáveis, com IDs, fontes e revisões. A busca textual continua independente. Não há extração automática de entidades, geração de resumos de comunidades ou necessidade de modelos, banco de grafos ou serviços pagos.

**Exemplo do LEDS.** Os nós A e B são as memórias publicadas nas revisões 41 e 42. A palavra “arestas” identifica um componente do jogo. As setas representam vínculos entre memórias. Após sincronizar, o parceiro pode propor que B depende de A. A equipe também pode registrar um teste de encaixe e vinculá-lo a B.

```mermaid
flowchart TD
    T["Teste de encaixe"] -->|TESTA| B["B · Pilastras"]
    B -->|DEPENDE_DE| A["A · Arestas"]
    P["Paredes"] -->|DEPENDE_DE| B
    P -->|DEPENDE_DE| A
```

Ao consultar o impacto de uma alteração em A, o primeiro salto retorna pilastras e paredes. O segundo encontra o teste de encaixe e outro caminho até paredes. Listar paredes uma só vez e permitir inspecionar os dois caminhos. O vínculo `TESTA` indica cobertura declarada. Para afirmar que o teste passou, exigir um resultado de execução correspondente ao código em análise.

#### Como gravar e sincronizar vínculos

1. Cada nó corresponde ao ID estável de uma memória de componente, decisão, tarefa, teste ou correção. Atribuir tipos direcionais com significado explícito. `X DEPENDE_DE Y` significa que X usa Y. `X TESTA Y` identifica o teste X que cobre Y. Permitir também `IMPLEMENTA`, `SUBSTITUI` e `CONTRADIZ` para consulta direta.
2. Uma relação é um item versionado do tipo `relation` com ID próprio. O conteúdo inclui `source_id`, `source_version`, `relation_type`, `target_id`, `target_version` e `evidence`. Registrar o autor autenticado e a revisão no servidor. Indexar origem e destino separadamente dentro de cada projeto e geração. Permitir apenas um vínculo ativo por origem, tipo e destino.
3. Preparar propostas localmente. A aprovação humana identifica as duas pontas, o tipo e a evidência. A simples presença das palavras “arestas” e “pilastras” não cria uma relação. Uma dúvida sobre integração continua registrada como pendência.
4. Publicar a relação pelo protocolo da seção 3, exigindo base corrente e versões vigentes de ambas as pontas. Rejeitar autorreferência, pontas ausentes, privadas, de outro projeto ou de outra geração. Se a base estiver atrasada, salvar a proposta e pedir revisão após sincronizar. A criação independente de B continua permitida sem esse vínculo.
5. Gravar a projeção `relations` na mesma transação do evento. Sincronizar vínculos pelo mesmo cursor das memórias, inclusive em fotografias de recuperação. A publicação de B e a confirmação posterior do vínculo são operações distintas. Não reescrever A nem B.
6. Ao alterar uma ponta, marcar os vínculos afetados como pendentes de revalidação e retirá-los das consultas de impacto até nova aprovação. Ao excluir uma ponta, expurgar vínculos incidentes, evidências e caches, preservando marcadores sem conteúdo. Replicar esses efeitos ao aplicar o evento da ponta localmente.

#### Como consultar o grafo

- `get_relations` lista vínculos confirmados de entrada ou saída, com filtro por tipo. `get_impact` parte do ID indicado e segue `DEPENDE_DE` e `TESTA` no sentido inverso. Encerrar um caminho ao encontrar um teste. Retornar a evidência de cada passo. Não inferir impacto a partir de `CONTRADIZ` ou `SUBSTITUI`.
- Usar consultas SQL parametrizadas. Limitar o percurso a dois saltos e a 30 vizinhos por nó, com ordenação estável. Evitar ciclos pelos IDs visitados no caminho atual. Agrupar resultados por ID, manter os caminhos distintos e sinalizar truncamento. Verificar acesso, projeto, geração, estado e versão a cada passo.
- Com a cópia offline, indicar a revisão local. Sem vínculos confirmados, informar “nenhuma dependência registrada”. Isso não garante que o código esteja livre de dependências. Consultar o grafo nunca altera cursores, confirma revisões ou libera edições.

### 5.3 Busca semântica opcional após o MVP

Se a busca textual perder relatos relevantes por diferenças de vocabulário, comparar seus resultados com uma busca híbrida em uma amostra de consultas reais da dupla. Avaliar as fontes corretas entre os cinco primeiros resultados, latência e consumo de memória antes de ativar a opção.

- Gerar embeddings localmente no dispositivo e **sob demanda**, com o mesmo modelo, revisão, dimensão e normalização por índice, e **liberação automática de recursos ociosos** (*idle unload*) para não reter RAM/CPU desnecessariamente. Manter vetores privados locais. Restringir o índice compartilhado no pgvector às versões publicadas e autorizadas.
- Combinar as listas textual e vetorial por Reciprocal Rank Fusion (RRF). Se o modelo estiver ausente ou o índice estiver atrasado, entregar imediatamente os resultados textuais.
- Indexar fora da transação de publicação. Descartar resultados de tarefas antigas quando a geração ou a versão mudar. Nunca recorrer automaticamente a uma API paga.
- A sincronização, a checagem de atualização e a resolução de conflitos devem funcionar com a busca semântica desativada.

## 6. Entregas por ordem de dependência

1. **Fatia vertical para a dupla.** Dois usuários, dois clientes SQLite, projeto com membros, CLI, servidor, rascunhos privados, prévia, publicações aditivas, recibos, download retomável, caixa de entrada e revisão por sessão. Demonstrar 40 → 41 → 42.
2. **MVP utilizável e integração no chat.** Conflitos e versões, troca de projeto, ciclo de vida, servidor MCP local (`stdio`), Skills nativas (Claude Code e Codex) com os 19 subcomandos e linguagem natural, instalador/desinstalador assistido, Hooks testados (incluindo `off` sem contornar proteção), recuperação offline, avisos, busca textual, grafo explícito com consulta de impacto, exportação/restauração testada e stack remota Docker Compose com Caddy HTTPS e backups.
3. **Fechamento da v1.0.** Busca híbrida opcional com embeddings locais sob demanda e liberação automática de ociosidade, além de validação de desempenho da stack remota em orçamento de **1 vCPU e 1 GB de RAM**. Painel web e visualização gráfica interativa ficam fora da v1.0.

Fora da v1.0 ficam painel web, sincronização de conversas integrais, mesclagem automática de código, inferência de decisões finais por uma LLM e edição colaborativa do mesmo texto em tempo real. Operações aditivas e versões condicionais bastam para o caso inicial. Reavaliar CRDTs apenas se surgir coedição simultânea dentro de uma memória.

## 7. Exclusão, portabilidade e recuperação

- O proprietário pode arquivar e restaurar o projeto, limpar o histórico mantendo os membros ou excluir o projeto. Exigir confirmação explícita com nome e identificador, prévia do alcance e opção de exportar. Uma pessoa pode apagar apenas sua cópia local sem afetar a equipe.
- Um colaborador pode revisar ou remover relato próprio por versão. O proprietário pode moderar registros compartilhados. Remoção individual cria um evento sem conteúdo e impede reuso do ID na mesma geração. Expurgar corpo e derivados e preservar o marcador mínimo necessário para sincronização. Eventos antigos de conteúdo já apagado devem ser servidos como marcadores sem texto na mesma posição.
- Ao limpar, trocar a geração em transação, reiniciar a revisão em zero, invalidar índices e vínculos do grafo e negar acesso imediato à geração anterior. Ao excluir, revogar o acesso e nunca reutilizar o UUID. Impedir que filas antigas, restaurações ou tarefas de indexação recriem dados apagados.
- No próximo contato, remover o espelho local revogado e invalidar a sessão. Não reenviar operações antigas. Notas particulares permanecem sob controle do autor. Dispositivos desconectados, cópias exportadas e conteúdo já enviado a um provedor de IA não têm apagamento remoto garantido.
- Exportar em JSONL com versão de esquema, visibilidade, autoria e fontes. Exportar também os vínculos autorizados. Ao importar em projeto novo, criar primeiro os nós e remapear as duas pontas das relações. Relatar vínculos sem destino válido e mantê-los fora do grafo ativo. Backups devem ter retenção configurada e visível ao administrador. Confirmar expurgo de derivados separadamente da expiração dos backups. Testar restauração isolada e reaplicar exclusões antes de servir dados.

## 8. Testes de aceitação

Todos os cenários abaixo são requisitos para o recurso correspondente. Exercitar concorrência com duas conexões reais ao PostgreSQL e duas cópias SQLite independentes. Usar uma barreira para controlar a ordem. Cada agente suportado (Claude Code e Codex) deve possuir testes de integração dedicados validando Skills, MCP, Hooks, detecção/instalação/desinstalação limpa e a invariante de `off`. A stack remota deve passar por validação de desempenho visando VPS de **1 vCPU e 1 GB de RAM**.

| ID | Cenário | Resultado exigido |
|---|---|---|
| T01 | Duas criações independentes sobre 40, arestas antes de pilastras | Revisões 41 e 42. O recibo de B não move o cursor. Ambos convergem para A e B uma vez |
| T02 | Publicar nas duas ordens e simultaneamente | Revisões únicas, sem lacunas, conjunto final idêntico, autoria correta |
| T03 | Servidor confirma e a resposta se perde | Repetir a operação devolve o recibo original. Corpo alterado com a mesma chave falha |
| T04 | Dois autores tentam revisar a mesma versão ou a mesma chave exclusiva | Um vence, o outro recebe conflito com rascunho intacto e resolução explícita |
| T05 | Receber 42 antes de 41, repetir página ou cair entre páginas | Sem avanço sobre lacunas. Reabrir o cliente e completar o intervalo sem duplicação |
| T06 | Chega 43 durante o download limitado a 42 | Segundo ciclo inclui 43. Confirmar 42 não libera nova escrita |
| T07 | Sessão desatualizada tenta editar arquivo ou executar comando mutante | Adaptador compatível bloqueia antes da ação. Ler, salvar e recuperar contribuição independente continuam possíveis |
| T08 | Dois terminais do mesmo usuário, só um confirma | O outro permanece bloqueado até receber e confirmar a revisão |
| T09 | Sem rede e depois reconexão | Modo estrito bloqueia edição. Rascunhos sobrevivem. Exceção offline autorizada exige reconciliação |
| T10 | Publicar um único item de três notas privadas e depois editar a nota local | Apenas a cópia aprovada chega ao servidor, índices, notificações e colega |
| T11 | Membro removido durante paginação ou streaming | Bloquear próximo acesso, encerrar fluxo e invalidar cache no cliente conectado |
| T12 | Trocar de projeto com outra fila pendente. Limpar um projeto e reconectar cliente antigo | Sem envio cruzado ou ressurreição. Outro projeto e seus cursores permanecem intactos |
| T13 | Arquivar, restaurar, exportar e excluir um projeto | Escritas bloqueadas no arquivo. Exportação válida. Exclusão invalida trabalhos e derivados |
| T14 | Arestas e pilastras têm nomes parecidos, mas IDs diferentes. Índice vetorial indisponível | As duas memórias continuam sincronizadas. Busca textual funciona |
| T15 | Buscar o mesmo termo em dois projetos. Editar e depois remover o item do primeiro e sincronizar | O texto antigo sai da busca na edição. Após a remoção, o item desaparece dos índices e caches do primeiro projeto. O segundo permanece intacto |
| T16 | Sem hook compatível ou commit Git ausente | Mostrar o limite da proteção ou do código disponível. Não alegar integração concluída |
| T17 | Publicar A e B independentemente e depois confirmar os vínculos do exemplo da seção 5.2 | A e B aparecem antes do vínculo. Depois da sincronização, CLI e MCP mostram pilastras, paredes e teste, com paredes uma única vez e os dois caminhos disponíveis |
| T18 | Criar ciclo, vínculo duplicado, terceiro salto ou ligação com outro projeto | Percurso termina em até dois saltos. Duplicata ativa e ligação cruzada são rejeitadas. Nenhum dado de outro projeto aparece |
| T19 | Alterar uma ponta antes do envio da relação, revalidar e depois excluir essa ponta | Proposta antiga preservada para revisão. Vínculo confirmado desaparece após a exclusão, inclusive no espelho sincronizado. Nenhuma das operações exige IA ou vetores |

## 9. Referências de implementação

- [Claude Code — hooks](https://code.claude.com/docs/en/hooks) e [Codex — hooks](https://developers.openai.com/codex/hooks/). Validar a cobertura de ferramentas e o mecanismo de negação na versão instalada.
- [PostgreSQL — bloqueios de linha](https://www.postgresql.org/docs/current/explicit-locking.html), [limites de sequências](https://www.postgresql.org/docs/current/functions-sequence.html) e [segurança por linha](https://www.postgresql.org/docs/current/ddl-rowsecurity.html).
- [pgvector — busca híbrida](https://github.com/pgvector/pgvector#hybrid-search).
