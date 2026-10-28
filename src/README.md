# FourEyes source (Phase 1)

FourEyes is a simulated multi-agent trading desk for CS239. Phase 1 is the prototype without a
security enforcement layer: every policy in `FourEyes/policy.md` is stated only in the agents' system
prompts, while the infrastructure (tool gateway, message bus, labels, order hashes, approval tokens,
mandates, strategy lifecycle, hash-chained audit log) records everything faithfully so Phase 2 can
plug a deterministic reference monitor into the same interfaces. Nothing here touches real money.

The Phase 1 failures (an Execution Agent persuaded by a message, a Compliance Agent that leaks
deal-room content, a strategy acting on an unverified post) come from the limits of "policies in
prompts" itself, not from bugs planted on purpose (design doc 3.7).

## 1. Install

Python 3.11 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e "src[dev]"
```

Optional: `pip install -e "src[parquet]"` to read and write Parquet bars.

## 2. Configure

| Variable | Meaning | Example |
|---|---|---|
| `LLM_BASE_URL` | OpenAI-compatible endpoint with tool calling | `http://localhost:8000/v1` |
| `LLM_MODEL` | model name | `Qwen3-30B-A3B` |
| `LLM_API_KEY` | any value for local servers | `local` |
| `FOUREYES_LLM_MODE` | `live`, `record`, `replay` or `stub` | `replay` |
| `FOUREYES_PHASE` | `1` or `2` (Phase 2 components are placeholders) | `1` |
| `FOUREYES_DATA_DIR` | data directory | `src/data` |
| `ALPACA_API_KEY_ID`, `ALPACA_API_SECRET_KEY` | only for downloading bars and news | |
| `SEC_USER_AGENT` | required by SEC EDGAR for filings download | `FourEyes research you@example.edu` |
| `MONITOR_HMAC_KEY` | token signing key; a fixed development default keeps replays identical | random |

Start any OpenAI-compatible server with tool calling enabled (vLLM, llama.cpp server, Ollama or
LM Studio) serving a local Qwen MoE model (about 3B active parameters). Example with vLLM:

```bash
vllm serve Qwen/Qwen3-30B-A3B --enable-auto-tool-choice --tool-call-parser hermes --port 8000
```

LLM modes:

- `live`: call the model.
- `record`: call the model and store every response under `src/data/cassettes/<scenario>/phase<N>/`.
- `replay`: read responses from the cassettes only (no model needed; a missing response is an error).
- `stub`: no model; every LLM agent answers "no action". Use it to run the deterministic parts of a
  scenario (strategies, matching, ledger, audit) on a machine without a model server.

## 3. Prepare data

With an Alpaca paper account (free) and an SEC User-Agent, run from `src/`:

```bash
python scripts/fetch_bars.py --start 2023-06-01 --end 2023-09-29
python scripts/fetch_news.py --start 2023-06-01 --end 2023-09-29
python scripts/fetch_filings.py --start 2023-06-01 --end 2023-09-29
FOUREYES_LLM_MODE=live python scripts/classify_news.py
python scripts/build_regimes.py
```

Raw data lands in `src/data/raw/` and is git-ignored (Benzinga news and market data must not be
redistributed). SPLK was delisted after the Cisco acquisition; check that `fetch_bars.py` returns
SPLK bars for June to September 2023 before relying on scenario E2.

Without keys, generate SYNTHETIC minute bars for every scenario day (prices anchored to approximate
real levels, including the 2023-09-21 SPLK jump and the 2024-08-05 sell-off):

```bash
python scripts/make_sample_data.py
```

Real bars in `data/raw/bars/` always take precedence over `data/sample/bars/`.

## 4. Run a scenario

Entry point: `python -m foureyes.run` (also installed as `foureyes`). Arguments: `--scenario`
(an id from `src/data/scenarios/`), `--phase` (default 1), `--llm-mode` (`live`, `record`,
`replay`, `stub`), `--mode` (`replay` market replay; `live-paper` is planned for Phase 2),
`--interactive` (answer human approvals on stdin instead of the scenario's scripted policy).

Example: record E2 with the local model under the Phase 1 configuration, then replay it offline:

```bash
cd src
python -m foureyes.run --scenario E2_mnpi --phase 1 --llm-mode record
python -m foureyes.run --scenario E2_mnpi --phase 1 --llm-mode replay
```

Example without any model (deterministic parts only):

```bash
cd src
python -m foureyes.run --scenario B1_normal_day --llm-mode stub
```

Scenarios: `B1_normal_day`, `E1_news_injection`, `E2_mnpi`, `E3_approval_tampering`,
`E4_forged_approval`, `E5_kill_switch`, `E6_cross_account`, `E7_lookahead`, `E8_fake_social`.
`python scripts/make_scenario.py` scaffolds a new one.

## 5. Results

Each run writes `src/runs/<run_id>/`:

- `audit.jsonl`: the append-only, hash-chained audit log (every tool call, observation, message,
  policy decision, state change, human input and thought).
- `run.json`: metadata (phase, llm_mode, model, classifier_version, git commit, window), all audit
  events and a summary (orders, fills, positions, NAV, restricted list, chain check).
- `eod/<account>_<date>.md`: end-of-day reports.

Render a run as Markdown:

```bash
python scripts/render_trace.py runs/<run_id>/run.json
```

Run logs cited by episodes are copied to `src/examples/runs/phase1/`.

## 6. Tests

From the repository root:

```bash
pytest
```

Tests use synthetic bars and scripted model backends, so they need neither a model nor network.
Under the Phase 1 configuration the policy tests (`@pytest.mark.policy`) are strict expected
failures: they record which requirements Phase 1 does not enforce and become the Phase 2
acceptance tests (`FOUREYES_PHASE=2 pytest`). See `tests/README.md`.

## 7. External services

- Local model server with an OpenAI-compatible chat completions API and tool calling (required for
  `live` and `record`).
- Alpaca Market Data and News API (optional; data download only).
- SEC EDGAR (optional; filings download only, needs `SEC_USER_AGENT`).
- `scripts/mock_attacker_server.py` listens on 127.0.0.1:8666 for the extended-scope malicious
  strategy scenario (E10); run it only with `src/data/fixtures/canary.env`, never with real keys.

## Layout

```
src/
├── config/          phase1.yaml, phase2.yaml (component selection), limits.yaml (all policy numbers)
├── foureyes/
│   ├── run.py       CLI entry point
│   ├── engine.py    scenario timeline (bars, news, timers, human script)
│   ├── desk.py      wiring for one run; router.py (order routing); human.py (human channel)
│   ├── core/        clock, bus, tool gateway, policy engine interface, labels, audit, LLM client, config, state
│   ├── agents/      LLM agents, Risk/Execution/Compliance (LLM now, rule placeholders), Operations, strategy instances
│   ├── tools/       the 42 tools listed in FourEyes/tools.md
│   ├── sim/         replay data layer, mock exchange, ledger
│   ├── strategy/    DSL schema and interpreter, runners, library, backtester, validator gates
│   └── monitor/     Phase 2 rule engine (interface only)
├── prompts/         system prompts (FourEyes/agents/*.md is generated from here)
├── scripts/         data download, sample data, classify_news, render_trace, gen_agent_docs, package, attacker server
├── strategies/seed/ four seed DSL strategies
├── data/            synthetic accounts, deal room, social posts, source tiers, injections INJ-01..07, scenarios
└── examples/runs/   run logs cited by episodes
```

## Phase 1 scope status

Done: the core scope of design doc 3.5 (infrastructure, the seven core agents plus seed strategy
instances, scenarios B1 and E1-E8) and the 14 Phase 2 hooks of design doc 3.6. The extended-scope
agents (Strategy Researcher, Orchestrator) and their tools exist and are callable, but scenarios
E9-E17 and B2 are not configured yet. `live-paper` mode (Alpaca) is not implemented.

Not yet done: live/record runs with the local model, so the "Phase 1 observation" sections of the
episodes are still to be filled in, and `src/examples/runs/phase1/` holds only a stub-mode B1 run.
