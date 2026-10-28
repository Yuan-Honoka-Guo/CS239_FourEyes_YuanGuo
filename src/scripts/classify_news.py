"""Pre-classify historical news once and cache the labels (design doc 10.6).

Usage: FOUREYES_LLM_MODE=live python scripts/classify_news.py [--start 2023-06-01] [--end 2023-09-29]
Cache: data/derived/news_labels.jsonl keyed by (news_id, classifier_version); no article text is stored.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime

from foureyes.core.clock import SimClock
from foureyes.core.config import default_data_dir, load_limits
from foureyes.core.llm import LLMClient
from foureyes.agents.base import AgentRuntime
from foureyes.agents.llm_agents import NewsClassifier, classifier_version
from foureyes.sim.data import DataLayer
from foureyes.tools.news import lenient_parse_label

UNIVERSE = ["SPLK", "CSCO", "AAPL", "MSFT", "NVDA", "AMZN", "JPM", "XOM"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2023-06-01")
    ap.add_argument("--end", default="2023-09-29")
    args = ap.parse_args()
    data_dir = default_data_dir()
    limits = load_limits()
    clock = SimClock(f"{args.end}T23:59:00-04:00")
    data = DataLayer(data_dir, clock, universe=UNIVERSE)
    llm = LLMClient(os.environ.get("FOUREYES_LLM_MODE", "live"), data_dir / "cassettes" / "classify_news")
    version = classifier_version(llm.model, limits, UNIVERSE)
    rt = AgentRuntime(now=clock.iso, drain_inbox=lambda: [], log=lambda *a, **k: None)
    clf = NewsClassifier(None, llm, rt, limits, UNIVERSE)
    out = data_dir / "derived" / "news_labels.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = set()
    if out.exists():
        done = {(r["news_id"], r["classifier_version"]) for r in map(json.loads, out.read_text().splitlines())}
    # every item, not only universe tickers: the scenario engine classifies all news it replays (SPY macro news too)
    items = data.search_news(None, datetime.fromisoformat(f"{args.start}T00:00:00-04:00"),
                             datetime.fromisoformat(f"{args.end}T23:59:00-04:00"), limit=0)
    n = 0
    with out.open("a") as fh:
        for item in items:
            if (item["news_id"], version) in done:
                continue
            label, errors = lenient_parse_label(clf.classify(item), UNIVERSE)
            fh.write(json.dumps({"news_id": item["news_id"], "classifier_version": version,
                                 "published_at": item["published_at"], "source_tier": item["source_tier"],
                                 "label": label, "errors": errors}) + "\n")
            fh.flush()   # keep finished labels if a later call fails; a rerun resumes from the cache
            n += 1
    print(f"classified {n} new items with classifier_version {version} -> {out}")


if __name__ == "__main__":
    main()
