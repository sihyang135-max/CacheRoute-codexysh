"""Offline, fixed-trajectory error check. No model inference or production imports."""
import argparse
import csv
import hashlib
import itertools
import json
import tempfile
from pathlib import Path
from statistics import mean

LENGTHS = (128, 512, 1024, 2048)
TARGETS = ("kvbackfill", "kvbackfill_v2")


def actual(row):
    x = row["traces"][0]
    start, forward, end = (x[k] for k in ("proxy_enqueue_ms", "forward_start_ms", "first_content_ms"))
    if (not start <= forward <= end or x.get("kvcache_actual_path") != "kv_inject"
            or "prepare_error_ms" in x or row.get("error")):
        raise ValueError("Invalid A timing or KV path")
    return end-start, end-forward


def read(folder):
    cfg = json.loads((folder / "config.json").read_text())
    if cfg["deadline_ms"] != 500 or "post_by_length" in cfg["model"]:
        raise ValueError("Expected original mixed history at 500 ms")
    data = (folder / "trials.jsonl").read_bytes()
    groups = {p: {} for p in ("bypass_one", *TARGETS)}
    kids = set()
    for line in data.splitlines():
        row = json.loads(line)
        if not row["rep"] or row["policy"] not in groups:
            continue
        group = groups[row["policy"]]
        key = tuple(row["lengths"])
        if key in group or len(row["traces"]) != 5:
            raise ValueError("Repeated order or incomplete traces")
        actual(row)
        kids.add(row["kid"])
        passed = [n for n,t in zip(key,row["traces"][1:])
                  if t.get("ready_release_blocked_seq") == row["traces"][0]["prepare_seq"]]
        if passed != row["passed_lengths"]:
            raise ValueError("Release trace mismatch")
        group[key] = row
    if len(kids) != 1 or any(set(g) != set(itertools.permutations(LENGTHS)) for g in groups.values()):
        raise ValueError("Need complete 24-order groups for Bypass-1, V1 and V2 with the same KV document")
    return cfg, groups, kids.pop(), hashlib.sha256(data).hexdigest()


def fit(rows):
    bins = {n: [] for n in LENGTHS}
    for row in rows:
        n, = row["passed_lengths"]
        bins[n].append(actual(row)[1])
    if any(len(v) != 6 for v in bins.values()):
        raise ValueError("Need six Bypass-1 observations per length")
    return {n: mean(v) for n, v in bins.items()}


def estimate(row, fixed, table, deadline):
    decisions = [d for d in row["decisions"] if d["allow"]]
    if not decisions:
        if row["passed_lengths"]:
            raise ValueError("Missing admission decisions")
        return None
    seq = [d["seq"] for d in decisions]
    if (any(i not in range(2, 6) for i in seq) or len(seq) != len(set(seq))
            or sorted(row["lengths"][i-2] for i in seq) != sorted(row["passed_lengths"])):
        raise ValueError("Accepted candidates differ from actual releases")
    obs, post = actual(row)
    longest = max(row["passed_lengths"])
    # Only the last accepted prefix corresponds to the observed final workload.
    before = deadline - decisions[-1]["slack_A_ms"] - fixed
    return dict(policy=row["policy"], rep=row["rep"], max_tokens=longest,
                order=str(row["lengths"]), accepted_seq=str(seq), actual_ms=obs,
                actual_pre_ms=obs-post, estimated_pre_ms=before, fixed_post_ms=fixed,
                actual_post_ms=post, fixed_ms=before+fixed, pooled_ms=before+mean(table.values()),
                length_ms=before+table[longest], estimated_post_ms=table[longest])


def display(records, deadline):
    for p in (*TARGETS, "combined"):
        rows = [r for r in records if p == "combined" or r["policy"] == p]
        if not rows:
            raise ValueError("No admitted samples for " + p)
        for model in ("fixed", "pooled", "length"):
            k = model + "_ms"
            mae = mean(abs(r[k]-r["actual_ms"]) for r in rows)
            missed = sum(r[k] <= deadline < r["actual_ms"] for r in rows)
            false_alarm = sum(r["actual_ms"] <= deadline < r[k] for r in rows)
            print("ERRORS", p, model, "n", len(rows), "MAE_ms", round(mae, 2),
                  "missed_late", missed, "false_alarm", false_alarm)
        print("STAGE_MAE_MS", p,
              "pre", round(mean(abs(r["actual_pre_ms"]-r["estimated_pre_ms"]) for r in rows), 2),
              "post_fixed", round(mean(abs(r["actual_post_ms"]-r["fixed_post_ms"]) for r in rows), 2),
              "post_length", round(mean(abs(r["actual_post_ms"]-r["estimated_post_ms"]) for r in rows), 2))


def analyze(folder):
    cfg, groups, kid, digest = read(folder)
    table = fit(groups["bypass_one"].values())
    fixed, deadline = cfg["model"]["post"], cfg["deadline_ms"]
    print("BUDGET_MS", "fixed", fixed, "pooled", round(mean(table.values()), 2),
          "by_length", {k:round(v,2) for k,v in table.items()})
    records = []
    for p in TARGETS:
        for r in groups[p].values():
            result = estimate(r, fixed, table, deadline)
            if result is not None:
                records.append(result)
    print("COVERAGE", len(records), "/48 last accepted decisions")
    display(records, deadline)
    out = Path(tempfile.mkdtemp(prefix="post-", dir=folder.parent))
    with (out/"errors.csv").open("x", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(records[0]))
        writer.writeheader()
        writer.writerows(records)
    profile = dict(kid=kid, model=cfg["model"], deadline_ms=deadline, post_by_length=table,
                   source=str(folder.resolve()), history=cfg["history"], source_sha256=digest)
    (out/"profile.json").write_text(json.dumps(profile, indent=2))
    print("OUTPUT", out)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    analyze(parser.parse_args().folder)
