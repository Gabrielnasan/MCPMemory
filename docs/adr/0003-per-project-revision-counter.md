# ADR 0003 — Contador de Revisão por Projeto sob `SELECT ... FOR UPDATE`

- **Status:** Aceito
- **Data:** 2026-12-21

## Contexto / Problema

O contrato de sincronização incremental de [spec.md](../../spec.md) (seções 1 e 3) exige que cada projeto possua uma sequência de revisões estritamente crescente e **contígua** por geração (`(project_id, generation, rev)`), permitindo ao cliente detectar lacunas e nunca avançar o cursor `applied` sobre eventos ausentes.

## Alternativas consideradas

1. **Sequência global do PostgreSQL (`SERIAL` / `IDENTITY`):** produz lacunas entre projetos distintos e em transações revertidas, violando o cursor contíguo por projeto.
2. **`SELECT MAX(rev) + 1` sem serialização:** sujeito a condições de corrida sob gravações concorrentes, causando falhas de unicidade ou reordenação inconsistente.
3. **Relógios ou timestamps (`created_at`):** sujeitos a desvio de relógio, empates e visibilidade fora de ordem entre transações concorrentes.
4. **Coluna de contador na linha do projeto bloqueada com `SELECT ... FOR UPDATE`:** serializa gravações dentro do mesmo projeto, permite paralelismo entre projetos diferentes e garante atomicidade de contador, evento, versão, projeção, recibo e job na mesma transação.

## Decisão

Manter o contador `head_rev` e a `generation` na tabela `projects`. Toda operação de publicação ou mutação administrativa (membros, arquivamento, limpeza) inicia uma transação e bloqueia a linha do projeto com `SELECT ... FOR UPDATE`, calcula `rev = head_rev + 1` e persiste todas as tabelas afetadas atomicamente antes do commit.

## Consequências

- **Positivas:** elimina lacunas no histórico de cada projeto, garante determinismo nos cenários T01–T04 e permite paralelismo completo entre projetos distintos.
- **Negativas:** gravações simultâneas no mesmo projeto são serializadas pela trava de linha. Para manter a latência baixa, notificações e indexação derivada devem sempre ocorrer fora da transação (via fila `jobs`).
