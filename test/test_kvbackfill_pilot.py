"""CPU-only checks for the controlled KVBackfill pilot."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kvbackfill_pilot as pilot


class AdmissionTest(unittest.TestCase):
    def setUp(self):
        self.a = dict(proxy_enqueue_ms=1000)
        self.b = dict(proxy_enqueue_ms=1003)
        self.profile = dict(prep=160, post=140, gate=80, content=90)

    def check(self, previous=(), deadline=400, now=1060):
        return pilot.decide(now, self.a, self.b, previous, self.profile, deadline, 20)

    def test_deadline_inclusive(self):
        self.assertTrue(self.check(deadline=300)["allow"])
        self.assertEqual(self.check(deadline=299)["reason"], "head_deadline")

    def test_cumulative_cost(self):
        self.assertTrue(self.check([{}])["allow"])
        self.assertFalse(self.check([{}, {}])["allow"])
        self.assertTrue(self.check([{}, {}], deadline=500)["allow"])

    def test_elapsed_and_done(self):
        active = {"forward_start_ms": 1020}
        self.assertEqual(self.check([active])["pending_ms"], 40)
        self.assertEqual(self.check([active], now=1100)["reason"], "pending_overrun")
        active["first_token_ms"] = 1055
        self.assertEqual(self.check([active])["pending_ms"], 0)

    def test_text_deadline(self):
        self.profile["content"] = 350
        self.assertEqual(self.check()["reason"], "text_deadline")

    def test_missing_or_finished(self):
        self.a["kv_ack_end_ms"] = 1058
        self.assertEqual(self.check()["reason"], "head_done")
        self.profile = None
        self.assertFalse(self.check()["allow"])

    def test_history_required(self):
        with self.assertRaises(FileNotFoundError):
            pilot.fit(Path(__file__).with_suffix(".nonexistent"), "doc")


class BenefitTest(unittest.TestCase):
    def setUp(self):
        self.a = {"proxy_enqueue_ms": 1000}
        self.b = {"proxy_enqueue_ms": 1003}
        self.profile = dict(prep=160, post=140, gate=80, content=90, ordered_gate=120)

    def choose(self, n, previous=(), ms=500):
        return pilot.benefit_decision(1060, self.a, self.b, previous, [self.b]*n,
                                      self.profile, ms, 20)

    def test_deadline_tie_stays_ordered(self):
        self.assertEqual(self.choose(0, ms=367)["reason"], "on_time_if_wait")
        self.assertTrue(self.choose(0, ms=366)["allow"])

    def test_later_candidate_can_benefit(self):
        self.assertFalse(self.choose(1)["allow"])
        d = self.choose(2)
        self.assertEqual(d["reason"], "predicted_rescue")
        self.assertEqual((d["predicted_wait_ms"], d["predicted_now_ms"]), (527, 147))

    def test_protects_preceding_text(self):
        self.assertEqual(self.choose(2, [{}])["reason"], "displaces_text")

    def test_head_and_text_deadlines_still_apply(self):
        self.assertEqual(self.choose(3, ms=299)["reason"], "head_deadline")
        self.profile["content"] = 470
        self.assertEqual(self.choose(3)["reason"], "text_deadline")

    def test_missing_gate_estimate(self):
        del self.profile["ordered_gate"]
        self.assertEqual(self.choose(2)["reason"], "unknown")


class BenefitFlushTest(unittest.IsolatedAsyncioTestCase):
    async def test_scan_and_release_only_the_third_candidate(self):
        class Base:
            _ready_concurrency_per_instance = 8
            _READY_DEQUEUE_INTERVAL_S = .02

            async def _release_prepared_task_to_ready(self, **kwargs):
                self.selected = kwargs["buf"].pop(kwargs["seq"])

        row = dict(policy="kvbackfill_v2", decisions=[])
        model = dict(prep=160, post=140, gate=80, content=90, ordered_gate=120)

        class Manager(pilot.controller(row, model, 500), Base):
            pass

        m = Manager()
        m.head = NS(prepare_seq=1, trace=dict(injection_mode="kvcache", proxy_enqueue_ms=1000))
        m._qmap = {"i": object()}
        buf = {i: NS(prepare_seq=i, trace=dict(injection_mode="text", proxy_enqueue_ms=1003))
               for i in (4, 2, 3)}
        await m._benefit_flush("i", 1, buf, 1060)
        self.assertEqual(m.selected.prepare_seq, 4)
        self.assertEqual(sorted(buf), [2, 3])
        self.assertEqual(len(m.prior), 1)
        self.assertEqual([d["allow"] for d in row["decisions"]], [False, False, True])


class FlushTest(unittest.IsolatedAsyncioTestCase):
    async def test_head_recovers_after_rejection(self):
        class Base:
            _ready_concurrency_per_instance = 8
            _READY_DEQUEUE_INTERVAL_S = .02

            async def _flush_prepared_to_ready(self, instance_id):
                self.flushed = True

        row = dict(policy="kvbackfill", decisions=[])
        class Manager(pilot.controller(row, None, 500), Base):
            pass

        m = Manager()
        m.flushed = False
        m.head = NS(prepare_seq=1, trace=dict(injection_mode="kvcache"))
        m._instance_next_ready_release_seq = {"i": 1}
        buf = {2: NS(prepare_seq=2, trace=dict(injection_mode="text"))}
        m._instance_prepared_buffer = {"i": buf}
        await m._flush_prepared_to_ready("i")
        self.assertFalse(m.flushed)
        self.assertEqual(row["decisions"][0]["reason"], "unknown")
        buf[1] = m.head
        await m._flush_prepared_to_ready("i")
        self.assertTrue(m.flushed)


if __name__ == "__main__":
    unittest.main()
