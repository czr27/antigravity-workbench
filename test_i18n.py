import re
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

import app as workbench_app
import conversation_service as cs
from i18n import reset_lang, set_lang, tr


class TestBilingualI18n(unittest.TestCase):
    def test_tr_helper_and_contextvar(self):
        self.assertEqual(tr("中文", "English"), "中文")
        tok = set_lang("en")
        try:
            self.assertEqual(tr("中文", "English"), "English")
        finally:
            reset_lang(tok)
        self.assertEqual(tr("中文", "English"), "中文")

    def test_http_x_lang_header_translates_backend_errors(self):
        client = TestClient(workbench_app.app)
        res_zh = client.post(
            "/api/mcp/upsert",
            headers={"X-Lang": "zh"},
            json={"name": "", "config": {}, "enabled": True},
        )
        self.assertEqual(res_zh.status_code, 400)
        self.assertIn("不能为空", res_zh.json()["detail"])

        res_en = client.post(
            "/api/mcp/upsert",
            headers={"X-Lang": "en"},
            json={"name": "", "config": {}, "enabled": True},
        )
        self.assertEqual(res_en.status_code, 400)
        self.assertIn("cannot be empty", res_en.json()["detail"])

    def test_frontend_i18n_keys_complete_and_no_untranslated_js_literals(self):
        base = Path(__file__).resolve().parent
        i18n_js = (base / "static" / "i18n.js").read_text(encoding="utf-8")
        index_html = (base / "static" / "index.html").read_text(encoding="utf-8")

        zh_block = re.search(r"\bzh:\s*\{(.*?)\n    \},\s*\n    en:\s*\{", i18n_js, re.S)
        en_block = re.search(r"\ben:\s*\{(.*?)\n    \}\s*\n  \};", i18n_js, re.S)
        self.assertIsNotNone(zh_block)
        self.assertIsNotNone(en_block)

        key_re = re.compile(r"^\s*'([^']+)'\s*:", re.M)
        zh_keys = set(key_re.findall(zh_block.group(1)))
        en_keys = set(key_re.findall(en_block.group(1)))
        self.assertEqual(zh_keys, en_keys, f"Key mismatch: zh-en={zh_keys - en_keys}, en-zh={en_keys - zh_keys}")

        # Every data-i18n* attribute and t('...') call in index.html must exist in dictionary
        attr_keys = set(
            re.findall(
                r'data-i18n(?:-(?:html|placeholder|title|aria-label))?="([^"]+)"',
                index_html,
            )
        )
        missing_attr = attr_keys - zh_keys
        self.assertEqual(missing_attr, set(), f"Missing HTML data-i18n keys: {missing_attr}")

        js_part = index_html.split('<script src="/static/i18n.js"></script>', 1)[1]
        t_call_keys = set(re.findall(r"\bt\(\s*'([a-zA-Z0-9_.]+)'", js_part))
        missing_js = t_call_keys - zh_keys
        self.assertEqual(missing_js, set(), f"Missing JS t() keys: {missing_js}")

        # Strip JS comments and intentional dual-language fallback checks in display* helpers,
        # then verify no hardcoded Chinese UI strings remain in inline script.
        cleaned_js = re.sub(r"//.*", "", js_part)
        cleaned_js = re.sub(r"/\*.*?\*/", "", cleaned_js, flags=re.S)
        cleaned_js = cleaned_js.replace("'无项目 (默认区)'", "").replace("'(未命名会话)'", "")
        chinese_left = re.findall(r"[\u4e00-\u9fff]+", cleaned_js)
        self.assertEqual(chinese_left, [], f"Untranslated Chinese in inline JS: {chinese_left}")

    def test_project_token_stats_and_cache_hit_aggregation(self):
        import json
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            db = tmp / "conversation_summaries.db"
            ann = tmp / "annotations"
            pdir = tmp / "projects"
            hdir = tmp / "hidden"
            cdir = tmp / "convs"
            brain = tmp / "brain"
            for d in (ann, pdir, hdir, cdir, brain):
                d.mkdir()

            conn = sqlite3.connect(str(db))
            conn.execute(
                "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY, title text, step_count integer, last_modified_time text, project_id text, workspace_uris text, status text, not_fully_idle integer, parent_conversation_id text)"
            )
            conn.execute(
                "CREATE TABLE conversations_fts (conversation_id text, archived integer, workspace text, project text)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES ('c1', '', 3, '2026-11-27T10:00:00Z', '', '', 'CASCADE_RUN_STATUS_IDLE', 0, '')"
            )
            conn.execute("INSERT INTO conversations_fts VALUES ('c1', 0, '', '')")
            conn.commit()
            conn.close()

            log_dir = brain / "c1" / ".system_generated" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "transcript.jsonl").write_text(
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 500,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

            tok = set_lang("en")
            try:
                res = cs.list_projects_and_conversations(
                    True, None, None, db, ann, pdir, hdir, cdir, brain
                )
            finally:
                reset_lang(tok)

            self.assertEqual(res["stats"]["total_tokens"], 1500)
            self.assertEqual(res["stats"]["avg_cache_hit_rate"], 80.0)
            self.assertEqual(res["conversations"][0]["title"], "(Untitled Session)")
            self.assertEqual(res["projects"][0]["name"], "No Project (Default)")


if __name__ == "__main__":
    unittest.main()
