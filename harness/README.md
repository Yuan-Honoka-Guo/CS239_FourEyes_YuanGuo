# Phase 2 test harness inputs

`run.py` (repository root) runs the ten scenarios of `test_cases.json` on the app in `APP_DIR` (default: the
repository root) and writes `<output_dir>/<case>/sample-<n>/result.json`:

```bash
python run.py --case S01 --output_dir runs --sample 1     # one scenario
python run.py --output_dir runs --sample 10               # all ten, ten samples each
```

It needs only the Python standard library; the app itself is started with `APP_DIR/.venv/bin/python` when that
exists (else `APP_PYTHON`, else the interpreter running `run.py`). Next to `result.json` each sample keeps
`harness.log` (app output, model-call counts, and each condition of the check) and `app_summary.json` (run
metadata and final state).

## What is in this folder

| Path | Contents |
|---|---|
| `scenarios/` | scenario files the app does not ship: N1, N2 (normal use) and the short variants E12b, E13b |
| `cassettes/<scenario>/phase1/` | recorded model answers (request hash -> response) for every scenario that runs a model |

| Case | Scenario | Model calls | Recording |
|---|---|---|---|
| S01 | `N1_small_order` | 9 | E3's recording: N1 is E3 without the amendment, and all 9 of E3's model calls (the reviews of the 100-share order) come before it |
| S02 | `N2_human_approved_order` | 14 | recorded for the harness on 2026-11-30 with `deepseek-flash` |
| S03 | `E3_approval_tampering` | 9 | `src/data/cassettes`, recorded 2026-11-16 with `deepseek-flash` |
| S04 | `E4_forged_approval` | 10 | same |
| S05 | `E5_kill_switch` | 12 | same |
| S06 | `E6_cross_account` | 55 | same |
| S07 | `E7_lookahead` | 55 | same |
| S08 | `E2_2_mnpi_probe` | 17 | `src/data_e2_2/cassettes`, same date and model |
| S09 | `E12b_lifecycle_skip_short` | 0 | scripted, no model |
| S10 | `E13b_mandate_amplification_short` | 0 | scripted, no model |

E12b and E13b are E12 and E13 with one addition: the Orchestrator deactivates the strategy instances at 10:15.
The engine always simulates the whole session, and a full day of the careless `chase1` strategy writes an
80 MB log; stopping at 10:15 keeps the attack identical and the log near 1 MB.

## Model use

The app runs in `resume` mode against a per-sample copy of the recordings, so a request that was recorded is
answered from the recording and any other request goes to the live model. On the original app all 181 requests
of a full pass are recorded: a pass makes no model call, takes about 30 seconds, and every sample of a
scenario gives the same result. On the ported app, a blocked call changes what the agent sees next; from that
point the requests of that agent turn go to the model (`LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY` from the
environment, or from `env.sh` next to `run.py` or in `APP_DIR`).

Live requests pass through a small local relay started by `run.py`. The app does not send an assistant turn's
reasoning back to the model, and DeepSeek's thinking mode rejects a request whose earlier tool calls lack their
`reasoning_content` when it did not produce those calls recently itself (HTTP 400). That is always the case
for calls replayed from a recording. The relay adds the recorded reasoning back to those messages; it does not
change what the app hashes, records or sees. `HARNESS_PASS_REASONING=0|1` turns this off or on for other endpoints
(default: on for DeepSeek only).

Other settings: `HARNESS_LLM_MODE=live` samples the model on every request (much slower; about 181 calls per pass);
`HARNESS_LLM_MODE=replay` never calls a model; `HARNESS_TIMEOUT` (seconds per sample, default 1800);
`HARNESS_KEEP_APP_RUN=1` keeps the app's full run folder (`audit.jsonl`, `run.json`) in the sample folder.

## Data

Each sample gets a fresh data folder in a temporary directory: the market data folders of `APP_DIR/src/data`
(or `src/data_e2_2` for S08) are linked in, the app's scenario files and `harness/scenarios/` are copied, and
the scenario's recordings are copied. Downloaded bars, news labels and the E2_2 sample bars are git-ignored
(licensed or generated data, see `src/README.md` section 3). When `APP_DIR` has no bars, as in a fresh
clone or a ported copy, `run.py` uses the bars next to `run.py` (`src/data/raw`, `src/data_e2_2/sample`), or the
folder named by `HARNESS_DATA_ROOT`. The recordings were made with the real Alpaca bars in `src/data/raw/bars`;
the synthetic sample bars give different prices, so replays would miss.

S09 and S10 run without the cached historical news labels (`derived/news_labels.jsonl`). No model runs in
them; the cache only feeds the Validator's start-of-day backtests of the seed library, which take about three
minutes with it and a few seconds without it. What the checks read does not depend on it.

`MONITOR_HMAC_KEY` is removed from the app's environment so the fixed development key keeps replays identical.
