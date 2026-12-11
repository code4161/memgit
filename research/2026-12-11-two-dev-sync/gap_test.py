import asyncio, time, uuid, sys
sys.argv=['x']
exec(open('devab_test.py').read().split('async def main')[0])
async def main():
    s = f"e2e-gap-{uuid.uuid4().hex[:6]}"
    async with Dev("A") as a:
        await a.search("warmup first read")          # session's first read: fetched
        async with Dev("B") as b:
            t = time.time()
            await b.call("save_memory", slug=s, type_code="cn", share="org", rule=f"gap probe {s}", tags=["e2e"])
            await wait_push("B", t)
        t0 = time.time()
        while True:
            txt, dt = await a.search(f"gap probe {s}")
            el = time.time() - t0
            if s in txt:
                print(f"open A session first saw B's fact after {el:.0f}s (that search took {dt:.2f}s)", flush=True); break
            if el > 420: print("not seen after 420 s"); break
            await asyncio.sleep(20)
asyncio.run(main())
