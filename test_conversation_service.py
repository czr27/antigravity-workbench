import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import conversation_service as cs


class TestConversationService(unittest.TestCase):
    def _create_fixture(self, tmp: Path):
        db = tmp / "conversation_summaries.db"
        ann = tmp / "annotations"
        conv_dir = tmp / "conversations"
        brain = tmp / "brain"
        backups = tmp / "backups"
        ann.mkdir()
        conv_dir.mkdir()
        brain.mkdir()

        proj_dir = tmp / "proj_old"
        proj_dir.mkdir()
        (proj_dir / "readme.txt").write_text("hello", encoding="utf-8")

        enc_uri, colon_uri = cs.local_path_to_uris(str(proj_dir))
        conn = sqlite3.connect(str(db))
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id text PRIMARY KEY,
                title text,
                step_count integer,
                last_modified_time text,
                project_id text,
                workspace_uris text,
                status text,
                not_fully_idle integer,
                parent_conversation_id text
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE conversations_fts (
                conversation_id text,
                archived integer,
                workspace text,
                project text
            )
            """
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "cid-1",
                "Test Session",
                12,
                "2026-11-27T07:00:00Z",
                "proj-1",
                json.dumps([enc_uri]),
                "CASCADE_RUN_STATUS_IDLE",
                0,
                "",
            ),
        )
        conn.execute(
            "INSERT INTO conversations_fts VALUES (?, ?, ?, ?)",
            ("cid-1", 0, str(proj_dir), "proj-1"),
        )
        conn.commit()
        conn.close()

        # Single conv DB with protobuf blob
        cdb = conv_dir / "cid-1.db"
        cconn = sqlite3.connect(str(cdb))
        cconn.execute("CREATE TABLE trajectory_metadata_blob (id text PRIMARY KEY, data blob)")
        blob = cs._encode_protobuf(
            [
                (1, 2, cs._encode_protobuf([(1, 2, colon_uri.encode("utf-8")), (3, 2, b"")])),
                (7, 2, enc_uri.encode("utf-8")),
                (18, 2, b"proj-1"),
            ]
        )
        cconn.execute("INSERT INTO trajectory_metadata_blob VALUES ('main', ?)", (blob,))
        cconn.commit()
        cconn.close()

        return db, ann, conv_dir, brain, backups, proj_dir

    def test_uri_roundtrip(self):
        enc, col = cs.local_path_to_uris(r"E:\workspace\示例项目\demo tools")
        self.assertTrue(enc.startswith("file:///e%3A/"))
        self.assertTrue(col.startswith("file:///e:/"))
        self.assertEqual(cs.uri_to_local_path(enc), r"E:\workspace\示例项目\demo tools")

    def test_archive_move_and_update_path_with_folder_move(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, ann, conv_dir, brain, backups, proj_dir = self._create_fixture(tmp)

            # Archive & restore
            cs.set_conversation_archived("cid-1", True, db, ann, backups)
            res = cs.list_projects_and_conversations(True, None, None, db, ann)
            self.assertTrue(res["conversations"][0]["archived"])

            cs.set_conversation_archived("cid-1", False, db, ann, backups)
            res = cs.list_projects_and_conversations(True, None, None, db, ann)
            self.assertFalse(res["conversations"][0]["archived"])

            # Update project path WITH folder move
            new_dir = tmp / "proj_new"
            upd = cs.update_project_path("proj-1", str(new_dir), True, db, conv_dir, backups)
            self.assertTrue(upd["moved_folder"])
            self.assertFalse(proj_dir.exists())
            self.assertTrue((new_dir / "readme.txt").exists())

            # Move conversation to outside-of-project
            mv = cs.move_conversation("cid-1", cs.OUTSIDE_PROJECT_ID, "", db, conv_dir, backups)
            self.assertEqual(mv["project_id"], cs.OUTSIDE_PROJECT_ID)
            res2 = cs.list_projects_and_conversations(True, None, None, db, ann)
            self.assertEqual(res2["conversations"][0]["project_id"], cs.OUTSIDE_PROJECT_ID)

            # Backups created
            self.assertGreaterEqual(len(list(backups.glob("conversation_summaries_*.db"))), 3)

    def test_transcript_metrics_context_and_tps(self):
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            log_dir = brain / "cid-m" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            lines = [
                {"step_index": 1, "type": "USER_INPUT", "created_at": "2026-11-27T07:00:00Z"},
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-27T07:00:05Z",
                    "model": "gemini-4-neon-medium",
                    "input_tokens": 2000,
                    "cache_read_tokens": 8000,
                    "output_tokens": 500,
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-27T07:00:15Z",
                    "model": "gemini-4-neon-medium",
                    "input_tokens": 1000,
                    "cache_read_tokens": 19000,
                    "output_tokens": 1000,
                },
            ]
            (log_dir / "transcript.jsonl").write_text(
                "\n".join(json.dumps(x) for x in lines), encoding="utf-8"
            )
            m = cs.get_conversation_metrics("cid-m", brain)
            self.assertTrue(m["has_transcript"])
            self.assertEqual(m["summary"]["current_context_tokens"], 20000)
            self.assertEqual(m["summary"]["peak_context_tokens"], 20000)
            self.assertEqual(m["summary"]["avg_cache_hit_rate"], 90.0)
            self.assertEqual(m["summary"]["avg_tps"], 100.0)
            self.assertEqual(len(m["series"]), 2)

    def test_clone_conversation_rewrites_ids_and_preserves_context(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, ann, conv_dir, brain, backups, proj_dir = self._create_fixture(tmp)

            # Use a valid 36-char UUID fixture for exact-length protobuf replacement
            old_cid = "11111111-1111-4111-8111-111111111111"
            old_tid = "22222222-2222-4222-8222-222222222222"
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE conversation_summaries SET conversation_id = ? WHERE conversation_id = 'cid-1'", (old_cid,))
            conn.execute("UPDATE conversations_fts SET conversation_id = ? WHERE conversation_id = 'cid-1'", (old_cid,))
            conn.commit()
            conn.close()

            cdb = conv_dir / f"{old_cid}.db"
            (conv_dir / "cid-1.db").rename(cdb)
            cc = sqlite3.connect(str(cdb))
            cc.execute("CREATE TABLE trajectory_meta (trajectory_id text PRIMARY KEY, cascade_id text)")
            cc.execute("INSERT INTO trajectory_meta VALUES (?, ?)", (old_tid, old_cid))
            cc.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_payload blob)")
            cc.execute("INSERT INTO steps VALUES (1, ?)", (f"ref:{old_cid}:{old_tid}".encode("utf-8"),))
            cc.commit()
            cc.close()

            (brain / old_cid).mkdir(parents=True)
            (brain / old_cid / "notes.md").write_text(f"path brain/{old_cid}/a.png", encoding="utf-8")

            res = cs.clone_conversation(
                source_cid=old_cid,
                new_title="Cloned Session",
                summaries_db=db,
                annotations_dir=ann,
                conv_dir=conv_dir,
                brain_dir=brain,
                backup_dir=backups,
            )
            new_cid = res["new_conversation_id"]
            self.assertNotEqual(new_cid, old_cid)
            self.assertEqual(res["project_id"], "proj-1")
            self.assertTrue((conv_dir / f"{new_cid}.db").is_file())
            self.assertTrue((ann / f"{new_cid}.pbtxt").is_file())
            self.assertIn(new_cid, (brain / new_cid / "notes.md").read_text(encoding="utf-8"))

            # Verify internal IDs inside cloned conv DB were rewritten cleanly
            nc = sqlite3.connect(str(conv_dir / f"{new_cid}.db"))
            tmeta = nc.execute("SELECT trajectory_id, cascade_id FROM trajectory_meta").fetchone()
            payload = nc.execute("SELECT step_payload FROM steps WHERE idx = 1").fetchone()[0]
            nc.close()
            self.assertEqual(tmeta[1], new_cid)
            self.assertNotEqual(tmeta[0], old_tid)
            self.assertIn(new_cid.encode("utf-8"), payload)
            self.assertIn(tmeta[0].encode("utf-8"), payload)
            self.assertNotIn(old_cid.encode("utf-8"), payload)

    def test_context_view_and_edit_checkpoint_and_user_input(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, ann, conv_dir, brain, backups, proj_dir = self._create_fixture(tmp)

            cdb = conv_dir / "cid-1.db"
            cc = sqlite3.connect(str(cdb))
            cc.execute("CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, step_payload blob)")

            # Step 1: USER_INPUT (type 14) -> field 19 -> sub 2 + sub 3.1
            u_inner = cs._encode_protobuf(
                [
                    (2, 2, b"old user prompt"),
                    (3, 2, cs._encode_protobuf([(1, 2, b"old user prompt")])),
                ]
            )
            u_payload = cs._encode_protobuf([(19, 2, u_inner)])
            cc.execute("INSERT INTO steps VALUES (1, 14, ?)", (u_payload,))

            # Step 2: CHECKPOINT (type 23) -> field 30 -> sub 5
            cp_inner = cs._encode_protobuf([(5, 2, b"<summary>old summary</summary>")])
            cp_payload = cs._encode_protobuf([(30, 2, cp_inner)])
            cc.execute("INSERT INTO steps VALUES (2, 23, ?)", (cp_payload,))
            cc.commit()
            cc.close()

            ctx = cs.get_conversation_context_steps("cid-1", conv_dir, db)
            self.assertEqual(ctx["total_items"], 2)
            self.assertEqual(ctx["last_checkpoint_step"], 2)
            self.assertFalse(ctx["items"][0]["in_active_window"])
            self.assertTrue(ctx["items"][1]["in_active_window"])

            # Edit checkpoint summary with a longer UTF-8 string
            new_summary = "<summary>新的自定义压缩摘要内容，长度完全不同！</summary>"
            upd = cs.update_conversation_context_step(
                "cid-1", 2, new_summary, conv_dir, db, brain, backups
            )
            self.assertTrue(upd["ok"])
            self.assertTrue(len(list(backups.glob("conv_*.db"))) >= 1)

            ctx2 = cs.get_conversation_context_steps("cid-1", conv_dir, db)
            self.assertEqual(ctx2["items"][1]["text"], new_summary)

            # Edit user input
            cs.update_conversation_context_step(
                "cid-1", 1, "updated prompt 123", conv_dir, db, brain, backups
            )
            ctx3 = cs.get_conversation_context_steps("cid-1", conv_dir, db)
            self.assertEqual(ctx3["items"][0]["text"], "updated prompt 123")

    def test_hide_restore_rename_and_sync_project_config(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db, ann, conv_dir, brain, backups, proj_dir = self._create_fixture(tmp)
            pdir = tmp / "projects"
            hdir = tmp / ".hidden_projects"
            pdir.mkdir()
            cfg = {
                "id": "proj-1",
                "name": "Old Name",
                "projectResources": {"resources": [{"folderUri": "file:///e%3A/old"}]},
            }
            (pdir / "proj-1.json").write_text(json.dumps(cfg), encoding="utf-8")

            # Rename syncs to project json
            self.assertTrue(cs.rename_project_config("proj-1", "New Name", pdir, hdir))
            self.assertEqual(json.loads((pdir / "proj-1.json").read_text(encoding="utf-8"))["name"], "New Name")

            # Hide sets archived=True in projects/<pid>.json AND archives active convs
            hres = cs.set_project_hidden("proj-1", True, pdir, hdir, db, ann, backups)
            self.assertTrue((pdir / "proj-1.json").is_file())
            self.assertTrue(json.loads((pdir / "proj-1.json").read_text(encoding="utf-8"))["archived"])
            self.assertEqual(hres["affected_conversations"], ["cid-1"])
            listed = cs.list_projects_and_conversations(True, None, None, db, ann, pdir, hdir)
            self.assertTrue(listed["projects"][0]["hidden"])
            self.assertTrue(listed["conversations"][0]["archived"])

            # Restore removes archived flag AND unarchives previously hidden convs
            cs.set_project_hidden("proj-1", False, pdir, hdir, db, ann, backups, hres["affected_conversations"])
            self.assertNotIn("archived", json.loads((pdir / "proj-1.json").read_text(encoding="utf-8")))
            listed2 = cs.list_projects_and_conversations(True, None, None, db, ann, pdir, hdir)
            self.assertFalse(listed2["projects"][0]["hidden"])
            self.assertFalse(listed2["conversations"][0]["archived"])


if __name__ == "__main__":
    unittest.main()
