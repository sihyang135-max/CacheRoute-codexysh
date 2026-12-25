import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kvbackfill_review as audit
import kvbackfill_pilot as pilot


class ReviewTest(unittest.TestCase):
    def setUp(self):
        self.model = dict(prep=205, post=128,
                          by_length={128:dict(gate=82,content=82),2048:dict(gate=209,content=209)},
                          post_by_length={128:123.67,2048:220})
        self.params = (205,self.model['by_length'],self.model['post_by_length'],128)
        self.t = 1798200000000

    def row(self, length):
        a = dict(proxy_enqueue_ms=self.t)
        b = dict(proxy_enqueue_ms=self.t+2,input_tokens=length)
        z = pilot.decide(self.t+60,a,b,[],self.model,500,20)
        if z['allow'] and z['slack_A_ms'] < 17.5:
            z.update(allow=False,reason='head_margin')
        return dict(rid=1,traces=[a,b],lengths=[length],deadline_ms=500,margin_ms=17.5,wait_ms=5,
                    decisions=[dict(z,seq=2,at=self.t+60)],passed_lengths=[length] if z['allow'] else [])

    def test_guard_and_prep(self):
        counts = Counter()
        for n in (128,2048):
            audit.decisions(self.row(n),self.params,counts)
        self.assertEqual((counts['prep_sets_max'],counts['prep_flips']),(1,0))
        self.assertEqual((counts['margin_blocks'],counts['fixed128_post_flips']),(1,1))

    def test_drift(self):
        r = self.row(128)
        r['decisions'][0]['slack_A_ms'] += 1
        with self.assertRaises(ValueError):
            audit.decisions(r,self.params,Counter())

    def test_boundary_and_missing(self):
        self.assertEqual(audit.score(dict(proxy_enqueue_ms=100,first_content_ms=600),500),1)
        self.assertEqual(audit.score(dict(proxy_enqueue_ms=100),500),0)
