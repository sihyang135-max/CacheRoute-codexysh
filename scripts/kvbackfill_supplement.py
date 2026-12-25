"""Supplemental timer-only comparison. Isolated stack only. Controlled bursts."""
import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import kvbackfill_formal as formal

adapt, mix = formal.adapt, formal.mix
ARMS = ("ordered", "timer_sjf2", "timer_sjf3", "timer_guard2", "original", "timer_dynamic")
VERIFY = tuple("text_bypass" if arm=="original" else arm for arm in ARMS)
WAIT, MARGIN = formal.WAIT, formal.MARGIN


def settings(arm):
    if arm=="text_bypass":
        return arm, 0, 0
    if arm not in ARMS:
        raise ValueError(arm)
    policy = {"ordered":"ordered","timer_sjf2":"wait_sjf_two",
              "timer_sjf3":"wait_sjf_three"}.get(arm,adapt.PAIR[1])
    return policy, WAIT, MARGIN if policy == adapt.PAIR[1] else 0


def schedule(seed, arms=ARMS):
    for rep,c,ls,order in adapt.schedule(seed,24):
        yield rep,c,ls,tuple(arms[adapt.ARMS.index(p)] for p in order)


def hook_for(row,model):
    return adapt.window.admission(row,model,WAIT,row["deadline_ms"],
                                  timer_only=row["timer_only"],guard_cap=row["guard_cap"])


def report(rows,folder,arms=ARMS,primary="timer_dynamic"):
    keys = [(c,i) for c in adapt.CELLS for i in range(1,25)]
    groups = {p:{} for p in arms}
    for r in rows:
        if not r["rep"]:
            continue
        k = (tuple(r["cell"]),r["rep"])
        g = groups[r["arm"]]
        if k in g or r.get("error"):
            raise ValueError("Duplicate or failed trial")
        g[k] = r
    dyn = groups[primary]
    if any(set(g)!=set(keys) for g in groups.values()):
        raise ValueError("Incomplete run")
    with (folder/"summary.csv").open("x",newline="") as fh, (folder/"pairs.csv").open("x",newline="") as fp:
        w,pairs = csv.writer(fh),csv.writer(fp)
        pairs.writerow(["slo","count","kind","rep","baseline","delta_A","delta_B","delta_all","same"])
        for arm,g in groups.items():
            if g is not dyn:
                for k in keys:
                    a,b = dyn[k],g[k]
                    if a["lengths"]!=b["lengths"]:
                        raise ValueError("Inputs differ")
                    da,dt = a["a_ok"]-b["a_ok"],a["total_ok"]-b["total_ok"]
                    pairs.writerow([*k[0],k[1],arm,da,dt-da,dt,a["passed_seq"]==b["passed_seq"]])
            for c in [*adapt.CELLS,None]:
                batch = [g[k] for k in keys if c is None or c==k[0]]
                m = formal.metrics(batch)
                longs = [(mix.slo.latency(t), r["deadline_ms"]) for r in batch
                         for n,t in zip(r["lengths"],r["traces"][1:]) if n==2048]
                m["long_ok"] = sum(v is not None and v<=deadline for v,deadline in longs)
                m["long_n"] = len(longs)
                m["wait_p95"] = mix.slo.quantiles([r.get("wait_actual_ms") for r in batch])[3]
                if arms == VERIFY:
                    errors = [abs(t["proxy_enqueue_ms"]-r["traces"][0]["proxy_enqueue_ms"]-2)
                              for r in batch for t in r["traces"][1:]]
                    m.update(arrival_p95=mix.slo.quantiles(errors)[3], arrival_max=max(errors),
                             init50=mix.slo.quantiles([r["client_init_ms"] for r in batch])[0],
                             ack50=mix.slo.quantiles([r["stats"]["ack"] for r in batch])[0])
                if not fh.tell():
                    w.writerow(["arm","slo","count","kind",*m])
                w.writerow([arm,*(c or ("all",)*3),*m.values()])
                if c is None:
                    print("RESULT",arm,"A/B/all",m["A"],m["B"],m["all_ok"],"pct",m["pct"],
                          "B2048",m["long_ok"],"/",m["long_n"],"passes",m["passes"],"wait95",m["wait_p95"])
                    if arms == VERIFY:
                        print("TIMING",arm,"err95/max",m["arrival_p95"],m["arrival_max"],
                              "init50/ack50",m["init50"],m["ack50"],"A95",m["A_p95_ms"])
        for c in adapt.CELLS:
            print("CELL",*c,*[p+"="+str(sum(g[c,i]["total_ok"] for i in range(1,25))) for p,g in groups.items()])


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
    verify = getattr(args,"verify",False)
    arms = VERIFY if verify else ARMS
    primary = "timer_guard2" if verify else "timer_dynamic"
    if verify:
        import kvbackfill_nq as nq
    plan = list(schedule(args.seed,arms))
    if args.smoke_only:
        plan = plan[:2]
    print("PLAN",args.seed,len(plan)*6,"groups",sum(6*(1+c[1]) for _,c,_,_ in plan),"requests including warmups")
    if args.check:
        return
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8", PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics as counters
    folder = Path(tempfile.mkdtemp(prefix="verify-" if verify else "supp-",dir=mix.ROOT/"experiment_artifacts"))
    print("OUTPUT",folder,flush=True)
    modules = (formal,adapt,adapt.window,mix,mix.pilot,mix.sweep,mix.sweep.hol,mix.slo,q)
    files = [Path(mod.__file__) for mod in modules]+[Path(__file__)]
    if verify:
        files.append(Path(nq.__file__))
    config = dict(preclient=verify,primary=primary,smoke=args.smoke_only,seed=args.seed,profile=extra,plan=plan,arms={p:settings(p) for p in arms},
                  sha256={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in files})
    (folder/"config.json").write_text(json.dumps(config,indent=2))
    rows = []
    for block,(rep,cell,lengths,rotation) in enumerate(plan,1):
        for arm in rotation:
            policy,wait,margin = settings(arm)
            row = dict(rep=rep,cell=cell,deadline_ms=cell[0],count=cell[1],lengths=lengths,
                       policy=policy,arm=arm,margin_ms=margin,wait_ms=wait,kid=local["kid"],
                       timer_only=arm not in ("original","ordered","text_bypass"),guard_cap=2 if arm=="timer_guard2" else None,
                       rid=9800000+10*len(rows),tags=[],usage={},decisions=[])
            hook = hook_for(row,model)
            try:
                try:
                    if verify:
                        row.update(preclient=True,offsets=[2]*cell[1])
                        with patch.object(mix.sweep,"workload",lambda m,t:nq.timed_replay(q,m,t,row)):
                            await mix.sweep.trial(q,local,row,fetch,counters,admission=hook)
                        if any(row["stats"][k]!=1024 for k in ("group_cached","group_external")):
                            raise ValueError("Unexpected group cache counters")
                    else:
                        await mix.sweep.trial(q,local,row,fetch,counters,admission=hook)
                finally:
                    if hook:
                        await hook.cleanup()
                adapt.validate(row,hook)
                if row["timer_only"] and row.get("trigger")=="full":
                    raise RuntimeError("Early trigger in timer-only arm")
                if arm=="timer_guard2" and len(row["passed_seq"])>2:
                    raise RuntimeError("Guard limit exceeded")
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
        report(rows,folder,arms,primary)
    print("DONE",args.seed,folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-profile",type=Path,required=True)
    parser.add_argument("--seed",type=int,default=54)
    parser.add_argument("--verify",action="store_true",help="Prebuild KV client, replace original with text_bypass, pair Guard2 against all others")
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check",action="store_true")
    flags.add_argument("--smoke-only",action="store_true")
    asyncio.run(main(parser.parse_args()))
