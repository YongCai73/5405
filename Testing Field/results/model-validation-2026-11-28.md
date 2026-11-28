# API model validation — 2026-11-28

## Scope

Three provider configurations were run once against the same frozen 22-question synthetic fixture:

| Configuration | Provider/model | Skills | Auto routing | Release gate |
|---|---|---:|---:|---|
| DeepSeek | `openai` / `deepseek-flash` | 22/22 | 22/22 | Passed |
| OpenAI | `openai` / `gpt-6.1-sol` | 22/22 | 22/22 | Passed |
| Anthropic | `anthropic` / `claude-sonnet-4-6` | 20/22 | 21/22 | Not passed |

All three runs passed the routing suite (36/36), skill-control suite (17/17), security suite (10/10), exact-quotation membership checks (22/22), and future-evidence-leakage checks (0 cases).

The Anthropic run abstained where the fixture expected an answer for `q03` (Skills) and `q21` (Skills and Auto).  These are expected-content/abstention mismatches; they are not citation, routing, security, or temporal-isolation failures.  The sample is too small to rank model quality, so this result is recorded as a compatibility observation rather than a general quality conclusion.

## Auto-routing operating metrics

| Provider/model | Provider calls | p50 / p95 answer latency | Input / output tokens | Estimated cost |
|---|---:|---:|---:|---:|
| `openai` / `deepseek-flash` | 20 | 983 / 1700 ms | 9859 / 1825 | Not available |
| `openai` / `gpt-6.1-sol` | 20 | 1833 / 4855 ms | 9941 / 1700 | Not available |
| `anthropic` / `claude-sonnet-4-6` | 20 | 1714 / 6362 ms | 10649 / 3289 | Not available |

## Conditions and limits

- Fixture SHA-256: `5a2f64239e6a71acce74d0969a349766545e7efa160e57e5d98cf462d5004fdf`.
- The evaluator forced tool rounds, re-search, general answers, and wide transcript context off.  It is not an end-to-end desktop, long-meeting, multilingual, multi-turn, or agentic-loop validation.
- Correctness means expected-term matching plus the expected abstention.  Citation support means exact quotation membership, not semantic entailment or human-rated answer quality.
- Each latency value is one networked run; it is not a benchmark or service-level guarantee.
- Providers did not supply usable estimated-cost totals for this run.  Raw local reports retain returned token counts but are deliberately not versioned.
- The raw JSON reports and local comparison Markdown contain run-level detail and remain outside Git.  Follow the endpoint smoke checks in `docs/MODEL_EVALUATION.md` before marking a configuration as fully verified.
