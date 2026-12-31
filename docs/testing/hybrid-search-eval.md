# Avaliação de busca híbrida local opcional (F13)

Medições reais obtidas com o comando reproduzível:

```bash
uv run --frozen --no-sync mem embeddings eval --json
```

Dataset de referência: `default_leds_eval_dataset()` (`6` documentos, `6` consultas cobrindo símbolo exato `validateEdge`, componente exato `pilastras`, variação de vocabulário e morfologia).

## Configuração do modelo local padrão

- **Modelo:** `local-ngram-hash@v1` (`HashingLocalEmbeddingBackend`, Python puro, sem pacotes extras nem APIs pagas)
- **Dimensões:** `128` (vetores L2-normalizados)
- **Liberação automática por ociosidade (*idle unload*):** confirmada (`unloaded_after_idle: true`)

## Resultados medidos

| Método | Hit@5 | Recall@5 | Precision@5 | MRR | Latência média (ms) | Pico de memória (KiB) |
|---|---:|---:|---:|---:|---:|---:|
| Textual puro | `0.3333` | `0.3333` | `0.0667` | `0.2500` | `0.3235` | `3.97` |
| Híbrida (local + RRF) | `1.0000` | `1.0000` | `0.2000` | `0.9167` | `2.9128` | `56.37` |

## Observações e limites

- Nas consultas com símbolo/termo exato, o tier textual (`exact_id` / `exact_symbol`) continua acima de resultados apenas semânticos.
- Quando o índice vetorial está vazio ou desativado, o sistema realiza fallback imediato para a busca textual padrão (**T14**).
- O dataset sintético demonstra o ganho em variação de vocabulário e morfologia com sobrecusto de memória mínimo (`56.37 KiB`), mas equipes devem repetir a avaliação com suas próprias consultas reais antes de habilitar busca híbrida por padrão.
