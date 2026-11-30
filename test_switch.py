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


if __name__ == "__main__":
    unittest.main()
