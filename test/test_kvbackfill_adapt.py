from collections import Counter
from pathlib import Path
import sys
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kvbackfill_adapt as adapt
from test_kvbackfill_choice import Stub


class AdaptTests(unittest.IsolatedAsyncioTestCase):
    def test_design(self):
        for n in (12,24):
            plan = list(adapt.schedule(49,n))
            self.assertEqual(plan, list(adapt.schedule(49,n)))
            self.assertEqual(len(plan), 2+8*n)
            for cell in adapt.CELLS:
                blocks = [(lengths,arms) for rep,c,lengths,arms in plan if rep and c==cell]
                self.assertEqual(len(blocks),n)
                for i in range(6):
                    self.assertEqual(Counter(a[i] for _,a in blocks),Counter(adapt.ARMS*(n//6)))
                self.assertTrue(all(len(lengths)==cell[1] for lengths,_ in blocks))
            for rep in range(1,n+1):
                self.assertEqual(len({order for r,(_,count,kind),order,_ in plan
                                      if rep==r and count==4 and kind=="mixed"}),1)

    def test_repeated_lengths_and_inclusive_slo(self):
        traces = [dict(prepare_seq=i,proxy_enqueue_ms=0,first_content_ms=399+i)
                  for i in range(1,4)]
        traces[2]["ready_release_blocked_seq"]=1
        row = dict(traces=traces,policy="wait_sjf_one",decisions=[dict(seq=3,allow=True)],
                   lengths=[128,128],deadline_ms=400,count=2)
        adapt.validate(row,True)
        self.assertEqual((row["passed_seq"],row["a_ok"],row["total_ok"]),([3],1,1))
        row["decisions"][0]["seq"]=2
        with self.assertRaises(ValueError):
            adapt.validate(row,True)

    async def test_deadline_changes_admission(self):
        costs = {n:dict(gate=g,content=g) for n,g in zip(adapt.mix.LENGTHS,[82,105,142,209])}
        model = dict(prep=205,post=128,by_length=costs,
                     post_by_length={128:124,512:123,1024:158,2048:220})
        for deadline,expected in [(400,2),(500,2),(600,3),(800,3)]:
            row = dict(policy="wait_kvbackfill",count=4,decisions=[])
            class Manager(adapt.window.admission(row,model,5,deadline),Stub):
                pass
            manager = Manager()
            manager.head = NS(prepare_seq=1,trace=dict(injection_mode="kvcache",proxy_enqueue_ms=0))
            for seq,n in enumerate(adapt.mix.LENGTHS,2):
                manager._instance_prepared_buffer["x"][seq] = NS(
                    trace=dict(injection_mode="text",proxy_enqueue_ms=2,input_tokens=n))
            with patch.object(adapt.window.time,"time_ns",return_value=60000000):
                await manager._flush_prepared_to_ready("x")
            self.assertEqual(len(manager.released),expected)

    def test_margin_balance(self):
        plan = list(adapt.paired_plan(adapt.schedule(50,12),50))
        self.assertEqual(len(plan),98)
        for cell in adapt.CELLS:
            self.assertEqual(Counter(ps[0] for rep,c,_,ps in plan if rep and c==cell),
                             Counter(adapt.PAIR*6))

    async def test_margin_only_on_head(self):
        model = dict(prep=205,post=220,by_length={2048:dict(gate=209,content=209)})
        for margin,expected in [(0,[2]),(11,[2]),(17.5,[])]:
            row = dict(policy=adapt.PAIR[bool(margin)],margin_ms=margin,count=1,decisions=[])
            class Manager(adapt.window.admission(row,model,5,500),Stub):
                pass
            manager = Manager()
            manager.head = NS(prepare_seq=1,trace=dict(injection_mode="kvcache",proxy_enqueue_ms=0))
            manager._instance_prepared_buffer["x"][2] = NS(
                trace=dict(injection_mode="text",proxy_enqueue_ms=2,input_tokens=2048))
            with patch.object(adapt.window.time,"time_ns",return_value=60000000):
                await manager._flush_prepared_to_ready("x")
            self.assertEqual(manager.released,expected)
            d = row["decisions"][0]
            self.assertEqual((d["slack_A_ms"],d["slack_B_ms"]),(11,233))
            self.assertEqual(d["reason"],"fits" if expected else "head_margin")
