import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import agy_auto as app


def _init_profile_db(home: Path, rows: list[tuple[str, str, int, str, str]]):
    cli = home / ".gemini" / "antigravity-cli"
    (cli / "conversations").mkdir(parents=True, exist_ok=True)
    (cli / "brain").mkdir(parents=True, exist_ok=True)
    sum_db = cli / "conversation_summaries.db"
    with sqlite3.connect(str(sum_db)) as conn:
        conn.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', "
            "preview TEXT NOT NULL DEFAULT '', step_count INTEGER NOT NULL DEFAULT 0, "
            "last_modified_time TEXT NOT NULL, workspace_uris TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT '')"
        )
        conn.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)")
        for sid, title, steps, mtime, cwd in rows:
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, '', ?, ?, ?, 'IDLE')",
                (sid, title, steps, mtime, json.dumps([f"file://{cwd}"])),
            )
            conv_db = cli / "conversations" / f"{sid}.db"
            with sqlite3.connect(str(conv_db)) as cconn:
                cconn.execute("PRAGMA journal_mode=WAL")
                cconn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, payload TEXT)")
                cconn.execute("INSERT INTO steps VALUES (0, ?)", (title,))
                cconn.commit()
            brain_dir = cli / "brain" / sid
            brain_dir.mkdir(parents=True, exist_ok=True)
            (brain_dir / "note.md").write_text(f"artifact for {sid}", encoding="utf-8")
        conn.commit()


class SwitchAndConversationTests(unittest.TestCase):
    def test_all_conversations_merges_and_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2, p3 = Path(tmp) / "acc1", Path(tmp) / "acc2", Path(tmp) / "acc3"
            sid_shared = "11111111-1111-1111-1111-111111111111"
            sid_prime = "22222222-2222-2222-2222-222222222222"
            sid_zero = "33333333-3333-3333-3333-333333333333"
            sid_third = "44444444-4444-4444-4444-444444444444"
            _init_profile_db(
                p1,
                [
                    (sid_shared, "Old Title", 5, "2026-11-24 10:00:00+00:00", "/tmp/proj"),
                    (sid_prime, app.PRIME_PROMPT, 2, "2026-11-25 01:00:00+00:00", "/tmp/prime"),
                    (sid_zero, "Empty", 0, "2026-11-25 02:00:00+00:00", "/tmp/proj"),
                ],
            )
            _init_profile_db(p2, [(sid_shared, "Newer Title", 9, "2026-11-25 03:00:00+00:00", "/tmp/proj")])
            _init_profile_db(p3, [(sid_third, "Third Account Task", 3, "2026-11-25 04:00:00+00:00", "/tmp/proj")])
            cfg = {"accounts": {"acc1": {"home": str(p1)}, "acc2": {"home": str(p2)}, "acc3": {"home": str(p3)}}}
            merged = app.all_conversations(cfg)
            self.assertEqual(set(merged.keys()), {sid_shared, sid_third})
            self.assertEqual(merged[sid_shared]["account"], "acc2")
            self.assertEqual(merged[sid_shared]["title"], "Newer Title")
            self.assertEqual(set(merged[sid_shared]["accounts"]), {"acc1", "acc2"})
            self.assertEqual(merged[sid_third]["account"], "acc3")

    def test_resume_uses_latest_copy_and_releases_reservation_on_interrupt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            cfg = json.loads((app.ROOT / "settings.example.json").read_text())
            for name, date in [("acc1", "2026-11-24"), ("acc2", "2026-11-25")]:
                home = root / name
                cfg["accounts"][name]["home"] = str(home)
                _init_profile_db(home, [(sid, name, 2, date, tmp)])
            settings = root / "settings.json"
            settings.write_text(json.dumps(cfg))
            store = app.Store(root / "state")
            with store.transaction() as data:
                data["sessions"][sid] = dict(account="acc1", group="gemini")
            args = ["agy-auto", "resume", sid, "--model", "claude-sonnet-5-5-high",
                    "--settings", str(settings), "--state-dir", str(store.path)]
            selected = dict(account="acc1", fingerprint="test", windows=[])
            with mock.patch.object(app.sys, "argv", args), mock.patch.object(
                app, "query_all", return_value=[]
            ) as query, mock.patch.object(app, "choose", return_value=(selected, "test")), mock.patch.object(
                app, "sync_conversation", side_effect=KeyboardInterrupt
            ) as sync:
                with self.assertRaises(KeyboardInterrupt):
                    app.main()
            query.assert_called_once_with(app.load_settings(settings), group="3p")
            sync.assert_called_once_with(sid, str(root / "acc2"), str(root / "acc1"))
            with store.transaction() as data:
                self.assertFalse(data["active"])

    def test_sync_conversation_copies_db_brain_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1, p2 = Path(tmp) / "acc1", Path(tmp) / "acc2"
            sid1 = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            sid2 = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
            _init_profile_db(p1, [(sid1, "Move Me", 12, "2026-11-25 04:00:00+00:00", "/tmp/work")])
            _init_profile_db(p2, [(sid2, "Keep Me", 4, "2026-11-24 04:00:00+00:00", "/tmp/other")])

            app.sync_conversation(sid1, p1, p2)

            dst_conv = p2 / ".gemini" / "antigravity-cli" / "conversations" / f"{sid1}.db"
            self.assertTrue(dst_conv.is_file())
            with sqlite3.connect(str(dst_conv)) as conn:
                self.assertEqual(conn.execute("SELECT payload FROM steps WHERE idx=0").fetchone()[0], "Move Me")

            dst_note = p2 / ".gemini" / "antigravity-cli" / "brain" / sid1 / "note.md"
            self.assertEqual(dst_note.read_text(encoding="utf-8"), f"artifact for {sid1}")

            convs_p2 = app.account_conversations("acc2", p2)
            self.assertEqual(set(convs_p2.keys()), {sid1, sid2})
            self.assertEqual(convs_p2[sid1]["title"], "Move Me")


class ResumeAccountPickerTests(unittest.TestCase):
    def _make_cfg(self):
        return app.normalize_config(
            {
                "binary": "agy",
                "model": "Gemini 4 Neon (High)",
                "min_remaining_percent": 5,
                "refresh_priority_minutes": 60,
                "busy_penalty": 20,
                "query_timeout_seconds": 20,
                "accounts": {
                    "acc1": {"home": "/tmp/acc1", "weight": 1.0, "label": "work1", "aliases": ["1", "agy1"]},
                    "acc2": {"home": "/tmp/acc2", "weight": 1.0, "label": "work2", "aliases": ["2", "agy2"]},
                    "acc3": {"home": "/tmp/acc3", "weight": 1.0, "label": "work3", "aliases": ["3", "agy3"]},
                },
            }
        )

    def _make_quota(self, account, g_5h=80, g_wk=90, p_5h=80, p_wk=90, ok=True):
        now = app.time.time()
        g_wins = [
            dict(window="primary", bucket="gemini-5h", remaining=g_5h, duration_mins=300,
                 resets_at=now + 3600, reset_in_mins=60, idle=False),
            dict(window="secondary", bucket="gemini-weekly", remaining=g_wk, duration_mins=10080,
                 resets_at=now + 86400, reset_in_mins=1440, idle=False),
        ]
        p_wins = [
            dict(window="primary", bucket="3p-5h", remaining=p_5h, duration_mins=300,
                 resets_at=now + 3600, reset_in_mins=60, idle=False),
            dict(window="secondary", bucket="3p-weekly", remaining=p_wk, duration_mins=10080,
                 resets_at=now + 86400, reset_in_mins=1440, idle=False),
        ]
        g_ok = ok and min(g_5h, g_wk) > 5
        p_ok = ok and min(p_5h, p_wk) > 5
        return dict(
            account=account,
            display_name=account,
            fingerprint="fp-" + account,
            ok=ok,
            groups={
                "gemini": dict(windows=g_wins, eligible=g_ok, reason="可用" if g_ok else "额度不足（≤ 5%）"),
                "3p": dict(windows=p_wins, eligible=p_ok, reason="可用" if p_ok else "额度不足（≤ 5%）"),
            },
            windows=g_wins,
            eligible=g_ok,
            reason="可用" if g_ok else "查询失败",
        )

    def test_pick_account_fzf_retries_ineligible_and_handles_esc(self):
        cfg = self._make_cfg()
        quotas = [
            self._make_quota("acc1", g_5h=70),
            self._make_quota("acc2", g_5h=90),
            self._make_quota("acc3", g_5h=2),
        ]
        fzf_replies = [
            mock.Mock(returncode=0, stdout="work3 ...\tacc3\n"),
            mock.Mock(returncode=0, stdout="work2 ...\tacc2\n"),
        ]
        with mock.patch.object(app.subprocess, "run", side_effect=fzf_replies) as run_mock:
            chosen = app.pick_account(quotas, cfg, {}, focus_group="gemini", current_account="acc1", use_fzf=True)
        self.assertEqual(chosen, "acc2")
        self.assertEqual(run_mock.call_count, 2)
        self.assertIn("不可用", " ".join(run_mock.call_args_list[1].args[0]))

        with mock.patch.object(app.subprocess, "run", return_value=mock.Mock(returncode=130, stdout="")):
            self.assertIsNone(app.pick_account(quotas, cfg, {}, focus_group="gemini", current_account="acc1", use_fzf=True))

    def test_pick_account_status_view_accepts_index_label_alias_and_enter(self):
        import io
        cfg = self._make_cfg()
        quotas = [
            self._make_quota("acc1", g_5h=70),
            self._make_quota("acc2", g_5h=90),
            self._make_quota("acc3", g_5h=2),
        ]
        with mock.patch.object(app.sys, "stdin", io.StringIO("3\n2\n")), mock.patch.object(app.sys, "stderr", io.StringIO()):
            self.assertEqual(app.pick_account(quotas, cfg, {}, current_account="acc1", status_view=True), "acc2")
        with mock.patch.object(app.sys, "stdin", io.StringIO("work2\n")), mock.patch.object(app.sys, "stderr", io.StringIO()):
            self.assertEqual(app.pick_account(quotas, cfg, {}, current_account="acc1", status_view=True), "acc2")
        with mock.patch.object(app.sys, "stdin", io.StringIO("agy2\n")), mock.patch.object(app.sys, "stderr", io.StringIO()):
            self.assertEqual(app.pick_account(quotas, cfg, {}, current_account="acc1", status_view=True), "acc2")
        with mock.patch.object(app.sys, "stdin", io.StringIO("\n")), mock.patch.object(app.sys, "stderr", io.StringIO()):
            self.assertIsNone(app.pick_account(quotas, cfg, {}, current_account="acc1", status_view=True))
        with mock.patch.object(app.sys, "stdin", io.StringIO("")), mock.patch.object(app.sys, "stderr", io.StringIO()):
            self.assertIs(app.pick_account(quotas, cfg, {}, current_account="acc1", status_view=True), app._PICK_EOF)

    def test_pick_session_ctrl_a_ctrl_s_and_fallback(self):
        import io
        cfg = self._make_cfg()
        sid = "11111111-1111-1111-1111-111111111111"
        conv_rows = {sid: dict(id=sid, account="acc1", title="Fix bug", step_count=3, updated_at=1700000000.0, cwd="/tmp", status="IDLE")}
        tracked = {sid: dict(account="acc1", model="claude-sonnet-5-5-high", group="3p")}
        quotas = [self._make_quota("acc1", p_5h=60), self._make_quota("acc2", p_5h=95)]

        with tempfile.TemporaryDirectory() as tmp:
            store = app.Store(tmp)
            fake_tty = mock.MagicMock()
            fake_tty.isatty.return_value = True
            fake_tty.fileno.return_value = 0
            term_size = app.os.terminal_size((120, 30))

            fzf_calls = [
                mock.Mock(returncode=0, stdout=f"\nctrl-a\nline\tFix bug\twork1\t/tmp\t{sid}\n"),
                mock.Mock(returncode=130, stdout=""),
                mock.Mock(returncode=0, stdout=f"\nctrl-a\nline\tFix bug\twork1\t/tmp\t{sid}\n"),
                mock.Mock(returncode=0, stdout="work2 ...\tacc2\n"),
            ]
            with (
                mock.patch.object(app.sys, "stdin", fake_tty),
                mock.patch.object(app.sys, "stderr", fake_tty),
                mock.patch.object(app.os, "get_terminal_size", return_value=term_size),
                mock.patch.object(app.shutil, "which", return_value="/usr/bin/fzf"),
                mock.patch.dict(app.os.environ, {"TERM": "xterm-256color"}),
                mock.patch.object(app, "query_all", return_value=quotas) as qmock,
                mock.patch.object(app.subprocess, "run", side_effect=fzf_calls),
            ):
                choice = app.pick_session(conv_rows, tracked, cfg, "/tmp", store=store, focus_group="gemini")
            self.assertEqual(choice[:3], ("resume", sid, "acc2"))
            self.assertEqual(choice[3][2], "3p")
            qmock.assert_called_with(cfg, group="3p")

            fake_in = io.StringIO("2\n")
            fake_in.isatty = lambda: True
            fake_in.fileno = lambda: 0
            with (
                mock.patch.object(app.sys, "stdin", fake_in),
                mock.patch.object(app.sys, "stderr", fake_tty),
                mock.patch.object(app.os, "get_terminal_size", return_value=term_size),
                mock.patch.object(app.shutil, "which", return_value="/usr/bin/fzf"),
                mock.patch.dict(app.os.environ, {"TERM": "xterm-256color"}),
                mock.patch.object(app, "query_all", return_value=quotas),
                mock.patch.object(app.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=f"\nctrl-s\nline\tFix bug\twork1\t/tmp\t{sid}\n")),
            ):
                choice_s = app.pick_session(conv_rows, tracked, cfg, "/tmp", store=store, focus_group="gemini")
            self.assertEqual(choice_s[:3], ("resume", sid, "acc2"))

            fake_in2 = io.StringIO("1@work2\n")
            fake_in2.isatty = lambda: True
            fake_in2.fileno = lambda: 0
            with (
                mock.patch.object(app.sys, "stdin", fake_in2),
                mock.patch.object(app.sys, "stderr", io.StringIO()),
                mock.patch.object(app.os, "get_terminal_size", return_value=term_size),
                mock.patch.object(app.shutil, "which", return_value=None),
            ):
                choice_fb = app.pick_session(conv_rows, tracked, cfg, "/tmp", store=store)
            self.assertEqual(choice_fb, ("resume", sid, "acc2", None))

    def test_main_resume_reuses_prefetched_quotas_and_forces_chosen_account(self):
        import io
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            cfg = json.loads((app.ROOT / "settings.example.json").read_text())
            for name in ("acc1", "acc2"):
                home = root / name
                cfg["accounts"][name]["home"] = str(home)
                _init_profile_db(home, [(sid, "Task", 2, "2026-11-24", tmp)] if name == "acc1" else [])
            settings = root / "settings.json"
            settings.write_text(json.dumps(cfg))
            store = app.Store(root / "state")
            quotas = [self._make_quota("acc1", g_5h=90), self._make_quota("acc2", g_5h=80)]
            prefetched = (quotas, app.time.monotonic(), "gemini")
            stdout = io.StringIO()
            with (
                mock.patch.object(app.sys, "argv", ["agy-auto", "resume", "--dry-run", "--settings", str(settings), "--state-dir", str(store.path)]),
                mock.patch.object(app.sys, "stdout", stdout),
                mock.patch.object(app.sys, "stderr", io.StringIO()),
                mock.patch.object(app, "pick_session", return_value=("resume", sid, "acc2", prefetched)),
                mock.patch.object(app, "query_all") as qmock,
            ):
                code = app.main()
            self.assertEqual(code, 0)
            qmock.assert_not_called()
            out = json.loads(stdout.getvalue())
            self.assertEqual(out["account"], "acc2")
            self.assertEqual(out["sync_from"], "acc1")
            self.assertIn("手动指定账号", out["reason"])


if __name__ == "__main__":
    unittest.main()
