import json
import tempfile
import unittest
from pathlib import Path

import antigravity_switcher as sw


class TestAntigravitySwitcher(unittest.TestCase):
    def test_build_credential_payload(self):
        raw = sw.build_credential_payload(
            access_token="ya29.test",
            refresh_token="1//0e_test",
            expiry_timestamp=1800000000,
            id_token="id.tok",
        )
        data = json.loads(raw)
        self.assertEqual(data["auth_method"], "consumer")
        self.assertEqual(data["token"]["access_token"], "ya29.test")
        self.assertEqual(data["token"]["refresh_token"], "1//0e_test")
        self.assertEqual(data["token"]["token_type"], "Bearer")
        self.assertTrue(data["token"]["expiry"].endswith("Z"))
        self.assertEqual(data["id_token"], "id.tok")

    def test_write_fallback_and_cli_without_touching_system_cred(self):
        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td)
            (gdir / "antigravity-cli").mkdir()
            res = sw.write_antigravity_switch_credentials(
                access_token="ya29.abc",
                refresh_token="1//0e_abc",
                expiry_timestamp=1800000000,
                email="test@gmail.com",
                gemini_dir=gdir,
                write_system_cred=False,
                sync_legacy_db=False,
            )
            self.assertTrue(res["ok"])
            fb = json.loads((gdir / sw.DESKTOP_FALLBACK_FILE).read_text(encoding="utf-8"))
            cli = json.loads((gdir / "antigravity-cli" / "antigravity-oauth-token").read_text(encoding="utf-8"))
            self.assertEqual(fb["token"]["refresh_token"], "1//0e_abc")
            self.assertEqual(cli["token"]["access_token"], "ya29.abc")


if __name__ == "__main__":
    unittest.main()
