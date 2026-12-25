"""Experiment-only timer and admissions for a single KV head and a text burst."""
import asyncio
import time

import kvbackfill_mixed as mix

ARMS = ("ordered", "text_bypass", "bypass_one", "wait_sjf_one", "wait_sjf_two", "wait_kvbackfill")
LIMITS = {"wait_sjf_three": 3, "wait_sjf_one": 1, "wait_sjf_two": 2}


def admission(row, model, wait_ms, slo_ms=500, *, timer_only=False, guard_cap=None):
    row["choices"] = []
    policy = row["policy"]
    if policy in ARMS[:3]:
        return None
    margin = 0
    if policy == "wait_kvbackfill_margin":
        margin = row["margin_ms"]
        policy = "wait_kvbackfill"
    if policy not in ARMS and policy not in LIMITS:
        raise ValueError(policy)
    limit = LIMITS.get(policy)
    cap = guard_cap if limit is None else limit
    timers = []

    class Window(mix.pilot.controller(row, model, slo_ms)):
        started = None
        expired = False
        closed = False

        @staticmethod
        async def cleanup():
            for task in timers:
                task.cancel()
            for task in timers:
                try:
                    await task
                except asyncio.CancelledError:
                    if not task.cancelled():
                        raise

        async def _wake(self, instance_id, deadline):
            loop = asyncio.get_running_loop()
            while loop.time() < deadline:
                await asyncio.sleep(max(0, deadline-loop.time()))
            async with self._get_prepared_flush_lock(instance_id):
                if not self.closed and not self.expired:
                    await self._flush_prepared_to_ready(instance_id)

        async def _flush_prepared_to_ready(self, instance_id):
            buf = self._instance_prepared_buffer[instance_id]
            head = self._instance_next_ready_release_seq[instance_id]
            if head != self.head.prepare_seq or head in buf:
                self.closed = True
                return await super()._flush_prepared_to_ready(instance_id)
            a = self.head.trace
            if (not buf or self.closed or "kv_ack_end_ms" in a or "prepare_error_ms" in a
                    or a.get("injection_mode") != "kvcache"):
                return
            loop = asyncio.get_running_loop()
            now = loop.time()
            if self.started is None:
                self.started = now
            deadline = self.started + wait_ms/1000
            if not self.expired:
                if now < deadline and (timer_only or len(buf) < row["count"]):
                    if not timers:
                        timers.append(asyncio.create_task(self._wake(instance_id, deadline)))
                    return
                self.expired = True
                row["wait_actual_ms"] = round((now-self.started)*1000, 3)
                row["trigger"] = "full" if now < deadline else "timeout"
            while buf and (cap is None or len(self.prior) < cap):
                if "kv_ack_end_ms" in a or "prepare_error_ms" in a:
                    return
                now_ms = time.time_ns() // 1000000
                row["choices"].append(dict(at=now_ms, ready=list(buf), prior=len(self.prior)))
                candidates = sorted(buf, key=lambda i: (mix.pilot.cost(model, buf[i].trace)["gate"], i))
                for seq in candidates:
                    task = buf[seq]
                    if task.trace.get("injection_mode") != "text":
                        raise ValueError("Expected prepared text")
                    if limit:
                        d = dict(allow=True, reason=policy)
                    elif sum("forward_end_ms" not in y for y in self.prior) >= self._ready_concurrency_per_instance-1:
                        d = dict(allow=False, reason="reserve_worker")
                    else:
                        d = mix.pilot.decide(now_ms, a, task.trace, self.prior, model, slo_ms,
                                             round(self._READY_DEQUEUE_INTERVAL_S*1000))
                        if d["allow"] and d["slack_A_ms"] < margin:
                            d.update(allow=False, reason="head_margin")
                    row["decisions"].append(dict(at=now_ms, seq=seq, prior=len(self.prior), **d))
                    if d["allow"]:
                        await self._release_prepared_task_to_ready(
                            instance_id=instance_id, q=self._qmap.get(instance_id), buf=buf,
                            seq=seq, task=task, bypass=True, blocked_seq=head)
                        break
                else:
                    return
    return Window
