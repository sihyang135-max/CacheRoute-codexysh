"""Frozen, balanced controlled bursts on an idle isolated stack. May evict test keys."""
import argparse
import asyncio
from collections import Counter
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import random
from statistics import mean
import tempfile

import kvbackfill_adapt as adapt

mix = adapt.mix
ARMS = (*adapt.ARMS, "no_wait_margin", "kvbackfill_final")
MARGIN = 17.5
WAIT = 5
SAMPLES = 24


def settings(arm):
    if arm in ARMS[-2:]:
        return adapt.PAIR[1], (0 if arm == "no_wait_margin" else WAIT), MARGIN
    return arm, WAIT, 0


def schedule(seed):
    rng = random.Random(seed+2000)
    rotations = {}
    for cell in adapt.CELLS:
        orders = []
        for _ in range(3):
            base = rng.sample(ARMS, len(ARMS))
            orders.extend(base[i:]+base[:i] for i in range(8))
        rng.shuffle(orders)
        rotations[cell] = orders
    for rep,cell,lengths,_ in adapt.schedule(seed,SAMPLES):
        order = rotations[cell].pop() if rep else (ARMS if len(lengths)==4 else ARMS[::-1])
        yield rep,cell,lengths,order


def metrics(batch):
    ts = [t for r in batch for t in r["traces"]]
    lat = [mix.slo.latency(t) for t in ts]
    valid = sorted(x for x in lat if x is not None)
    a = sum(r["a_ok"] for r in batch)
    total = sum(r["total_ok"] for r in batch)
    duration = sum(r["span_ms"] for r in batch)
    return dict(A=a, A_n=len(batch), B=total-a, B_n=len(ts)-len(batch),
                all_ok=total, n=len(ts), pct=round(total*100/len(ts),2),
                valid_n=len(valid), mean_ms=round(mean(valid),2) if valid else None,
                p95_ms=mix.slo.quantiles(valid)[3],
                p99_ms=valid[math.ceil(.99*len(valid))-1] if valid else None,
                A_p95_ms=mix.slo.quantiles([r["a_ms"] for r in batch])[3],
                burst_rps=round(len(ts)*1000/duration,3),
                passes=json.dumps(Counter(len(r["passed_seq"]) for r in batch)),
                unknown_B_cache=sum(r["stats"]["B_cached"].count(None) for r in batch),
                positive_B_cache=sum((x or 0)>0 for r in batch for x in r["stats"]["B_cached"]),
                max_gap_ms=max(r["stats"]["gap"] for r in batch))


def report(rows, folder):
    groups = {p:{} for p in ARMS}
    for r in rows:
        if not r["rep"]:
            continue
        g = groups[r["arm"]]
        key = (tuple(r["cell"]), r["rep"])
        if key in g or r.get("error"):
            raise ValueError("Duplicate or failed group")
        g[key] = r
    keys = [(c,i) for c in adapt.CELLS for i in range(1,SAMPLES+1)]
    if any(set(g)!=set(keys) for g in groups.values()):
        raise ValueError("Incomplete cells")
    final = groups[ARMS[-1]]
    if any(g[k]["lengths"] != final[k]["lengths"] for k in keys for g in groups.values()):
        raise ValueError("Unpaired inputs")
    with (folder/"summary.csv").open("x",newline="") as f, (folder/"pairs.csv").open("x",newline="") as pf:
        pairs = csv.writer(pf)
        pairs.writerow(["slo","count","kind","rep","baseline","delta_A","delta_B","delta_all","same_selection"])
        for p,g in groups.items():
            if p!=ARMS[-1]:
                for k in keys:
                    x,y = final[k],g[k]
                    a = x["a_ok"]-y["a_ok"]
                    d = x["total_ok"]-y["total_ok"]
                    pairs.writerow([*k[0], k[1],p,a,d-a,d,x["passed_seq"]==y["passed_seq"]])
            for c in [*adapt.CELLS,None]:
                m = metrics([g[k] for k in keys if c is None or k[0]==c])
                if f.tell()==0:
                    writer = csv.writer(f)
                    writer.writerow(["policy","slo","count","kind",*m])
                writer.writerow([p,*(c or ("all","all","all")),*m.values()])
                if c is None:
                    print("RESULT",p,"A/B/all",m["A"],m["B"],m["all_ok"],"pct",m["pct"],
                          "mean/p95/p99",m["mean_ms"],m["p95_ms"],m["p99_ms"],
                          "A_p95",m["A_p95_ms"],"burst_rps",m["burst_rps"])


async def main(args):
    audit = Path(os.environ["KVBACKFILL_AUDIT_DIR"])
    local = json.loads((audit/"local.json").read_text())
    extra = json.loads(args.post_profile.read_text())
    model = mix.frozen(mix.previous(mix.ROOT,Path(extra["history"])),local["kid"])
    table = {int(n):v for n,v in extra["post_by_length"].items()}
    if (extra["kid"] != local["kid"] or extra["deadline_ms"] != 500
            or (local["blocks"],local["payload_bytes"]) != (4,56*1024**2)
            or json.loads(json.dumps(model)) != extra["model"] or set(table) != set(mix.LENGTHS)
            or any(not math.isfinite(v) or v<=0 for v in table.values())):
        raise ValueError("Profile mismatch")
    model["post_by_length"] = table
    plan = list(schedule(args.seed))
    if args.smoke_only:
        plan = plan[:2]
    print("PLAN",args.seed,len(plan)*8,"groups",sum(8*(1+c[1]) for _,c,_,_ in plan),"requests including warmups")
    if args.check:
        return
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8", PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics as counters
    folder = Path(tempfile.mkdtemp(prefix="formal-",dir=mix.ROOT/"experiment_artifacts"))
    print("OUTPUT",folder,flush=True)
    modules = (adapt,adapt.window,mix,mix.pilot,mix.sweep,mix.sweep.hol,mix.slo,q)
    files = [Path(mod.__file__) for mod in modules]+[Path(__file__)]
    config = dict(seed=args.seed,profile=extra,plan=plan,arms={p:settings(p) for p in ARMS},
                  sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files})
    (folder/"config.json").write_text(json.dumps(config,indent=2))
    rows = []
    for block,(rep,cell,lengths,rotation) in enumerate(plan,1):
        for arm in rotation:
            policy,wait,margin = settings(arm)
            row = dict(rep=rep,cell=cell,deadline_ms=cell[0],count=cell[1],lengths=lengths,
                       policy=policy,arm=arm,margin_ms=margin,wait_ms=wait,kid=local["kid"],
                       rid=9700000+10*len(rows),tags=[],usage={},decisions=[])
            hook = adapt.window.admission(row,model,wait,cell[0])
            try:
                try:
                    await mix.sweep.trial(q,local,row,fetch,counters,admission=hook)
                finally:
                    if hook:
                        await hook.cleanup()
                adapt.validate(row,hook)
                ts = row["traces"]
                row["span_ms"] = max(t["forward_end_ms"] for t in ts)-min(t["proxy_enqueue_ms"] for t in ts)
                if row["span_ms"]<=0:
                    raise ValueError("Invalid burst duration")
                rows.append(row)
            except Exception as exc:
                row["error"] = repr(exc)
                print("FAILED",rep,cell,arm,repr(exc))
                raise
            finally:
                with (folder/"trials.jsonl").open("a") as f:
                    print(json.dumps(row,default=str),file=f)
        if block<=2 or (block-2)%8==0:
            print("PROGRESS",block,"/",len(plan),flush=True)
    if not args.smoke_only:
        report(rows,folder)
    print("DONE",args.seed,folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-profile",type=Path,required=True)
    parser.add_argument("--seed",type=int,default=51)
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check",action="store_true")
    flags.add_argument("--smoke-only",action="store_true")
    asyncio.run(main(parser.parse_args()))
