import time
import unittest

import agy_auto as app


def make_probe_row(remaining=100, resets_at=0.0, idle=True, eligible=True, ok=True, group="gemini"):
    win = dict(
        window="primary",
        bucket=f"{group}-5h",
        remaining=remaining,
        duration_mins=300,
        resets_at=resets_at,
        reset_in_mins=None if resets_at == 0.0 else (resets_at - time.time()) / 60.0,
        idle=idle,
    )
    weekly = dict(
        window="secondary",
        bucket=f"{group}-weekly",
        remaining=100,
        duration_mins=10080,
        resets_at=0.0,
        reset_in_mins=None,
        idle=True,
    )
    return dict(
        account="acc1",
        fingerprint="fp1",
        ok=ok,
        groups={group: dict(windows=[win, weekly], eligible=eligible, reason="可用" if eligible else "不可用")},
        windows=[win, weekly],
        eligible=eligible,
    )


class PrimeTests(unittest.TestCase):
    def test_allows_exact_idle_window(self):
        now = 1795500000.0
        row = make_probe_row(remaining=100, resets_at=0.0, idle=True)
        allowed, reason = app.prime_decision(row, now, group="gemini")
        self.assertTrue(allowed)
        self.assertIn("空闲", reason)

    def test_allows_conservative_now_plus_5h(self):
        now = 1795500000.0
        row = make_probe_row(remaining=100, resets_at=now + 5 * 3600 + 10, idle=False)
        allowed, _ = app.prime_decision(row, now, group="gemini")
        self.assertTrue(allowed)

    def test_rejects_active_window(self):
        now = 1795500000.0
        row = make_probe_row(remaining=99.8, resets_at=now + 4 * 3600, idle=False)
        allowed, reason = app.prime_decision(row, now, group="gemini")
        self.assertFalse(allowed)
        self.assertIn("仍在运行", reason)

    def test_rejects_busy_and_previous_and_ineligible(self):
        now = 1795500000.0
        row = make_probe_row(remaining=100, resets_at=0.0, idle=True)
        self.assertFalse(app.prime_decision(row, now, group="gemini", busy=True)[0])
        self.assertFalse(app.prime_decision(row, now, group="gemini", previous={"resets_at": now + 100})[0])
        self.assertTrue(app.prime_decision(row, now, group="gemini", previous={"resets_at": now - 10})[0])
        bad = make_probe_row(remaining=0, resets_at=now + 1000, idle=False, eligible=False)
        self.assertFalse(app.prime_decision(bad, now, group="gemini")[0])


if __name__ == "__main__":
    unittest.main()
