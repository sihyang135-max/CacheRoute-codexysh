"""Offline first-content SLO diagnostics for the 512-token three-policy burst sweep.

Only stdlib. Read-only input. The fixed grid illustrates sensitivity, not a
production SLA. Do not select a winning deadline on these evaluation rows.
"""
import argparse
import csv
import json
from collections import defaultdict
from math import ceil
from pathlib import Path

POLICIES = ("ordered", "text_bypass", "bypass_one")
COUNTS = (1, 2, 4, 8)
GRID = (200, 300, 400, 500, 600, 800, 1000, 1200)


def latency(trace):
    # Missing content and known request failures stay in the denominator.
    if (trace.get("error") or trace.get("timeout") or "prepare_error_ms" in trace
            or "ready_failed_before_forward_ms" in trace or trace.get("ttft_observable") == 0):
        return None
    start = trace.get("proxy_enqueue_ms")
    end = trace.get("first_content_ms")
    if end is None:
        return None
    if type(start) is not int or type(end) is not int or end < start:
        raise ValueError(f"Invalid enqueue/content timestamps: {start}, {end}")
    return end - start


def load(path):
    expected = {(p, r, n) for p in POLICIES for r in range(7)
                for n in (COUNTS if r else (1,))}
    groups = defaultdict(list)
    seen = set()
    ids = set()
    for line in path.read_text().splitlines():
        row = json.loads(line)
        p, r, n = row["policy"], row["rep"], row["count"]
        key = p, r, n
        if row["tokens"] != 512 or key not in expected or key in seen:
            raise ValueError(f"Unexpected or duplicate cell {key}")
        seen.add(key)
        if row.get("error"):
            # A trial-level failure can occur before any request was sent.
            raise ValueError(f"Cannot infer submitted requests for {key}: {row['error']}")
        traces = row["traces"]
        if len(traces) != n + 1:
            raise ValueError(f"Missing traces in {key}")
        for i, trace in enumerate(traces):
            rid = row["rid"] + i
            mode = "text" if i else "kvcache"
            if rid in ids or trace.get("injection_mode") != mode:
                raise ValueError(f"Duplicate request or mode mismatch at {key}, rid={rid}")
            ids.add(rid)
            if r:
                value = latency(trace)
                for size in (n, 0):
                    groups[p, size, "B" if i else "A"].append(value)
                    groups[p, size, "all"].append(value)
    if seen != expected:
        raise ValueError(f"Missing cells: {sorted(expected - seen)}")
    return groups


def score(values, deadline):
    good = sum(v is not None and v <= deadline for v in values)
    return good, len(values), 100 * good / len(values)


def quantiles(values):
    ordered = sorted(v for v in values if v is not None)
    return [ordered[ceil(len(ordered) * q / 100) - 1] if ordered else None
            for q in (50, 75, 90, 95)]


def report(groups, deadlines, output):
    print("CHECK 75 trials, 3 warmups excluded, 342 measured requests")
    for p in POLICIES:
        for label in ("A", "B", "all"):
            values = groups[p, 0, label]
            print("PROFILE", p, label, "n", len(values), "miss_or_failed", values.count(None),
                  "valid_p50_p75_p90_p95_ms", quantiles(values))
    print("SLO ms | each policy: A/24 B/90 all/114 (overall %) | ordered text_bypass bypass_one")
    rows = []
    for d in deadlines:
        for size in (0, *COUNTS):
            cells = []
            for p in POLICIES:
                hits = []
                for label in ("A", "B", "all"):
                    values = groups[p, size, label]
                    good, total, pct = score(values, d)
                    rows.append((d, size or "pooled", p, label, good, total, total-good,
                                 values.count(None), round(pct, 3)))
                    hits.append(str(good))
                cells.append(f"{p} {' '.join(hits)} ({pct:.1f}%)")
            if not size:
                print("SLO", d, " | ".join(cells))
    if output:
        with output.open("x", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(("deadline_ms", "text_count", "policy", "class", "on_time",
                             "total", "missed", "missing_or_failed", "attainment_pct"))
            writer.writerows(rows)
        print("CSV", output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="sweep directory or trials.jsonl")
    parser.add_argument("--csv", type=Path, help="new CSV path, never overwrites")
    parser.add_argument("--ms", type=int, nargs="+", default=GRID)
    args = parser.parse_args()
    if min(args.ms) <= 0:
        parser.error("deadlines must be positive")
    source = args.source / "trials.jsonl" if args.source.is_dir() else args.source
    report(load(source), sorted(set(args.ms)), args.csv)
