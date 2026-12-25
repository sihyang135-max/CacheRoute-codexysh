import asyncio
from pathlib import Path
import sys
import time
from types import SimpleNamespace as NS
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import kvbackfill_supplement as s
from test_kvbackfill_choice import Stub


class Supplemental(unittest.IsolatedAsyncioTestCase):
    def test_design(self):
        plan = list(s.schedule(54))
        self.assertEqual(len(plan),194)
        self.assertEqual(sum((1+c[1])*6 for _,c,_,_ in plan),6132)
        for c in s.adapt.CELLS:
            for i in range(6):
                for arm in s.ARMS:
                    self.assertEqual(sum(p[i]==arm for rep,k,_,p in plan if rep and k==c),4)

    async def test_timer_without_count(self):
        for arm,expected in [('timer_guard2',2),('timer_dynamic',3),('timer_sjf3',3),('timer_sjf2',2)]:
            policy,wait,margin=s.settings(arm)
            row=dict(policy=policy,decisions=[],margin_ms=margin,deadline_ms=800,
                     timer_only=True,guard_cap=2 if arm=="timer_guard2" else None)
            model=dict(prep=205,post=128,by_length={128:dict(gate=82,content=82)})
            class Manager(s.hook_for(row,model),Stub):
                lock=asyncio.Lock()
                def _get_prepared_flush_lock(self,i):
                    return self.lock
            manager=Manager()
            now=time.time_ns()//1000000
            manager.head=NS(prepare_seq=1,trace=dict(injection_mode="kvcache",proxy_enqueue_ms=now-60))
            for i in range(2,5):
                manager._instance_prepared_buffer["x"][i]=NS(trace=dict(injection_mode="text",input_tokens=128,proxy_enqueue_ms=now-58))
            await manager._flush_prepared_to_ready("x")
            self.assertFalse(manager.released)
            await asyncio.sleep(.03)
            await manager.cleanup()
            self.assertEqual(row["trigger"],"timeout")
            self.assertEqual(len(manager.released),expected)

    def test_report(self):
        import csv
        import tempfile
        from unittest.mock import patch
        rows=[]
        for rep,c,ls,ps in s.schedule(54):
            for arm in ps:
                n=len(ls)
                traces=[dict(proxy_enqueue_ms=0,first_content_ms=120)]*(n+1)
                rows.append(dict(rep=rep,arm=arm,cell=c,lengths=ls,deadline_ms=c[0],traces=traces,
                              a_ok=1,a_ms=120,span_ms=500,total_ok=n+1,passed_seq=[],
                              stats=dict(gap=2,B_cached=[None]*n)))
        with tempfile.TemporaryDirectory() as d, patch('builtins.print'):
            s.report(rows,Path(d))
            with (Path(d)/'summary.csv').open() as f:
                out=list(csv.DictReader(f))
            self.assertEqual(len(out),54)
            self.assertEqual((out[-1]['n'],out[-1]['long_ok']),('1008','252'))
            with (Path(d)/'pairs.csv').open() as f:
                self.assertEqual(len(list(csv.DictReader(f))),960)
