# -*- coding: utf-8 -*-
"""v3.12.6 回归测试：掉线根因是"各路径各自登录"，这里守住三条约束。

1. passToken 已被当作凭据时，绝不走密码登录（会把手机米家 App 踢下线、
   并触发小米风控轮换 passToken）。
2. 登录失败后进入熔断窗口，别连续重试（连续 serviceLogin 本身就是踢掉
   手机端登录的主要原因）。
3. 小米只在 Set-Cookie 下发轮换后的 passToken 时，要能从 Cookie 里补抓，
   而不是抛 KeyError 让整次播报失败。

运行方式（容器内，避免本机缺依赖）：
    docker cp bridge.py xiaoai-ha-bridge:/tmp/t/bridge.py
    docker cp tests xiaoai-ha-bridge:/tmp/t/tests
    docker exec -w /tmp/t xiaoai-ha-bridge sh -c 'mkdir -p logs && python -m unittest discover -s tests -v'
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class _Cookie:
    def __init__(self, key, value):
        self.key = key
        self.value = value


class _Session:
    """只需要 cookie_jar 的 aiohttp session 替身。"""

    def __init__(self, cookies=()):
        self.cookie_jar = list(cookies)
        self.closed = False


class _Account:
    def __init__(self, token=None):
        self.token = token


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _PatchedAccount:
    """在打过补丁的 MiAccount 上跑 login，_serviceLogin 用脚本化响应。"""

    def __init__(self, responses, token):
        from miservice.miaccount import MiAccount
        bridge._patch_miservice_login()   # 幂等
        self.calls = []
        self.responses = list(responses)
        self.acct = MiAccount(_Session(), "user", "pass", None)
        self.acct.token = token
        self.acct._serviceLogin = self._fake_service_login
        self.acct._securityTokenService = self._fake_security_token

    async def _fake_service_login(self, uri, data=None):
        self.calls.append(uri)
        return self.responses.pop(0)

    async def _fake_security_token(self, location, nonce, ssecurity):
        return "svc-token-new"

    def login(self):
        return _run(self.acct.login("micoapi"))


class TestNoPasswordFallback(unittest.TestCase):
    def setUp(self):
        self._saved = bridge._login_blocked_until
        self._saved_paths = (bridge.AUTH_PATH, bridge.TOKEN_PATH)
        # 登录成功分支会调 _save_auth_and_token，必须重定向到临时目录，
        # 否则会把测试假 token 写进真实的 config/auth.json。
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        bridge.AUTH_PATH = root / "auth.json"
        bridge.TOKEN_PATH = root / ".mi.token"
        self._old_golden = bridge.GOLDEN_PATH
        bridge.GOLDEN_PATH = root / "auth.golden.json"
        bridge._login_blocked_until = 0.0
        bridge._login_block_reason = ""

    def tearDown(self):
        bridge._login_blocked_until = self._saved
        bridge.AUTH_PATH, bridge.TOKEN_PATH = self._saved_paths
        bridge.GOLDEN_PATH = self._old_golden
        self._tmp.cleanup()

    def test_expired_pass_token_never_falls_back_to_password(self):
        acc = _PatchedAccount([{"code": 70016, "description": "登录验证失败"}],
                              {"deviceId": "DEV", "passToken": "P-old", "userId": "42"})
        self.assertFalse(acc.login())
        # 只调了 serviceLogin，没有调密码登录 serviceLoginAuth2
        self.assertEqual(len(acc.calls), 1)
        self.assertIn("serviceLogin?sid=micoapi", acc.calls[0])
        # 进入熔断，短时间内同一进程不会再打登录接口
        self.assertGreater(bridge._login_blocked_until, 0.0)

    def test_second_login_within_cooldown_is_rejected_without_request(self):
        acc = _PatchedAccount([{"code": 70016}], {"deviceId": "DEV", "passToken": "P"})
        self.assertFalse(acc.login())
        with self.assertRaises(Exception) as ctx:
            acc.login()
        self.assertIn("熔断", str(ctx.exception))
        self.assertEqual(len(acc.calls), 1)

    def test_password_login_still_possible_for_pure_password_config(self):
        # 本地没有任何 passToken（纯账号密码配置）时才允许密码登录
        responses = [
            {"code": 70016, "qs": "q", "sid": "s", "_sign": "x",
             "callback": "https://x", "description": "验证失败"},
            {"code": 0, "userId": "42", "passToken": "P-new",
             "location": "https://x", "nonce": 1, "ssecurity": "ss"},
        ]
        acc = _PatchedAccount(responses, {"deviceId": "DEV"})
        acc.acct._bridge_allow_password = True
        self.assertTrue(acc.login())
        self.assertEqual(len(acc.calls), 2)
        self.assertEqual(acc.acct.token["passToken"], "P-new")
        self.assertEqual(acc.acct.token["micoapi"], ("ss", "svc-token-new"))


class TestPassTokenFromJar(unittest.TestCase):
    def setUp(self):
        self._saved_block = bridge._login_blocked_until
        self._saved_paths = (bridge.AUTH_PATH, bridge.TOKEN_PATH)
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        bridge.AUTH_PATH = root / "auth.json"
        bridge.TOKEN_PATH = root / ".mi.token"
        self._old_golden = bridge.GOLDEN_PATH
        bridge.GOLDEN_PATH = root / "auth.golden.json"
        bridge._login_blocked_until = 0.0

    def tearDown(self):
        bridge._login_blocked_until = self._saved_block
        bridge.AUTH_PATH, bridge.TOKEN_PATH = self._saved_paths
        bridge.GOLDEN_PATH = self._old_golden
        self._tmp.cleanup()

    def test_returns_pass_token_from_cookie_jar(self):
        sess = _Session([_Cookie("deviceId", "D"), _Cookie("passToken", "P-jar")])
        self.assertEqual(bridge._pass_token_from_jar(sess), "P-jar")

    def test_returns_empty_when_absent_or_session_lacks_jar(self):
        self.assertEqual(bridge._pass_token_from_jar(_Session()), "")
        self.assertEqual(bridge._pass_token_from_jar(object()), "")

    def test_login_uses_jar_token_when_body_omits_it(self):
        bridge._login_blocked_until = 0.0
        from miservice.miaccount import MiAccount
        bridge._patch_miservice_login()
        acct = MiAccount(_Session([_Cookie("passToken", "P-jar")]), "u", "p", None)
        acct.token = {"deviceId": "DEV", "passToken": "P-old", "userId": "42"}

        async def fake_service_login(uri, data=None):
            return {"code": 0, "userId": "42", "location": "https://x",
                    "nonce": 1, "ssecurity": "ss"}   # 没有 passToken

        async def fake_security_token(location, nonce, ssecurity):
            return "svc"

        acct._serviceLogin = fake_service_login
        acct._securityTokenService = fake_security_token
        self.assertTrue(_run(acct.login("micoapi")))
        self.assertEqual(acct.token["passToken"], "P-jar")


class TestRefreshLiveToken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_paths = (bridge.AUTH_PATH, bridge.TOKEN_PATH)
        self._old_live = bridge._live_na
        bridge.AUTH_PATH = self.root / "auth.json"
        bridge.TOKEN_PATH = self.root / ".mi.token"

    def tearDown(self):
        bridge.AUTH_PATH, bridge.TOKEN_PATH = self._old_paths
        bridge._live_na = self._old_live
        self.tmp.cleanup()

    def test_merges_new_pass_token_but_keeps_session(self):
        bridge.TOKEN_PATH.write_text(json.dumps({
            "passToken": "P-new", "userId": "42", "deviceId": "DEV",
            "micoapi": ["ss", "svc"],
        }), encoding="utf-8")
        bridge.AUTH_PATH.write_text(json.dumps({
            "passToken": "P-new", "userId": "42", "deviceId": "DEV",
        }), encoding="utf-8")

        acct = _Account({"deviceId": "DEV", "passToken": "P-old",
                         "userId": "42", "micoapi": ["ss", "svc"]})
        bridge._live_na = SimpleNamespace(account=acct)

        bridge._refresh_live_token({"xiaomi": {}})

        self.assertEqual(acct.token["passToken"], "P-new")
        self.assertEqual(acct.token["micoapi"], ["ss", "svc"])

    def test_noop_without_live_session(self):
        bridge._live_na = None
        bridge._refresh_live_token({"xiaomi": {}})   # 不应抛异常


class TestReloadTokenFromFiles(unittest.TestCase):
    """401 时先换用磁盘上别处登录写下的新会话，别急着拿旧 passToken 重登。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._old_paths = (bridge.AUTH_PATH, bridge.TOKEN_PATH)
        bridge.AUTH_PATH = self.root / "auth.json"
        bridge.TOKEN_PATH = self.root / ".mi.token"

    def tearDown(self):
        bridge.AUTH_PATH, bridge.TOKEN_PATH = self._old_paths
        self.tmp.cleanup()

    def test_adopts_newer_session_from_disk(self):
        bridge.TOKEN_PATH.write_text(json.dumps({
            "passToken": "P-old", "userId": "42", "deviceId": "DEV",
            "micoapi": ["ss-new", "svc-new"],
        }), encoding="utf-8")
        bridge.AUTH_PATH.write_text(json.dumps({
            "passToken": "P-old", "userId": "42", "deviceId": "DEV",
        }), encoding="utf-8")

        acct = _Account({"deviceId": "DEV", "passToken": "P-old",
                         "userId": "42", "micoapi": ["ss-old", "svc-old"]})
        self.assertTrue(bridge._reload_token_from_files(acct))
        self.assertEqual(acct.token["micoapi"], ["ss-new", "svc-new"])

    def test_reports_unchanged_when_same(self):
        bridge.TOKEN_PATH.write_text(json.dumps({
            "passToken": "P1", "userId": "42", "deviceId": "DEV",
            "micoapi": ["ss", "svc"],
        }), encoding="utf-8")
        bridge.AUTH_PATH.write_text(json.dumps({
            "passToken": "P1", "userId": "42", "deviceId": "DEV",
        }), encoding="utf-8")
        acct = _Account({"deviceId": "DEV", "passToken": "P1",
                         "userId": "42", "micoapi": ["ss", "svc"]})
        self.assertFalse(bridge._reload_token_from_files(acct))


if __name__ == "__main__":
    unittest.main()
