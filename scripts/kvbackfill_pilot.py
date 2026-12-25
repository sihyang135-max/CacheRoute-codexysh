"""Controlled A(KV) + N 512-token text requests. Run only on the idle 7B test stack.

Reads a separate historical sweep. Real runs warm caches and can evict test keys.
The admission hook is local to this experiment. No production Proxy changes.
"""
import argparse
import asyncio
from collections import Counter
import json
import os
from pathlib import Path
import random
import tempfile
import time

import kvbackfill_slo as slo
import kvbackfill_sweep as sweep

POLICIES = (*slo.POLICIES, "bypass_two", "kvbackfill")


def fit(source, kid, *, benefit=False):
    """Freeze estimates from completed historical observations before starting."""
    slo.load(source)
    prep, post, gate, content, ordered_gate = [], [], [], [], []
    for line in source.read_text().splitlines():
        r = json.loads(line)
        if not r["rep"]:
            continue
        if r["kid"] != kid or any(slo.latency(t) is None for t in r["traces"]):
            raise ValueError("Expected the same document and complete historical samples")
        x, *ys = r["traces"]
        if r["policy"] == "ordered":
            ordered_gate.append(x["first_token_ms"] - x["ready_enqueue_ms"])
            post.append(x["first_content_ms"] - x["kv_ack_end_ms"])
        prep.append(x["kv_ack_end_ms"] - x["proxy_enqueue_ms"])
        for y in ys:
            if y.get("ready_release_bypass"):
                gate.append(y["first_token_ms"] - y["forward_start_ms"])
                content.append(y["first_content_ms"] - y["forward_start_ms"])
    if not all((prep, post, gate, content)):
        raise ValueError("Missing historical observations")
    profile = dict(prep=slo.quantiles(prep)[0], post=slo.quantiles(post)[2],
                   gate=slo.quantiles(gate)[1], content=slo.quantiles(content)[1])
    if benefit:
        profile["ordered_gate"] = slo.quantiles(ordered_gate)[1]
    if min(profile.values()) <= 0 or profile["content"] < profile["gate"]:
        raise ValueError(f"Invalid historical timings: {profile}")
    return profile


def cost(model, trace):
    if "by_length" in model:
        return model["by_length"].get(trace.get("input_tokens"))
    return model


def decide(now, a, b, previous, model, deadline, interval):
    """Inputs are current traces only. The gate opens on first chunk, not content."""
    if not model or any(t.get("proxy_enqueue_ms") is None for t in (a, b)):
        return dict(allow=False, reason="unknown")
    if a.get("kv_ack_end_ms") is not None or a.get("prepare_error_ms") is not None:
        return dict(allow=False, reason="head_done")
    current = cost(model, b)
    if not current:
        return dict(allow=False, reason="unknown")
    cursor = now
    for y in previous:
        start = y.get("forward_start_ms")
        if y.get("first_token_ms") is not None:
            if start is not None:
                cursor = max(cursor, start + interval)
            continue
        previous_cost = cost(model, y)
        if not previous_cost:
            return dict(allow=False, reason="unknown")
        if start is not None:
            if now >= start + previous_cost["gate"]:
                return dict(allow=False, reason="pending_overrun")
            cursor = max(cursor, start + max(interval, previous_cost["gate"]))
        else:
            cursor += max(interval, previous_cost["gate"])
    remaining = max(0, a["proxy_enqueue_ms"] + model["prep"] - now)
    post = model["post"]
    if "post_by_length" in model:
        lengths = [y.get("input_tokens") for y in (*previous, b)]
        if any(n not in model["post_by_length"] for n in lengths):
            return dict(allow=False, reason="unknown")
        post = model["post_by_length"][max(lengths)]
    a_finish = max(now + remaining, cursor + max(interval, current["gate"])) + post
    b_finish = cursor + current["content"]
    slack_a = a["proxy_enqueue_ms"] + deadline - a_finish
    slack_b = b["proxy_enqueue_ms"] + deadline - b_finish
    reason = "head_deadline" if slack_a < 0 else "text_deadline" if slack_b < 0 else "fits"
    return dict(allow=reason == "fits", reason=reason, remaining_ms=remaining, post_ms=post,
                pending_ms=cursor-now, slack_A_ms=slack_a, slack_B_ms=slack_b)


def benefit_decision(now, a, b, previous, ahead, model, deadline, interval):
    """Compare release now with waiting behind A and earlier ready texts.

    Count only prepared, unreleased predecessors. Missing earlier candidates
    may delay ordered service further. Do not read future completion times.
    """
    result = decide(now, a, b, previous, model, deadline, interval)
    if not result["allow"]:
        return result
    if not model.get("ordered_gate"):
        return dict(result, allow=False, reason="unknown")
    current = cost(model, b)
    step = max(current["gate"], interval)
    cursor = (now + max(result["remaining_ms"], result["pending_ms"])
              + max(model["ordered_gate"], interval))
    earlier_slacks = []
    for prior in ahead:
        c = cost(model, prior)
        if not c or prior.get("proxy_enqueue_ms") is None:
            return dict(result, allow=False, reason="unknown")
        earlier_slacks.append(prior["proxy_enqueue_ms"] + deadline - cursor - c["content"])
        cursor += max(c["gate"], interval)
    wait_finish = cursor + current["content"]
    slack_wait = b["proxy_enqueue_ms"] + deadline - wait_finish
    result.update(wait_slack_B_ms=slack_wait, ahead=len(ahead),
                  predicted_wait_ms=wait_finish - b["proxy_enqueue_ms"],
                  predicted_now_ms=deadline - result["slack_B_ms"])
    if slack_wait >= 0:
        return dict(result, allow=False, reason="on_time_if_wait")
    # A rescue should not turn an earlier ready text from on-time to late.
    shift = max(0, result["pending_ms"] + step - result["remaining_ms"])
    if any(0 <= slack < shift for slack in earlier_slacks):
        return dict(result, allow=False, reason="displaces_text")
    return dict(result, reason="predicted_rescue")


def controller(row, model, deadline):
    """One manager per group, one KV head. All state is local to the group."""
    class Admission:
        def __init__(self):
            super().__init__()
            self.head = None
            self.prior = []
            self._text_bypass_max_per_flush = 1

        async def enqueue_prepare(self, task):
            if self.head is None:
                self.head = task
            await super().enqueue_prepare(task)

        async def _benefit_flush(self, instance_id, head, buf, now):
            ahead = []
            for seq in sorted(buf):
                task = buf[seq]
                if (self.head.trace.get("injection_mode") != "kvcache"
                        or task.trace.get("injection_mode") != "text"):
                    decision = dict(allow=False, reason="unexpected_path")
                elif sum("forward_end_ms" not in y for y in self.prior) >= self._ready_concurrency_per_instance - 1:
                    decision = dict(allow=False, reason="reserve_worker")
                else:
                    decision = benefit_decision(
                        now, self.head.trace, task.trace, self.prior, ahead, model,
                        deadline, round(1000 * self._READY_DEQUEUE_INTERVAL_S))
                row["decisions"].append(dict(at=now, seq=seq, prior=len(self.prior), **decision))
                if decision["allow"]:
                    # The stock flush always takes the earliest text. Reuse its
                    # actual release path for the chosen later candidate instead.
                    await self._release_prepared_task_to_ready(
                        instance_id=instance_id, q=self._qmap.get(instance_id),
                        buf=buf, seq=seq, task=task, bypass=True, blocked_seq=head)
                    return
                # With mixed lengths a shorter candidate may still fit A's budget.
                skippable = ("on_time_if_wait", "text_deadline")
                if model and "by_length" in model:
                    skippable += ("head_deadline", "displaces_text")
                if decision["reason"] not in skippable:
                    return
                ahead.append(task.trace)

        async def _flush_prepared_to_ready(self, instance_id):
            # The original per-instance flush lock is already held.
            head = self._instance_next_ready_release_seq[instance_id]
            buf = self._instance_prepared_buffer[instance_id]
            if head == self.head.prepare_seq and head not in buf and buf:
                candidate = buf[min(buf)]
                now = time.time_ns() // 1000000
                if row.get("admission_policy", row["policy"]) == "kvbackfill_v2":
                    return await self._benefit_flush(instance_id, head, buf, now)
                if row["policy"] == "bypass_two":
                    decision = dict(allow=len(self.prior) < 2, reason="fixed_two")
                elif (candidate.trace.get("injection_mode") != "text"
                      or self.head.trace.get("injection_mode") != "kvcache"):
                    decision = dict(allow=False, reason="unexpected_path")
                elif sum("forward_end_ms" not in y for y in self.prior) >= self._ready_concurrency_per_instance - 1:
                    decision = dict(allow=False, reason="reserve_worker")
                else:
                    decision = decide(now, self.head.trace, candidate.trace, self.prior,
                                      model, deadline, round(1000 * self._READY_DEQUEUE_INTERVAL_S))
                row["decisions"].append(dict(at=now, seq=candidate.prepare_seq,
                                             prior=len(self.prior), **decision))
                if not decision["allow"]:
                    return
            await super()._flush_prepared_to_ready(instance_id)

        async def _release_prepared_task_to_ready(self, **kwargs):
            await super()._release_prepared_task_to_ready(**kwargs)
            if kwargs["blocked_seq"] == self.head.prepare_seq:
                self.prior.append(kwargs["task"].trace)
    return Admission


def report(rows, deadline, policies=POLICIES):
    for policy in policies:
        selected = [r for r in rows if r["rep"] and r["policy"] == policy]
        for n in (*slo.COUNTS, 0):
            batch = [r for r in selected if not n or r["count"] == n]
            a = [slo.latency(r["traces"][0]) for r in batch]
            b = [slo.latency(y) for r in batch for y in r["traces"][1:]]
            def rate(values):
                k, total, pct = slo.score(values, deadline)
                return f"{k}/{total}({pct:.1f}%)"
            print("CELL" if n else "TOTAL", policy, n or "pooled", "A", rate(a), "B", rate(b),
                  "all", rate(a+b), "A_p95_ms", slo.quantiles(a)[3],
                  "passed_A", dict(Counter(r["stats"]["passed_A"] for r in batch)))
        if policy in ("kvbackfill", "kvbackfill_v2"):
            events = [d for r in selected for d in r["decisions"]]
            print("DECISIONS", policy, dict(Counter(d["reason"] for d in events)))
            if policy == "kvbackfill_v2":
                admitted = [slo.latency(y) for r in selected for y in r["traces"][1:]
                            if y.get("ready_release_blocked_seq") == r["traces"][0]["prepare_seq"]]
                print("ADMITTED_ON_TIME", rate(admitted) if admitted else "0/0")
        starts = [r["traces"][0] for r in selected]
        print("TIMING", policy, "max_prepare_wait_ms",
              max(x["prepare_start_ms"] - x["proxy_enqueue_ms"] for x in starts),
              "max_gap_ms", max(r["stats"]["gap"] for r in selected))


async def main(args):
    source = args.history / "trials.jsonl" if args.history.is_dir() else args.history
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"]) / "local.json").read_text())
    if (local["blocks"], local["payload_bytes"]) != (4, 56 * 1024**2):
        raise ValueError("Expected audited 56 MiB document")
    benefit = getattr(args, "benefit", False)
    policies = (*POLICIES, "kvbackfill_v2") if benefit else POLICIES
    profile = fit(source, local["kid"], benefit=benefit)
    print("PROFILE_MS", profile, "SLO_MS", args.ms)
    if args.check:
        return
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    os.environ.update(PREPARE_CONCURRENCY="8", READY_CONCURRENCY="8",
                      PROXY_TEXT_BYPASS_MAX_PER_FLUSH="1")
    folder = Path(tempfile.mkdtemp(prefix="pilot-", dir=sweep.hol.ROOT / "experiment_artifacts"))
    print("OUTPUT", folder)
    (folder / "config.json").write_text(json.dumps(dict(history=str(source.resolve()),
        profile=profile, deadline_ms=args.ms, seed=42, policies=policies), indent=2))
    rows = []
    rng = random.Random(42)
    for rep in range(len(policies) + 1):
        counts = list(slo.COUNTS) if rep else [1]
        rng.shuffle(counts)
        for n in counts:
            # Each policy occupies each position once per burst size.
            shift = (rep + slo.COUNTS.index(n)) % len(policies)
            for policy in policies[shift:] + policies[:shift]:
                row = dict(rep=rep, tokens=512, count=n, policy=policy, kid=local["kid"],
                           rid=9200000 + 10 * len(rows), tags=[], usage={}, decisions=[])
                hook = controller(row, profile, args.ms) if policy in ("kvbackfill", "kvbackfill_v2", "bypass_two") else None
                try:
                    await sweep.trial(q, local, row, fetch, metrics, admission=hook)
                    if hook and row["stats"]["passed_A"] != sum(d["allow"] for d in row["decisions"]):
                        raise RuntimeError("Decision and release logs differ")
                    rows.append(row)
                    print("RUN", rep, n, policy, row["stats"]["passed_A"])
                except Exception as exc:
                    row["error"] = repr(exc)
                    raise
                finally:
                    with (folder / "trials.jsonl").open("a") as f:
                        print(json.dumps(row, default=str), file=f)
    report(rows, args.ms, policies)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("history", type=Path)
    parser.add_argument("--ms", type=int, default=500)
    parser.add_argument("--benefit", action="store_true", help="add V2 and run six balanced rotations")
    parser.add_argument("--check", action="store_true", help="validate history without GPU requests")
    args = parser.parse_args()
    if args.ms <= 0:
        parser.error("deadline must be positive")
    asyncio.run(main(args))
