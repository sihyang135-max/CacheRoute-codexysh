"""Controlled length pilot. One audited KV head plus four same-length texts.

Reuses a previous length sweep and a 512-token burst sweep. --check is
read-only. Live trials require the isolated idle stack and may evict test keys.
"""
import argparse
import asyncio
import csv
import json
import os
from pathlib import Path
import random
import tempfile

import kvbackfill_pilot as pilot
from kvbackfill_pilot import slo, sweep

LENGTHS = (128, 512, 1024, 2048)
POLICIES = (*pilot.POLICIES, "kvbackfill_v2")


def length_estimates(path, kid):
    samples = {n: {} for n in LENGTHS}
    for line in path.read_text().splitlines():
        r = json.loads(line)
        n = r["tokens"]
        if not r["rep"] or n not in samples or r["policy"] != "text_bypass":
            continue
        if r["count"] != 1 or r["kid"] != kid or r.get("error"):
            raise ValueError("Need same-document, single-text length history")
        a, b = r["traces"]
        if (slo.latency(a) is None or slo.latency(b) is None
                or not b.get("ready_release_bypass") or b.get("text_actual_path") != "text_inject"
                or r["usage"][str(r["rid"]+1)]["prompt_tokens"] != n
                or r["rep"] in samples[n]):
            raise ValueError(f"Invalid historical observation at {n} tokens")
        gate = b["first_token_ms"] - b["forward_start_ms"]
        content = b["first_content_ms"] - b["forward_start_ms"]
        if not 0 < gate <= content:
            raise ValueError(f"Invalid timing at {n} tokens")
        samples[n][r["rep"]] = (gate, content)
    result = {}
    for n, obs in samples.items():
        if set(obs) != {1, 2, 3, 4}:
            raise ValueError(f"Expected four prior bypass observations for {n}, got {len(obs)}")
        gates, contents = zip(*obs.values())
        result[n] = dict(gate=slo.quantiles(gates)[1], content=slo.quantiles(contents)[1])
    return result


def locate(root, explicit, kid):
    if explicit:
        path = explicit / "trials.jsonl" if explicit.is_dir() else explicit
        return path, length_estimates(path, kid)
    # Select the newest complete matching sweep. Never use the new pilot as input.
    for file in sorted(root.glob("sweep-*/trials.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            return file, length_estimates(file, kid)
        except (KeyError, TypeError, ValueError):
            continue
    raise ValueError("No matching historical length sweep. Inspect sweep-*/trials.jsonl or use --length-history.")


def schedule():
    rng = random.Random(42)
    for rep in range(7):
        lengths = list(LENGTHS) if rep else [512]
        rng.shuffle(lengths)
        for n in lengths:
            shift = (rep + LENGTHS.index(n)) % len(POLICIES)
            for p in POLICIES[shift:] + POLICIES[:shift]:
                yield rep, n, p


def report(rows, folder, deadline):
    with (folder / "summary.csv").open("x", newline="") as f:
        out = csv.writer(f)
        out.writerow(("policy", "tokens", "A_ok", "A_n", "B_ok", "B_n", "ok", "total",
                      "A_max_ms", "passed_A", "max_gap_ms", "max_prepare_wait_ms",
                      "B_cached_unknown", "B_cached_positive"))
        print("RESULT policy | 128 512 1024 2048 (on-time/30:mean_bypass) | A/24 B/96 all/120")
        for p in POLICIES:
            cells = []
            hits_a = hits_b = 0
            for n in LENGTHS:
                group = [r for r in rows if r["policy"] == p and r["tokens"] == n and r["rep"]]
                if {r["rep"] for r in group} != set(range(1, 7)) or len(group) != 6:
                    raise ValueError("Incomplete comparison")
                heads = [r["traces"][0] for r in group]
                a = [slo.latency(t) for t in heads]
                b = [slo.latency(t) for r in group for t in r["traces"][1:]]
                ka, kb = slo.score(a, deadline)[0], slo.score(b, deadline)[0]
                hits_a += ka
                hits_b += kb
                passes = [r["stats"]["passed_A"] for r in group]
                cache = [v for r in group for v in r["stats"]["B_cached"]]
                out.writerow((p, n, ka, len(a), kb, len(b), ka+kb, len(a)+len(b),
                              max(a), json.dumps(passes), max(r["stats"]["gap"] for r in group),
                              max(t["prepare_start_ms"]-t["proxy_enqueue_ms"] for t in heads),
                              cache.count(None), sum((v or 0)>0 for v in cache)))
                cells.append(f"{ka+kb}/30:{sum(passes)/6:.2f}")
            print("RESULT", p, *cells, "|", hits_a, hits_b, hits_a+hits_b)


async def main(args):
    root = sweep.hol.ROOT / "experiment_artifacts"
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"]) / "local.json").read_text())
    if local["blocks"] != 4 or local["payload_bytes"] != 56*1024**2:
        raise ValueError("Expected audited 56 MiB document")
    kid = local["kid"]
    burst = args.history / "trials.jsonl" if args.history.is_dir() else args.history
    base = pilot.fit(burst, kid, benefit=True)
    path, estimates = locate(root, args.length_history, kid)
    profiles = {n: dict(base, **estimates[n]) for n in LENGTHS}
    print("HISTORY", path, "SLO", args.ms)
    print("PROFILE gate/content ms", {n:(m["gate"],m["content"]) for n,m in profiles.items()})
    if args.check:
        return
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8",
                      PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    folder = Path(tempfile.mkdtemp(prefix="lengths-", dir=root))
    print("OUTPUT", folder)
    (folder / "config.json").write_text(json.dumps(dict(length_history=str(path.resolve()),
        burst_history=str(burst.resolve()), deadline_ms=args.ms, profiles=profiles,
        policies=POLICIES, seed=42, texts_per_group=4), indent=2))
    rows = []
    plan = list(schedule())
    for i, (rep, n, p) in enumerate(plan, 1):
        r = dict(rep=rep, tokens=n, count=4 if rep else 1, policy=p, kid=kid,
                 rid=9300000 + i*10, tags=[], usage={}, decisions=[])
        hook = pilot.controller(r, profiles[n], args.ms) if p in ("bypass_two", "kvbackfill", "kvbackfill_v2") else None
        try:
            await sweep.trial(q, local, r, fetch, metrics, admission=hook)
            if hook and r["stats"]["passed_A"] != sum(d["allow"] for d in r["decisions"]):
                raise RuntimeError("Decision and release logs differ")
            rows.append(r)
        except Exception as exc:
            r["error"] = repr(exc)
            raise
        finally:
            with (folder / "trials.jsonl").open("a") as f:
                print(json.dumps(r, default=str), file=f)
        if i % 6 == 0:
            print("PROGRESS", f"{i}/{len(plan)}", "rep", rep, "tokens", n, flush=True)
    report(rows, folder, args.ms)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path, help="historical 512-token three-policy burst sweep")
    parser.add_argument("--length-history", type=Path, help="explicit historical length sweep")
    parser.add_argument("--ms", type=int, default=500)
    parser.add_argument("--check", action="store_true", help="read history only")
    args = parser.parse_args()
    if args.ms <= 0:
        parser.error("deadline must be positive")
    asyncio.run(main(args))
