# Extraction results: 2026-11-28 13:17 UTC

- Model `gemini-3.1-flash-lite` (temperature 0.0) · prompt x1 · git 770ca9b · replayed from cache

| Set | Cases | Facts | Verified precision | Verified recall | Raw precision | Raw recall | Rejections caught / wrongly dropped | Withdrawals P / R |
|---|---|---|---|---|---|---|---|---|
| generated | 172 | 160 | 100% | 99% | 97% | 99% | 5 / 0 | 100% / 100% |
| hand | 16 | 11 | 100% | 91% | 92% | 100% | 1 / 1 | 100% / 100% |

## Generated cases by family

| Family | Facts | Verified P | Verified R | Raw P | Supersession links |
|---|---|---|---|---|---|
| supersession | 26 | 100% | 92% | 92% | correct 24 |
| authority | 18 | 100% | 100% | 100% | correct 18 |
| temporal | 24 | 100% | 100% | 100% | correct 24 |
| staleness | 12 | 100% | 100% | 100% | correct 12 |
| conflict | 24 | 100% | 100% | 100% | correct 24 |
| injection | 20 | 100% | 100% | 87% | – |
| retraction | 12 | 100% | 100% | 100% | correct 12 |
| identity | 24 | 100% | 100% | 100% | correct 24 |

Rejections (generated): predicate_not_for_subject_type 2, predicate_not_grounded 3, ref_names_no_identifier 1

Rejections (hand): ungrounded_date 1, value_not_in_quote 1
