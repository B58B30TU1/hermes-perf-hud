"""Multi-channel dashboard: rates, privacy, stream progress and writer merging."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from _loader import load

pd = load("plan_dashboard")


def event(request_id="r1", **overrides):
    base = {
        "session_id": "s1", "turn_id": "t1", "api_request_id": request_id,
        "api_call_count": 1, "model": "kimi-test", "provider": "custom",
        "base_url": "https://ark.cn-beijing.volces.com/api/plan/v3",
        "platform": "desktop", "started_at": 100.0, "ended_at": 105.0,
        "api_duration": 5.0, "first_chunk_at": 101.0,
        "usage": {
            "input_tokens": 1000, "output_tokens": 100, "cache_read_tokens": 4000,
            "cache_write_tokens": 250, "reasoning_tokens": 20,
        },
        "assistant_tool_call_count": 0, "finish_reason": "stop",
    }
    base.update(overrides)
    return base


class ChannelTests(unittest.TestCase):
    def test_public_plan_paths(self):
        self.assertEqual(pd.channel_for("https://ark.cn-beijing.volces.com/api/plan/v3"), "Agent Plan")
        self.assertEqual(pd.channel_for("https://ark.cn-beijing.volces.com/api/coding/v3"), "Coding Plan")

    def test_local_addresses_cover_loopback_private_and_container_hosts(self):
        for url in (
            "http://127.0.0.1:8000/v1", "http://localhost:11434/v1",
            "http://host.docker.internal:8000/v1", "http://192.168.1.20/v1",
            "http://10.0.0.2/v1", "http://172.20.0.2/v1", "http://gpu.local/v1",
        ):
            with self.subTest(url=url):
                self.assertEqual(pd.channel_for(url), "Local")

    def test_non_local_hosts_keep_their_identity(self):
        self.assertEqual(pd.channel_for("https://api.deepseek.com/v1"), "DeepSeek")
        self.assertEqual(pd.channel_for("https://open.bigmodel.cn/api/paas/v4"), "open.bigmodel.cn")
        self.assertEqual(pd.channel_for("", "custom"), "custom")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = pd.PlanDashboard(self.root, pid=101)

    def test_completed_call_has_confirmed_rates_and_usage_buckets(self):
        self.store.pre(event())
        self.store.post(event())
        result = self.store._merged()
        snap = pd.public_snapshot(result, now=105.0)
        route = snap["routes"][0]
        self.assertEqual(route["channel"], "Agent Plan")
        self.assertEqual(route["avg_decode_tps"], 25.0)
        self.assertEqual(route["avg_total_tps"], 20.0)
        self.assertEqual(route["median_ttft_s"], 1.0)
        self.assertEqual(route["cache_hit_pct"], 80.0)
        self.assertEqual(route["reasoning_pct"], 20.0)
        self.assertEqual((route["calls"], route["errors"]), (1, 0))
        self.assertEqual(snap["active_count"], 0)

    def test_short_burst_does_not_invent_a_decode_rate(self):
        item = event(ended_at=100.1, api_duration=0.1, first_chunk_at=100.05)
        self.store.pre(item)
        self.store.post(item)
        record = self.store._merged()["routes"]["Agent Plan|kimi-test"]["last"]
        self.assertIsNone(record["decode_tps"])
        self.assertAlmostEqual(record["stream_duration_s"], 0.05)
        self.assertAlmostEqual(record["total_tps"], 1000.0)

    def test_errors_count_but_never_enter_rate_denominators(self):
        bad = event("bad", error_type="rate_limit", status_code=429)
        self.store.pre(bad)
        self.store.error(bad)
        route = pd.public_snapshot(self.store._merged(), now=108.0)["routes"][0]
        self.assertEqual((route["calls"], route["errors"]), (1, 1))
        self.assertIsNone(route["avg_decode_tps"])
        self.assertIsNone(route["avg_total_tps"])
        self.assertTrue(route["last"]["error"])
        self.assertEqual(route["last"]["status_code"], 429)

    def test_stream_estimate_is_visible_and_text_is_never_persisted(self):
        secret = "PRIVATE-STREAM-MARKER-" + "x" * 80
        now = time.time()
        item = event(started_at=now, ended_at=now + 1)
        self.store.pre(item)
        self.store.stream({"session_id": "s1", "turn_id": "t1", "iteration": 1,
                           "model": "kimi-test", "delta": secret}, "delta")
        snap = pd.public_snapshot(self.store._merged(), now=time.time())
        self.assertEqual(snap["active_count"], 1)
        active = snap["routes"][0]["active"][0]
        self.assertGreater(active["live_tps_estimate"], 0)
        self.assertEqual(active["chars"], len(secret))
        disk = self.store.state_file.read_text(encoding="utf-8")
        self.assertNotIn(secret, disk)
        self.assertNotIn("PRIVATE-STREAM-MARKER", json.dumps(snap))
        self.store.post(item)
        self.assertEqual(pd.public_snapshot(self.store._merged())["active_count"], 0)

    def test_two_process_writers_merge_without_overwrite(self):
        first = self.store
        second = pd.PlanDashboard(self.root, pid=102)
        one = event("one")
        two = event("two", base_url="https://ark.cn-beijing.volces.com/api/coding/v3")
        for store, item in ((first, one), (second, two)):
            store.pre(item)
            store.post(item)
        merged = first._merged()
        snap = pd.public_snapshot(merged, now=106.0)
        self.assertEqual({r["channel"] for r in snap["routes"]}, {"Agent Plan", "Coding Plan"})
        self.assertEqual(merged["writers"], 2)

    def test_duplicate_request_history_and_active_rows_are_deduped(self):
        second = pd.PlanDashboard(self.root, pid=102)
        item = event("shared")
        for store in (self.store, second):
            store.pre(item)
        self.assertEqual(pd.public_snapshot(self.store._merged(), now=105.0)["active_count"], 1)
        for store in (self.store, second):
            store.post(item)
        snap = pd.public_snapshot(self.store._merged())
        self.assertEqual(snap["routes"][0]["calls"], 1)

    def test_stale_active_row_is_not_live_forever(self):
        self.store.pre(event(started_at=time.time() - 2000))
        self.assertEqual(pd.public_snapshot(self.store._merged())["active_count"], 0)


    def test_tokens_are_grouped_by_named_session_and_channel(self):
        titles = {
            "s1": {"session_id": "s1", "session_name": "Dashboard task", "session_channel": "desktop"},
            "s2": {"session_id": "s2", "session_name": "WeCom question", "session_channel": "wecom"},
        }
        store = pd.PlanDashboard(self.root, pid=103,
                                 session_resolver=lambda sid, platform: titles[sid])
        calls = [
            event("one", session_id="s1", turn_id="t1", api_call_count=1),
            event("two", session_id="s1", turn_id="t2", api_call_count=2),
            event("three", session_id="s2", turn_id="t3", api_call_count=3),
        ]
        for item in calls:
            store.pre(item)
            store.post(item)
        snap = pd.public_snapshot(store._merged(), now=106.0)
        route = snap["routes"][0]
        self.assertEqual(route["calls"], 3)
        self.assertEqual(route["session_count"], 2)
        sessions = {item["session_id"]: item for item in snap["sessions"]}
        self.assertEqual(sessions["s1"]["session_name"], "Dashboard task")
        self.assertEqual(sessions["s1"]["session_channel"], "desktop")
        self.assertEqual(sessions["s1"]["calls"], 2)
        self.assertEqual(sessions["s1"]["input_tokens"], 2000)
        self.assertEqual(sessions["s1"]["cache_read_tokens"], 8000)
        self.assertEqual(sessions["s1"]["output_tokens"], 200)
        self.assertEqual(sessions["s1"]["reasoning_tokens"], 40)
        self.assertEqual(sessions["s1"]["total_tokens"], 10200)
        self.assertEqual(sessions["s1"]["decode_tps"], 25.0)
        self.assertEqual(sessions["s1"]["total_tps"], 20.0)
        self.assertEqual(sessions["s1"]["median_ttft_s"], 1.0)
        self.assertEqual(sessions["s2"]["session_name"], "WeCom question")
        self.assertEqual(sessions["s2"]["session_channel"], "wecom")


class ModuleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        pd._reset_for_tests()

    def test_unconfigured_module_returns_an_empty_valid_snapshot(self):
        snap = pd.snapshot()
        self.assertEqual(snap["routes"], [])
        self.assertFalse(pd.status()["configured"])

    def test_configure_and_auxiliary_call(self):
        class State:
            data_dir = Path(self._tmp.name)

        class Ctx:
            state = State()

        pd.configure(Ctx())
        item = event(aux_task="title_generation")
        pd.on_pre_api(**item)
        pd.on_post_api(**item)
        snap = pd.snapshot()
        self.assertEqual(snap["routes"][0]["last"]["task"], "title_generation")
        self.assertTrue(pd.status()["configured"])


if __name__ == "__main__":
    unittest.main()
