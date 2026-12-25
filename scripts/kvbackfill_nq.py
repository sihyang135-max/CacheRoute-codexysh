"""Isolated stack only. Real NQ payloads substituted after the existing KDN fetch.
Default only tokenizes. Smoke/run exercise real inference and may evict test keys.
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import random
import secrets
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

import kvbackfill_supplement as sup

mix = sup.mix
sweep = mix.sweep
ARMS = ("ordered", "timer_sjf2", "timer_guard2", "timer_dynamic")
MODES = ("burst", "stagger")
ROOT = mix.ROOT / "experiment_artifacts"


def interpolate(table, n):
    # Floor at first knot. Extrapolate above last knot with last segment.
    keys = sorted(table)
    if n <= keys[0]:
        return table[keys[0]]
    j = next((i for i, k in enumerate(keys) if k >= n), len(keys)-1)
    a, b = keys[j-1:j+1]
    return table[a] + (table[b]-table[a])*(n-a)/(b-a)


def extend(model, lengths):
    costs, posts = model["by_length"], model["post_by_length"]
    grid = set(lengths) | set(costs)
    return dict(model, by_length={n: {k: interpolate({x:v[k] for x,v in costs.items()}, n)
                                      for k in ("gate","content")} for n in grid},
                post_by_length={n:interpolate(posts,n) for n in grid})


def schedule(seed, ids):
    rng = random.Random(seed)
    ids = sorted(ids)
    rng.shuffle(ids)
    plan = []
    for i in range(0,len(ids),4):
        docs = ids[i:i+4]
        times = [2]
        for _ in docs[1:]:
            times.append(times[-1]+rng.randint(5,40))
        for mode in MODES:
            order = list(ARMS)
            rng.shuffle(order)
            plan.append((i//4+1,mode,docs,times if mode=="stagger" else [2]*len(docs),order))
    rng.shuffle(plan)
    return [(0,"burst",ids[:4],[2]*4,list(ARMS))]+plan


def tag(run, block, arm, pos):
    # Fixed-width separated digits keep tokenizer length stable across arms.
    return " ".join(f"{(run+block*16+arm*4+pos)%10000000000:010d}"[::-1])+"\n"


def tokens(q, fetch, text):
    task = sweep.hol.make_task(SimpleNamespace,1,"text","probe")
    body = q.inject_rag_into_instance_body(task.instance_body,"chat/completions",text,"text")
    return json.loads(fetch("/tokenize",dict(model=sweep.hol.MODEL,
                      messages=body["messages"],add_generation_prompt=True)))["count"]


async def replay(manager,tasks,offsets):
    loop = asyncio.get_running_loop()
    start = loop.time()
    await manager.enqueue_prepare(tasks[0])
    for offset,t in zip(offsets,tasks[1:]):
        delay = start+offset/1000-loop.time()
        if delay>0:
            await asyncio.sleep(delay)
        await manager.enqueue_prepare(t)
    await asyncio.gather(*(sweep.hol.consume(manager,t) for t in tasks))


async def timed_replay(q, manager, tasks, row):
    if not row["preclient"]:
        return await replay(manager, tasks, row["offsets"])
    # Single isolated burst. Move only construction outside the arrival clock.
    # No connection is made here. The manager still performs the POST and close.
    start = time.perf_counter()
    client = q.httpx.AsyncClient(timeout=manager._http_timeout_s)
    row["client_init_ms"] = round(1000*(time.perf_counter()-start), 3)
    calls = 0

    def supply(*, timeout):
        nonlocal calls
        calls += 1
        if calls != 1 or timeout != manager._http_timeout_s:
            raise RuntimeError("Unexpected KV HTTP client usage")
        return client

    try:
        with patch.object(q, "httpx", SimpleNamespace(AsyncClient=supply)):
            await replay(manager, tasks, row["offsets"])
        if calls != 1:
            raise RuntimeError("Prebuilt client was not used")
    finally:
        if not client.is_closed:
            await client.aclose()


async def execute(q,local,row,model,texts,tags,fetch,counters):
    payload = dict(zip(tags,texts))
    stream = iter(tags)
    def context(task,target,key,inject,fetch):
        return key+payload[key]
    hook = sup.hook_for(row,model)
    try:
        with patch.object(sweep,"secrets",SimpleNamespace(token_hex=lambda size: next(stream))), \
             patch.object(sweep,"size_context",context), \
             patch.object(sweep,"workload",lambda m,t:timed_replay(q,m,t,row)):
            await sweep.trial(q,local,row,fetch,counters,admission=hook)
    finally:
        if hook:
            await hook.cleanup()
    sup.adapt.validate(row,hook)
    ts = row["traces"]
    t0 = ts[0]["proxy_enqueue_ms"]
    row["actual"] = [t["proxy_enqueue_ms"]-t0 for t in ts[1:]]
    row["span_ms"] = max(t["forward_end_ms"] for t in ts)-t0
    if (row.get("trigger")=="full" or row["span_ms"]<=0 or row["tags"]!=tags
            or (row["guard_cap"] and len(row["passed_seq"])>2)):
        raise ValueError("Timer, input or release invariant failed")
    if any(row["stats"][k]!=1024 for k in ("group_cached","group_external")):
        raise ValueError("Unexpected group cache counters. Inspect trials.jsonl")


def report(rows):
    results = {}
    for mode in MODES:
        for arm in ARMS:
            batch = [r for r in rows if r["rep"] and r["mode"]==mode and r["arm"]==arm]
            if not batch:
                continue
            m = sup.formal.metrics(batch)
            long = [mix.slo.latency(t) for r in batch
                    for n,t in zip(r["lengths"],r["traces"][1:]) if n>2048]
            errors = [abs(x-y) for r in batch for x,y in zip(r["actual"],r["offsets"])]
            m.update(long_ok=sum(v is not None and v<=500 for v in long),long_n=len(long),
                     arrival_error_p95=mix.slo.quantiles(errors)[3],
                     arrival_error_max=max(errors),
                     client_init_p50=mix.slo.quantiles([r.get("client_init_ms") for r in batch])[0],
                     ack_p50=mix.slo.quantiles([r["stats"]["ack"] for r in batch])[0])
            results[mode+"_"+arm] = m
            print("RESULT",mode,arm,"A/B/all",m["A"],m["B"],m["all_ok"],"/",m["n"],
                  "pct",m["pct"],"A95",m["A_p95_ms"],"B>2048",m["long_ok"],"/",len(long),
                  "arrival_err95/max",m["arrival_error_p95"],m["arrival_error_max"],
                  "init50/ack50",m["client_init_p50"],m["ack_p50"])
    return results


async def main(args):
    local = json.loads((args.audit/"local.json").read_text())
    extra = json.loads(args.profile.read_text())
    model = mix.frozen(mix.previous(mix.ROOT,Path(extra["history"])),local["kid"])
    table = {int(k):v for k,v in extra["post_by_length"].items()}
    if (extra["kid"]!=local["kid"] or extra["deadline_ms"]!=500
            or (local["blocks"],local["payload_bytes"])!=(4,56*1024**2)
            or json.loads(json.dumps(model))!=extra["model"] or set(table)!=set(mix.LENGTHS)
            or any(not math.isfinite(v) or v<=0 for v in table.values())):
        raise ValueError("Profile mismatch")
    model["post_by_length"] = table
    head = Path("/tmp/kvbackfill-doc-path").read_text().strip()
    files = sorted(Path("/tmp/kvbackfill-dataset").glob("*.txt"))
    if len(files)!=100 or Path(head) not in files:
        raise ValueError("Expected 100 NQ files including the audited document")
    docs = {p.stem:p.read_text(encoding="utf-8").strip() for p in files if p!=Path(head)}
    if not all(docs.values()) or Path(head).read_text().strip() in docs.values():
        raise ValueError("Empty document or repeated head")
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8", PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    run = secrets.randbelow(10**10)
    lengths = {}
    for i,(key,text) in enumerate(docs.items(),1):
        lengths[key] = tokens(q,fetch,tag(run,0,0,0)+text)
        if i%25==0:
            print("TOKENIZED",i,flush=True)
    ns = sorted(lengths.values())
    print("NQ",len(ns),"min/median/max",ns[0],ns[len(ns)//2],ns[-1],
          "below128",sum(n<128 for n in ns),"above2048",sum(n>2048 for n in ns))
    if ns[-1]+8>4096:
        raise ValueError("Input exceeds model limit. No truncation applied")
    model = extend(model,ns)
    plan = schedule(args.seed,docs)
    if not (args.smoke or args.run):
        print("CHECK OK, no generation")
        return
    if args.smoke:
        plan = [plan[0]]+[next(r for r in plan if r[0]==1 and r[1]==m) for m in MODES]
    folder = Path(tempfile.mkdtemp(prefix="nq-smoke-" if args.smoke else "nq-",dir=ROOT))
    print("OUTPUT",folder,flush=True)
    cfg = dict(seed=args.seed,run=run,plan=plan,lengths=lengths,profile=extra,head=head,
               preclient=args.preclient,smoke=args.smoke,
               margin=sup.MARGIN,wait=sup.WAIT,arms=ARMS,
               hashes={k:hashlib.sha256(v.encode()).hexdigest() for k,v in docs.items()},
               script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    (folder/"config.json").write_text(json.dumps(cfg,indent=2))
    rows = []
    for block,(rep,mode,ids,offsets,order) in enumerate(plan,1):
        for arm in order:
            policy,wait,margin = sup.settings(arm)
            row = dict(rep=rep,mode=mode,docs=ids,offsets=offsets,deadline_ms=500,count=len(ids),
                       lengths=[lengths[k] for k in ids],policy=policy,arm=arm,margin_ms=margin,
                       wait_ms=wait,kid=local["kid"],timer_only=True,preclient=args.preclient,
                       guard_cap=2 if arm=="timer_guard2" else None,
                       rid=9900000+10*len(rows),tags=[],usage={},decisions=[])
            tags = [tag(run,block,ARMS.index(arm),i) for i in range(len(ids))]
            try:
                await execute(q,local,row,model,[docs[k] for k in ids],tags,fetch,metrics)
                rows.append(row)
            except Exception as exc:
                row["error"] = repr(exc)
                print("FAILED",rep,mode,arm,repr(exc))
                raise
            finally:
                with (folder/"trials.jsonl").open("a") as f:
                    print(json.dumps(row,default=str),file=f)
        if block<=3 or block%5==0:
            print("PROGRESS",block,"/",len(plan),flush=True)
    (folder/"summary.json").write_text(json.dumps(report(rows),indent=2))
    print("DONE",args.seed,folder)


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit",type=Path,default=ROOT/"iws-audit-3ppgc5sy")
    parser.add_argument("--profile",type=Path,default=ROOT/"post-uqi14vkw/profile.json")
    parser.add_argument("--seed",type=int,default=57)
    parser.add_argument("--preclient",action="store_true",
                        help="Construct one KV HTTP client per group before replay; keep frozen budgets")
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--smoke",action="store_true")
    flags.add_argument("--run",action="store_true")
    asyncio.run(main(parser.parse_args()))
