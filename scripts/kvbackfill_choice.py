"""Compare four-ready selection or use --wait-ms for the bounded-window pilot."""
import argparse
import asyncio
from collections import Counter
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time

import kvbackfill_mixed as mix
import kvbackfill_window as window

ARMS = ("bypass_one", "sjf_one", "kvbackfill_v2_post",
        "four_first", "four_sjf", "four_v2_one")


def shortest(buf, model):
    return min(buf, key=lambda i: (mix.pilot.cost(model, buf[i].trace)["gate"], i))


def admission(row, model):
    policy = row["policy"]
    row["admission_policy"] = "kvbackfill_v2"
    row["choices"] = []

    class Choice(mix.pilot.controller(row, model, 500)):
        async def _flush_prepared_to_ready(self, instance_id):
            buf = self._instance_prepared_buffer[instance_id]
            head = self._instance_next_ready_release_seq[instance_id]
            if head != self.head.prepare_seq or head in buf or not buf:
                return await super()._flush_prepared_to_ready(instance_id)
            if policy.startswith("four_") and len(buf) < 4:
                return
            if self.prior and policy != "kvbackfill_v2_post":
                return
            now = time.time_ns() // 1000000
            row["choices"].append(dict(at=now, ready=list(buf), prior=len(self.prior)))
            if policy in ("kvbackfill_v2_post", "four_v2_one"):
                return await super()._flush_prepared_to_ready(instance_id)
            if policy in ("sjf_one", "four_sjf"):
                seq = shortest(buf, model)
            elif policy == "four_first":
                seq = next(iter(buf))  # first inserted under the flush lock
            else:
                seq = min(buf)
            row["decisions"].append(dict(at=now, seq=seq, allow=True, reason=policy))
            await self._release_prepared_task_to_ready(
                instance_id=instance_id, q=self._qmap.get(instance_id), buf=buf,
                seq=seq, task=buf[seq], bypass=True, blocked_seq=head)
    return Choice


def schedule(seed, arms=ARMS):
    for order, rotation in mix.schedule(seed):
        yield order, tuple(arms[mix.POLICIES.index(p)] for p in rotation)


def report(rows, label, arms=ARMS):
    groups = {p: {} for p in arms}
    for r in rows:
        if r["rep"]:
            key = (r["rep"], tuple(r["lengths"]))
            group = groups[r["policy"]]
            if key in group or r.get("error"):
                raise ValueError("Duplicate or failed trial")
            group[key] = r
    ref = groups[arms[0]]
    if not ref or any(set(g) != set(ref) for g in groups.values()):
        raise ValueError("Unpaired trials")
    print("SCORES", label, "A_n", len(ref), "all_n", 5*len(ref))
    for p, g in groups.items():
        a = total = 0
        sizes, passes = Counter(), Counter()
        lat = []
        for r in g.values():
            x, _, y = mix.counts(r)
            a += x
            total += y
            lat.append(mix.slo.latency(r["traces"][0]))
            sizes[len(r["choices"][0]["ready"]) if r["choices"] else 0] += 1
            passes[len(r["passed_lengths"])] += 1
        print("RESULT", label, p, "A/B/all", a, total-a, total,
              "A_p95", mix.slo.quantiles(lat)[3], "first_pool", "NA" if p in window.ARMS[:3] and arms == window.ARMS else dict(sizes), "passes", dict(passes))
        if p in window.ARMS[3:]:
            waits = [r.get("wait_actual_ms") for r in g.values()]
            print("WAIT", label, p, "p95_ms", mix.slo.quantiles(waits)[3],
                  "trigger", dict(Counter(r.get("trigger", "no_choice") for r in g.values())))
    if arms == window.ARMS:
        pairs = [(5,i) for i in range(5)] + [(3,2)]
    else:
        pairs = [(o+i,o+j) for o in (0,3) for i,j in ((1,0),(2,0),(2,1))]
    for i,j in pairs:
        p, b = arms[i], arms[j]
        diffs = []
        da = same = both = 0
        for k, r in groups[p].items():
            base = groups[b][k]
            x, _, y = mix.counts(r)
            u, _, v = mix.counts(base)
            da += x-u
            diffs.append(y-v)
            same += r["passed_lengths"] == base["passed_lengths"]
            both += bool(r["choices"] and base["choices"])
        print("PAIR", label, p, b, "W/T/L", sum(d>0 for d in diffs), diffs.count(0),
              sum(d<0 for d in diffs), "net_A/all", da, sum(diffs), "same", same, "both", "NA" if arms == window.ARMS and j < 3 else both)


async def main(args):
    if args.rounds < 1:
        raise ValueError("Positive rounds required")
    wait = getattr(args, "wait_ms", None)
    if wait is not None and (not math.isfinite(wait) or wait < 0):
        raise ValueError("Expected finite non-negative wait")
    arms = ARMS if wait is None else window.ARMS
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"])/"local.json").read_text())
    extra = json.loads(args.post_profile.read_text())
    model = mix.frozen(mix.previous(mix.ROOT, Path(extra["history"])), local["kid"])
    table = {int(n): v for n,v in extra["post_by_length"].items()}
    if (extra["kid"] != local["kid"] or extra["deadline_ms"] != 500
            or (local["blocks"], local["payload_bytes"]) != (4, 56*1024**2)
            or json.loads(json.dumps(model)) != extra["model"]
            or set(table) != set(mix.LENGTHS) or any(not math.isfinite(v) or v <= 0 for v in table.values())):
        raise ValueError("Profile mismatch")
    model["post_by_length"] = table
    seeds = list(range(args.seed, args.seed+args.rounds))
    plan = [(0, mix.LENGTHS, arms), (0, mix.LENGTHS[::-1], arms[::-1])]
    if not args.smoke_only:
        for rep, seed in enumerate(seeds, 1):
            plan.extend((rep, order, rotation) for order, rotation in schedule(seed, arms))
    print("PLAN", len(plan)*6, "groups including 12 warmups", "seeds", seeds)
    if args.check:
        return
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8", PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    folder = Path(tempfile.mkdtemp(prefix="choice-" if wait is None else "window-", dir=mix.ROOT/"experiment_artifacts"))
    print("OUTPUT", folder, flush=True)
    files = [Path(mod.__file__) for mod in (mix, mix.pilot, mix.sweep, q, window)] + [Path(__file__)]
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    (folder/"config.json").write_text(json.dumps(dict(profile=extra, wait_ms=wait, seeds=seeds, plan=plan, sha256=hashes), indent=2))
    rows = []
    for block, (rep, order, rotation) in enumerate(plan, 1):
        for policy in rotation:
            row = dict(rep=rep, policy=policy, lengths=order, count=4, kid=local["kid"],
                       rid=9500000+10*len(rows), decisions=[], tags=[], usage={})
            hook = admission(row, model) if wait is None else window.admission(row, model, wait)
            try:
                try:
                    await mix.sweep.trial(q, local, row, fetch, metrics, admission=hook)
                finally:
                    if wait is not None and hook:
                        await hook.cleanup()
                mix.validate(row, hook)
                if wait is not None:
                    if len(row["passed_lengths"]) > window.LIMITS.get(policy, 4):
                        raise RuntimeError("Fixed SJF limit violated")
                elif policy != "kvbackfill_v2_post" and len(row["passed_lengths"]) > 1:
                    raise RuntimeError("One-pass limit violated")
                rows.append(row)
            except Exception as exc:
                row["error"] = repr(exc)
                print("FAILED", rep, policy, order, repr(exc))
                raise
            finally:
                with (folder/"trials.jsonl").open("a") as f:
                    print(json.dumps(row, default=str), file=f)
        print("PROGRESS", block, "/", len(plan), flush=True)
        if rep and (block-2) % 24 == 0:
            report(rows[-144:], rep, arms)
    if not args.smoke_only:
        report(rows, "all", arms)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--post-profile", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seed", type=int, default=43)
    parser.add_argument("--wait-ms", type=float, help="run the six bounded-window arms instead")
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check", action="store_true")
    flags.add_argument("--smoke-only", action="store_true")
    asyncio.run(main(parser.parse_args()))
