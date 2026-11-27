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
            res = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        # High priority on a2 runs first, then mid priority on a1 runs (independent CD),
        # while low priority on a1 is skipped due to a1's cooldown.
        self.assertEqual(executed, ["cmd_high_a2", "cmd_mid_a1"])
        self.assertEqual(res["triggered"], 2)
        self.assertEqual(res["skipped"], 1)

    def test_glitch_spike_filtered_by_recheck(self):
        executed = []
        sleeps = []
        calls = {"count": 0}

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def glitch_then_real_quota(at):
            calls["count"] += 1
            if calls["count"] == 1:
                return {"buckets": {"gemini:5h": 100}, "models": []}
            return {"buckets": {"gemini:5h": 13}, "models": []}

        async def fake_sleep(sec):
            sleeps.append(sec)

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "free@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 13}}},
            ],
            "tasks": [
                {"id": "t1", "name": "c_g_5+", "account_id": "a1", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 0, "command": "notify", "enabled": True},
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=glitch_then_real_quota), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            res = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(executed, [])
        self.assertEqual(res["triggered"], 0)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(sleeps, [scheduler.TRIGGER_RECHECK_DELAY_SECONDS])
        self.assertEqual(store["accounts"][0]["quota"]["buckets"]["gemini:5h"], 13)
        self.assertEqual(store["logs"][0]["type"], "task_skipped_glitch")

    def test_recheck_failure_keeps_baseline_and_skips(self):
        executed = []
        calls = {"count": 0}

        async def fake_refresh(rt):
            return {"access_token": "tok"}

        async def glitch_then_fail(at):
            calls["count"] += 1
            if calls["count"] == 1:
                return {"buckets": {"gemini:5h": 100}, "models": []}
            raise RuntimeError("timeout")

        async def fake_sleep(sec):
            pass

        def fake_exec(cmds, env_extra=None):
            executed.append(cmds[0])
            return {"success": True, "returncode": 0, "stdout": "", "stderr": "", "duration_ms": 1, "steps": []}

        store = {
            "accounts": [
                {"id": "a1", "email": "free@test.com", "refresh_token": "rt1", "enabled": True, "quota": {"buckets": {"gemini:5h": 13}}},
            ],
            "tasks": [
                {"id": "t1", "name": "c_g_5+", "account_id": "a1", "model_key": "gemini:5h", "condition": "increased", "threshold": 3, "priority": 0, "command": "notify", "enabled": True},
            ],
            "logs": [],
        }

        with patch.object(scheduler, "refresh_access_token", side_effect=fake_refresh), \
             patch.object(scheduler, "fetch_account_quota", side_effect=glitch_then_fail), \
             patch.object(scheduler, "execute_commands_sync", side_effect=fake_exec), \
             patch.object(asyncio, "sleep", side_effect=fake_sleep):
            res = asyncio.run(scheduler.run_refresh_cycle(lambda: store, lambda s: None, lambda l: None))

        self.assertEqual(executed, [])
        self.assertEqual(res["triggered"], 0)
        self.assertEqual(res["skipped"], 1)
        self.assertEqual(store["accounts"][0]["quota"]["buckets"]["gemini:5h"], 13)
        self.assertEqual(store["logs"][0]["type"], "task_skipped_glitch")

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


if __name__ == "__main__":
    unittest.main()
