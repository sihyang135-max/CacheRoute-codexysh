import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kvbackfill_mixed as mixed
import kvbackfill_post as post


class PostTest(unittest.TestCase):
    def setUp(self):
        self.table = {128: 124, 512: 123, 1024: 158, 2048: 220}
        self.row = dict(policy="kvbackfill", rep=1, passed_lengths=[2048, 128],
                        lengths=[2048, 128, 512, 1024],
                        traces=[dict(proxy_enqueue_ms=1000, forward_start_ms=1300,
                                     first_content_ms=1520, kvcache_actual_path="kv_inject")],
                        decisions=[dict(seq=2, allow=True, slack_A_ms=106),
                                   dict(seq=3, allow=True, slack_A_ms=1),
                                   dict(seq=4, allow=False, slack_A_ms=-30)])

    def test_last_accepted(self):
        r = post.estimate(self.row, 128, self.table, 500)
        self.assertEqual((r["actual_ms"], r["actual_post_ms"]), (520, 220))
        self.assertEqual((r["fixed_ms"], r["length_ms"]), (499, 591))

    def test_missed_late(self):
        self.row.update(passed_lengths=[2048], decisions=self.row["decisions"][:1])
        r = post.estimate(self.row, 128, self.table, 500)
        self.assertEqual(r["length_ms"], 486)
        self.assertGreater(r["actual_ms"], 500)

    def test_invalid_release(self):
        self.row["decisions"][0]["seq"] = 1
        with self.assertRaises(ValueError):
            post.estimate(self.row, 128, self.table, 500)

    def test_no_admission(self):
        self.row.update(passed_lengths=[], decisions=[])
        self.assertIsNone(post.estimate(self.row, 128, self.table, 500))

    def test_longest_previous_and_boundary(self):
        m = dict(post=128, prep=280, by_length={n: dict(gate=80, content=80) for n in self.table})
        a = dict(proxy_enqueue_ms=0)
        b = dict(proxy_enqueue_ms=1, input_tokens=128)
        prior = [dict(input_tokens=2048, first_token_ms=40)]
        def run(deadline):
            return mixed.pilot.decide(90, a, b, prior, m, deadline, 0)
        self.assertEqual(run(500)["slack_A_ms"], 92)
        m["post_by_length"] = self.table
        self.assertTrue(run(500)["allow"])
        self.assertEqual(run(500)["slack_A_ms"], 0)
        self.assertEqual(run(499)["reason"], "head_deadline")

    def test_schedule(self):
        policies = mixed.POLICIES + ("kvbackfill_post", "kvbackfill_v2_post")
        plan = list(mixed.schedule(policies=policies))
        self.assertEqual(len(set(order for order, _ in plan)), 24)
        for i in range(8):
            self.assertEqual(Counter(ps[i] for _, ps in plan), Counter(policies * 3))


if __name__ == "__main__":
    unittest.main()
