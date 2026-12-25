"""CPU checks for per-request timing and mixed queue releases."""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kvbackfill_mixed as mixed
import kvbackfill_probe as probe
from kvbackfill_mixed import pilot

MODEL = dict(prep=200, post=140, ordered_gate=120, by_length={
    128: dict(gate=40, content=45), 2048: dict(gate=330, content=340)})
A = dict(proxy_enqueue_ms=1000, injection_mode="kvcache")


def text(n):
    return dict(input_tokens=n, proxy_enqueue_ms=1002, injection_mode="text")


class Costs(unittest.TestCase):
    def test_balanced(self):
        plan = list(mixed.schedule())
        self.assertEqual(len(plan), 24)
        self.assertEqual(len(set(x for x, _ in plan)), 24)
        for n in mixed.LENGTHS:
            for pos in range(6):
                self.assertEqual({ps[pos] for order, ps in plan if order[0] == n}, set(mixed.POLICIES))

    def test_previous_uses_own_cost(self):
        d = pilot.decide(1060, A, text(128), [text(2048)], MODEL, 500, 20)
        self.assertEqual(d["pending_ms"], 330)
        self.assertFalse(d["allow"])

    def test_ahead_uses_own_cost(self):
        d = pilot.benefit_decision(1060, A, text(128), [], [text(2048)], MODEL, 500, 20)
        self.assertEqual(d["predicted_wait_ms"], 693)
        self.assertTrue(d["allow"])

    def test_equal_lengths(self):
        single = dict(MODEL, gate=40, content=45)
        del single["by_length"]
        def evaluate(model):
            return pilot.benefit_decision(1060, A, text(128), [text(128)], [text(128)], model, 500, 20)
        self.assertEqual(evaluate(single), evaluate(MODEL))

    def test_missing_profile(self):
        self.assertFalse(pilot.decide(1060, A, text(512), [], MODEL, 500, 20)["allow"])


class Queue(unittest.IsolatedAsyncioTestCase):
    async def run_order(self, lengths, expected):
        row = dict(policy="kvbackfill_v2", decisions=[])
        class Manager(pilot.controller(row, MODEL, 500), probe.load_queue()):
            pass
        m = Manager()
        q = NS(ready_q=asyncio.Queue())
        m._qmap = {"i": q}
        m._ready_release_policy = "text_bypass"
        m._instance_prepared_buffer = {"i": {}}
        m._instance_next_ready_release_seq = {"i": 1}
        m._instance_released_prepare_seqs = {"i": set()}
        m._ensure_instance_reservation_state = lambda *_: None
        m._get_prepared_flush_lock = lambda _: asyncio.Lock()
        m._reserve_ready_task = AsyncMock()
        m._start_stage = lambda *_: None
        m._READY_DEQUEUE_INTERVAL_S = .02
        m._ready_concurrency_per_instance = 8
        def task(seq, trace):
            return NS(trace=trace, prepare_seq=seq, request_id=seq,
                      req_obj=NS(Service=NS(Injection_type=trace["injection_mode"])))
        m.head = task(1, dict(A))
        with patch.object(pilot.time, "time_ns", return_value=1060000000):
            await m._flush_prepared_to_ready("i")
            self.assertFalse(row["decisions"])
            for i, n in enumerate(lengths, 2):
                await m._mark_prepare_done_and_flush("i", task(i, text(n)))
            await m._mark_prepare_done_and_flush("i", m.head)
        result = [q.ready_q.get_nowait().prepare_seq for _ in range(q.ready_q.qsize())]
        self.assertEqual(result, expected)
        self.assertEqual(m._instance_next_ready_release_seq["i"], 4)
        self.assertFalse(m._instance_prepared_buffer["i"])

    async def test_long_then_short(self):
        await self.run_order([2048, 128], [3, 1, 2])

    async def test_short_then_long(self):
        await self.run_order([128, 2048], [1, 2, 3])


if __name__ == "__main__":
    unittest.main()
