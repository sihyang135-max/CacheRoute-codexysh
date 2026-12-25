"""Controlled one-factor screen on an idle, isolated stack. May evict test keys."""
import argparse
import asyncio
from collections import Counter
import csv
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import random
import tempfile

import kvbackfill_window as window

mix = window.mix
ARMS = window.ARMS
CELLS = [(d, 4, "mixed") for d in (400, 500, 600, 800)] + [
    (500, 2, "mixed"), (500, 8, "mixed"), (500, 4, "short"), (500, 4, "long")]
WAIT = 5


def schedule(seed, samples):
    if samples not in (12, 24):
        raise ValueError("Use 12 or 24 samples")
    rng = random.Random(seed)
    orders = []
    for first in mix.LENGTHS:
        tail = list(itertools.permutations(n for n in mix.LENGTHS if n != first))
        rng.shuffle(tail)
        orders.extend((first, *t) for t in tail[:samples//4])
    rng.shuffle(orders)
    shifts = {}
    for cell in CELLS:
        shifts[cell] = list(range(6)) * (samples//6)
        rng.shuffle(shifts[cell])
    # All six unordered length pairs occur equally often in the two-text cell.
    pairs = list(itertools.permutations(mix.LENGTHS, 2)) * (samples//12)
    rng.shuffle(pairs)
    yield 0, (500,4,"mixed"), mix.LENGTHS, ARMS
    yield 0, (500,8,"mixed"), mix.LENGTHS*2, ARMS[::-1]
    for rep, order in enumerate(orders, 1):
        eight = list(order*2)
        rng.shuffle(eight)
        for cell in rng.sample(CELLS, len(CELLS)):
            _, count, kind = cell
            lengths = {2:pairs[rep-1], 4:order, 8:tuple(eight)}[count]
            if kind != "mixed":
                lengths = (128 if kind == "short" else 2048,)*4
            i = shifts[cell].pop()
            yield rep, cell, lengths, ARMS[i:]+ARMS[:i]


def validate(row, hook):
    traces = row["traces"]
    if [t["prepare_seq"] for t in traces] != list(range(1,row["count"]+2)):
        raise ValueError("Invalid sequence")
    passed = [t["prepare_seq"] for t in traces[1:] if t.get("ready_release_blocked_seq") == 1]
    if hook and passed != sorted(d["seq"] for d in row["decisions"] if d["allow"]):
        raise ValueError("Admission and release mismatch")
    if len(passed) > window.LIMITS.get(row["policy"],row["count"]):
        raise ValueError("Fixed limit exceeded")
    row["passed_seq"] = passed
    row["passed_lengths"] = [row["lengths"][i-2] for i in passed]
    values = [mix.slo.latency(t) for t in traces]
    ok = [int(v is not None and v <= row["deadline_ms"]) for v in values]
    row.update(a_ok=ok[0], total_ok=sum(ok), a_ms=values[0])


def report(rows, folder, samples):
    with (folder/"summary.csv").open("x", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slo","count","kind","policy","A","B","all","N","A_p95","passes","pool","max_gap_ms","unknown_cache"])
        for cell in CELLS:
            data = {p:{} for p in ARMS}
            for r in rows:
                if not r["rep"] or tuple(r["cell"]) != cell:
                    continue
                g = data[r["policy"]]
                if r.get("error") or r["rep"] in g:
                    raise ValueError("Failed or duplicate trial")
                g[r["rep"]] = r
            scores = {}
            for p,g in data.items():
                if set(g) != set(range(1,samples+1)):
                    raise ValueError("Incomplete cell")
                batch = list(g.values())
                a = sum(r["a_ok"] for r in batch)
                total = sum(r["total_ok"] for r in batch)
                passes = dict(Counter(len(r["passed_seq"]) for r in batch))
                pool = dict(Counter(len(r["choices"][0]["ready"]) if r["choices"] else 0
                                    for r in batch)) if p in ARMS[3:] else None
                scores[p] = (a,total,passes)
                w.writerow([*cell,p,a,total-a,total,samples*(1+cell[1]),
                            mix.slo.quantiles([r["a_ms"] for r in batch])[3],passes,pool,
                            max(r["stats"]["gap"] for r in batch),
                            sum(r["stats"]["B_cached"].count(None) for r in batch)])
            dyn = data[ARMS[-1]]
            for p in ARMS[:-1]:
                if any(tuple(r["lengths"]) != tuple(data[p][i]["lengths"]) for i,r in dyn.items()):
                    raise ValueError("Unpaired workload")
            base = data["wait_sjf_two"]
            diff = [r["total_ok"]-base[i]["total_ok"] for i,r in dyn.items()]
            same = sum(r["passed_seq"] == base[i]["passed_seq"] for i,r in dyn.items())
            a,total,passes = scores[ARMS[-1]]
            print("CELL", *cell, "A/all", f"{a}/{samples}", f"{total}/{samples*(1+cell[1])}",
                  "passes", passes, "delta_A/all_vs_SJF2", a-scores["wait_sjf_two"][0],sum(diff),
                  "same",same,"W/T/L",sum(d>0 for d in diff),diff.count(0),sum(d<0 for d in diff))


PAIR = ("wait_kvbackfill", "wait_kvbackfill_margin")


def paired_plan(plan, seed):
    rng = random.Random(seed+1000)
    order = {c: rng.randrange(2) for c in CELLS}
    for i,(rep,cell,lengths,_) in enumerate(plan):
        reverse = (rep+order[cell])%2 if rep else i%2
        yield rep,cell,lengths,PAIR[::-1] if reverse else PAIR


def paired_report(rows, folder, samples):
    groups = {}
    for r in rows:
        if r["rep"]:
            key = (tuple(r["cell"]),r["rep"],r["policy"])
            if key in groups or r.get("error"):
                raise ValueError("Duplicate or failed trial")
            groups[key] = r
    if len(groups) != len(CELLS)*samples*2:
        raise ValueError("Incomplete paired experiment")
    with (folder/"summary.csv").open("x", newline="") as f:
        w = csv.writer(f)
        w.writerow(["slo","count","kind","policy","margin_ms","A","B","all","N",
                    "A_p95","passes","changed_pairs","wins","ties","losses"])
        total = [0,0,0,0]
        for cell in CELLS:
            batches = [[groups[cell,i,p] for i in range(1,samples+1)] for p in PAIR]
            pairs = list(zip(*batches))
            if any(x["lengths"] != y["lengths"] for x,y in pairs):
                raise ValueError("Unpaired inputs")
            changed = sum(x["passed_seq"] != y["passed_seq"] for x,y in pairs)
            scores = []
            for idx,batch in enumerate(batches):
                a = sum(r["a_ok"] for r in batch)
                n = sum(r["total_ok"] for r in batch)
                passes = dict(Counter(len(r["passed_seq"]) for r in batch))
                diff = [x["total_ok"]-y["total_ok"] for x,y in zip(batch,batches[1-idx])]
                w.writerow([*cell,PAIR[idx],batch[0]["margin_ms"],a,n-a,n,samples*(1+cell[1]),
                            mix.slo.quantiles([r["a_ms"] for r in batch])[3],passes,changed,
                            sum(d>0 for d in diff),diff.count(0),sum(d<0 for d in diff)])
                scores.extend([a,n])
            total = [x+y for x,y in zip(total,scores)]
            print("CELL",*cell,"A/all",*scores[:2],"->",*scores[2:],"changed",changed,"passes",passes)
        print("TOTAL A/all",*total[:2],"->",*total[2:])


async def main(args):
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"])/"local.json").read_text())
    extra = json.loads(args.post_profile.read_text())
    model = mix.frozen(mix.previous(mix.ROOT,Path(extra["history"])),local["kid"])
    table = {int(n):v for n,v in extra["post_by_length"].items()}
    if (extra["kid"] != local["kid"] or extra["deadline_ms"] != 500
            or (local["blocks"],local["payload_bytes"]) != (4,56*1024**2)
            or json.loads(json.dumps(model)) != extra["model"] or set(table) != set(mix.LENGTHS)
            or any(not math.isfinite(v) or v<=0 for v in table.values())):
        raise ValueError("Profile mismatch")
    model["post_by_length"] = table
    plan = list(schedule(args.seed,args.samples))
    margin = getattr(args, "pair_margin_ms", None)
    if margin is not None:
        if not math.isfinite(margin) or margin <= 0:
            raise ValueError("Expected a positive finite margin")
        plan = list(paired_plan(plan,args.seed))
    if args.smoke_only:
        plan = plan[:2]
    print("PLAN",sum(len(ps) for _,_,_,ps in plan),"groups",sum((1+c[1])*len(ps) for _,c,_,ps in plan),"requests including warmups")
    if args.check:
        return
    os.environ.update(PREPARE_CONCURRENCY="8",READY_CONCURRENCY="8",PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    folder = Path(tempfile.mkdtemp(prefix="adapt-" if margin is None else "margin-",dir=mix.ROOT/"experiment_artifacts"))
    print("OUTPUT",folder,flush=True)
    files = [Path(mod.__file__) for mod in (window,mix,mix.pilot,mix.sweep,mix.slo,q)] + [Path(__file__)]
    hashes = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    (folder/"config.json").write_text(json.dumps(dict(profile=extra,seed=args.seed,plan=plan,pair_margin_ms=margin,
                                                       wait_ms=WAIT,sha256=hashes),indent=2))
    rows = []
    for block,(rep,cell,lengths,rotation) in enumerate(plan,1):
        for policy in rotation:
            row = dict(rep=rep,cell=cell,deadline_ms=cell[0],count=cell[1],lengths=lengths,
                       policy=policy,kid=local["kid"],rid=9600000+10*len(rows),tags=[],usage={},decisions=[])
            row["margin_ms"] = margin if policy == PAIR[1] else 0
            hook = window.admission(row,model,WAIT,cell[0])
            try:
                try:
                    await mix.sweep.trial(q,local,row,fetch,metrics,admission=hook)
                finally:
                    if hook:
                        await hook.cleanup()
                validate(row,hook)
                rows.append(row)
            except Exception as exc:
                row["error"] = repr(exc)
                print("FAILED",rep,cell,policy,repr(exc))
                raise
            finally:
                with (folder/"trials.jsonl").open("a") as f:
                    print(json.dumps(row,default=str),file=f)
        if block<=2 or (block-2)%4==0:
            print("PROGRESS",block,"/",len(plan),flush=True)
    if not args.smoke_only:
        (report if margin is None else paired_report)(rows,folder,args.samples)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-profile",type=Path,required=True)
    parser.add_argument("--samples",type=int,choices=(12,24),default=12)
    parser.add_argument("--seed",type=int,default=49)
    parser.add_argument("--pair-margin-ms",type=float,help="pair original dynamic admission with an A-only guard")
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check",action="store_true")
    flags.add_argument("--smoke-only",action="store_true")
    asyncio.run(main(parser.parse_args()))
