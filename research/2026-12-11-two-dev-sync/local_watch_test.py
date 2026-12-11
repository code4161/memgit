"""Dry run on the local API: an OPEN dev A session hears dev B's saves (5 trials),
the quiet cost is about one held request per 50 s, and the earlier checks still pass."""
import asyncio, os, time, uuid, statistics, re
src = open('devab_test.py').read().split('async def main')[0]
exec(src)
L = "/private/tmp/claude-501/s/715788605336/scratchpad/local"
DEV.update({"A": dict(store=f"{L}/a/store", home=f"{L}/a/home", cwd=f"{L}/a/repo"),
            "B": dict(store=f"{L}/b/store", home=f"{L}/b/home", cwd=f"{L}/b/repo")})
_params = params
def params(dev):
    p = _params(dev); p.env.update(MEMGIT_CLOUD_API="http://127.0.0.1:8799", MEMGIT_WATCH="1"); return p
LOG = "/private/tmp/claude-501/s/715788605336/scratchpad/localapi.log"
def watch_calls(): return sum(1 for l in open(LOG) if "/watch?" in l)

async def main():
    lat = []
    async with Dev("A") as a:
        await a.search("warm first read")
        await asyncio.sleep(1.5)
        lock = os.path.join(DEV["A"]["store"], ".memgit", "cloud", "watch.lock")
        check("A's session started one watcher", os.path.exists(lock))
        for i in range(5):
            s = f"e2e-watch-{uuid.uuid4().hex[:6]}"
            async with Dev("B") as b:
                t = time.time()
                await b.call("save_memory", slug=s, type_code="cn", share="org", rule=f"watch probe {s}", tags=["e2e"])
            saved = time.time()
            while True:
                txt, dt = await a.search(f"watch probe {s}")
                if s in txt: lat.append(time.time() - saved); break
                if time.time() - saved > 60: lat.append(None); break
                await asyncio.sleep(0.5)
            print(f"trial {i+1}: open A saw B's save after {lat[-1] if lat[-1] is None else round(lat[-1],1)} s", flush=True)
        check("open session sees every save within 10 s", all(x is not None and x < 10 for x in lat),
              f"latencies {[round(x,1) if x else x for x in lat]}")
        # Quiet cost: no saves for 110 s with the session open.
        n0 = watch_calls(); await asyncio.sleep(110); n1 = watch_calls()
        check("quiet session costs about one held request per 50 s", n1 - n0 <= 4, f"{n1-n0} watch requests in 110 s")
    print(f"\n{sum(o for _,o,_ in results)}/{len(results)} passed")
asyncio.run(main())
