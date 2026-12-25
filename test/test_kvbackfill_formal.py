from collections import Counter
import csv
import itertools
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import kvbackfill_formal as f


class FormalTests(unittest.TestCase):
    def test_design(self):
        for seed in (51,52,53):
            plan = list(f.schedule(seed))
            self.assertEqual(len(plan),194)
            self.assertEqual(sum((1+c[1])*len(ps) for _,c,_,ps in plan),8176)
            for cell in f.adapt.CELLS:
                batch = [(order,ps) for rep,c,order,ps in plan if rep and c==cell]
                self.assertEqual(len(batch),24)
                if cell[1:]==(4,"mixed"):
                    self.assertEqual(set(o for o,_ in batch),set(itertools.permutations(f.mix.LENGTHS)))
                for i in range(8):
                    self.assertEqual(Counter(ps[i] for _,ps in batch),Counter(f.ARMS*3))

    def test_ablations(self):
        self.assertEqual(f.settings("kvbackfill_final"),("wait_kvbackfill_margin",5,17.5))
        self.assertEqual(f.settings("no_wait_margin"),("wait_kvbackfill_margin",0,17.5))
        self.assertEqual(f.settings("wait_kvbackfill"),("wait_kvbackfill",5,0))

    def test_reports(self):
        rows = []
        for rep,cell,order,ps in f.schedule(51):
            for p in ps:
                n = len(order)
                rows.append(dict(arm=p,cell=cell,rep=rep,lengths=order,
                    traces=[dict(proxy_enqueue_ms=10,first_content_ms=130)]*(n+1),
                    span_ms=500,a_ok=1,a_ms=120,total_ok=n+1,passed_seq=[],
                    stats=dict(B_cached=[None]*n,gap=3)))
        with tempfile.TemporaryDirectory() as tmp, patch("builtins.print"):
            folder = Path(tmp)
            f.report(rows,folder)
            with (folder/"summary.csv").open() as s:
                result = list(csv.DictReader(s))
            self.assertEqual(len(result),72)
            self.assertEqual(result[-1]["n"],"1008")
            self.assertEqual(result[-1]["burst_rps"],"10.5")
            self.assertEqual(result[-1]["p99_ms"],"120")
            with (folder/"pairs.csv").open() as s:
                self.assertEqual(len(list(csv.DictReader(s))),1344)
            with self.assertRaises(ValueError):
                f.report(rows[:-1],folder)
