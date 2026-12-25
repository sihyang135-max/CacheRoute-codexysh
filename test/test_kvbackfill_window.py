import asyncio
from pathlib import Path
import sys
import time
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kvbackfill_window as window
from test_kvbackfill_choice import Stub


class WindowTests(unittest.IsolatedAsyncioTestCase):
    def build(self, policy="wait_kvbackfill", wait=5):
        self.row = dict(policy=policy, count=4, decisions=[])
        costs = {n: dict(gate=g, content=g) for n,g in zip(window.mix.LENGTHS,[82,105,142,209])}
        model = dict(prep=205, post=128, by_length=costs,
                     post_by_length={128:124,512:123,1024:158,2048:220})
        class Manager(window.admission(self.row, model, wait), Stub):
            lock = asyncio.Lock()
            def _get_prepared_flush_lock(self, instance_id):
                return self.lock
        self.m = Manager()
        self.addAsyncCleanup(self.m.cleanup)
        self.now = time.time_ns()//1000000
        self.m.head = NS(prepare_seq=1,trace=dict(injection_mode="kvcache", proxy_enqueue_ms=self.now-60))
        self.buf = self.m._instance_prepared_buffer["x"]
        for i,n in enumerate([2048,1024,128,512],2):
            self.buf[i] = NS(trace=dict(input_tokens=n,injection_mode="text",proxy_enqueue_ms=self.now-58))

    async def test_timeout_without_arrival(self):
        self.build("wait_sjf_one", 2)
        del self.buf[4]
        await self.m._flush_prepared_to_ready("x")
        self.assertFalse(self.m.released)
        await asyncio.sleep(.03)
        self.assertEqual(self.m.released,[5])
        self.assertEqual(self.row["trigger"], "timeout")

    async def test_head_preempts(self):
        self.build()
        del self.buf[4]
        await self.m._flush_prepared_to_ready("x")
        self.buf[1] = self.m.head
        await self.m._flush_prepared_to_ready("x")
        self.assertTrue(self.m.normal)
        await asyncio.sleep(.02)
        self.assertFalse(self.m.released)

    async def test_full_before_timer(self):
        self.build("wait_sjf_two", 10)
        last = self.buf.pop(4)
        await self.m._flush_prepared_to_ready("x")
        self.buf[4] = last
        await self.m._flush_prepared_to_ready("x")
        await asyncio.sleep(.02)
        self.assertEqual(self.m.released,[4,5])
        self.assertEqual(self.row["trigger"], "full")

    async def test_dynamic_budget(self):
        self.build()
        await self.m._flush_prepared_to_ready("x")
        self.assertEqual(self.m.released,[4,5])
        self.assertEqual(self.row["decisions"][2]["reason"], "head_deadline")

    async def test_late_head(self):
        self.build()
        self.m.head.trace["proxy_enqueue_ms"] -= 400
        await self.m._flush_prepared_to_ready("x")
        self.assertFalse(self.m.released)

    async def test_no_second_window(self):
        self.build(wait=0)
        other = self.buf.pop(5)
        await self.m._flush_prepared_to_ready("x")
        self.buf[5] = other
        await self.m._flush_prepared_to_ready("x")
        self.assertEqual(self.row["trigger"], "timeout")
        self.assertEqual(self.m.released,[4,3])

    async def test_ack_wins(self):
        self.build()
        del self.buf[4]
        await self.m._flush_prepared_to_ready("x")
        self.m.head.trace["kv_ack_end_ms"] = self.now
        await asyncio.sleep(.02)
        self.assertFalse(self.m.released)
