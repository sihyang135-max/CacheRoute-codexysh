import itertools
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kvbackfill_choice as ch


class Stub:
    def __init__(self):
        self._instance_next_ready_release_seq = {"x": 1}
        self._instance_prepared_buffer = {"x": {}}
        self._qmap = {"x": None}
        self._ready_concurrency_per_instance = 8
        self._READY_DEQUEUE_INTERVAL_S = .01
        self.released = []
        self.normal = False

    async def _flush_prepared_to_ready(self, instance):
        self.normal = True

    async def _release_prepared_task_to_ready(self, **kw):
        self.released.append(kw["seq"])
        del kw["buf"][kw["seq"]]


class ChoiceTests(unittest.IsolatedAsyncioTestCase):
    def build(self, policy):
        self.row = dict(policy=policy, decisions=[])
        self.model = dict(by_length={n: dict(gate=g, content=g) for n,g in
                                     zip(ch.mix.LENGTHS, [82,105,142,209])},
                          ordered_gate=124, prep=205, post=128)
        class Manager(ch.admission(self.row, self.model), Stub):
            pass
        self.m = Manager()
        self.m.head = NS(prepare_seq=1, trace=dict(injection_mode="kvcache"))
        self.buf = self.m._instance_prepared_buffer["x"]
        for i, n in zip([4,2,5,3], [2048,512,128,1024]):
            self.buf[i] = NS(trace=dict(input_tokens=n, injection_mode="text"))

    async def test_shared_pool(self):
        for policy, chosen in [("four_first",4), ("four_sjf",5)]:
            self.build(policy)
            await self.m._flush_prepared_to_ready("x")
            self.assertEqual(self.m.released, [chosen])
            self.assertEqual(self.row["choices"][0]["ready"], [4,2,5,3])

    async def test_no_wait_for_head(self):
        for p in ch.ARMS[3:]:
            self.build(p)
            del self.buf[5]
            await self.m._flush_prepared_to_ready("x")
            self.assertFalse(self.row["choices"])
            self.buf[1] = self.m.head
            await self.m._flush_prepared_to_ready("x")
            self.assertTrue(self.m.normal)

    async def test_immediate_once(self):
        for p in ch.ARMS[:2]:
            self.build(p)
            held = self.buf.pop(5)
            await self.m._flush_prepared_to_ready("x")
            self.buf[5] = held
            await self.m._flush_prepared_to_ready("x")
            self.assertEqual(self.m.released, [2])

    def test_estimate_not_tokens(self):
        self.build("four_sjf")
        self.model["by_length"][2048]["gate"] = 10
        self.assertEqual(ch.shortest(self.buf, self.model), 4)
        self.model["by_length"][512]["gate"] = 10
        self.assertEqual(ch.shortest(self.buf, self.model), 2)

    def test_rotations(self):
        for seed in range(43,46):
            plan = list(ch.schedule(seed))
            self.assertEqual(set(o for o,_ in plan), set(itertools.permutations(ch.mix.LENGTHS)))
            for n in ch.mix.LENGTHS:
                for i in range(6):
                    self.assertEqual({r[i] for o,r in plan if o[0]==n},set(ch.ARMS))
