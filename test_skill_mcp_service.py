import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

import skill_mcp_service as sm


class TestSkillMcpService(unittest.TestCase):
    def test_parse_frontmatter(self):
        md = "---\nname: demo-skill\ndescription: >-\n  Line one\n  line two.\n---\n# Body\n"
        name, desc = sm.parse_skill_frontmatter(md)
        self.assertEqual(name, "demo-skill")
        self.assertEqual(desc, "Line one line two.")

    def test_skill_lifecycle_create_toggle_assign_delete(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            g_active = tmp / "global" / "skills"
            g_disabled = tmp / "global" / ".disabled_skills"
            proj = tmp / "my_project"
            proj.mkdir(parents=True)

            # Create global skill
            created = sm.create_new_skill(
                "my-tool", "Test skill", "# Steps", "global", None, g_active, g_disabled
            )
            self.assertTrue(created["ok"])

            # Assign (copy) to project
            assigned = sm.assign_skill(
                created["path"], "project", str(proj), False, g_active, g_disabled
            )
            self.assertTrue((proj / ".agents" / "skills" / "my-tool" / "SKILL.md").is_file())

            # Toggle disable & enable on global
            sm.toggle_skill("my-tool", "global", False, None, g_active, g_disabled)
            self.assertTrue((g_disabled / "my-tool" / "SKILL.md").is_file())
            self.assertFalse((g_active / "my-tool").exists())

            sm.toggle_skill("my-tool", "global", True, None, g_active, g_disabled)
            self.assertTrue((g_active / "my-tool" / "SKILL.md").is_file())

            # List both global and project
            all_skills = sm.list_all_skills(
                [{"project_id": "p1", "name": "my_project", "workspace_path": str(proj)}],
                g_active,
                g_disabled,
            )
            self.assertEqual(len(all_skills), 2)

            # Delete project copy
            sm.delete_skill("my-tool", "project", True, str(proj), g_active, g_disabled)
            self.assertFalse((proj / ".agents" / "skills" / "my-tool").exists())

    def test_mcp_config_parse_write_and_backup(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            mcp_file = tmp / "mcp_config.json"
            backups = tmp / "backups"

            parsed = sm.parse_mcp_json_snippet(
                json.dumps(
                    {
                        "mcpServers": {
                            "sqlite": {"command": "uvx", "args": ["mcp-server-sqlite"]},
                            "remote": {"url": "https://example.com/mcp"},
                        }
                    }
                )
            )
            self.assertEqual(set(parsed.keys()), {"sqlite", "remote"})

            sm.write_mcp_config({"mcpServers": parsed}, mcp_file, backups)
            # Second write creates backup
            sm.write_mcp_config({"mcpServers": {"sqlite": parsed["sqlite"]}}, mcp_file, backups)
            self.assertEqual(len(list(backups.glob("mcp_config_*.json"))), 1)

            listed = sm.list_mcp_servers({"remote": parsed["remote"]}, mcp_file)
            self.assertEqual(len(listed["servers"]), 2)
            by_name = {s["name"]: s for s in listed["servers"]}
            self.assertTrue(by_name["sqlite"]["enabled"])
            self.assertFalse(by_name["remote"]["enabled"])
            self.assertEqual(by_name["remote"]["transport"], "http")

    def test_stdio_mcp_handshake_and_tools_probe(self):
        mock_server_code = (
            "import sys, json\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':'2024-11-05','serverInfo':{'name':'mock-mcp','version':'0.1'}}}), flush=True)\n"
            "    elif m == 'tools/list':\n"
            "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'tools':[{'name':'ping'},{'name':'echo'}]}}), flush=True)\n"
        )
        res = asyncio.run(
            sm.test_mcp_server_config(
                {"command": sys.executable, "args": ["-c", mock_server_code]},
                timeout=8.0,
            )
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["server_info"]["name"], "mock-mcp")
        self.assertEqual(res["tools_count"], 2)
        self.assertEqual(res["tools_sample"], ["ping", "echo"])


if __name__ == "__main__":
    unittest.main()
