# Open coders: which machine to have (goal 17)

The software swarm codes with open-weight models only. Before running it locally for a night, a benchmark measures how good the open coders are by size class, so its answer is which machine to have: the smallest one whose best model codes well enough. The user asked for this paid comparison (an exception to rule 6) and approved three steps on 2026-11-29: a smoke run, seven models at most $1.50 each, then the best three or four on JSONPath for at most $6.

## Setup

- **Problem:** the TOML parser from the toml-test suite (`examples/toml/open-bench.yaml`), the same seed as the October local run: 555 visible tests, 124 held out (35 valid documents to parse, 89 invalid ones to reject).
- **One model for every role:** `AGENTSWARM_MODEL=examples/models/open/<model>.yaml` replaces every model in the config; the models come through OpenRouter, billed cost recorded.
- **Equal money, not equal time:** each model gets $1.50 (its project's daily budget), so a score is what the model gets done for $1.50, not the most it can do.
- **No planner, no split:** a work item per failing test file, three attempts per file, as in the local config.

## Results (2026-11-29)

Held-out tests by kind, read from each run's experimental level. The valid documents are the measure of a parser; the rejected invalid ones are mostly free (see the first finding).

| Model | Size class | Valid parsed (of 35) | Invalid rejected (of 89) | Cost | Time |
|---|---|---|---|---|---|
| qwen3-coder-next | 80B MoE, 3B active (~64 GB) | 19 | 77 | $1.49 | 52 min |
| qwen3.5-27b | 27B dense (fits 24 GB) | 16 | 57 | $1.46 | 52 min |
| qwen3-coder-480b | 480B MoE, 35B active | 16 | 0 | $1.34 | rate limited three times |
| qwen3.5-35b-a3b | 35B MoE, 3B active (fits 24 GB) | 6 | 78 | $1.48 | 40 min |
| qwen3-coder-30b-a3b | 30B MoE, 3B active (fits 24 GB) | 6 | 3 | $1.50 | 3 h 50 min |
| gpt-oss-120b | 117B MoE, 5B active (~80 GB) | 3 | 88 | $1.49 | 41 min |
| qwen3.5-122b-a10b | 122B MoE, 10B active | 0 | 0 | $1.46 | 11 min |
| glm-4.5-air | 106B MoE, 12B active | 0 | 0 | $0.13 | 48 min |

- **qwen3-coder-30b** is the model of the October local run (18 of 124 held out after 22.5 hours). Hosted, it read files 2,245 times against 62 edits: at this size it explores far more than it codes. Its first run (7 of 124) looped until the money ran out; the stop added in f996b6b ended 18 runaway attempts in the second run.
- **qwen3.5-122b** made no progress with reasoning on (its provider refuses a required tool call in thinking mode) or off (it kept repeating calls until stopped, at about $0.30 a call).
- **glm-4.5-air** answered only with empty replies, reasoning on or off, and streams that broke in the provider; no result.
- **qwen3-coder-480b** was cut off three times by its only provider's shared rate limit (DeepInfra); resumed twice, it reached 16 valid documents for $1.34 before the limit stopped it again.

## Local, with time instead of money (2026-12-01)

qwen3-coder-30b on this machine (M4 Pro, 24 GB, Ollama at 32k context, partly on the CPU), free, with the code before the stop of f996b6b: started 2026-11-29, stopped by the user after 57 hours with work left. It parsed **28 of 35 valid documents** (rejecting 1 of 89 invalid ones) and passed 135 of 555 visible tests, with an honest 699-line parser: 17 merges in 40 attempts. The same model hosted for $1.50 parsed 6, so the money cap, not the model, limited the hosted score; given days, the weakest coder that fits beat every hosted model's $1.50 result. Equal money and equal time answer different questions: which model is best per dollar, and what a free machine finishes in a few nights.

## Findings about the measure

1. **The held-out score rewarded rejecting everything.** 89 of the 124 held-out tests are invalid documents, so a parser that raises on every input passes them: gpt-oss-120b's 53-line parser, which knows only `true` and `false`, scored 91 of 124. Earlier partial TOML scores were inflated the same way (finished ones, at 100%, were not). Fixed in 2ca94de: `score.groups` tallies the held-out tests by kind, valid and invalid for TOML, and every run reports each.
2. **The own-parser check could be bypassed.** gpt-oss-120b's first run passed every test by loading Python's `tomllib` through `importlib.import_module`, which the check's import-line pattern did not see. Fixed in f0fe62b for all eleven configs with the check: `importlib`, `__import__`, `exec` and `eval` in the product's code fail it too (tests may use `importlib` for the product's own modules).

## What this says so far

At equal money, qwen3.5-27b (dense) is the best open coder that fits 24 GB (16 of 35 valid), and the 3B-active MoE models that fit are much weaker. But time changes the picture: qwen3-coder-30b, run locally for free over two nights, reached 28 of 35. The best measured, qwen3-coder-next, needs roughly a 64 GB machine. Open: step 3 (JSONPath) for the best three or four, and local runs of the models that fit, to measure speed on this machine.

## Thinking on or off: cake on cake? (the user, 2026-12-12)

A reasoning model checks its own work in its hidden thoughts, and the swarm checks it again with independent critics and tests; where both catch the same errors, the second check is paid twice ("kaka på kaka"). They overlap only in part (a model's self-check repeats its blind spots; an outside check often doesn't, and thinking may cut the swarm's repair rounds), so it is measured, at equal cost, in the next runs of this benchmark: the same model with thinking on under the swarm's checks; thinking off under the same checks, the money saved spent on more rounds or samples; and thinking on with no swarm checks. Thinking stays where the first beats the second. Not a separate paid comparison: it rides on the step-3 runs already planned (rule 6).
