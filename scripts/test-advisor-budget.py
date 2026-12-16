#!/usr/bin/env python3
"""Offline tests: persistent, concurrent-safe synergy advisory admission."""
import concurrent.futures
import json
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_router.advisor_budget import AdvisorGate, reserve_usd


class Budget(unittest.TestCase):
    def test_legacy_spacing_never_blocks_and_restart_preserves_counts(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'budget.json'
            g = AdvisorGate(path)
            self.assertTrue(g.consult(g.request()))
            for _ in range(6):
                self.assertTrue(g.consult(g.request()))
            reopened = AdvisorGate(path)
            self.assertTrue(reopened.consult(reopened.request()))

    def test_reserve_records_without_hourly_throttle(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'budget.json'
            g = AdvisorGate(path, hourly_calls=2, hourly_usd=1, now=lambda: 100)
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(lambda _: g.reserve('capable-a', .4), range(8)))
            self.assertEqual(sum(ticket is not None for ticket, _ in outcomes), 8)
            self.assertEqual(g.snapshot()['hourly_attempts'], 8)
            self.assertEqual(g.snapshot()['hourly_throttle'], False)
            later = AdvisorGate(path, now=lambda: 3701)
            later.reserve('capable-a', .4)
            self.assertEqual(later.snapshot()['hourly_attempts'], 1)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(set(json.loads(path.read_text())['attempts'][0]),
                             {'at', 'candidate', 'ceiling_usd', 'charge_usd'})

    def test_charge_accounting_keeps_subscription_free(self):
        with tempfile.TemporaryDirectory() as d:
            g = AdvisorGate(Path(d) / 'b.json', hourly_usd=1, now=lambda: 100)
            for _ in range(3):
                self.assertIsNotNone(g.reserve('prepaid', 1.32, 0)[0])
            self.assertIsNotNone(g.reserve('metered', .6)[0])
            snap = g.snapshot()
            self.assertEqual(snap['hourly_attempts'], 4)
            self.assertAlmostEqual(snap['hourly_charged_usd'], .6)
            self.assertGreater(snap['hourly_reserved_ceiling_usd'], 4)

    def test_utf8_ceiling_not_claimed_bill(self):
        small = reserve_usd([{'content': 'abc'}], 2000)
        chinese = reserve_usd([{'content': '中文字'}], 2000)
        self.assertGreater(chinese, small)
        self.assertIn('not a bill', AdvisorGate().snapshot()['price_basis'])

    def test_corrupt_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'budget.json'
            path.write_text('{broken')
            with self.assertRaises(ValueError):
                AdvisorGate(path)


if __name__ == '__main__':
    unittest.main(verbosity=2)
