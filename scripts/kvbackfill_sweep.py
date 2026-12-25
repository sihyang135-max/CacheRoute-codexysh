"""Controlled Proxy experiment on the isolated 7B stack. Never run on shared traffic.

Default: sweep B's total chat input. --burst-tokens N: sweep the number of
N-token texts. A uses the audited KV document. B still fetches it from KDN,
then substitutes synthetic text before formatting, only in this process.
Use --with-bypass-one for six balanced three-policy rounds.
The requests warm caches and may evict test keys. No flush or service edits.
"""
import argparse
import asyncio
import json
from itertools import permutations
import os
import random
import secrets
import tempfile
from pathlib import Path
from statistics import median
from unittest.mock import patch

import kvbackfill_hol as hol


class OnePerHead:
    """Experiment-only restriction on text_bypass under the existing flush lock."""

    def __init__(self):
        super().__init__()
        self._text_bypass_max_per_flush = 1
        self._used_head = {}

    async def _flush_prepared_to_ready(self, instance_id):
        head = self._instance_next_ready_release_seq.get(instance_id, 1)
        if (self._used_head.get(instance_id) == head
                and head not in self._instance_prepared_buffer[instance_id]):
            return
        await super()._flush_prepared_to_ready(instance_id)
        if self._used_head.get(instance_id) != self._instance_next_ready_release_seq[instance_id]:
            self._used_head.pop(instance_id, None)

    async def _release_prepared_task_to_ready(self, **kwargs):
        await super()._release_prepared_task_to_ready(**kwargs)
        if kwargs["bypass"]:
            self._used_head[kwargs["instance_id"]] = kwargs["blocked_seq"]


def size_context(task, target, tag, inject, fetch):
    """Size outside the timed region using the serving model's chat template."""
    count = target - 64
    for _ in range(5):
        context = f"{tag} The river flows through a valley." + " river" * count
        body = inject(task.instance_body, "chat/completions", context, "text")
        answer = json.loads(fetch("/tokenize", dict(model=hol.MODEL,
                            messages=body["messages"], add_generation_prompt=True)))
        actual = answer["count"]
        if actual == target:
            return context
        count += target - actual
        if count < 0:
            break
    raise ValueError(f"Cannot size input to {target} tokens, last count {actual}")


def usage(chunks):
    for line in reversed(b"".join(chunks).splitlines()):
        if line.startswith(b"data:") and line[5:].strip() != b"[DONE]":
            item = json.loads(line[5:]).get("usage")
            if item and "prompt_tokens" in item:
                return item
    raise RuntimeError("Missing streamed usage. Check the Instance and vLLM stream_options.")


async def workload(manager, tasks):
    await manager.enqueue_prepare(tasks[0])
    await asyncio.sleep(.002)
    for task in tasks[1:]:
        await manager.enqueue_prepare(task)
    await asyncio.gather(*(hol.consume(manager, t) for t in tasks))


def summarize(tasks, record, local):
    a, *texts = tasks
    x = a.trace
    for i, t in enumerate(tasks):
        u = record["usage"][str(t.request_id)]
        if t is not a and u["prompt_tokens"] != lengths_for(record)[i-1]:
            raise ValueError(f"Unexpected B input length: {u}")
        if t.error or "prepare_error_ms" in t.trace:
            raise RuntimeError(f"Invalid preparation for {t.request_id}")
    # Reuse the two-request path and ACK checks on the first candidate.
    engine = record["engine_policy"]
    stats = hol.measure(a, texts[0], local, engine)
    ys = [b.trace for b in texts]
    for i, b in enumerate(texts, 1):
        y = b.trace
        if (y["prepare_seq"] != x["prepare_seq"] + i or b.miss_kids
                or local["kid"] not in b.kv_ready_kids
                or y.get("text_actual_path") != "text_inject"
                or y["ready_release_policy"] != engine
                or record["tags"][i-1] not in b.instance_body["messages"][0]["content"]):
            raise ValueError("Unexpected text path, context or sequence")
        if record["policy"] == "ordered" and (y["ready_release_bypass"]
                                              or y["ready_enqueue_ms"] < x["kv_ack_end_ms"]):
            raise ValueError("Unexpected ordered release")
    caches = [(record["usage"][str(b.request_id)].get("prompt_tokens_details") or {})
              .get("cached_tokens") for b in texts]
    # Aggregate counters cannot attribute nonzero hits to a particular request.
    stats.update(A_cached=(record["usage"][str(a.request_id)].get("prompt_tokens_details") or {})
                 .get("cached_tokens"),
                 A_post_ack=x["first_content_ms"] - x["kv_ack_end_ms"],
                 A_ready_wait=x["forward_start_ms"] - x["ready_enqueue_ms"],
                 A_gate=x["forward_wait_end_ms"] - x["forward_wait_start_ms"],
                 A_backend=x["first_content_ms"] - x["forward_start_ms"],
                 B_median=median(y["first_content_ms"] - y["proxy_enqueue_ms"] for y in ys),
                 B_cached=caches, group_cached=record["delta"]["cached"],
                 group_external=record["delta"]["hits"],
                 bypass_count=sum(y["ready_release_bypass"] for y in ys),
                 pending_at_A_ready=sum(y["ready_release_bypass"] and
                                        y["first_token_ms"] > x["ready_enqueue_ms"] for y in ys),
                 early_count=sum(y["first_content_ms"] < x["kv_ack_end_ms"] for y in ys))
    stats["passed_A"] = sum(y.get("ready_release_blocked_seq") == x["prepare_seq"] for y in ys)
    if record["policy"] == "bypass_one":
        heads = [y["ready_release_blocked_seq"] for y in ys if y["ready_release_bypass"]]
        if None in heads or len(heads) != len(set(heads)):
            raise RuntimeError("Repeated bypass of the same head")
        if sum(y["ready_enqueue_ms"] < x["ready_enqueue_ms"] for y in ys) > 1:
            raise RuntimeError("Multiple texts passed A")
    return stats


def lengths_for(record):
    lengths = record["lengths"] if "lengths" in record else [record["tokens"]] * record["count"]
    if len(lengths) != record["count"]:
        raise ValueError("Wrong number of requested text lengths")
    return lengths


async def trial(q, local, record, fetch, metrics, *, admission=None):
    class Observer(q.QueueManager):
        async def iter_response(self, task):
            chunks = []
            async for chunk in super().iter_response(task):
                chunks.append(chunk)
                yield chunk
            record["usage"][str(task.request_id)] = usage(chunks)

    class Limited(OnePerHead, Observer):
        pass

    limited = record["policy"] == "bypass_one"
    record["engine_policy"] = "text_bypass" if limited or admission else record["policy"]
    os.environ["PROXY_READY_RELEASE_POLICY"] = record["engine_policy"]
    if admission:
        class Controlled(admission, Observer):
            pass
        manager = Controlled()
    else:
        manager = Limited() if limited else Observer()
    tasks = [hol.make_task(q.ProxyTask, record["rid"] + i, "text" if i else "kvcache",
                           local["kid"]) for i in range(record["count"] + 1)]
    record["traces"] = [t.trace for t in tasks]
    original = q.inject_rag_into_instance_body
    contexts = {}
    for i, t in enumerate(tasks):
        t.instance_body["stream_options"] = {"include_usage": True}
        if i:
            target = lengths_for(record)[i-1]
            t.req_obj.Service.Knowledge_length = target - 47
            t.trace.update(input_tokens=target, knowledge_proxy_tokens=target - 47)
            tag = secrets.token_hex(8)
            record["tags"].append(tag)
            contexts[id(t.instance_body)] = size_context(t, target, tag, original, fetch)

    def inject(instance_body, endpoint_type, retrieved_context, injection_type="text"):
        if injection_type == "text":
            if not retrieved_context.strip():
                raise ValueError("Missing real KDN context")
            retrieved_context = contexts[id(instance_body)]
        return original(instance_body, endpoint_type, retrieved_context, injection_type)

    try:
        before = metrics()
        with patch.object(q, "inject_rag_into_instance_body", inject):
            await asyncio.wait_for(workload(manager, tasks), 120)
        for _ in range(30):
            after = metrics()
            if after["n"] - before["n"] >= len(tasks):
                break
            await asyncio.sleep(.1)
        record["delta"] = {k: after[k] - before[k] for k in before}
        if record["delta"]["n"] != len(tasks):
            raise RuntimeError("Unexpected vLLM TTFT count. Check for other traffic.")
        record["stats"] = summarize(tasks, record, local)
    finally:
        record["ack"] = tasks[0].kv_ack
        workers = list(manager._worker_tasks.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


def report(rows):
    groups = {}
    for r in rows:
        if r["rep"]:
            groups.setdefault((r["tokens"], r["count"]), {}).setdefault(
                r["rep"], {})[r["policy"]] = r["stats"]
    for key, reps in sorted(groups.items()):
        comparisons = [("text_bypass", "ordered")]
        if "bypass_one" in next(iter(reps.values())):
            comparisons += [("bypass_one", "ordered"), ("bypass_one", "text_bypass")]
        for policy, base in comparisons:
            pairs = [(v[base], v[policy]) for v in reps.values()]
            report_pairs(key, pairs, policy, base)


def report_pairs(key, pairs, policy, base):
    diff = {k: median(b[k] - o[k] for o, b in pairs)
            for k in ("A", "ack", "A_post_ack", "A_ready_wait", "A_gate",
                      "A_backend", "A_end", "B_median")}
    cached = [c for pair in pairs for s in pair for c in s["B_cached"]]
    print("SUMMARY", key, policy, "vs", base, "gap_range", (min(s["gap"] for p in pairs for s in p),
                                        max(s["gap"] for p in pairs for s in p)),
          "A_cached", sorted({str(s["A_cached"]) for p in pairs for s in p}), "pairs", len(pairs), "bypassed",
          [b["bypass_count"] for _, b in pairs], "passed_A",
          [b["passed_A"] for _, b in pairs], "pending",
          [b["pending_at_A_ready"] for _, b in pairs], "B_cache_unknown",
          cached.count(None), "B_cache_positive", sum((c or 0) > 0 for c in cached),
          "group_cached", sorted({s["group_cached"] for p in pairs for s in p}),
          "median_policy_minus_base_ms", diff)


async def main(args):
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"]) / "local.json").read_text())
    if local["blocks"] != 4 or local["payload_bytes"] != 56 * 1024**2:
        raise ValueError("Expected audited 56 MiB document")
    import proxy.queue.manager as q
    from kvbackfill_calibrate import fetch, metrics
    os.environ.update(PREPARE_CONCURRENCY="8" if args.burst_tokens else "2", READY_CONCURRENCY="8")
    folder = Path(tempfile.mkdtemp(prefix="sweep-", dir=hol.ROOT / "experiment_artifacts"))
    print("OUTPUT", folder)
    cells = ([(args.burst_tokens, n) for n in (1, 2, 4, 8)] if args.burst_tokens
             else [(n, 1) for n in (128, 512, 1024, 2048, 3072)])
    rows = []
    rng = random.Random(42)
    if args.with_bypass_one:
        policies = (*hol.POLICIES, "bypass_one")
        orders = [policies, *permutations(policies)]
        os.environ["PROXY_TEXT_BYPASS_MAX_PER_FLUSH"] = "1"
    else:
        orders = [hol.POLICIES if i % 2 == 0 else hol.POLICIES[::-1] for i in range(5)]
    for rep, order in enumerate(orders):
        rng.shuffle(cells)
        for tokens, count in (cells if rep else [(512, 1)]):
            for policy in order:
                r = dict(rep=rep, tokens=tokens, count=count, policy=policy, kid=local["kid"],
                         rid=9100000 + 10 * len(rows), tags=[], usage={})
                try:
                    await trial(q, local, r, fetch, metrics)
                    print("RUN", rep, tokens, count, policy, r["stats"])
                    rows.append(r)
                except Exception as exc:
                    r["error"] = repr(exc)
                    raise
                finally:
                    with (folder / "trials.jsonl").open("a") as out:
                        print(json.dumps(r, default=str), file=out)
    report(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--burst-tokens", type=int, choices=[128, 512, 1024, 2048, 3072])
    parser.add_argument("--with-bypass-one", action="store_true",
                        help="add one bypass per blocked head and run all six policy orders")
    asyncio.run(main(parser.parse_args()))
