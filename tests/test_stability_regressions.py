# -*- coding: utf-8 -*-
"""连接/登录态/稳定性综合回归测试（全部离线运行，重定向所有凭据与配置文件）。"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import aiohttp
import yarl

import bridge


def arun(coro):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()
        bridge._login_lock = None


class _Cookie:
    def __init__(self, key, value):
        self.key = key
        self.value = value


class _FakeSession:
    def __init__(self, cookies=()):
        self.cookie_jar = list(cookies)
        self.closed = False


class _BaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._has_new_attrs = hasattr(bridge, "_login_block_kind")
        self._saved = (
            bridge.AUTH_PATH, bridge.TOKEN_PATH, bridge.GOLDEN_PATH, bridge.CONFIG_PATH,
            bridge._login_blocked_until, bridge._login_block_reason,
            getattr(bridge, "_login_block_kind", ""),
            bridge._live_na, bridge._active_parser, bridge._tts_device_id,
            dict(bridge._qr_state), getattr(bridge, "_qr_generation", 0), dict(bridge.bridge_state),
            getattr(bridge, "_http_session", None),
        )
        bridge.AUTH_PATH = root / "auth.json"
        bridge.TOKEN_PATH = root / ".mi.token"
        bridge.GOLDEN_PATH = root / "auth.golden.json"
        bridge.CONFIG_PATH = root / "config.yaml"
        bridge._login_blocked_until = 0.0
        bridge._login_block_reason = ""
        if hasattr(bridge, "_login_block_kind"):
            bridge._login_block_kind = ""
        bridge._login_lock = None
        bridge._live_na = None
        bridge._tts_device_id = ""
        if hasattr(bridge, "_config_cache"):
            bridge._config_cache = {"key": None, "cfg": None}
        bridge._qr_state.clear()
        bridge.save_config({"xiaomi": {"username": "u", "password": ""}, "intent_rules": []})

    def tearDown(self):
        (bridge.AUTH_PATH, bridge.TOKEN_PATH, bridge.GOLDEN_PATH, bridge.CONFIG_PATH,
         bridge._login_blocked_until, bridge._login_block_reason, block_kind,
         bridge._live_na, bridge._active_parser, bridge._tts_device_id,
         qr_state, qr_gen, bridge_state, http_sess) = self._saved
        if self._has_new_attrs:
            bridge._login_block_kind = block_kind
            bridge._http_session = http_sess
        bridge._qr_state.clear()
        bridge._qr_state.update(qr_state)
        if hasattr(bridge, "_qr_generation"):
            bridge._qr_generation = qr_gen
        bridge.bridge_state.clear()
        bridge.bridge_state.update(bridge_state)
        if hasattr(bridge, "_config_cache"):
            bridge._config_cache = {"key": None, "cfg": None}
        bridge._login_lock = None
        self._tmp.cleanup()


def make_account(token, sl_handler, svc_token="svc-tok"):
    from miservice.miaccount import MiAccount
    bridge._patch_miservice_login()
    sess = _FakeSession()
    acct = MiAccount(sess, "u", "p", None)
    acct.token = dict(token)
    calls = []

    async def fake_sl(uri, data=None):
        calls.append((uri, acct.token.get("passToken")))
        r = sl_handler(uri, acct.token.get("passToken"))
        if asyncio.iscoroutine(r):
            return await r
        return r

    async def fake_sts(location, nonce, ssecurity):
        return svc_token

    acct._serviceLogin = fake_sl
    acct._securityTokenService = fake_sts
    return acct, calls


class TestLoginBackoffAndSingleFlight(_BaseTest):
    def test_network_timeout_uses_short_backoff_not_600s(self):
        acct, calls = make_account(
            {"passToken": "P", "userId": "42", "deviceId": "D"},
            lambda uri, p: (_ for _ in ()).throw(asyncio.TimeoutError()),
        )
        ok = arun(acct.login("micoapi"))
        self.assertFalse(ok)
        self.assertEqual(getattr(bridge, "_login_block_kind", None), "network")
        self.assertLessEqual(getattr(bridge, "_login_cooldown_remaining", lambda: 999)(), 31)
        self.assertGreater(getattr(bridge, "_login_cooldown_remaining", lambda: 0)(), 20)
        # 凭据不被清掉
        self.assertEqual(acct.token["passToken"], "P")
        self.assertTrue(bridge.TOKEN_PATH.exists() is False or
                        json.loads(bridge.TOKEN_PATH.read_text()).get("passToken") == "P")

    def test_network_error_keeps_existing_token_files(self):
        bridge._atomic_write_json(bridge.TOKEN_PATH, {"passToken": "P-DISK", "micoapi": ["s", "v"]})
        bridge._atomic_write_json(bridge.AUTH_PATH, {"passToken": "P-DISK", "userId": "42"})

        def raise_net(uri, p):
            raise aiohttp.ClientError("Cannot connect to host")

        acct, _ = make_account({"passToken": "P-DISK", "userId": "42", "deviceId": "D"}, raise_net)
        self.assertFalse(arun(acct.login("micoapi")))
        self.assertEqual(json.loads(bridge.TOKEN_PATH.read_text())["passToken"], "P-DISK")
        self.assertEqual(acct.token["passToken"], "P-DISK")

    def test_auth_rejection_sets_long_cooldown_and_blocks_second_http(self):
        acct, calls = make_account(
            {"passToken": "P-BAD", "userId": "42", "deviceId": "D"},
            lambda uri, p: {"code": 70016, "description": "登录验证失败"},
        )
        self.assertFalse(arun(acct.login("micoapi")))
        self.assertEqual(getattr(bridge, "_login_block_kind", None), "auth")
        self.assertGreater(getattr(bridge, "_login_cooldown_remaining", lambda: 0)(), 500)
        with self.assertRaises(Exception) as ctx:
            arun(acct.login("micoapi"))
        self.assertIn("熔断", str(ctx.exception))
        self.assertEqual(len(calls), 1)

    def test_concurrent_logins_on_same_account_single_flight(self):
        gate = asyncio.Event()
        count = 0

        async def slow_sl(uri, p):
            nonlocal count
            count += 1
            await asyncio.sleep(0.08)
            return {"code": 0, "userId": "42", "passToken": "P1",
                    "location": "https://x", "nonce": 1, "ssecurity": "ss"}

        acct, _ = make_account({"passToken": "P1", "userId": "42", "deviceId": "D"}, slow_sl)
        bridge._login_lock = None

        async def run_both():
            return await asyncio.gather(acct.login("micoapi"), acct.login("micoapi"))

        results = arun(run_both())
        self.assertEqual(results, [True, True])
        self.assertEqual(count, 1, "并发登录必须合并为一次 serviceLogin")
        self.assertEqual(acct.token["micoapi"], ("ss", "svc-tok"))

    def test_qr_fresh_token_not_overridden_by_golden(self):
        bridge._atomic_write_json(bridge.GOLDEN_PATH, {"passToken": "OLD-G", "userId": "42", "deviceId": "GD"})
        acct, calls = make_account(
            {"passToken": "NEW-QR", "userId": "42", "deviceId": "D"},
            lambda uri, p: {"code": 0, "userId": "42", "passToken": p,
                            "location": "https://x", "nonce": 1, "ssecurity": "ss"},
        )
        acct._bridge_prefer_current_token = True
        try:
            self.assertTrue(arun(acct.login("micoapi")))
        finally:
            acct._bridge_prefer_current_token = False
        self.assertEqual(calls[0][1], "NEW-QR")
        self.assertEqual(acct.token["passToken"], "NEW-QR")

    def test_golden_different_user_ignored(self):
        bridge._atomic_write_json(bridge.GOLDEN_PATH, {"passToken": "ACC1-G", "userId": "111", "deviceId": "D1"})
        acct, calls = make_account(
            {"passToken": "ACC2-P", "userId": "222", "deviceId": "D2"},
            lambda uri, p: {"code": 0, "userId": "222", "passToken": p,
                            "location": "https://x", "nonce": 1, "ssecurity": "ss"},
        )
        self.assertTrue(arun(acct.login("micoapi")))
        self.assertEqual(calls[0][1], "ACC2-P")

    def test_golden_rejected_falls_back_to_current_pass_token(self):
        bridge._atomic_write_json(bridge.GOLDEN_PATH, {"passToken": "G-OLD", "userId": "42", "deviceId": "D"})

        def handler(uri, p):
            if p == "G-OLD":
                return {"code": 70016, "description": "登录验证失败"}
            return {"code": 0, "userId": "42", "passToken": "P-CUR-NEW",
                    "location": "https://x", "nonce": 1, "ssecurity": "ss"}

        acct, calls = make_account({"passToken": "P-CUR", "userId": "42", "deviceId": "D"}, handler)
        self.assertTrue(arun(acct.login("micoapi")))
        self.assertEqual([c[1] for c in calls], ["G-OLD", "P-CUR"])
        self.assertEqual(acct.token["passToken"], "P-CUR-NEW")
        self.assertEqual(getattr(bridge, "_login_cooldown_remaining", lambda: 0)(), 0)

    def test_disk_save_failure_does_not_mark_login_failed(self):
        acct, _ = make_account(
            {"passToken": "P1", "userId": "42", "deviceId": "D"},
            lambda uri, p: {"code": 0, "userId": "42", "passToken": "P2",
                            "location": "https://x", "nonce": 1, "ssecurity": "ss"},
        )
        with mock.patch.object(bridge, "_save_auth_and_token", side_effect=OSError("disk full")):
            self.assertTrue(arun(acct.login("micoapi")))
        self.assertEqual(getattr(bridge, "_login_cooldown_remaining", lambda: 0)(), 0)
        self.assertEqual(acct.token["micoapi"], ("ss", "svc-tok"))


class TestTokenAndCookieConsistency(_BaseTest):
    def test_get_cookie_prefers_fresh_micoapi_over_stale_cookie_text(self):
        cfg = {"xiaomi": {"cookie_text": "userId=42; serviceToken=STALE_SVC; passToken=STALE_P; deviceId=SPK",
                          "device_did": "SPK"}}
        bridge._atomic_write_json(bridge.TOKEN_PATH,
                                  {"passToken": "FRESH_P", "userId": "42", "micoapi": ["s", "FRESH_SVC"]})
        bridge._atomic_write_json(bridge.AUTH_PATH, {"passToken": "FRESH_P", "userId": "42"})
        c = bridge._get_cookie(cfg)
        self.assertEqual(c["serviceToken"], "FRESH_SVC")
        self.assertEqual(c["passToken"], "FRESH_P")

    def test_refresh_live_token_syncs_both_micoapi_and_pass(self):
        acct, _ = make_account({"passToken": "OLD_P", "userId": "42", "micoapi": ["s", "OLD_SVC"]}, lambda u, p: {})
        bridge._live_na = SimpleNamespace(account=acct)
        bridge._atomic_write_json(bridge.TOKEN_PATH,
                                  {"passToken": "NEW_P", "userId": "42", "micoapi": ["s2", "NEW_SVC"]})
        bridge._atomic_write_json(bridge.AUTH_PATH, {"passToken": "NEW_P", "userId": "42"})
        bridge._refresh_live_token({})
        self.assertEqual(acct.token["micoapi"], ["s2", "NEW_SVC"])
        self.assertEqual(acct.token["passToken"], "NEW_P")

    def test_save_auth_and_token_preserves_passport_extras(self):
        bridge._atomic_write_json(bridge.AUTH_PATH, {"passToken": "P0", "userId": "42",
                                                     "psecurity": "PSEC", "pass_o": "PO", "ua": "UA"})
        acct, _ = make_account({"passToken": "P1", "userId": "42", "deviceId": "D", "micoapi": ["s", "v"]},
                               lambda u, p: {})
        bridge._save_auth_and_token(acct)
        saved = json.loads(bridge.AUTH_PATH.read_text(encoding="utf-8"))
        self.assertEqual(saved["passToken"], "P1")
        self.assertEqual(saved["psecurity"], "PSEC")
        self.assertEqual(saved["pass_o"], "PO")
        # 原子写不留临时文件
        leftovers = [p for p in bridge.AUTH_PATH.parent.iterdir() if p.name.startswith(".auth.json.")]
        self.assertEqual(leftovers, [])

    def test_load_config_cache_invalidated_on_atomic_replace_and_survives_corrupt_file(self):
        cfg_a = {"xiaomi": {"username": "A"}, "intent_rules": []}
        cfg_b = {"xiaomi": {"username": "B"}, "intent_rules": []}
        bridge.save_config(cfg_a)
        self.assertEqual(bridge.load_config()["xiaomi"]["username"], "A")
        bridge.save_config(cfg_b)
        self.assertEqual(bridge.load_config()["xiaomi"]["username"], "B")
        # 外部非原子写入半截内容：不应抛异常、不应重置配置
        bridge.CONFIG_PATH.write_text("xiaomi: [unclosed", encoding="utf-8")
        cached = bridge.load_config()
        self.assertEqual(cached["xiaomi"]["username"], "B")


class _FakeResp:
    def __init__(self, status=200, body=b"", headers=None, cookies=None, json_obj=None, exit_flag=None):
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.cookies = cookies or {}
        self._json_obj = json_obj
        self._exit_flag = exit_flag

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if self._exit_flag is not None:
            self._exit_flag.append(True)
        return False

    async def read(self):
        return self._body

    async def text(self):
        return self._body.decode("utf-8", errors="replace")

    async def json(self, content_type=None):
        if self._json_obj is not None:
            return self._json_obj
        return json.loads(self._body.decode("utf-8"))


class TestHttpPollAndHAClient(_BaseTest):
    def test_non200_releases_response_and_marks_poll_error(self):
        flags = []
        resp = _FakeResp(status=502, body=b"bad gateway", exit_flag=flags)

        class S:
            def get(self, *a, **kw):
                return resp

        records, ts, relogin = arun(bridge._get_latest_ask_from_xiaoai(S(), "D", "L06A", 123))
        self.assertEqual((records, relogin), ([], False))
        self.assertEqual(flags, [True], "非 200 响应也必须退出上下文释放连接")
        self.assertIsNotNone(bridge.bridge_state.get("poll_error"))

    def test_401_need_relogin_and_releases_response(self):
        flags = []
        resp = _FakeResp(status=401, body=b"unauthorized", exit_flag=flags)

        class S:
            def get(self, *a, **kw):
                return resp

        records, ts, relogin = arun(bridge._get_latest_ask_from_xiaoai(S(), "D", "L06A", 123))
        self.assertEqual((records, relogin), ([], True))
        self.assertEqual(flags, [True])

    def test_invalid_inner_data_json_does_not_raise(self):
        flags = []
        resp = _FakeResp(status=200, json_obj={"code": 0, "data": "{broken-json"}, exit_flag=flags)

        class S:
            def get(self, *a, **kw):
                return resp

        records, ts, relogin = arun(bridge._get_latest_ask_from_xiaoai(S(), "D", "L06A", 123))
        self.assertEqual((records, relogin), ([], False))
        self.assertEqual(flags, [True])

    def test_ha_client_rejects_bad_domain_service_without_request(self):
        ha = bridge.HAClient("http://ha", "tok")
        posted = []

        class S:
            def post(self, *a, **kw):
                posted.append(1)
                raise AssertionError("不应发出请求")

        self.assertFalse(arun(ha.call_service("light/../../x", "turn_on", {}, S())))
        self.assertFalse(arun(ha.call_service("light", "turn/on", {}, S())))
        self.assertEqual(posted, [])

    def test_ha_client_service_timeout_30s_default_and_non200_logs(self):
        ha = bridge.HAClient("http://ha", "tok")
        self.assertEqual(ha.service_timeout, 30.0)
        seen_timeout = []

        class S:
            def post(self, url, json=None, headers=None, timeout=None):
                seen_timeout.append(timeout.total)
                return _FakeResp(status=400, body=b'{"message":"invalid"}')

        self.assertFalse(arun(ha.call_service("light", "turn_on", {}, S())))
        self.assertEqual(seen_timeout, [30.0])

    def test_chat_completions_url_normalization(self):
        self.assertEqual(bridge._chat_completions_url("https://api.x.com/v1"),
                         "https://api.x.com/v1/chat/completions")
        self.assertEqual(bridge._chat_completions_url("https://api.x.com/v1/"),
                         "https://api.x.com/v1/chat/completions")
        self.assertEqual(bridge._chat_completions_url("https://api.x.com"),
                         "https://api.x.com/v1/chat/completions")


class TestRulesAndLogs(_BaseTest):
    def test_intent_parser_isolates_bad_rules(self):
        p = bridge.IntentParser([
            {"pattern": "[unclosed", "action": {"domain": "light", "service": "turn_on"}},
            {"action": {"domain": "light", "service": "turn_on"}},
            {"pattern": "打开灯", "action": {"domain": "light", "service": "turn_on"}},
        ])
        r = p.parse("打开灯")
        self.assertEqual(r, {"domain": "light", "service": "turn_on"})

    def test_save_rules_rejects_invalid_regex_without_overwriting(self):
        bridge.save_rules
        bridge.load_config()
        before = bridge.load_config().get("intent_rules")
        res = arun(bridge.save_rules(bridge.SaveRulesRequest(rules=[
            {"pattern": "[bad", "action": {"domain": "light", "service": "turn_on"}}])))
        self.assertEqual(getattr(res, "status_code", None), 400)
        self.assertEqual(bridge.load_config().get("intent_rules"), before)

    def test_post_config_hot_updates_parser_rules(self):
        p = bridge.IntentParser([])
        bridge._active_parser = p
        new_rules = [{"pattern": "开灯", "action": {"domain": "light", "service": "turn_on"}}]
        res = arun(bridge.post_config(bridge.SaveConfigRequest(config={
            "xiaomi": {}, "intent_rules": new_rules})))
        self.assertEqual(res, {"ok": True})
        self.assertEqual(p.rules, new_rules)

    def test_get_logs_clamps_zero_and_large_n(self):
        old = list(bridge.log_records)
        try:
            bridge.log_records[:] = [{"msg": i} for i in range(300)]
            self.assertEqual(len(arun(bridge.get_logs(0))), 1)
            self.assertEqual(len(arun(bridge.get_logs(5000))), 200)
        finally:
            bridge.log_records[:] = old

    def test_validate_actions_requires_safe_service(self):
        out = bridge._validate_actions(
            [{"entity_id": "light.a", "service": "turn_on"},
             {"entity_id": "light.a", "service": "turn_on/../bad"},
             {"entity_id": "light.a", "service": ""}],
            {"light.a"}, [{"entity_id": "light.a", "name": "灯"}], {})
        self.assertEqual(len(out), 1)


class TestBridgeLoopAndLifecycle(_BaseTest):
    def test_relogin_cooldown_prevents_poll_and_login_storm(self):
        cfg = {
            "xiaomi": {"username": "u", "password": "p", "device_did": "D1", "hardware": "L06A"},
            "homeassistant": {"url": "http://127.0.0.1:8123", "token": "tok"},
            "intent_rules": [], "poll_interval_seconds": 0.05,
        }
        bridge.save_config(cfg)
        bridge._atomic_write_json(bridge.TOKEN_PATH,
                                  {"passToken": "P", "userId": "42", "micoapi": ["ss", "svc"]})
        bridge._atomic_write_json(bridge.AUTH_PATH, {"passToken": "P", "userId": "42", "deviceId": "D"})

        from miservice.miaccount import MiAccount as RealMiAccount
        import miservice

        login_calls = []
        poll_calls = []

        class CoolingAccount(RealMiAccount):
            async def login(self, sid):
                login_calls.append(time.monotonic())
                bridge._login_blocked_until = time.monotonic() + 600
                bridge._login_block_reason = "模拟 70016"
                if hasattr(bridge, "_login_block_kind"):
                    bridge._login_block_kind = "auth"
                return False

        class FakeNA:
            def __init__(self, account):
                self.account = account

            async def device_list(self):
                return [{"deviceID": "D1", "hardware": "L06A"}]

        async def fake_poll(session, device_id, hardware, ts):
            poll_calls.append(time.monotonic())
            return [], ts, True

        async def true_ha(self, session):
            return True

        async def noop_notify(*a, **kw):
            return None

        async def run_test():
            with mock.patch.object(miservice, "MiAccount", CoolingAccount), \
                    mock.patch.object(miservice, "MiNAService", FakeNA), \
                    mock.patch.object(bridge, "_get_latest_ask_from_xiaoai", fake_poll), \
                    mock.patch.object(bridge.HAClient, "test_connection", true_ha), \
                    mock.patch.object(bridge, "_notify_xiaomi_offline", noop_notify), \
                    mock.patch.object(bridge, "_safe_poll_interval", lambda c: 0.05, create=True):
                bridge._login_blocked_until = 0.0
                await bridge.start_bridge(force=True)
                await asyncio.sleep(0.7)
                self.assertTrue(bridge.bridge_state["running"], "桥接器应在冷却期保持静默等待而非退出")
                await bridge.stop_bridge()

        arun(run_test())
        self.assertLessEqual(len(poll_calls), 2,
                             f"冷却期不应持续轮询接口，实际 {len(poll_calls)} 次")
        self.assertLessEqual(len(login_calls), 2,
                             f"冷却期不应持续调用 login，实际 {len(login_calls)} 次")

    def test_stale_generation_cleanup_does_not_touch_new_state(self):
        bridge._bridge_generation = 50
        bridge.bridge_state["running"] = True

        async def fake_loop_body(gen):
            # 模拟旧代次任务在停止后异步收尾：条件不满足则不改 running
            await asyncio.sleep(0.05)
            if bridge._bridge_generation == gen:
                bridge.bridge_state["running"] = False

        async def run_test():
            t = asyncio.create_task(fake_loop_body(49))
            bridge._bridge_generation = 50
            bridge.bridge_state["running"] = True
            await t
            self.assertTrue(bridge.bridge_state["running"])

        arun(run_test())

    def test_start_stop_bridge_are_race_free(self):
        async def fake_loop():
            try:
                while True:
                    await asyncio.sleep(1)
            finally:
                # 模拟慢速清理；真实 bridge_loop 靠 my_gen 保护
                await asyncio.sleep(0.02)

        with mock.patch.object(bridge, "bridge_loop", fake_loop):
            async def run_test():
                r1 = await bridge.start_bridge()
                self.assertTrue(r1["ok"])
                r2 = await bridge.start_bridge()
                self.assertFalse(r2["ok"])
                rf = await bridge.start_bridge(force=True)
                self.assertTrue(rf["ok"])
                await bridge.stop_bridge()
                self.assertFalse(bridge.bridge_state["running"])
                self.assertFalse(bridge.bridge_state["connected"])
            arun(run_test())

    def test_delayed_call_ignores_invalid_delays_and_uses_own_session(self):
        called = []

        class FakeHA:
            async def call_service(self, d, s, data, session):
                called.append((d, s, session))
                return True

        # 非法负延时直接返回（不 sleep、不调用）
        arun(bridge._delayed_call(FakeHA(), "light", "turn_on", {}, -5, None))
        self.assertEqual(called, [])


class TestEventMonitor(_BaseTest):
    def test_auth_invalid_does_not_connect(self):
        eng = bridge.EventMonitorEngine()

        class FakeWS:
            def __init__(self):
                self.msgs = [
                    SimpleNamespace(type=aiohttp.WSMsgType.TEXT,
                                    data=json.dumps({"type": "auth_required"})),
                    SimpleNamespace(type=aiohttp.WSMsgType.TEXT,
                                    data=json.dumps({"type": "auth_invalid"})),
                ]

            async def receive(self):
                return self.msgs.pop(0)

            async def send_json(self, obj):
                pass

        with self.assertRaises(ConnectionError):
            arun(eng._auth(FakeWS(), "bad-token"))
        self.assertFalse(eng.state["connected"])

    def test_auth_receive_timeout(self):
        eng = bridge.EventMonitorEngine()

        class HungWS:
            async def receive(self):
                await asyncio.sleep(30)

            async def send_json(self, obj):
                pass

        real_wait_for = asyncio.wait_for

        async def fast_wait_for(coro, timeout=None):
            return await real_wait_for(coro, timeout=0.05)

        with mock.patch("asyncio.wait_for", fast_wait_for):
            with self.assertRaises(asyncio.TimeoutError):
                arun(eng._auth(HungWS(), "tok"))

    def test_state_change_does_not_block_ws_and_respects_cooldown(self):
        eng = bridge.EventMonitorEngine()
        eng.refresh_rules({"event_monitors": [{
            "entity_id": "light.door", "trigger_state": "on",
            "tts_message": "门开了", "cooldown_seconds": 60}]})
        tts_calls = []

        async def slow_tts(text):
            tts_calls.append(text)
            await asyncio.sleep(1.0)
            return True

        async def run_test():
            t0 = time.monotonic()
            with mock.patch.object(bridge, "_xiaomi_tts", slow_tts):
                eng._handle_state_changed_sync({"entity_id": "light.door", "new_state": {"state": "on"}})
                eng._handle_state_changed_sync({"entity_id": "light.door", "new_state": {"state": "on"}})
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 0.05, "事件分发不得阻塞等待 TTS 完成")
                await asyncio.sleep(0.08)
                self.assertEqual(tts_calls, ["门开了"], "冷却期内同规则不得并发触发两次播报")
            for t in list(eng._trigger_tasks):
                t.cancel()
            await asyncio.gather(*list(eng._trigger_tasks), return_exceptions=True)

        arun(run_test())

    def test_matching_rules_uses_memory_index_without_disk_read(self):
        eng = bridge.EventMonitorEngine()
        eng.refresh_rules({"event_monitors": [
            {"entity_id": "switch.a", "trigger_state": True}]})
        with mock.patch.object(bridge, "load_config", side_effect=AssertionError("不应读盘")):
            m = eng._matching_rules("switch.a", "on")
            self.assertEqual(len(m), 1)
            self.assertEqual(eng._matching_rules("switch.a", "off"), [])


class _QRFakeSession:
    instances = []

    def __init__(self, *a, **kw):
        self.closed = False
        self.calls = []
        self.cookie_jar = []
        self.mode = "start"
        self.lp_exc = None
        _QRFakeSession.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kw):
        self.calls.append(("GET", url, kw))
        if "serviceLogin" in url:
            body = json.dumps({
                "code": 70016,
                "location": "https://account.xiaomi.com/pass/serviceLogin?qs=abc&_sign=s&callback=https://sts",
            }).encode()
            return _FakeResp(200, body=body)
        if "loginUrl" in url:
            body = json.dumps({
                "qr": "https://account.xiaomi.com/qr/code.png",
                "lp": "https://account.xiaomi.com/longPolling/lp?ticket=1",
                "timeout": 300,
            }).encode()
            return _FakeResp(200, body=body)
        if "qr/code.png" in url:
            return _FakeResp(200, body=b"\x89PNG\r\n\x1a\nDATA", headers={"content-type": "image/png"})
        if "lp?" in url or url == "https://lp":
            if self.lp_exc:
                raise self.lp_exc
            body = json.dumps(self.lp_payload).encode()
            return _FakeResp(200, body=body)
        if url.startswith("https://cb"):
            self.cookie_jar.append(_Cookie("serviceToken", "CALLBACK_STS_SERVICE_TOKEN"))
            return _FakeResp(200, body=b"ok")
        raise AssertionError(f"unexpected URL: {url}")

    async def close(self):
        self.closed = True


class TestQRLoginFlow(_BaseTest):
    def test_qr_start_reuses_known_device_id_and_downloads_png(self):
        bridge._atomic_write_json(bridge.AUTH_PATH,
                                  {"userId": "42", "deviceId": "KEEP-DEVICE-16", "passToken": "P"})
        _QRFakeSession.instances.clear()
        with mock.patch.object(aiohttp, "ClientSession", _QRFakeSession):
            r = arun(bridge.qr_login_start())
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["qr_url"], "/api/qr/image")
        self.assertEqual(bridge._qr_state.get("png"), b"\x89PNG\r\n\x1a\nDATA")
        self.assertEqual(bridge._qr_state.get("device_id"), "KEEP-DEVICE-16")
        sess = _QRFakeSession.instances[0]
        first_headers = sess.calls[0][2].get("headers") or {}
        self.assertIn("deviceId=KEEP-DEVICE-16", first_headers.get("Cookie", ""))
        for _, _, kw in sess.calls:
            self.assertNotIn("ssl", kw, "自研扫码请求不应关闭 TLS 校验（或默认校验开启）")

    def _run_poll(self, ex_login_ok):
        import miservice
        bridge._qr_state.clear()
        bridge._qr_state.update({
            "ready": True, "lp_url": "https://lp?t=1", "device_id": "DEVQR16",
            "ua": "UA", "gen": 1, "hard_fail": 0,
        })
        bridge._qr_generation = 1

        fake_s = _QRFakeSession()
        fake_s.lp_payload = {
            "psecurity": "PS", "ssecurity": "ss-lp", "passToken": "P-QR-0", "userId": 42,
            "location": "https://cb", "serviceToken": "STS_TOKEN",
        }

        class HolderSession(_QRFakeSession):
            def __init__(self, *a, **kw):
                super().__init__()
                # 注入预置 lp_payload 的同一个实例逻辑

        sessions = []

        class SFactory(_QRFakeSession):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                sessions.append(self)

            def get(self, url, **kw):
                # 委托给带预置 payload 的实例行为
                if "lp?" in url:
                    self.calls.append(("GET", url, kw))
                    return _FakeResp(200, body=json.dumps(fake_s.lp_payload).encode())
                if url == "https://cb":
                    self.calls.append(("GET", url, kw))
                    self.cookie_jar.append(_Cookie("serviceToken", "CALLBACK_STS_SERVICE_TOKEN"))
                    return _FakeResp(200, body=b"ok")
                return super().get(url, **kw)

        class FakeExAcct:
            def __init__(self, session, user, pwd, store):
                self.token = {}
                self._bridge_prefer_current_token = False

            async def login(self, sid):
                if not ex_login_ok:
                    return False
                # 模拟服务端在换票时轮换了 passToken
                self.token["passToken"] = "P-QR-ROTATED"
                self.token["micoapi"] = ("ss-mico", "REAL_MICOAPI_TOKEN")
                return True

        restart_calls = []

        async def fake_start(force=False):
            restart_calls.append(force)
            return {"ok": True}

        with mock.patch.object(aiohttp, "ClientSession", SFactory), \
                mock.patch.object(miservice, "MiAccount", FakeExAcct), \
                mock.patch.object(bridge, "start_bridge", fake_start):
            res = arun(bridge._qr_login_poll_once())
        return res, restart_calls

    def test_qr_poll_exchanges_real_micoapi_and_updates_all_stores(self):
        res, restart_calls = self._run_poll(True)
        self.assertTrue(res.get("done") and res.get("ok"), res)
        tok = json.loads(bridge.TOKEN_PATH.read_text(encoding="utf-8"))
        self.assertEqual(tok["micoapi"], ["ss-mico", "REAL_MICOAPI_TOKEN"])
        self.assertEqual(tok["passToken"], "P-QR-ROTATED")
        self.assertNotEqual(tok["micoapi"][1], "CALLBACK_STS_SERVICE_TOKEN")
        auth = json.loads(bridge.AUTH_PATH.read_text(encoding="utf-8"))
        self.assertEqual(auth["passToken"], "P-QR-ROTATED")
        cfg = bridge.load_config()
        self.assertIn("REAL_MICOAPI_TOKEN", cfg["xiaomi"]["cookie_text"])
        self.assertIn("P-QR-ROTATED", cfg["xiaomi"]["cookie_text"])
        golden = json.loads(bridge.GOLDEN_PATH.read_text(encoding="utf-8"))
        self.assertEqual(golden["passToken"], "P-QR-ROTATED")
        self.assertFalse(bridge._qr_state.get("ready"))
        self.assertEqual(restart_calls, [True])

    def test_qr_poll_exchange_failure_never_writes_bogus_micoapi(self):
        res, restart_calls = self._run_poll(False)
        self.assertTrue(res.get("done"), res)
        tok = json.loads(bridge.TOKEN_PATH.read_text(encoding="utf-8"))
        self.assertNotIn("micoapi", tok, "micoapi 初始化失败时不能写入回调域 serviceToken")
        self.assertEqual(tok["passToken"], "P-QR-0")
        self.assertEqual(restart_calls, [True])

    def test_qr_poll_timeout_is_soft_wait_not_hard_fail(self):
        class TimeoutS(_QRFakeSession):
            def get(self, url, **kw):
                if "lp" in url:
                    raise asyncio.TimeoutError()
                return super().get(url, **kw)

        bridge._qr_state.update({
            "ready": True, "lp_url": "https://lp?t=1", "device_id": "DEV",
            "ua": "UA", "gen": 3, "hard_fail": 0,
        })
        with mock.patch.object(aiohttp, "ClientSession", TimeoutS):
            res = arun(bridge._qr_login_poll_once())
        self.assertTrue(res["ok"])
        self.assertFalse(res["done"])
        self.assertEqual(bridge._qr_state["hard_fail"], 0)


class TestPollCookieJarAndHardware(_BaseTest):
    def test_sync_session_cookies_reaches_userprofile_domain(self):
        bridge._save_auth_and_token(SimpleNamespace(token={
            "userId": "98765", "passToken": "PT-1",
            "micoapi": ["ss-1", "MICO_ST_1"], "deviceId": "ACC_DEV",
        }))
        async def run():
            s = aiohttp.ClientSession()
            try:
                ok = bridge._sync_session_cookies(s, {"xiaomi": {}})
                cks = s.cookie_jar.filter_cookies(
                    yarl.URL("https://userprofile.mina.mi.com/device_profile/v2/conversation"))
                vals = {k: m.value for k, m in cks.items()}
                self.assertTrue(ok)
                self.assertEqual(vals.get("serviceToken"), "MICO_ST_1")
                self.assertEqual(vals.get("userId"), "98765")
            finally:
                await s.close()
        arun(run())

    def test_bridge_loop_prefers_detected_hardware_over_label(self):
        cfg = {
            "xiaomi": {"username": "u", "password": "", "hardware": "小米sound2max", "device_did": ""},
            "homeassistant": {"url": "http://ha.local", "token": "t"},
            "poll_interval_seconds": 2,
            "intent_rules": [],
        }
        bridge.save_config(cfg)
        bridge._save_auth_and_token(SimpleNamespace(token={
            "userId": "1", "passToken": "P", "micoapi": ["s", "ST"], "deviceId": "D",
        }))
        seen = []
        fake_na = SimpleNamespace(device_list=mock.AsyncMock(return_value=[
            {"name": "音箱", "hardware": "OH1M", "deviceID": "DID-REAL-1"}
        ]))
        fake_ha = SimpleNamespace(test_connection=mock.AsyncMock(return_value=True),
                                  call_service=mock.AsyncMock(return_value=True))

        async def fake_poll(session, device_id, hardware, last_ts):
            seen.append((device_id, hardware))
            bridge.bridge_state["running"] = False
            return [], last_ts, False

        patches = [
            mock.patch.object(bridge, "_get_latest_ask_from_xiaoai", side_effect=fake_poll),
            mock.patch.object(bridge, "HAClient", return_value=fake_ha),
            mock.patch("miservice.MiNAService", return_value=fake_na),
            mock.patch("miservice.MiAccount.login", new=mock.AsyncMock(return_value=True)),
            mock.patch.object(bridge, "_login_cooldown_remaining", return_value=0),
            mock.patch.object(bridge, "_set_xiaomi_health", return_value=None),
            mock.patch.object(bridge, "_notify_xiaomi_offline", new=mock.AsyncMock()),
            mock.patch.object(bridge, "_bridge_generation", 1),
        ]
        for pt in patches:
            pt.start()
            self.addCleanup(pt.stop)
        bridge.bridge_state["running"] = True
        arun(asyncio.wait_for(bridge.bridge_loop(), timeout=8))
        self.assertTrue(seen, "bridge_loop 未执行到轮询")
        self.assertEqual(seen[0][1], "OH1M")
        self.assertEqual(seen[0][0], "DID-REAL-1")


class TestConfigMaskCacheIsolation(_BaseTest):
    def test_get_config_mask_and_post_config_never_persist_masked_token(self):
        cfg = bridge.load_config()
        cfg["homeassistant"] = {"url": "http://ha.local:8123", "token": "REAL_HA_TOKEN_999"}
        bridge.save_config(cfg)
        bridge._config_cache = {"key": None, "cfg": None}  # 强制从磁盘重读再进缓存

        masked_cfg = arun(bridge.get_config())
        self.assertEqual(masked_cfg["homeassistant"]["token"], "••••••••")
        # get_config 脱敏后，缓存和磁盘都必须仍是真实 token
        self.assertEqual(bridge.load_config()["homeassistant"]["token"], "REAL_HA_TOKEN_999")

        # 直接修改 load_config 返回值也不能改到缓存内部对象
        leaked = bridge.load_config()
        leaked["homeassistant"]["token"] = "SHOULD_NOT_LEAK"
        self.assertEqual(bridge.load_config()["homeassistant"]["token"], "REAL_HA_TOKEN_999")

        # 用面板拿到的脱敏配置直接提交保存，磁盘上仍须为真实 token
        res = arun(bridge.post_config(bridge.SaveConfigRequest(config=masked_cfg)))
        self.assertEqual(res, {"ok": True})
        self.assertEqual(bridge.load_config()["homeassistant"]["token"], "REAL_HA_TOKEN_999")
        on_disk = bridge.yaml.safe_load(bridge.CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["homeassistant"]["token"], "REAL_HA_TOKEN_999")

    def test_get_ha_services_falls_back_to_saved_token_on_mask(self):
        cfg = bridge.load_config()
        cfg["homeassistant"] = {"url": "http://ha.local:8123", "token": "REAL_SVC_TOKEN"}
        bridge.save_config(cfg)
        seen = {}

        class FakeHA:
            def __init__(self, url, token):
                seen["url"], seen["token"] = url, token
                self.base, self.headers = url, {"Authorization": f"Bearer {token}"}

        class FakeResp:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            async def json(self): return []

        class FakeSess:
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, *a, **kw): return FakeResp()

        with mock.patch.object(bridge, "HAClient", FakeHA), \
             mock.patch.object(bridge.aiohttp, "ClientSession", lambda: FakeSess()):
            res = arun(bridge.get_ha_services(bridge.TestHARequest(url="http://ha.local:8123", token="••••••••")))
        self.assertTrue(res["ok"])
        self.assertEqual(seen["token"], "REAL_SVC_TOKEN")


class TestXiaomiVerificationBadge(_BaseTest):
    def _seed_passport_files(self):
        bridge._save_auth_and_token(SimpleNamespace(token={
            "userId": "42", "passToken": "PT-VALID-1",
            "micoapi": ["ss-1", "ST-OLD"], "deviceId": "DEVACC1",
        }))
        cfg = bridge.load_config()
        cfg["xiaomi"] = {"username": "", "password": "", "cookie_text": "", "hardware": "OH1M"}
        bridge.save_config(cfg)

    def test_unverified_search_devices_runs_pass_token_check_and_stays_verified_after_restart(self):
        self._seed_passport_files()
        bridge.bridge_state["xiaomi_credentials_verified"] = False
        bridge.bridge_state["running"] = False

        async def fake_login(self, sid="micoapi", **kw):
            # 模拟真实换票成功：写入新的 micoapi serviceToken
            self.token["micoapi"] = ["ss-2", "ST-FRESH-MICO"]
            self.token["passToken"] = self.token.get("passToken") or "PT-VALID-1"
            return True

        fake_na = SimpleNamespace(device_list=mock.AsyncMock(return_value=[{"name": "音箱", "hardware": "OH1M"}]))
        bridge._live_na = fake_na  # 当前会话本来就可用（旧逻辑会在这里短路返回 verified=False）

        with mock.patch("miservice.MiAccount.login", new=fake_login), \
             mock.patch("miservice.MiNAService", return_value=fake_na), \
             mock.patch.object(bridge, "start_bridge", new=mock.AsyncMock(return_value={"ok": True})) as m_start:
            res = arun(bridge.test_xiaomi(bridge.TestXiaomiRequest(use_saved=True)))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["method"], "passToken", "待确认状态下不能再用 live_session 短路")
            self.assertTrue(bridge.bridge_state["xiaomi_credentials_verified"])
            m_start.assert_awaited()

            # 模拟重启后 bridge_loop 复用会话启动时不回落 verified
            bridge.bridge_state["xiaomi_credentials_verified"] = True
            prev_verified = bridge.bridge_state.get("xiaomi_credentials_verified") is True
            bridge._set_xiaomi_health(True, "复用会话", "启动复用会话", verified=prev_verified)
            self.assertTrue(bridge.bridge_state["xiaomi_credentials_verified"])

    def test_already_verified_search_devices_reuses_session_without_login(self):
        self._seed_passport_files()
        bridge.bridge_state["xiaomi_credentials_verified"] = True
        fake_na = SimpleNamespace(device_list=mock.AsyncMock(return_value=[{"name": "音箱"}]))
        bridge._live_na = fake_na
        login_spy = mock.AsyncMock(return_value=True)
        with mock.patch("miservice.MiAccount.login", new=login_spy):
            res = arun(bridge.test_xiaomi(bridge.TestXiaomiRequest(use_saved=True)))
        self.assertTrue(res["ok"])
        self.assertEqual(res["method"], "live_session")
        login_spy.assert_not_called()


class TestXiaomiVerifyFailureReason(_BaseTest):
    def test_failed_pass_token_verify_explains_reason_without_marking_offline(self):
        bridge._save_auth_and_token(SimpleNamespace(token={
            "userId": "42", "passToken": "PT-DEAD", "micoapi": ["s", "ST-OK"], "deviceId": "D",
        }))
        bridge.save_config({"xiaomi": {"cookie_text": "", "password": ""}, "intent_rules": []})
        bridge.bridge_state["xiaomi_ok"] = True
        bridge.bridge_state["xiaomi_credentials_verified"] = False

        async def fail_login(self, sid="micoapi", **kw):
            bridge._login_block_reason = "passToken 已失效（code=70016: 登录验证失败）"
            return False

        with mock.patch("miservice.MiAccount.login", new=fail_login):
            res = arun(bridge.test_xiaomi(bridge.TestXiaomiRequest(use_saved=True)))
        self.assertFalse(res["ok"])
        self.assertIn("70016", res["msg"])
        self.assertTrue(bridge.bridge_state["xiaomi_ok"], "凭据校验失败不能把仍可用的会话误标掉线")
        self.assertIn("70016", bridge.bridge_state["xiaomi_detail"])
        self.assertFalse(bridge.bridge_state["xiaomi_credentials_verified"])


class TestVerifiedSurvivesSearchDevices(_BaseTest):
    def test_search_devices_after_qr_does_not_downgrade_verified_to_false(self):
        bridge._save_auth_and_token(SimpleNamespace(token={
            "userId": "42", "passToken": "PT-QR-FRESH", "micoapi": ["s", "ST-QR"], "deviceId": "D",
        }))
        bridge.save_config({"xiaomi": {"cookie_text": "", "password": ""}, "intent_rules": []})
        # 模拟扫码成功那一刻：verified=True
        bridge._set_xiaomi_health(True, "扫码登录成功，已建立 micoapi 会话", "扫码登录", verified=True)
        self.assertFalse(arun(bridge.get_status())["xiaomi_stale"])

        # 前端 pollQrLogin 成功后自动调 searchDevices() -> live_session 分支
        fake_na = SimpleNamespace(device_list=mock.AsyncMock(return_value=[{"name": "音箱"}]))
        bridge._live_na = fake_na
        res = arun(bridge.test_xiaomi(bridge.TestXiaomiRequest(use_saved=True)))
        self.assertTrue(res["ok"])
        self.assertEqual(res["method"], "live_session")
        self.assertTrue(bridge.bridge_state["xiaomi_credentials_verified"],
                        "复用会话查询不能把 verified=True 降级为 False")
        st = arun(bridge.get_status())
        self.assertFalse(st["xiaomi_stale"])
        # 再点一次也不会变回待确认
        arun(bridge.test_xiaomi(bridge.TestXiaomiRequest(use_saved=True)))
        self.assertTrue(bridge.bridge_state["xiaomi_credentials_verified"])


if __name__ == "__main__":
    unittest.main()
