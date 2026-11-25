import json
import os
from pathlib import Path
import tempfile
import time
import unittest

import agy_auto as app


def make_cfg(account_names=("acc1", "acc2")):
    return app.normalize_config(
        {
            "binary": "/usr/local/bin/agy",
            "profile_launcher": "",
            "model": "Gemini 4 Neon (High)",
            "min_remaining_percent": 5,
            "refresh_priority_minutes": 60,
            "busy_penalty": 20,
            "query_timeout_seconds": 20,
            "accounts": {
                name: {
                    "home": f"/tmp/agy-test-{name}",
                    "weight": 1.0,
                    "label": f"label-{name}",
                    "aliases": [str(i + 1)],
                }
                for i, name in enumerate(account_names)
            },
        }
    )


def make_row(account, g_5h, g_wk, p_5h=100, p_wk=100, g_reset_mins=180, p_reset_mins=None, ok=True):
    now = time.time()
    g_wins = [
        dict(
            window="primary",
            bucket="gemini-5h",
            remaining=g_5h,
            duration_mins=300,
            resets_at=0.0 if g_reset_mins is None else now + g_reset_mins * 60,
            reset_in_mins=g_reset_mins,
            idle=g_reset_mins is None and g_5h >= 100,
        ),
        dict(
            window="secondary",
            bucket="gemini-weekly",
            remaining=g_wk,
            duration_mins=10080,
            resets_at=now + 3 * 86400,
            reset_in_mins=3 * 1440,
            idle=False,
        ),
    ]
    p_wins = [
        dict(
            window="primary",
            bucket="3p-5h",
            remaining=p_5h,
            duration_mins=300,
            resets_at=0.0 if p_reset_mins is None else now + p_reset_mins * 60,
            reset_in_mins=p_reset_mins,
            idle=p_reset_mins is None and p_5h >= 100,
        ),
        dict(
            window="secondary",
            bucket="3p-weekly",
            remaining=p_wk,
            duration_mins=10080,
            resets_at=0.0 if p_reset_mins is None else now + 3 * 86400,
            reset_in_mins=None if p_reset_mins is None else 3 * 1440,
            idle=p_reset_mins is None and p_wk >= 100,
        ),
    ]
    return dict(
        account=account,
        display_name=account,
        fingerprint="fp-" + account,
        ok=ok,
        groups={
            "gemini": dict(windows=g_wins, eligible=ok and min(g_5h, g_wk) > 5, reason="可用"),
            "3p": dict(windows=p_wins, eligible=ok and min(p_5h, p_wk) > 5, reason="可用"),
        },
        windows=g_wins,
        eligible=ok and min(g_5h, g_wk) > 5,
        reason="可用" if ok else "查询失败",
    )


class RouterTests(unittest.TestCase):
    def test_example_settings_loads_cleanly(self):
        cfg = app.load_settings(app.ROOT / "settings.example.json")
        self.assertGreaterEqual(len(cfg["accounts"]), 2)
        self.assertEqual(app.resolve_account_name("1", cfg), "acc1")
        self.assertEqual(app.resolve_account_name("agy2", cfg), "acc2")

    def test_dynamic_account_counts_one_to_five(self):
        # Single account works for normal routing; switch raises clearly
        cfg1 = make_cfg(("solo",))
        rows1 = [make_row("solo", 80, 80)]
        self.assertEqual(app.choose(rows1, cfg1, {}, group="gemini")[0]["account"], "solo")
        with self.assertRaises(ValueError):
            app.choose(rows1, cfg1, {}, group="gemini", exclude="solo")

        # Five accounts with custom weight, label, and aliases
        names = ("a1", "a2", "a3", "a4", "a5")
        cfg5 = make_cfg(names)
        cfg5["accounts"]["a4"]["weight"] = 1.5
        self.assertEqual(app.resolve_account_name("4", cfg5), "a4")
        self.assertEqual(app.resolve_account_name("label-a5", cfg5), "a5")
        rows5 = [make_row(n, 70 + i * 2, 70 + i * 2) for i, n in enumerate(names)]
        self.assertEqual(app.choose(rows5, cfg5, {}, group="gemini")[0]["account"], "a4")

    def test_parse_quota_groups_idle_and_active(self):
        cfg = make_cfg()
        now = 1795500000.0
        raw = {
            "gemini-5h": {"remaining_fraction": 0.65, "reset_time": "2026-11-25T10:00:00Z", "reset_in_seconds": 3600},
            "gemini-weekly": {"remaining_fraction": 0.42, "reset_time": "2026-11-30T10:00:00Z", "reset_in_seconds": 435600},
            "3p-5h": {"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0},
            "3p-weekly": {"remaining_fraction": 1, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0},
        }
        groups = app.parse_quota_groups(raw, cfg, now=now)
        self.assertTrue(groups["gemini"]["eligible"])
        self.assertFalse(groups["gemini"]["windows"][0]["idle"])
        self.assertTrue(groups["3p"]["eligible"])
        self.assertTrue(groups["3p"]["windows"][0]["idle"])
        self.assertEqual(groups["3p"]["windows"][0]["resets_at"], 0.0)

    def test_parse_quota_groups_rejects_low_and_disabled(self):
        cfg = make_cfg()
        now = 1795500000.0
        raw = {
            "gemini-5h": {"remaining_fraction": 0.04, "reset_time": "2026-11-25T10:00:00Z", "reset_in_seconds": 3600},
            "gemini-weekly": {"remaining_fraction": 0.9, "reset_time": "2026-11-30T10:00:00Z", "reset_in_seconds": 435600},
            "3p-5h": {"remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z", "reset_in_seconds": 0, "disabled": True},
        }
        groups = app.parse_quota_groups(raw, cfg, now=now)
        self.assertFalse(groups["gemini"]["eligible"])
        self.assertFalse(groups["3p"]["eligible"])

    def test_quota_group_for_model(self):
        self.assertEqual(app.quota_group_for_model("Gemini 4 Neon (High)"), "gemini")
        self.assertEqual(app.quota_group_for_model("claude-opus-5-5-high"), "3p")
        self.assertEqual(app.quota_group_for_model("gpt-oss-120b-medium"), "3p")
        self.assertEqual(app.quota_group_for_model("Gemini 4 Neon (High)", "3p"), "3p")

    def test_choose_prefers_higher_headroom_and_group_isolation(self):
        cfg = make_cfg()
        rows = [
            make_row("acc1", g_5h=95, g_wk=95, p_5h=0, p_wk=50),
            make_row("acc2", g_5h=50, g_wk=50, p_5h=100, p_wk=100),
        ]
        self.assertEqual(app.choose(rows, cfg, {}, group="gemini")[0]["account"], "acc1")
        self.assertEqual(app.choose(rows, cfg, {}, group="3p")[0]["account"], "acc2")

    def test_choose_urgency_busy_preferred_exclude_forced(self):
        cfg = make_cfg()
        rows = [
            make_row("acc1", g_5h=60, g_wk=60, g_reset_mins=15),
            make_row("acc2", g_5h=80, g_wk=80, g_reset_mins=200),
        ]
        self.assertEqual(app.choose(rows, cfg, {}, group="gemini")[0]["account"], "acc1")

        active = {"a1": {"account": "acc1"}, "a2": {"account": "acc1"}}
        self.assertEqual(app.choose(rows, cfg, active, group="gemini")[0]["account"], "acc2")

        sel_pref, reason = app.choose(rows, cfg, {}, group="gemini", preferred="acc2")
        self.assertEqual(sel_pref["account"], "acc2")
        self.assertIn("保留会话归属", reason)

        self.assertEqual(app.choose(rows, cfg, {}, group="gemini", exclude="acc1")[0]["account"], "acc2")
        self.assertEqual(app.choose(rows, cfg, {}, group="gemini", forced="acc2")[0]["account"], "acc2")

    def test_validate_extra_and_command_builder(self):
        app.validate_extra(["--disable-slash-commands", "hello"])
        with self.assertRaises(ValueError):
            app.validate_extra(["--model", "foo"])
        with self.assertRaises(ValueError):
            app.validate_extra(["--conversation=abc"])

        cfg = make_cfg()
        cmd = app.build_launch_command(
            cfg,
            "acc1",
            mode="exec",
            model="Gemini 4 Neon (High)",
            effort="high",
            session="11111111-1111-1111-1111-111111111111",
            extra=["--disable-slash-commands", "Reply OK"],
        )
        self.assertIn("--output-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("gemini-4-neon-high", cmd)
        self.assertEqual(cmd[-2:], ["-p", "Reply OK"])

    def test_store_prunes_dead_pid(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            with store.transaction() as data:
                data["active"]["dead"] = {"pid": 99999999, "process_key": "0", "account": "acc1"}
                data["active"]["alive"] = {
                    "pid": os.getpid(),
                    "process_key": app.process_key(os.getpid()),
                    "account": "acc2",
                }
            with store.transaction() as data:
                self.assertNotIn("dead", data["active"])
                self.assertIn("alive", data["active"])


if __name__ == "__main__":
    unittest.main()
