"""Reproducible memgit benchmark: the same code path the MCP tools use (handle_tool), on a
fresh store in a temporary folder. Nothing touches your own store.

    python benchmarks/bench_memgit.py [--sizes 100,1000,5000] [--out benchmarks/results.json]

What it measures, per store size N:
  save_ms     time for one save_memory call (index update + checkpoint), median and p95
  search_ms   time for one search_memories call over N memories, median and p95
  resume_tokens  size of the session-start digest (resume_session), in tokens estimated
                 as characters / 4 (the common rule of thumb; no tokenizer dependency)
  model_tokens_to_save  model tokens memgit spends to create a memory: always 0, because
                 the agent writes the memory itself; memgit runs no second model.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from memgit import __version__  # noqa: E402
from memgit.mcp_server import handle_tool  # noqa: E402
from memgit.repo import Repository  # noqa: E402

TOPICS = ["auth", "billing", "deploy", "database", "frontend", "api", "tests", "cache", "queue", "search",
          "payments", "migrations", "logging", "release", "docker", "ci", "infra", "mobile", "email", "analytics"]
VERBS = ["always run", "never restart", "pin", "retry", "index", "rotate", "validate", "cache", "batch", "lock"]
OBJS = ["the staging worker", "the user table", "the webhook handler", "the build cache", "the token store",
        "the nightly job", "the feature flag", "the read replica", "the upload bucket", "the rate limiter"]


def fact(i: int, rnd: random.Random) -> dict:
    t = rnd.choice(TOPICS)
    rule = f"{t}: {rnd.choice(VERBS)} {rnd.choice(OBJS)} before {rnd.choice(VERBS)} {rnd.choice(OBJS)} (case {i})"
    return {"slug": f"bench-{t}-{i}", "rule": rule, "why": f"Measured during incident {i} on {t}.",
            "tags": [t, "bench"], "type_code": rnd.choice(["fb", "pj", "lx", "cn", "rf"])}


def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


async def run(sizes: list[int], queries: int) -> dict:
    rnd = random.Random(42)
    out = {"memgit_version": __version__, "python": platform.python_version(),
           "machine": f"{platform.system()} {platform.machine()}", "date": time.strftime("%Y-%m-%d"),
           "method": __doc__.strip().splitlines()[0], "sizes": []}
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["MEMGIT_STORE"] = tmp        # never the user's store
        repo = Repository.init(Path(tmp))
        n = 0
        for size in sizes:
            saves = []
            while n < size:
                t0 = time.perf_counter()
                await handle_tool(repo, "save_memory", fact(n, rnd), remote=True)
                saves.append((time.perf_counter() - t0) * 1000)
                n += 1
            searches = []
            for _ in range(queries):
                q = f"{rnd.choice(TOPICS)} {rnd.choice(VERBS)} {rnd.choice(OBJS)}"
                t0 = time.perf_counter()
                await handle_tool(repo, "search_memories", {"query": q, "top_k": 8}, remote=True)
                searches.append((time.perf_counter() - t0) * 1000)
            digest = await handle_tool(repo, "resume_session", {}, remote=True)
            chars = sum(len(c.text) for c in digest)
            out["sizes"].append({
                "memories": size,
                "save_ms_median": round(statistics.median(saves), 2) if saves else None,
                "save_ms_p95": round(pct(saves, 0.95), 2) if saves else None,
                "search_ms_median": round(statistics.median(searches), 2),
                "search_ms_p95": round(pct(searches, 0.95), 2),
                "resume_tokens": chars // 4,
                "model_tokens_to_save": 0,
            })
            print(json.dumps(out["sizes"][-1]), flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", default="100,1000,5000")
    ap.add_argument("--queries", type=int, default=50)
    ap.add_argument("--out", default=str(Path(__file__).with_name("results.json")))
    a = ap.parse_args()
    res = asyncio.run(run([int(s) for s in a.sizes.split(",")], a.queries))
    Path(a.out).write_text(json.dumps(res, indent=1) + "\n")
    print("wrote", a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
