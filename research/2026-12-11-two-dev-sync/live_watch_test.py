"""Live run on api.memgit.dev v21: an OPEN dev A session hears dev B's saves (5 trials)."""
import asyncio, os, time, uuid
src = open('/Users/hari/Personal business/memgit/core/research/2026-12-11-two-dev-sync/devab_test.py').read().split('async def main')[0]
exec(src)
_params = params
def params(dev):
    p = _params(dev); p.env.update(MEMGIT_WATCH="1"); return p

async def main():
    lat = []
    for d in ("A", "B"):
        un = os.path.join(DEV[d]["store"], ".memgit", "cloud", "watch-unsupported.json")
        if os.path.exists(un):
            os.remove(un); print(f"cleared {d}'s 404 marker from the v20 run")
    async with Dev("A") as a:
        await a.search("warm first read")
        await asyncio.sleep(2)
        lock = os.path.join(DEV["A"]["store"], ".memgit", "cloud", "watch.lock")
        check("A's session started one watcher", os.path.exists(lock))
        for i in range(5):
            s = f"e2e-live-watch-{uuid.uuid4().hex[:6]}"
            async with Dev("B") as b:
                await b.call("save_memory", slug=s, type_code="cn", share="org", rule=f"live watch probe {s}", tags=["e2e"])
            saved = time.time()
            while True:
                txt, dt = await a.search(f"live watch probe {s}")
                if s in txt: lat.append(time.time() - saved); break
                if time.time() - saved > 90: lat.append(None); break
                await asyncio.sleep(0.5)
            print(f"trial {i+1}: open A saw B's save after {lat[-1] if lat[-1] is None else round(lat[-1],1)} s", flush=True)
        check("open session sees every save within 10 s", all(x is not None and x < 10 for x in lat),
              f"latencies {[round(x,1) if x else x for x in lat]}")
    print(f"\n{sum(o for _,o,_ in results)}/{len(results)} passed")
asyncio.run(main())
