"""Six-policy mixed-length pilot. Isolated idle 7B stack only, may evict test keys.

Replays the frozen length-pilot profiles. Smoke groups are excluded from scores.
"""
import argparse
import asyncio
import csv
import hashlib
import itertools
import json
import os
import math
from pathlib import Path
import random
import subprocess
import tempfile

from kvbackfill_lengths import LENGTHS, POLICIES, pilot, slo, sweep

ROOT = sweep.hol.ROOT


def previous(root, explicit=None):
    if explicit:
        return explicit if explicit.is_file() else explicit / "config.json"
    for path in sorted(root.glob("lengths-*/config.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.with_name("summary.csv").exists():
            return path
    raise ValueError("No completed length run. Provide --history path/to/lengths-directory")


def frozen(path, kid):
    cfg = json.loads(path.read_text())
    if cfg["texts_per_group"] != 4 or cfg["deadline_ms"] != 500:
        raise ValueError("Expected previous four-text, 500 ms pilot")
    profiles = cfg["profiles"]
    costs = {}
    for n in LENGTHS:
        m = profiles[str(n)]
        if not 0 < m["gate"] <= m["content"]:
            raise ValueError(f"Invalid history at {n}")
        costs[n] = dict(gate=m["gate"], content=m["content"])
    model = {"by_length": costs}
    for key in ("prep", "post", "ordered_gate"):
        vals = {profiles[str(n)][key] for n in LENGTHS}
        if len(vals) != 1 or min(vals) <= 0:
            raise ValueError(f"Inconsistent {key}")
        model[key] = vals.pop()
    if model["prep"] <= 0 or not kid:
        raise ValueError("Missing calibration")
    hist = path.with_name("trials.jsonl")
    with hist.open() as fh:
        if any(json.loads(line)["kid"] != kid for line in fh):
            raise ValueError("Historical document differs from audit")
    return model


def schedule(seed=42, policies=POLICIES):
    rng = random.Random(seed)
    orders = list(itertools.permutations(LENGTHS))
    rng.shuffle(orders)
    # Eight policies x three positions per policy across 24 permutations.
    if len(policies) == 8:
        shifts = list(range(8)) * 3
        rng.shuffle(shifts)
        for order, shift in zip(orders, shifts):
            yield order, policies[shift:] + policies[:shift]
        return
    positions = {n: list(range(len(POLICIES))) for n in LENGTHS}
    for shifts in positions.values():
        rng.shuffle(shifts)
    for order in orders:
        shift = positions[order[0]].pop()
        yield order, POLICIES[shift:] + POLICIES[:shift]


def counts(row, deadline=500):
    values = [slo.latency(t) for t in row["traces"]]
    ok = [int(v is not None and v <= deadline) for v in values]
    return ok[0], dict(zip(row["lengths"], ok[1:])), sum(ok)


def report(rows, folder, policies=POLICIES):
    groups = {p: {} for p in policies}
    for row in rows:
        if row["rep"]:
            order = tuple(row["lengths"])
            group = groups[row["policy"]]
            if order in group or row.get("error") or len(row["traces"]) != 5:
                raise ValueError("Duplicate or incomplete group")
            group[order] = row
    expected = set(itertools.permutations(LENGTHS))
    if any(set(g) != expected for g in groups.values()):
        raise ValueError("Incomplete schedule, no pooled results")
    with (folder / "summary.csv").open("x", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["policy", "A_ok", "B_ok", "all_ok", "A_p95_ms", "passes",
                         *[f"B{n}_ok" for n in LENGTHS], "max_prepare_wait_ms", "max_gap_ms",
                         "unknown_B_cache", "positive_B_cache"])
        print("RESULT policy A/24 B/96 all/120 A_p95_ms passes B128 B512 B1024 B2048 max_wait max_gap cache_unknown cache_positive")
        for p, group in groups.items():
            batch = list(group.values())
            scores = [counts(r) for r in batch]
            a = sum(x[0] for x in scores)
            by_n = [sum(x[1][n] for x in scores) for n in LENGTHS]
            heads = [r["traces"][0] for r in batch]
            cache = [v for r in batch for v in r["stats"]["B_cached"]]
            fields = [p, a, sum(by_n), a+sum(by_n), slo.quantiles([slo.latency(t) for t in heads])[3],
                      sum(r["stats"]["passed_A"] for r in batch), *by_n,
                      max(t["prepare_start_ms"]-t["proxy_enqueue_ms"] for t in heads),
                      max(r["stats"]["gap"] for r in batch), cache.count(None), sum((v or 0)>0 for v in cache)]
            writer.writerow(fields)
            print("RESULT", *fields)
    with (folder / "paired.csv").open("x", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["policy", "baseline", "B1", "B2", "B3", "B4", "delta_A", "delta_B", "delta_all"])
        for p in (name for name in policies if name.startswith("kvbackfill")):
            refs = ["bypass_one", "bypass_two", "text_bypass"]
            if p.endswith("_post"):
                refs.append(p[:-5])
            for ref in refs:
                diff = []
                for order, row in groups[p].items():
                    a, _, total = counts(row)
                    b, _, base = counts(groups[ref][order])
                    diff.append(total-base)
                    writer.writerow([p, ref, *order, a-b, total-base-a+b, total-base])
                print("PAIR", p, ref, "win/tie/loss", sum(d>0 for d in diff),
                      diff.count(0), sum(d<0 for d in diff), "net", sum(diff))


def validate(row, hook):
    ts = row["traces"]
    if [t["prepare_seq"] for t in ts] != [1, 2, 3, 4, 5]:
        raise ValueError("Unexpected request sequence")
    actual = {t["prepare_seq"] for t in ts[1:] if t.get("ready_release_blocked_seq") == 1}
    decisions = [d["seq"] for d in row["decisions"] if d["allow"]]
    if hook and (actual != set(decisions) or len(decisions) != len(actual)):
        raise RuntimeError("Decision and release logs differ")
    row["passed_lengths"] = [row["lengths"][i-2] for i in sorted(actual)]
    for key in ("prepare_self_done_ms", "forward_start_ms"):
        row[key + "_order"] = [t["prepare_seq"] for t in sorted(ts, key=lambda t:t[key])]


async def main(args):
    root = ROOT / "experiment_artifacts"
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"]) / "local.json").read_text())
    if (local["blocks"], local["payload_bytes"]) != (4, 56*1024**2):
        raise ValueError("Expected audited 56 MiB document")
    profile_path = getattr(args, "post_profile", None)
    extra = json.loads(profile_path.read_text()) if profile_path else None
    policies = POLICIES + (("kvbackfill_post", "kvbackfill_v2_post") if extra else ())
    history = args.history or (Path(extra["history"]) if extra else None)
    path = previous(root, history)
    model = frozen(path, local["kid"])
    if profile_path:
        if (not extra or extra["kid"] != local["kid"] or extra["deadline_ms"] != 500
                or json.loads(json.dumps(model)) != extra["model"]):
            raise ValueError("Document, deadline or history differs from the frozen pilot")
        table = {int(n): v for n, v in extra["post_by_length"].items()}
        if set(table) != set(LENGTHS) or any(not math.isfinite(v) or v <= 0 for v in table.values()):
            raise ValueError("Invalid service budget table")
        adjusted = dict(model, post_by_length=table)
        print("POST_MS", table)
    print("HISTORY", path)
    print("PROFILE", model)
    if args.check:
        return
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8", PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    folder = Path(tempfile.mkdtemp(prefix="mixed-", dir=root))
    print("OUTPUT", folder)
    plan = [(LENGTHS[::-1], policies), (LENGTHS, policies[::-1])]
    if not args.smoke_only:
        plan.extend(schedule(policies=policies))
    files = [Path(__file__), Path(pilot.__file__), Path(sweep.__file__), ROOT/"proxy/queue/manager.py"]
    commit = os.getenv("KVBACKFILL_REVISION")
    if not commit:
        try:
            commit = subprocess.check_output(["git","rev-parse","HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        except (OSError, subprocess.CalledProcessError):
            commit = "unavailable"
    config = dict(history=str(path.resolve()), model=model, deadline_ms=500, seed=42, revision=commit,
                  sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                  schedule=plan, smoke_blocks=2, post_profile=extra)
    (folder/"config.json").write_text(json.dumps(config, indent=2))
    rows = []
    for block, (order, rotation) in enumerate(plan):
        for policy in rotation:
            row = dict(rep=max(0, block-1), lengths=order, count=4, policy=policy, kid=local["kid"],
                       rid=9400000 + 10*len(rows), tags=[], usage={}, decisions=[])
            variant = policy.endswith("_post")
            base = policy[:-5] if variant else policy
            row["admission_policy"] = base
            selected = adjusted if variant else model
            hook = pilot.controller(row, selected, 500) if base in ("kvbackfill","kvbackfill_v2","bypass_two") else None
            try:
                await sweep.trial(q, local, row, fetch, metrics, admission=hook)
                validate(row, hook)
                rows.append(row)
                if block < 2:
                    print("SMOKE", policy, order, "passed", row["passed_lengths"],
                          "prepared", row["prepare_self_done_ms_order"], "forward", row["forward_start_ms_order"])
            except Exception as exc:
                row["error"] = repr(exc)
                print("FAILED", policy, order, repr(exc))
                raise
            finally:
                with (folder/"trials.jsonl").open("a") as f:
                    print(json.dumps(row, default=str), file=f)
        print("PROGRESS", f"{len(rows)}/{len(policies)*len(plan)}", flush=True)
    if not args.smoke_only:
        report(rows, folder, policies)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, help="previous lengths directory, default latest completed")
    parser.add_argument("--post-profile", type=Path, help="add both variants with frozen length budgets")
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check", action="store_true", help="validate profile without inference")
    flags.add_argument("--smoke-only", action="store_true", help="only two unscored orders")
    asyncio.run(main(parser.parse_args()))
