import datetime as dt
import tempfile
import unittest

import agy_auto as app
import window_schedule as sched


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = app.normalize_config(
            {
                "binary": "/usr/local/bin/agy",
                "accounts": {
                    "acc1": {"home": "/tmp/a1"},
                    "acc2": {"home": "/tmp/a2"},
                    "acc3": {"home": "/tmp/a3", "aliases": ["third"]},
                },
                "schedule": {
                    "timezone": "Asia/Shanghai",
                    "group": "gemini",
                    "slots": {
                        "acc1": ["07:00", 12, "17:00"],
                        "acc2": ["09:30", "14:30", "19:30"],
                        "third": ["10:15"],
                    },
                },
            }
        )
        self.zone, self.group, self.slots = sched.load_schedule_config(self.cfg)

    def test_dynamic_config_slots_and_aliases(self):
        self.assertEqual(self.group, "gemini")
        self.assertEqual(
            sched.format_slots(self.slots),
            {
                "acc1": ["07:00", "12:00", "17:00"],
                "acc2": ["09:30", "14:30", "19:30"],
                "acc3": ["10:15"],
            },
        )

    def test_rejects_unknown_account_in_schedule(self):
        bad = dict(self.cfg, schedule={"slots": {"ghost": ["08:00"]}})
        with self.assertRaises(ValueError):
            sched.load_schedule_config(bad)

    def test_due_slots_exact_hour_and_minute(self):
        t1 = dt.datetime(2026, 11, 25, 7, 0, 15, tzinfo=self.zone)
        self.assertEqual(sched.due_slots(t1, self.zone, self.slots), [("acc1", "2026-11-25/07:00/acc1")])

        t2 = dt.datetime(2026, 11, 25, 9, 30, 40, tzinfo=self.zone)
        self.assertEqual(sched.due_slots(t2, self.zone, self.slots), [("acc2", "2026-11-25/09:30/acc2")])

        t3 = dt.datetime(2026, 11, 25, 10, 15, 0, tzinfo=self.zone)
        self.assertEqual(sched.due_slots(t3, self.zone, self.slots), [("acc3", "2026-11-25/10:15/acc3")])

        t4 = dt.datetime(2026, 11, 25, 9, 31, 0, tzinfo=self.zone)
        self.assertEqual(sched.due_slots(t4, self.zone, self.slots), [])

    def test_upcoming_ordered_across_days(self):
        now = dt.datetime(2026, 11, 25, 18, 0, 0, tzinfo=self.zone)
        ups = sched.upcoming(now, self.zone, self.slots, group=self.group)
        self.assertEqual(ups[0]["account"], "acc2")
        self.assertTrue(ups[0]["at"].startswith("2026-11-25T19:30:00"))
        self.assertEqual(ups[1]["account"], "acc1")
        self.assertTrue(ups[1]["at"].startswith("2026-11-26T07:00:00"))

    def test_tick_claims_once_and_prunes_old(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            with store.transaction() as data:
                data["schedule_slots"] = {"2026-11-01/07:00/acc1": {"status": "finished"}}
            calls = []

            def fake_runner(name, st):
                calls.append(name)
                return dict(exit_code=0, reason="ok")

            now = dt.datetime(2026, 11, 25, 14, 30, 5, tzinfo=self.zone)
            res1 = sched.tick(now, store, zone=self.zone, slots=self.slots, group=self.group, runner=fake_runner)
            res2 = sched.tick(now, store, zone=self.zone, slots=self.slots, group=self.group, runner=fake_runner)
            self.assertEqual(len(res1), 1)
            self.assertEqual(res2, [])
            self.assertEqual(calls, ["acc2"])
            with store.transaction() as data:
                self.assertNotIn("2026-11-01/07:00/acc1", data["schedule_slots"])
                self.assertIn("2026-11-25/14:30/acc2", data["schedule_slots"])


if __name__ == "__main__":
    unittest.main()
