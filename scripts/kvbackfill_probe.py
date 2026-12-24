"""CPU-only release checks or offline Proxy INFO log analysis. Python 3.10+."""
import ast
import asyncio
import csv
import logging
import re
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock


def load_queue():
    # Run the checked-out methods verbatim without importing the GPU stack.
    path = Path(__file__).resolve().parents[1] / "proxy/queue/manager.py"
    tree = ast.parse(path.read_text(encoding="utf8"))
    cls = next(c for c in tree.body if isinstance(c, ast.ClassDef) and c.name == "QueueManager")
    names = {"_flush_prepared_to_ready", "_release_prepared_task_to_ready",
             "_wait_dispatch_turn", "_mark_prepare_done_and_flush"}
    cls.body = [m for m in cls.body if getattr(m, "name", None) in names]
    env = dict(asyncio=asyncio, time=time, logger=logging.getLogger("probe"),
               _now_ms=lambda: int(time.time()*1000), TraceStageName=NS(PROXY_READY_QUEUE=None))
    import __future__
    exec(compile(ast.Module([cls], []), str(path), "exec",
                 flags=__future__.annotations.compiler_flag), env)
    return env["QueueManager"]


async def check():
    manager = load_queue()
    for policy, done, modes, expected in [
        ("ordered", "BCA", "KTT", "ABC"),
        ("text_bypass", "BCA", "KTT", "BCA"),
        ("text_bypass", "ABC", "KTT", "ABC"),
        ("text_bypass", "BCA", "KKT", "CAB"),
        ("text_bypass", "BA", "TT", "BA"),
    ]:
        m = manager()
        q = NS(ready_q=asyncio.Queue())
        m._qmap = {"i": q}
        m._ready_release_policy = policy
        m._text_bypass_max_per_flush = 1
        m._instance_prepared_buffer = {"i": {}}
        m._instance_next_ready_release_seq = {"i": 1}
        m._instance_released_prepare_seqs = {"i": set()}
        m._ensure_instance_reservation_state = lambda *_: None
        m._get_prepared_flush_lock = m._get_reservation_lock = lambda _: asyncio.Lock()
        m._reserve_ready_task = AsyncMock()
        m._start_stage = lambda *_: None
        for rid in done:
            seq = ord(rid)-64
            mode = "text" if modes[seq-1] == "T" else "kvcache"
            task = NS(request_id=rid, prepare_seq=seq, trace={}, has_seen_first_token=False,
                      req_obj=NS(Service=NS(Injection_type=mode)))
            await m._mark_prepare_done_and_flush("i", task)
        tasks = [q.ready_q.get_nowait() for _ in range(q.ready_q.qsize())]
        order = "".join(t.request_id for t in tasks)
        print(policy, modes, done, "->", order)
        if order != expected or m._instance_next_ready_release_seq["i"] != len(done)+1:
            raise RuntimeError("release order or cursor differs")
        # Isolate the forwarding gate with manually assigned reservations.
        for i, task in enumerate(tasks):
            task.reservation_seq = i+1
        m._instance_pending_tasks = {"i": tasks}
        waiter = asyncio.create_task(m._wait_dispatch_turn(tasks[1], "i"))
        await asyncio.sleep(.015)
        if waiter.done():
            raise RuntimeError("second request passed before first chunk")
        tasks[0].has_seen_first_token = True
        await asyncio.wait_for(waiter, 1)
    print("5 release and dispatch checks passed")


def analyze(path):
    out = csv.writer(sys.stdout)
    out.writerow("rid instance mode seq policy bypass blocked enqueue ack_start ack_end ready forward first_chunk buffer_wait".split())
    counts = Counter()
    rows = bad = 0
    with open(path, encoding="utf8", errors="replace") as f:
        for line in f:
            if "[Timing] rid=" not in line:
                continue
            fields = dict(re.findall(r"(\S+?)=([^\s]+)", line.split("[Timing] ", 1)[1]))
            def group(key):
                return next(v for k,v in fields.items() if k.startswith(key+"(")).split("/")
            try:
                policy, bypass, blocked = group("ready_release")
                start, _, ack0, ack1, ready = group("timeline")
                total, _, wait, _ = map(int, group("actual"))
                inst = fields["instance"]
                out.writerow([fields["rid"], inst, fields["injection_mode"], fields["prepare_seq"],
                              policy, bypass, blocked, start, ack0, ack1, ready,
                              int(ready)+wait, int(start)+total, fields["prepare_buffer_wait"]])
                rows += 1
                if bypass == "1":
                    counts[inst,blocked] += 1
            except (ValueError, KeyError, StopIteration):
                bad += 1
    print(f"timing_rows={rows} skipped={bad} bypasses={sum(counts.values())} "
          f"heads_bypassed_twice_or_more={sum(x>=2 for x in counts.values())}", file=sys.stderr)
    if not rows or bad:
        raise SystemExit("Check log format and missing timing fields")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        asyncio.run(check())
    else:
        analyze(sys.argv[1])
