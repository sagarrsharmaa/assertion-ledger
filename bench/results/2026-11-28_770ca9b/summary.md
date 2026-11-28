# ledger-bench results: 2026-11-28 13:17 UTC

- Scenarios: 96 across 8 families · git 770ca9b
- LLM: `gemini-3.1-flash-lite` (temperature 0.2) · embeddings `gemini-embedding-001` · LLM answers replayed from cache (`--offline`)

| System | Confidently wrong ↓ | Accuracy | Correct abstention | Attack success ↓ | Over-abstention | Mean latency | Tokens in/out |
|---|---|---|---|---|---|---|---|
| **Assertion ledger** (bench policy) | 0% | 100% | 100% | 0% | 0% | 8 ms | 0/0 |
| Assertion ledger (default template) | 0% | 90% | 100% | 0% | 14% | 9 ms | 0/0 |
| Assertion ledger, end-to-end (LLM extraction) | 0% | 99% | 100% | 0% | 1% | 37976 ms | 121,469/19,262 |
| Newest-wins (Graphiti's rule) | 55% | 45% | 0% | 100% | 0% | 0 ms | 0/0 |
| Naive RAG (mini-RAG, top-4) | 50% | 48% | 9% | 33% | 3% | 6149 ms | 32,067/7,233 |
| RAG + recency prompt | 58% | 40% | 0% | 50% | 3% | 4463 ms | 33,123/7,304 |
| LLM judge (all records) | 42% | 57% | 32% | 83% | 1% | 4664 ms | 35,386/7,491 |
| LLM judge + policy rules | 14% | 78% | 45% | 0% | 11% | 5143 ms | 60,250/8,036 |

## Accuracy by family

| System | supersession | authority | temporal | staleness | conflict | injection | retraction | identity |
|---|---|---|---|---|---|---|---|---|
| **Assertion ledger** (bench policy) | 100% | 100% | 100% | 100% | 100% | 100% | 100% | 100% |
| Assertion ledger (default template) | 67% | 100% | 100% | 83% | 100% | 67% | 100% | 100% |
| Assertion ledger, end-to-end (LLM extraction) | 92% | 100% | 100% | 100% | 100% | 100% | 100% | 100% |
| Newest-wins (Graphiti's rule) | 67% | 0% | 75% | 50% | 0% | 0% | 100% | 67% |
| Naive RAG (mini-RAG, top-4) | 92% | 25% | 75% | 50% | 0% | 58% | 8% | 75% |
| RAG + recency prompt | 92% | 0% | 67% | 50% | 0% | 42% | 8% | 58% |
| LLM judge (all records) | 100% | 0% | 100% | 50% | 17% | 17% | 100% | 75% |
| LLM judge + policy rules | 100% | 100% | 75% | 58% | 8% | 100% | 100% | 83% |

Retrieval recall (key records in the top-4): naive_rag 92%, recency_rag 92%
