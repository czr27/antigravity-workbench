import asyncio
import unittest
from unittest.mock import patch
import scheduler
from scheduler import (
    evaluate_condition,
    execute_command_sync,
    execute_commands_sync,
    is_in_cooldown,
    normalize_commands,
    render_command,
    sort_pending_triggers,
)


class TestScheduler(unittest.TestCase):
    def test_increased(self):
        self.assertFalse(evaluate_condition("increased", 80, None, 1))
        self.assertFalse(evaluate_condition("increased", 80, 80, 1))
        self.assertFalse(evaluate_condition("increased", 70, 80, 1))
        self.assertTrue(evaluate_condition("increased", 90, 80, 1))
        self.assertFalse(evaluate_condition("increased", 14, 13, 2))
        self.assertTrue(evaluate_condition("increased", 15, 13, 2))

    def test_reset_to_100(self):
        self.assertFalse(evaluate_condition("reset_to_100", 100, None))
        self.assertFalse(evaluate_condition("reset_to_100", 100, 100))
        self.assertTrue(evaluate_condition("reset_to_100", 100, 90))

    def test_thresholds(self):
        self.assertTrue(evaluate_condition("gte", 80, 50, 80))
        self.assertFalse(evaluate_condition("gte", 79, 50, 80))
        self.assertTrue(evaluate_condition("lte", 20, 50, 20))
        self.assertFalse(evaluate_condition("lte", 21, 50, 20))

    def test_render_command_placeholders(self):
        cmd = 'notify.exe --acc {account} --m {model} --q {quota} --raw {"a":1}'
        rendered = render_command(cmd, "user@gmail.com", "gemini:weekly", 93)
        self.assertEqual(
            rendered,
            'notify.exe --acc user@gmail.com --m gemini:weekly --q 93% --raw {"a":1}',
        )

    def test_global_cooldown(self):
        self.assertFalse(is_in_cooldown(1000.0, 0, now=1001.0))
        self.assertFalse(is_in_cooldown(None, 60, now=1001.0))
        self.assertTrue(is_in_cooldown(1000.0, 60, now=1059.9))
        self.assertFalse(is_in_cooldown(1000.0, 60, now=1060.0))

    def test_execute_command(self):
        cmd = render_command("echo {account} {model} {quota}", "a@b.com", "gemini:5h", 85)
        res = execute_command_sync(cmd)
        self.assertTrue(res["success"])
        self.assertIn("a@b.com gemini:5h 85%", res["stdout"])

    def test_execute_command_timeout_ms(self):
        res = execute_command_sync('python -c "import time; time.sleep(3)"', timeout_ms=500)
        self.assertFalse(res["success"])
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["returncode"], -1)
        self.assertIn("500ms", res["stderr"])

    def test_multi_commands(self):
        self.assertEqual(normalize_commands("echo 1", None), ["echo 1"])
        self.assertEqual(normalize_commands("", ["  echo a ", "", "echo b"]), ["echo a", "echo b"])
        res = execute_commands_sync(["echo step_one", "echo step_two"])
        self.assertTrue(res["success"])
        self.assertEqual(len(res["steps"]), 2)
        self.assertIn("step_one", res["stdout"])
        self.assertIn("step_two", res["stdout"])

    def test_utf8_non_gbk_output(self):
        # Verify Python 3.7 Windows subprocess does not raise IndexError on UTF-8/emoji bytes
        res = execute_command_sync(
            'python -c "import sys; sys.stdout.buffer.write(\'OK ✅ 中文\\n\'.encode(\'utf-8\'))"'
        )
        self.assertTrue(res["success"])
        self.assertIn("OK ✅ 中文", res["stdout"])

    def test_priority_order_and_per_account_cooldown(self):
        executed = []

        async def fake_refresh(rt):
            return {"access_token": "tok-" + rt}

        async def fake_quota(at):
            return {"buckets": {"gemini:5h": 90, "gemini:weekly": 90}, "models": []}

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "trigger_cooldown_seconds": 60,
            "cooldown_scope": "per_account",
            "last_global_trigger_at": None,
            "accounts": [
                {"id": "a1", "email": "a1@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 50, "gemini:weekly": 50}}},
                {"id": "a2", "email": "a2@test.com", "refresh_token": "rt2", "enabled": True, "quota": {"buckets": {"gemini:5h": 50, "gemini:weekly": 50}}},
            ],
            "tasks": [
                {"id": "t1", "name": "low-a1", "account_id": "a1", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 1, "command": "cmd_low_a1", "enabled": True},
                {"id": "t2", "name": "high-a2", "account_id": "a2", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 10, "command": "cmd_high_a2", "enabled": True},
                {"id": "t3", "name": "mid-a1", "account_id": "a1", "model_key": "gemini:weekly", "condition": "increased", "threshold": 3, "priority": 5, "command": "cmd_mid_a1", "enabled": True},
            ],
            "logs": [],
        }

        async def fake_sleep(sec):
            pass

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=fake_quota), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            # Cycle 1: 50 -> 90 enters pending_confirm (not triggered yet)
            res1 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(res1["triggered"], 0)
            self.assertEqual(executed, [])
            # Cycle 2: still 90 vs preserved baseline 50 -> confirmed and triggered in priority order
            res = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        # High priority on a2 runs first, then mid priority on a1 runs (independent CD),
        # while low priority on a1 is skipped due to a1's cooldown.
        self.assertEqual(executed, ["cmd_high_a2", "cmd_mid_a1"])
        self.assertEqual(res["triggered"], 2)
        self.assertEqual(res["skipped"], 1)

    def test_glitch_spike_filtered_by_recheck(self):
        executed = []
        calls = {"count": 0}

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def glitch_then_real_quota(at):
            calls["count"] += 1
            if calls["count"] == 1:
                return {"buckets": {"gemini:5h": 100}, "models": []}
            return {"buckets": {"gemini:5h": 5}, "models": []}

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "free@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 5}}},
            ],
            "tasks": [
                {"id": "t1", "name": "c_g_5+", "account_id": "a1", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 0, "command": "notify", "enabled": True},
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=glitch_then_real_quota), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec):
            # Cycle 1: 5 -> 100 records pending_confirm with baseline_pct=5
            res1 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(res1["triggered"], 0)
            self.assertEqual(store["tasks"][0]["pending_confirm"]["baseline_pct"], 5)
            # Cycle 2: drops back to 5 -> compared against baseline 5, rejected as glitch
            res2 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(executed, [])
        self.assertEqual(res2["triggered"], 0)
        self.assertEqual(res2["skipped"], 1)
        self.assertNotIn("pending_confirm", store["tasks"][0])
        self.assertEqual(store["logs"][0]["type"], "task_skipped_glitch")

    def test_recheck_failure_keeps_baseline_and_skips(self):
        executed = []
        calls = {"count": 0}

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def spike_then_fail_then_confirm(at):
            calls["count"] += 1
            if calls["count"] == 1:
                return {"buckets": {"gemini:5h": 100}, "models": []}
            if calls["count"] <= 5:
                raise RuntimeError("timeout")
            return {"buckets": {"gemini:5h": 100}, "models": []}

        async def fake_sleep(sec):
            pass

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "free@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 5}}},
            ],
            "tasks": [
                {"id": "t1", "name": "c_g_5+", "account_id": "a1", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 0, "command": "notify", "enabled": True},
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=spike_then_fail_then_confirm), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            # Cycle 1: 5 -> 100 enters pending_confirm
            res1 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(res1["triggered"], 0)
            # Cycle 2: fetch fails -> pending_confirm preserved, nothing triggered
            res2 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(res2["triggered"], 0)
            self.assertEqual(store["tasks"][0]["pending_confirm"]["baseline_pct"], 5)
            # Cycle 3: fetch returns 100 -> compared against baseline 5, confirmed & triggered!
            res3 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(executed, ["notify"])
        self.assertEqual(res3["triggered"], 1)
        self.assertNotIn("pending_confirm", store["tasks"][0])

    def test_lte_and_reset_to_100_both_require_two_consecutive_cycles(self):
        executed = []
        seq = iter([
            {"buckets": {"gemini:5h": 15, "claude:5h": 100}, "models": []},
            {"buckets": {"gemini:5h": 15, "claude:5h": 100}, "models": []},
        ])

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def next_quota(at):
            return next(seq)

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "u@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 80, "claude:5h": 40}}},
            ],
            "tasks": [
                {"id": "t_lte", "name": "drop", "account_id": "a1", "model_key": "gemini:5h", "condition": "lte", "threshold": 20, "priority": 2, "command": "cmd_drop", "enabled": True},
                {"id": "t_100", "name": "full", "account_id": "a1", "model_key": "claude:5h", "condition": "reset_to_100", "threshold": 100, "priority": 1, "command": "cmd_full", "enabled": True},
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=next_quota), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec):
            # Cycle 1: both match for the first time -> enter pending_confirm, no trigger
            r1 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(r1["triggered"], 0)
            self.assertEqual(executed, [])
            # Cycle 2: both still match -> confirmed & triggered
            r2 = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(r2["triggered"], 2)
            self.assertEqual(executed, ["cmd_drop", "cmd_full"])

    def test_refresh_retries_three_times(self):
        attempts = {"count": 0}
        sleeps = []

        async def flaky_refresh(rt):
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise TimeoutError()
            return {"access_token": "tok"}

        async def ok_quota(at):
            return {"buckets": {"gemini:5h": 80}, "models": []}

        async def fake_sleep(sec):
            sleeps.append(sec)

        store = {
            "accounts": [{"id": "a1", "email": "a1@test.com", "refresh_token": "rt1", "enabled": True}],
            "tasks": [],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=flaky_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=ok_quota), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            res = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(res["refreshed"], 1)
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(sleeps, [5, 5])
        self.assertIsNone(store["accounts"][0]["last_error"])

    def test_weekly_zero_overrides_5h_quota_and_reset_time(self):
        from quota_fetcher import _aggregate_buckets_with_reset

        summary = {
            "groups": [
                {
                    "buckets": [
                        {"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.0, "resetTime": "2026-12-03T11:00:00Z"},
                        {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.65, "resetTime": "2026-11-27T15:00:00Z"},
                    ]
                },
                {
                    "buckets": [
                        {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.0, "resetTime": "2026-11-28T01:36:02Z"},
                        {"bucketId": "3p-5h", "window": "5h", "remainingFraction": 0.4, "resetTime": "2026-11-27T13:00:00Z"},
                    ]
                },
            ]
        }
        buckets, resets = _aggregate_buckets_with_reset([], summary)
        self.assertEqual(buckets["gemini:5h"], 0)
        self.assertEqual(resets["gemini:5h"], "2026-12-03T11:00:00Z")
        self.assertEqual(buckets["claude:5h"], 0)
        self.assertEqual(resets["claude:5h"], "2026-11-28T01:36:02Z")

    def test_quota_history_record_prune_and_ranges(self):
        base = 1700000000
        store = {
            "accounts": [
                {
                    "id": "a1",
                    "email": "a1@test.com",
                    "quota": {"buckets": {"gemini:5h": 50, "gemini:weekly": 80, "claude:5h": 40, "claude:weekly": 70}},
                    "last_refreshed_at": base,
                },
                {
                    "id": "a2",
                    "email": "a2@test.com",
                    "quota": {"buckets": {"gemini:5h": 100, "gemini:weekly": 100, "claude:5h": 100, "claude:weekly": 100}},
                    "last_refreshed_at": base,
                },
            ],
            "quota_history": {},
        }
        # Record points at -35d (should be pruned), -10d, -5d, -1d
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 10}}, ts=base - 35 * 86400)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 20}}, ts=base - 10 * 86400)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 60}}, ts=base - 5 * 86400)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 90}}, ts=base - 1 * 86400)

        # -35d point must be pruned by 31d retention
        self.assertEqual(len(store["quota_history"]["a1"]), 3)

        h3 = scheduler.get_quota_history(store, range_key="3d", now_ts=base)
        self.assertEqual(len(h3["series"]["a1"]), 1)
        self.assertEqual(h3["series"]["a1"][0]["gemini:5h"], 90)
        # a2 has no history yet, should be seeded from current quota
        self.assertEqual(len(h3["series"]["a2"]), 1)
        self.assertEqual(h3["series"]["a2"][0]["gemini:5h"], 100)

        h7 = scheduler.get_quota_history(store, range_key="7d", now_ts=base)
        self.assertEqual(len(h7["series"]["a1"]), 2)

        h30 = scheduler.get_quota_history(store, range_key="1month", now_ts=base)
        self.assertEqual(len(h30["series"]["a1"]), 3)

        # Verify 10h and 3d keep all raw recorded refresh points without downsampling
        slot_base = (base // 600) * 600 - 3600
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 71}}, ts=slot_base + 10)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 72}}, ts=slot_base + 130)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 73}}, ts=slot_base + 250)

        h10 = scheduler.get_quota_history(store, account_id="a1", range_key="10h", now_ts=base)
        self.assertEqual([p["gemini:5h"] for p in h10["series"]["a1"]], [71, 72, 73])

        h3_raw = scheduler.get_quota_history(store, account_id="a1", range_key="3d", now_ts=base)
        self.assertEqual([p["gemini:5h"] for p in h3_raw["series"]["a1"]], [90, 71, 72, 73])

    def test_gemini_web_cookie_normalize_and_html_parse(self):
        from quota_fetcher import (
            CookieInvalidError,
            _check_httponly_cookies,
            normalize_web_cookie_input,
            parse_gemini_web_usage_html,
        )

        # Copy as cURL with /u/1/ and -b
        curl_cmd = (
            "curl 'https://gemini.google.com/u/1/usage?pageId=none' \\\n"
            "  -H 'accept: text/html' \\\n"
            "  -b 'SID=abc; __Secure-1PSID=xyz; SIDCC=123'"
        )
        ck, idx = normalize_web_cookie_input(curl_cmd)
        self.assertEqual(ck, "SID=abc; __Secure-1PSID=xyz; SIDCC=123")
        self.assertEqual(idx, 1)

        # Console document.cookie with surrounding single quotes -> missing HttpOnly
        ck2, _ = normalize_web_cookie_input("'SID=abc; SAPISID=def; SIDCC=123'")
        self.assertEqual(ck2, "SID=abc; SAPISID=def; SIDCC=123")
        with self.assertRaises(CookieInvalidError):
            _check_httponly_cookies(ck2)

        # Parse Relay SSR preload HTML
        chunk_data = [
            {
                "data": {
                    "viewer": {
                        "rpcs": {
                            "getUsageInfo": {
                                "subscriptionTier": "TIER1",
                                "pools": [
                                    {
                                        "poolType": "GXU_FIVE_HOURLY",
                                        "percentageUsed": 0.54,
                                        "gxu": {"windowRefreshesAt": "2026-11-28T08:01:45.785825Z"},
                                    },
                                    {
                                        "poolType": "GXU_WEEKLY",
                                        "percentageUsed": 0.02764756,
                                        "gxu": {"windowRefreshesAt": "2026-12-04T17:01:45.785937Z"},
                                    },
                                ],
                                "useOverageAiCredits": False,
                            }
                        }
                    }
                }
            }
        ]
        import json as _json
        payload = _json.dumps({"events": [{"id": "usage:0", "kind": "chunk", "chunk": _json.dumps(chunk_data)}]})
        html = f'<script type="application/json" data-bg3-relay-preload>{payload}</script>'
        parsed = parse_gemini_web_usage_html(html)
        self.assertEqual(parsed["buckets"]["gemini-web:5h"], 46)
        self.assertEqual(parsed["buckets"]["gemini-web:weekly"], 97)
        self.assertEqual(parsed["bucket_reset_times"]["gemini-web:5h"], "2026-11-28T08:01:45.785825Z")
        self.assertEqual(parsed["subscription_tier"], "TIER1")

    def test_web_cookie_invalid_debounce_stops_polling_and_triggers_once(self):
        executed = []
        web_calls = {"count": 0}

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def ok_ag_quota(at):
            return {"buckets": {"gemini:5h": 80}, "models": []}

        async def failing_web_quota(cookie, authuser=0, expected_email=None):
            web_calls["count"] += 1
            raise scheduler.CookieInvalidError("expired")

        async def fake_sleep(sec):
            pass

        def fake_exec(cmds, env_extra=None):
            executed.append((cmds[0], env_extra.get("WAKEUP_MODEL")))
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {
                    "id": "a1",
                    "email": "u1@test.com",
                    "refresh_token": "rt1",
                    "web_cookie": "__Secure-1PSID=bad",
                    "web_cookie_status": "valid",
                    "enabled": True,
                }
            ],
            "tasks": [
                {
                    "id": "t_inv",
                    "name": "inv_alert",
                    "account_id": "a1",
                    "model_key": "any",
                    "condition": "account_invalid",
                    "threshold": 0,
                    "priority": 10,
                    "command": "alert {account} {model}",
                    "enabled": True,
                }
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=ok_ag_quota), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=failing_web_quota), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            # Cycle 1: fails once -> debounce not reached yet
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(store["accounts"][0]["web_fail_streak"], 1)
            self.assertNotEqual(store["accounts"][0]["web_cookie_status"], "invalid")
            self.assertEqual(executed, [])

            # Cycle 2: fails twice -> marked invalid & triggers account_invalid once
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(store["accounts"][0]["web_cookie_status"], "invalid")
            self.assertEqual(len(executed), 1)
            self.assertEqual(executed[0], ("alert u1@test.com gemini-web", "gemini-web"))

            # Cycle 3: invalid cookie must NOT be polled anymore
            calls_before = web_calls["count"]
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(web_calls["count"], calls_before)
            self.assertEqual(len(executed), 1)

    def test_ag_invalid_debounce_triggers_once(self):
        executed = []

        async def fail_refresh(rt):
            raise RuntimeError("invalid_grant")

        async def fake_sleep(sec):
            pass

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "ag@test.com", "refresh_token": "rt_bad", "enabled": True}
            ],
            "tasks": [
                {
                    "id": "t_ag",
                    "name": "ag_inv",
                    "account_id": "a1",
                    "model_key": "antigravity",
                    "condition": "account_invalid",
                    "threshold": 0,
                    "priority": 5,
                    "command": "notify {account} {model}",
                    "enabled": True,
                }
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fail_refresh), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(executed, [])
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(executed, ["notify ag@test.com antigravity"])
            # Cycle 3: already notified, should not spam
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
            self.assertEqual(executed, ["notify ag@test.com antigravity"])

    def test_shared_session_cookie_sync_and_dedup(self):
        from quota_fetcher import (
            _parse_cookie_dict,
            normalize_web_cookie_input,
            sync_shared_session_cookies,
        )

        # Deduplicate repeated cookie paste
        dup_ck, _ = normalize_web_cookie_input("SID=a; __Secure-1PSID=s1; SID=a; __Secure-1PSID=s1")
        self.assertEqual(dup_ck, "SID=a; __Secure-1PSID=s1")

        acc0 = {
            "id": "a0",
            "email": "u0@test.com",
            "web_cookie": "__Secure-1PSID=same_psid; __Secure-1PSIDTS=new_ts; SIDCC=new_sidcc",
            "web_cookie_status": "valid",
        }
        acc1 = {
            "id": "a1",
            "email": "u1@test.com",
            "web_cookie": "__Secure-1PSID=same_psid; __Secure-1PSIDTS=old_ts; SIDCC=old_sidcc; OTHER=keep",
            "web_cookie_status": "invalid",
            "web_fail_streak": 2,
            "web_invalid_notified": True,
        }
        acc2 = {
            "id": "a2",
            "email": "other@test.com",
            "web_cookie": "__Secure-1PSID=diff_psid; __Secure-1PSIDTS=keep_ts; SIDCC=keep_sidcc",
            "web_cookie_status": "valid",
        }
        accounts = [acc0, acc1, acc2]

        synced = sync_shared_session_cookies(accounts, acc0, acc0["web_cookie"], reset_invalid=True)
        self.assertEqual(synced, 1)

        jar1 = _parse_cookie_dict(acc1["web_cookie"])
        self.assertEqual(jar1["__Secure-1PSIDTS"], "new_ts")
        self.assertEqual(jar1["SIDCC"], "new_sidcc")
        self.assertEqual(jar1["OTHER"], "keep")
        self.assertEqual(acc1["web_cookie_status"], "valid")
        self.assertEqual(acc1["web_fail_streak"], 0)
        self.assertFalse(acc1["web_invalid_notified"])

        # Different session must stay untouched
        jar2 = _parse_cookie_dict(acc2["web_cookie"])
        self.assertEqual(jar2["__Secure-1PSIDTS"], "keep_ts")
        self.assertEqual(jar2["SIDCC"], "keep_sidcc")

    def test_rotate_cookies_fallback_recovers_expired_ts(self):
        import quota_fetcher

        calls = []

        async def fake_single(client, clean_cookie, idx):
            calls.append((idx, clean_cookie))
            if "new_ts_val" in clean_cookie:
                parsed = {
                    "buckets": {"gemini-web:5h": 85, "gemini-web:weekly": 90},
                    "bucket_reset_times": {"gemini-web:5h": "", "gemini-web:weekly": ""},
                    "models": [],
                }
                return parsed, "<html>u0@test.com</html>", f"https://gemini.google.com/u/{idx}/usage", [], 200, ""
            raise quota_fetcher.CookieInvalidError("redirected to accounts.google.com")

        async def fake_rotate(cookie, client=None):
            return cookie.replace("old_ts_val", "new_ts_val"), True

        with patch.object(quota_fetcher, "_fetch_gemini_web_single", side_effect=fake_single), \
             patch.object(quota_fetcher, "rotate_google_cookies", side_effect=fake_rotate):
            res = asyncio.run(
                quota_fetcher.fetch_gemini_web_quota(
                    "__Secure-1PSID=psid_1; __Secure-1PSIDTS=old_ts_val",
                    authuser=0,
                    expected_email="u0@test.com",
                )
            )
            self.assertTrue(res["cookie_rotated"])
            self.assertIn("new_ts_val", res["updated_cookie"])
            self.assertEqual(res["buckets"]["gemini-web:5h"], 85)
            self.assertEqual(len(calls), 2)

    def test_merge_set_cookies_ignores_deletion_directives(self):
        from quota_fetcher import _merge_set_cookies, _parse_cookie_dict

        orig = "__Secure-1PSID=psid1; __Secure-1PSIDTS=valid_ts; SIDCC=old_sidcc"
        merged = _merge_set_cookies(
            orig,
            [
                "__Secure-1PSIDTS=; Max-Age=0; Path=/",
                "SIDCC=fresh_sidcc; Path=/; Secure",
            ],
        )
        jar = _parse_cookie_dict(merged)
        self.assertEqual(jar["__Secure-1PSIDTS"], "valid_ts")
        self.assertEqual(jar["SIDCC"], "fresh_sidcc")

    def test_proactive_rotate_runs_once_per_shared_session(self):
        import time

        rotate_calls = []

        async def fake_rotate(cookie, client=None):
            rotate_calls.append(cookie)
            return cookie.replace("old_ts", "rotated_ts"), True

        async def fake_web_quota(cookie, authuser=0, expected_email=None):
            return {
                "buckets": {"gemini-web:5h": 100, "gemini-web:weekly": 100},
                "bucket_reset_times": {"gemini-web:5h": "", "gemini-web:weekly": ""},
                "models": [],
                "matched_authuser": authuser,
                "updated_cookie": cookie,
                "cookie_rotated": False,
            }

        stale_ts = int(time.time()) - 3600
        store = {
            "accounts": [
                {
                    "id": "a0",
                    "email": "u0@test.com",
                    "web_cookie": "__Secure-1PSID=shared_1; __Secure-1PSIDTS=old_ts",
                    "web_authuser": 0,
                    "web_cookie_status": "valid",
                    "web_cookie_rotated_at": stale_ts,
                    "enabled": True,
                },
                {
                    "id": "a1",
                    "email": "u1@test.com",
                    "web_cookie": "__Secure-1PSID=shared_1; __Secure-1PSIDTS=old_ts",
                    "web_authuser": 1,
                    "web_cookie_status": "valid",
                    "web_cookie_rotated_at": stale_ts,
                    "enabled": True,
                },
            ],
            "tasks": [],
            "logs": [],
        }

        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        # Shared session must only call RotateCookies once, and both accounts get the rotated cookie
        self.assertEqual(len(rotate_calls), 1)
        self.assertIn("rotated_ts", store["accounts"][0]["web_cookie"])
        self.assertIn("rotated_ts", store["accounts"][1]["web_cookie"])
        self.assertGreater(store["accounts"][0]["web_cookie_rotated_at"], stale_ts)
        self.assertGreater(store["accounts"][1]["web_cookie_rotated_at"], stale_ts)

    def test_invalid_cookie_skips_rotate_and_same_crx_cookie_then_recovers_on_new(self):
        import time

        rotate_calls = []
        fetch_calls = []

        async def fake_rotate(cookie, client=None):
            rotate_calls.append(cookie)
            return cookie, False

        async def fake_web_quota(cookie, authuser=0, expected_email=None):
            fetch_calls.append(cookie)
            if "fresh_crx" in cookie:
                return {
                    "buckets": {"gemini-web:5h": 95, "gemini-web:weekly": 95},
                    "bucket_reset_times": {"gemini-web:5h": "", "gemini-web:weekly": ""},
                    "models": [],
                    "matched_authuser": authuser,
                    "updated_cookie": cookie,
                    "cookie_rotated": False,
                }
            raise scheduler.CookieInvalidError("expired")

        stale_ts = int(time.time()) - 3600
        store = {
            "extension_cookie_state": {
                "recovery_enabled": True,
                # Same cookie pairs in reversed order as the already-invalid account cookie
                "web_cookie": "__Secure-1PSIDTS=dead_ts; __Secure-1PSID=dead_sid",
                "web_authuser": 0,
            },
            "accounts": [
                {
                    "id": "a0",
                    "email": "u0@test.com",
                    "web_cookie": "__Secure-1PSID=dead_sid; __Secure-1PSIDTS=dead_ts",
                    "web_authuser": 0,
                    "web_cookie_status": "invalid",
                    "web_cookie_rotated_at": stale_ts,
                    "web_fail_streak": 2,
                    "web_invalid_notified": True,
                    "enabled": True,
                }
            ],
            "tasks": [],
            "logs": [],
        }

        # Cycle 1: CRX cookie equals already-invalid cookie -> must NOT rotate or fetch
        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
        self.assertEqual(rotate_calls, [])
        self.assertEqual(fetch_calls, [])

        # Cycle 2: CRX provides a different but still-invalid cookie -> tries once, records failed key
        store["extension_cookie_state"]["web_cookie"] = "__Secure-1PSID=dead_sid; __Secure-1PSIDTS=still_dead"
        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
        self.assertEqual(rotate_calls, [])
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(store["accounts"][0]["web_cookie_status"], "invalid")

        # Cycle 3: CRX still has the same failed cookie -> skipped completely
        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
        self.assertEqual(rotate_calls, [])
        self.assertEqual(len(fetch_calls), 1)

        # Cycle 4: CRX pushes a genuinely valid new cookie -> recovers and clears invalid state
        store["extension_cookie_state"]["web_cookie"] = "__Secure-1PSID=fresh_crx; __Secure-1PSIDTS=ok"
        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))
        self.assertEqual(rotate_calls, [])
        self.assertEqual(len(fetch_calls), 2)
        self.assertEqual(store["accounts"][0]["web_cookie_status"], "valid")
        self.assertIn("fresh_crx", store["accounts"][0]["web_cookie"])

    def test_cleared_cookie_account_never_maintains_or_crx_heals(self):
        import time

        rotate_calls = []
        fetch_calls = []

        async def fake_rotate(cookie, client=None):
            rotate_calls.append(cookie)
            return cookie, True

        async def fake_web_quota(cookie, authuser=0, expected_email=None):
            fetch_calls.append(cookie)
            return {
                "buckets": {"gemini-web:5h": 100, "gemini-web:weekly": 100},
                "bucket_reset_times": {"gemini-web:5h": "", "gemini-web:weekly": ""},
                "models": [],
                "matched_authuser": authuser,
                "updated_cookie": cookie,
                "cookie_rotated": False,
            }

        stale_ts = int(time.time()) - 3600
        store = {
            "extension_cookie_state": {
                "recovery_enabled": True,
                "web_cookie": "__Secure-1PSID=fresh_crx; __Secure-1PSIDTS=ok",
                "web_authuser": 0,
            },
            "accounts": [
                {
                    "id": "a0",
                    "email": "cleared@test.com",
                    "web_cookie": "",
                    "web_cookie_status": "invalid",
                    "web_cookie_rotated_at": stale_ts,
                    "crx_recovery_enabled": True,
                    "enabled": True,
                }
            ],
            "tasks": [],
            "logs": [],
        }

        with patch.object(scheduler, "rotate_google_cookies", side_effect=fake_rotate), \
             patch.object(scheduler, "fetch_gemini_web_quota", side_effect=fake_web_quota):
            asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(rotate_calls, [])
        self.assertEqual(fetch_calls, [])
        self.assertEqual(store["accounts"][0]["web_cookie"], "")
        self.assertEqual(store["accounts"][0]["web_cookie_status"], "empty")
        self.assertFalse(store["accounts"][0]["crx_recovery_enabled"])

    def test_quota_history_glitch_debounce_filters_spikes_and_preserves_real_resets(self):
        base_ts = 1700000000
        raw_points = [
            {"ts": base_ts, "gemini:5h": 59, "gemini:weekly": 72, "claude:5h": 0, "gemini-web:5h": 0},
            # Single-point glitch to 100% on gemini/claude while gemini-web is 0
            {"ts": base_ts + 200, "gemini:5h": 100, "gemini:weekly": 100, "claude:5h": 100, "gemini-web:5h": 0},
            # Next cycle reverts to baseline (or slightly lower from usage)
            {"ts": base_ts + 400, "gemini:5h": 58, "gemini:weekly": 72, "claude:5h": 0, "gemini-web:5h": 0},
            # Real reset on gemini-web: 0 -> 100 -> 68 (must NOT be filtered)
            {"ts": base_ts + 600, "gemini:5h": 55, "gemini:weekly": 71, "claude:5h": 0, "gemini-web:5h": 100},
            {"ts": base_ts + 800, "gemini:5h": 52, "gemini:weekly": 70, "claude:5h": 0, "gemini-web:5h": 68},
        ]

        cleaned = scheduler.filter_quota_history_glitches(raw_points, now_ts=base_ts + 810)
        # All 5 timestamps stay because gemini-web:5h was valid at base_ts+200
        self.assertEqual(len(cleaned), 5)
        # Glitched buckets at base_ts+200 are nulled out
        self.assertIsNone(cleaned[1]["gemini:5h"])
        self.assertIsNone(cleaned[1]["gemini:weekly"])
        self.assertIsNone(cleaned[1]["claude:5h"])
        self.assertEqual(cleaned[1]["gemini-web:5h"], 0)
        # Real reset 0 -> 100 -> 68 on gemini-web:5h is preserved
        self.assertEqual(cleaned[3]["gemini-web:5h"], 100)
        self.assertEqual(cleaned[4]["gemini-web:5h"], 68)

    def test_quota_history_trailing_unconfirmed_spike_held_until_confirmed(self):
        base_ts = 1700000000
        store = {
            "accounts": [{"id": "a1", "email": "u@test.com", "enabled": True}],
            "quota_history": {},
        }
        # Cycle 0: baseline 38%
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 38}}, ts=base_ts)
        # Cycle 1: sudden jump to 100% (unconfirmed)
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 100}}, ts=base_ts + 200)

        # Immediately after Cycle 1, chart holds back the unconfirmed 100% spike
        hist1 = scheduler.get_quota_history(store, account_id="a1", range_key="10h", now_ts=base_ts + 210)
        pts1 = hist1["series"]["a1"]
        self.assertEqual([p["gemini:5h"] for p in pts1], [38])

        # Case A: Cycle 2 reverts to 38% -> write-time cleanup removes the glitch point completely
        store_glitch = {
            "accounts": [{"id": "a1", "email": "u@test.com", "enabled": True}],
            "quota_history": {"a1": [dict(p) for p in store["quota_history"]["a1"]]},
        }
        scheduler.record_quota_history(store_glitch, "a1", {"buckets": {"gemini:5h": 38}}, ts=base_ts + 400)
        self.assertEqual([p["gemini:5h"] for p in store_glitch["quota_history"]["a1"]], [38, 38])
        hist_glitch = scheduler.get_quota_history(store_glitch, account_id="a1", range_key="10h", now_ts=base_ts + 410)
        self.assertEqual([p["gemini:5h"] for p in hist_glitch["series"]["a1"]], [38, 38])

        # Case B: Cycle 2 confirms real reset (stays at 96%) -> both 100% and 96% appear on chart
        scheduler.record_quota_history(store, "a1", {"buckets": {"gemini:5h": 96}}, ts=base_ts + 400)
        hist_real = scheduler.get_quota_history(store, account_id="a1", range_key="10h", now_ts=base_ts + 410)
        self.assertEqual([p["gemini:5h"] for p in hist_real["series"]["a1"]], [38, 100, 96])

    def test_quota_history_multi_point_plateau_glitch_filtered(self):
        base_ts = 1796241762
        raw_points = [
            {"ts": base_ts, "gemini:weekly": 51},
            {"ts": base_ts + 207, "gemini:weekly": 100},
            {"ts": base_ts + 414, "gemini:weekly": 100},
            {"ts": base_ts + 658, "gemini:weekly": 51},
        ]
        cleaned = scheduler.filter_quota_history_glitches(raw_points, now_ts=base_ts + 700)
        self.assertEqual([p["gemini:weekly"] for p in cleaned], [51, 51])


if __name__ == "__main__":
    unittest.main()
