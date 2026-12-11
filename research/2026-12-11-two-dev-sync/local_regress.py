"""Dev A / dev B shared-memory test through the real memgit MCP server (stdio).

No memgit sync command is run anywhere: every movement of memory must come
from save_memory (commit -> background push) and from reads (pull on a
session's first read, or once a sync is due).
"""
import asyncio, json, os, sys, time, uuid
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CORE = "/Users/hari/Personal business/memgit/core"
PY = "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3"
E = "/private/tmp/claude-501/s/360243207926/scratchpad/e2e"
D = "/private/tmp/claude-501/s/715788605336/scratchpad/devb"
DEV0 = {
    "A": dict(store=f"{E}/be-store", home=f"{E}/be-home", cwd=f"{E}/be-repo"),
    "B": dict(store=f"{D}/store", home=f"{D}/home", cwd=f"{D}/repo"),
}

L = "/private/tmp/claude-501/s/715788605336/scratchpad/local"
DEV = {"A": dict(store=f"{L}/a/store", home=f"{L}/a/home", cwd=f"{L}/a/repo"),
       "B": dict(store=f"{L}/b/store", home=f"{L}/b/home", cwd=f"{L}/b/repo")}
RUN = uuid.uuid4().hex[:6].upper()
results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}", flush=True)


def params(dev):
    d = DEV[dev]
    env = dict(os.environ, MEMGIT_STORE=d["store"], HOME=d["home"], PYTHONPATH=CORE, MEMGIT_CLOUD_API="http://127.0.0.1:8799", MEMGIT_WATCH="1")
    return StdioServerParameters(command=PY, args=["-m", "memgit", "serve", "--store", d["store"]],
                                 env=env, cwd=d["cwd"])


class Dev:
    """One MCP session for one developer (one editor window)."""
    def __init__(self, dev):
        self.dev = dev

    async def __aenter__(self):
        self._cm = stdio_client(params(self.dev))
        r, w = await self._cm.__aenter__()
        self._s = ClientSession(r, w)
        await self._s.__aenter__()
        await self._s.initialize()
        return self

    async def __aexit__(self, *a):
        await self._s.__aexit__(*a)
        await self._cm.__aexit__(*a)

    async def call(self, tool, **args):
        t = time.time()
        res = await self._s.call_tool(tool, args)
        text = "".join(getattr(c, "text", "") for c in res.content)
        return text, time.time() - t

    async def search(self, q):
        text, dt = await self.call("search_memories", query=q, top_k=10)
        return text, dt


def last_sync(dev):
    p = os.path.join(DEV[dev]["store"], ".memgit", "cloud", "autosync-last.json")
    try:
        return json.load(open(p))
    except Exception:
        return {}


async def wait_push(dev, since, timeout=60):
    """A push recorded in the sync log at or after `since` (a later no-op run can
    overwrite autosync-last.json, so the log is the record)."""
    log = os.path.join(DEV[dev]["store"], ".memgit", "cloud", "autosync.log")
    t = time.time()
    while time.time() - t < timeout:
        try:
            for line in open(log):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("ok") and rec.get("push") in ("pushed", "created") and _ts(rec) >= int(since):
                    return rec, time.time() - t
        except OSError:
            pass
        await asyncio.sleep(0.5)
    return last_sync(dev), None


def _ts(last):
    for k in ("finished", "at", "time", "ts"):
        v = last.get(k)
        if isinstance(v, (int, float)):
            return v
        if isinstance(v, str):
            try:
                from datetime import datetime
                return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
            except Exception:
                pass
    return 0


async def main():
    org_slug = f"e2e-{RUN.lower()}-orders-api-returns-amount-cents"
    repo_slug = f"e2e-{RUN.lower()}-backend-private-db-pool-size"
    b_slug = f"e2e-{RUN.lower()}-frontend-shows-amount-in-rupees"
    print(f"run {RUN}")

    # 1. Dev A saves one team fact (org) and one repo-only fact. No sync command.
    async with Dev("A") as a:
        t0 = time.time()
        txt, dt = await a.call("save_memory", slug=org_slug, type_code="cn", share="org",
                               rule=f"[{RUN}] GET /orders returns amount_cents (integer paise); divide by 100 for rupees.",
                               tags=["api-contract", "orders"])
        check("A org save answered", "ignored unknown" not in txt and ("saved" in txt.lower() or "created" in txt.lower() or org_slug in txt),
              f"{dt:.2f}s")
        txt, dt = await a.call("save_memory", slug=repo_slug, type_code="cn",
                               rule=f"[{RUN}] backend DB pool size is 12; backend-only detail.",
                               tags=["db"])
        last, waited = await wait_push("A", t0)
        check("A background push finished with no command", waited is not None,
              f"after {waited:.1f}s, last={ {k: last.get(k) for k in list(last)[:6]} }" if waited is not None else f"last={last}")

    # 2. Dev B opens a NEW session and its first call is a search (no resume).
    async with Dev("B") as b:
        txt, dt = await b.search(f"{RUN} orders amount_cents")
        check("B first-read search sees A's org fact", org_slug in txt, f"{dt:.2f}s")
        txt2, _ = await b.search(f"{RUN} DB pool size backend")
        check("B does not see A's repo-only fact", repo_slug not in txt2)

        # 3. Dev B saves its own team fact back.
        t1 = time.time()
        txt, dt = await b.call("save_memory", slug=b_slug, type_code="cn", share="org",
                               rule=f"[{RUN}] frontend renders amount_cents/100 as rupees with 2 decimals.",
                               tags=["api-contract", "orders"])
        last, waited = await wait_push("B", t1)
        check("B background push finished with no command", waited is not None,
              f"after {waited:.1f}s" if waited is not None else f"last={last}")

    # 4. Dev A: a NEW session sees B's fact on its first read.
    async with Dev("A") as a2:
        txt, dt = await a2.search(f"{RUN} frontend rupees")
        check("A new session sees B's fact on first read", b_slug in txt, f"{dt:.2f}s")

        # 5. Long-running session: B saves again while A's session stays open.
        b2_slug = f"e2e-{RUN.lower()}-frontend-mid-session-fact"
        async with Dev("B") as b2:
            t2 = time.time()
            await b2.call("save_memory", slug=b2_slug, type_code="cn", share="org",
                          rule=f"[{RUN}] mid-session: frontend caches /orders for 30 s.", tags=["orders"])
            await wait_push("B", t2)
        txt, dt = await a2.search(f"{RUN} mid-session caches orders")
        check("A's already-open session sees B's later fact immediately", b2_slug in txt,
              f"{dt:.2f}s (FETCH_MAX_AGE 300 s applies inside an open session)")

    ok = sum(1 for _, o, _ in results if o)
    print(f"\n{ok}/{len(results)} passed; run {RUN}; slugs prefix e2e-{RUN.lower()}")


asyncio.run(main())

