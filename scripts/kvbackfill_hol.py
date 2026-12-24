"""Controlled two-request Proxy queue probe for the isolated 7B stack.

Run from the checkout with KVBACKFILL_AUDIT_DIR set. Uses live KDN and
Instance, bypasses routing/IWS, rewrites the document's Redis keys and warms
prefix caches. ACK confirms injection only. No artificial service delays.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
MODEL = "deepseek-7b"
POLICIES = ("ordered", "text_bypass")


def make_task(task_cls, rid, mode, kid):
    question = "What is the main topic of this passage?"
    body = dict(model=MODEL, stream=True, max_tokens=8, temperature=0,
                messages=[dict(role="user", content=question)])
    # Fixed length proxies only affect reservation estimates, never the payload.
    req = NS(Prompt=NS(model=MODEL, token_length=11, max_tokens=8, stream=True),
             Service=NS(Enable_know_injection=True, Injection_type=mode,
                        Knowledge_List=[kid], Knowledge_length=1031,
                        Endpoint_type="chat/completions"))
    return task_cls(request_id=rid, req_obj=req, instance_body=body,
                    instance_id="probe", instance_host="127.0.0.1", instance_port=9001,
                    kdn_addr="127.0.0.1:9101", url_path="/v1/chat/completions")


async def consume(manager, task):
    pending = b""
    done = False
    async for chunk in manager.iter_response(task):
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            if not line.startswith(b"data:"):
                continue
            raw = line[5:].strip()
            if raw == b"[DONE]":
                done = True
                continue
            event = json.loads(raw)
            if "error" in event:
                raise RuntimeError(str(event["error"])[:300])
            for choice in event.get("choices", []):
                delta = choice.get("delta") or {}
                if any(delta.get(k) for k in ("content", "reasoning_content", "reasoning")):
                    task.trace.setdefault("first_content_ms", time.time_ns() // 1000000)
    if task.error or not done or "first_content_ms" not in task.trace:
        raise RuntimeError(f"rid={task.request_id} invalid stream or task: {task.error}, done={done}")


def measure(a, b, local, policy):
    x, y = a.trace, b.trace
    ack = a.kv_ack
    if not (x.get("kvcache_actual_path") == "kv_inject" and ack.get("ok")
            and local["kid"] in ack.get("injected_kids", [])
            and ack.get("keys_injected") == local["blocks"]
            and ack.get("payload_bytes") == local["payload_bytes"]
            and y.get("text_actual_path") == "text_inject"
            and local["kid"] in b.kv_ready_kids and not (a.miss_kids or b.miss_kids)
            and all(t.instance_body["messages"][0]["role"] == "system"
                    and t.instance_body["messages"][0]["content"].strip()
                    and t.trace["ready_release_policy"] == policy for t in (a, b))
            and x["prepare_seq"] + 1 == y["prepare_seq"]):
        raise RuntimeError("Unexpected injection, fallback, sequence or policy. Inspect traces.")
    end = x["kv_ack_end_ms"]
    start = max(y["prepare_self_done_ms"], x["kv_ack_start_ms"])
    wait = max(0, min(end, y["ready_enqueue_ms"]) - start)
    if policy == "ordered" and (y["ready_release_bypass"] or y["ready_enqueue_ms"] < end):
        raise RuntimeError("Ordered release invariant failed")
    return dict(gap=y["proxy_enqueue_ms"] - x["proxy_enqueue_ms"],
                ack=end - x["kv_ack_start_ms"], window=max(0, end - start),
                held_during_ack=wait, buffer=y["prepare_buffer_wait_ms"],
                bypass=y["ready_release_bypass"], early_forward=int(y["forward_start_ms"] < end),
                early_content=int(y["first_content_ms"] < end),
                A=x["first_content_ms"] - x["proxy_enqueue_ms"],
                B=y["first_content_ms"] - y["proxy_enqueue_ms"],
                A_end=x["forward_end_ms"] - x["proxy_enqueue_ms"])


async def pair(manager, a, b, gap):
    await manager.enqueue_prepare(a)
    if gap is None:  # sequential control
        await consume(manager, a)
        await manager.enqueue_prepare(b)
        await consume(manager, b)
    else:
        await asyncio.sleep(gap / 1000)
        await manager.enqueue_prepare(b)
        await asyncio.gather(consume(manager, a), consume(manager, b))


async def main():
    local = json.loads((Path(os.environ["KVBACKFILL_AUDIT_DIR"]) / "local.json").read_text())
    if local["blocks"] != 4 or local["payload_bytes"] != 56 * 1024**2:
        raise ValueError("Expected the audited four-block document")
    from proxy.queue.manager import QueueManager, ProxyTask
    from kvbackfill_calibrate import metrics  # read existing vLLM counters only
    folder = Path(tempfile.mkdtemp(prefix="hol-", dir=ROOT / "experiment_artifacts"))
    print("OUTPUT", folder)
    os.environ["PREPARE_CONCURRENCY"] = "2"
    os.environ["READY_CONCURRENCY"] = "8"
    rid = 9000000
    results = {}
    for rep in range(5):
        for policy in (POLICIES if rep % 2 == 0 else POLICIES[::-1]):
            os.environ["PROXY_READY_RELEASE_POLICY"] = policy
            for gap in ([None] if rep == 0 else [2, 20]):
                # Fresh manager prevents previous predicted link reservations
                # from delaying the next independent pair.
                manager = QueueManager()
                a = make_task(ProxyTask, rid, "kvcache", local["kid"])
                b = make_task(ProxyTask, rid + 1, "text", local["kid"])
                rid += 2
                record = dict(rep=rep, policy=policy, target_gap=gap, rid=a.request_id,
                              kid=local["kid"], A=a.trace, B=b.trace)
                try:
                    before = metrics()
                    await asyncio.wait_for(pair(manager, a, b, gap), 90)
                    stats = measure(a, b, local, policy)
                    for _ in range(25):
                        after = metrics()
                        if after["n"] - before["n"] >= 2:
                            break
                        await asyncio.sleep(.1)
                    record["vllm_delta"] = {k: after[k] - before[k] for k in before}
                    if record["vllm_delta"]["n"] != 2:
                        raise RuntimeError("Expected exactly two vLLM TTFT observations. Check traffic and backend.")
                    stats["pair_external_hits"] = record["vllm_delta"]["hits"]
                    stats["pair_cached"] = record["vllm_delta"]["cached"]
                    record["stats"] = stats
                    print(rep, policy, gap, stats)
                    if rep:
                        results.setdefault((gap, policy), []).append(stats)
                except Exception as exc:
                    record["error"] = repr(exc)
                    raise
                finally:
                    workers = list(manager._worker_tasks.values())
                    for worker in workers:
                        worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    record["ack"] = a.kv_ack
                    with (folder / "pairs.jsonl").open("a") as out:
                        print(json.dumps(record, default=str), file=out)
    for gap in (2, 20):
        ordered, bypass = (results[gap, p] for p in POLICIES)
        delta = {key: median(t[key] - o[key] for o, t in zip(ordered, bypass))
                 for key in ("A", "B", "A_end")}
        print("SUMMARY", gap, "ordered_held_ms", [o["held_during_ack"] for o in ordered],
              "bypass_early_forward", sum(t["early_forward"] for t in bypass),
              "bypass_early_content", sum(t["early_content"] for t in bypass),
              "n", len(bypass), "median_bypass_minus_ordered_ms", delta)


if __name__ == "__main__":
    asyncio.run(main())
