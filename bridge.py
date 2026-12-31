#!/usr/bin/env python3
"""
小爱同学 → Home Assistant 语音控制桥接器 v2
Web 配置版 | 端口 47521

依赖：
  pip install miservice aiohttp pyyaml fastapi uvicorn[standard] python-multipart
"""

import asyncio
import copy
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ──────────────── 常量 ────────────────
VERSION = "3.12.10"
CONFIG_PATH = Path("config/config.yaml")
LOG_PATH = Path("logs/bridge.log")
TOKEN_PATH = Path("config/.mi.token")
AUTH_PATH = Path("config/auth.json")
# golden 登录票：只在人工登录（扫码/密码）时写入，日常静默重登永远出示它（参考 xiaomusic）
GOLDEN_PATH = Path("config/auth.golden.json")
WEB_PORT = 47521

LATEST_ASK_API = "https://userprofile.mina.mi.com/device_profile/v2/conversation?source=dialogu&hardware={hardware}&timestamp={timestamp}&limit=2"
COOKIE_TEMPLATE = "deviceId={device_id}; serviceToken={service_token}; userId={user_id}"
GET_ASK_BY_MINA = ["M01"]

# QR 扫码登录状态。同一张票据只允许一个长轮询，避免小米回 403 HTML。
_qr_state: dict = {}
_qr_poll_lock = asyncio.Lock()
_qr_generation = 0  # 每次生成二维码自增，旧轮询据此丢弃过期结果

LOG_PATH.parent.mkdir(parents=True, exist_ok=True)

# ──────────────── 日志 ────────────────
log_records: list[dict] = []  # 内存中保留最近 200 条，供前端实时查看


class MemHandler(logging.Handler):
    def emit(self, record: logging.LogRecord):
        log_records.append(
            {
                "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                "level": record.levelname,
                "msg": self.format(record),
            }
        )
        if len(log_records) > 200:
            log_records.pop(0)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        MemHandler(),
    ],
)
log = logging.getLogger(__name__)

# 接入 miservice 库的 DEBUG 日志，便于诊断登录问题
logging.getLogger("miservice").setLevel(logging.INFO)
logging.getLogger("miservice.miaccount").setLevel(logging.INFO)


# ──────────────── miservice 登录加固补丁 ────────────────
# 上游 miservice 有两个会让登录态"越修越坏"的行为：
#   1. mi_request 收到 401 时直接 self.token = None，随后 login() 只能拿
#      deviceId 去走密码登录；当前小米风控下密码登录不返回 userId，触发
#      KeyError: 'userId'，异常分支还会把 .mi.token 删掉。
#   2. 只有库内部保存 .mi.token，auth.json 不会同步；passToken 轮换后
#      auth.json 变旧，下次启动/桥接重登就会失败。
# 进程启动时打两个补丁：401 重登保留 passToken/userId/deviceId；任何登录
# 成功都同步写回 auth.json + .mi.token。
# 2026-12 追加：登录凭据分两层——golden（人工认证时写死，日常只读）负责续命，
# auth.json/.mi.token（每次重登回写的轮换副本）负责携带会话。轮换丢票只脏副本、不断链。
def _patch_miservice_login() -> None:
    global _login_lock
    try:
        from miservice.miaccount import MiAccount as _MiAccount
    except Exception:  # miservice 未安装时不影响其他功能
        return
    if getattr(_MiAccount, "_bridge_patched", False):
        return

    def _set_cooldown(seconds: float, reason: str, kind: str) -> None:
        global _login_blocked_until, _login_block_reason, _login_block_kind
        _login_blocked_until = time.monotonic() + seconds
        _login_block_reason = (reason or "")[:120]
        _login_block_kind = kind

    def _restore_identity(token: dict, saved: dict) -> None:
        for k, v in saved.items():
            if v is None:
                token.pop(k, None)
            else:
                token[k] = v

    async def _do_login(self, sid: str) -> bool:
        global _login_blocked_until, _login_block_reason, _login_block_kind
        from miservice.miaccount import get_random as _get_random

        if not isinstance(self.token, dict):
            self.token = {"deviceId": _get_random(16).upper()}
        elif not self.token.get("deviceId"):
            self.token["deviceId"] = _get_random(16).upper()

        saved_identity = {k: self.token.get(k) for k in ("passToken", "userId", "deviceId")}
        cur_pass = self.token.get("passToken") or ""
        prefer_current = bool(getattr(self, "_bridge_prefer_current_token", False))
        golden = _read_json_dict(GOLDEN_PATH)
        golden_pass = golden.get("passToken") or ""
        # golden 只在同一账号（或 userId 未知）时可用，避免换账号/扫码串票
        uid_compatible = (
            not golden.get("userId") or not self.token.get("userId")
            or str(golden["userId"]) == str(self.token["userId"])
        )
        use_golden_first = bool(
            golden_pass and uid_compatible and not prefer_current
        )

        # 候选票顺序：默认 golden 静默续命优先（作者架构）；扫码/显式新票优先当前票。
        offers: list[tuple[str, str, str]] = []
        if use_golden_first and golden_pass != cur_pass:
            offers.append((golden_pass,
                           str(golden.get("userId") or self.token.get("userId") or ""),
                           str(golden.get("deviceId") or self.token.get("deviceId") or "")))
        if cur_pass:
            offers.append((cur_pass, str(self.token.get("userId") or ""),
                           str(self.token.get("deviceId") or "")))
        elif not use_golden_first and golden_pass and uid_compatible:
            offers.append((golden_pass,
                           str(golden.get("userId") or ""),
                           str(golden.get("deviceId") or self.token.get("deviceId") or "")))
        if not offers:
            offers.append(("", str(self.token.get("userId") or ""), str(self.token["deviceId"])))

        fresh_human_login = False
        last_err = ""
        for idx, (offer_pass, offer_uid, offer_did) in enumerate(offers):
            self.token["deviceId"] = offer_did or self.token["deviceId"]
            if offer_pass:
                self.token["passToken"] = offer_pass
            else:
                self.token.pop("passToken", None)
            if offer_uid:
                self.token["userId"] = offer_uid

            try:
                resp = await asyncio.wait_for(
                    self._serviceLogin(f"serviceLogin?sid={sid}&_json=true"), timeout=20)
            except Exception as e:
                _restore_identity(self.token, saved_identity)
                raise

            if not isinstance(resp, dict):
                _restore_identity(self.token, saved_identity)
                raise ValueError(f"serviceLogin 响应格式异常: {type(resp).__name__}")

            if resp.get("code") != 0:
                code = resp.get("code")
                desc = resp.get("description") or resp.get("desc") or ""
                # 本地已有 passToken（或不允许密码登录）：绝不在未授权时尝试密码登录
                if offer_pass or not getattr(self, "_bridge_allow_password", False):
                    last_err = f"code={code} {desc}".strip()
                    # 若优先出示的 golden 被拒，而本地还有另一张不同的当前票，允许再试当前票一次
                    if idx + 1 < len(offers):
                        log.warning("优先登录票被拒（%s），尝试备用登录票一次", last_err)
                        continue
                    _restore_identity(self.token, saved_identity)
                    raise _AuthRejectedError(
                        f"passToken 已失效（code={code}: {desc}），请到 Web 配置页重新扫码登录")

                # 纯账号密码且没有任何可用 passToken 时，才走密码路径（仅一次）
                log.warning("⚠️ 使用密码登录小米账号（可能触发风控），建议改用扫码登录")
                try:
                    data = {
                        "_json": "true",
                        "qs": resp["qs"],
                        "sid": resp["sid"],
                        "_sign": resp["_sign"],
                        "callback": resp["callback"],
                        "user": self.username,
                        "hash": hashlib.md5(self.password.encode()).hexdigest().upper(),
                    }
                    resp = await asyncio.wait_for(
                        self._serviceLogin("serviceLoginAuth2", data), timeout=20)
                except KeyError as e:
                    _restore_identity(self.token, saved_identity)
                    raise _AuthRejectedError(f"密码登录响应缺少字段（KeyError {e}）")
                except Exception:
                    _restore_identity(self.token, saved_identity)
                    raise
                if not isinstance(resp, dict) or resp.get("code") != 0:
                    _restore_identity(self.token, saved_identity)
                    pcode = resp.get("code") if isinstance(resp, dict) else "?"
                    pdesc = str((resp.get("description") or resp.get("desc") or "") if isinstance(resp, dict) else "")[:100]
                    raise _AuthRejectedError(f"密码登录被拒 code={pcode} {pdesc}".strip())
                fresh_human_login = True

            # 小米有时把轮换后的 passToken 只塞进 Set-Cookie、不放回 body。
            pass_token = resp.get("passToken") or ""
            if not pass_token:
                pass_token = _pass_token_from_jar(self.session)
                if pass_token:
                    log.warning("登录响应未返回 passToken，已从 Cookie 补抓（%s…）", _tok_hash(pass_token))
            if not pass_token:
                pass_token = offer_pass
                if pass_token:
                    log.warning("登录响应与 Cookie 均无新 passToken，沿用本次出示的票（%s…）；"
                                "若服务端已轮换，轮换副本会变旧，下次重登自动回到 golden 票",
                                _tok_hash(pass_token))
            if not resp.get("userId"):
                _restore_identity(self.token, saved_identity)
                raise _AuthRejectedError("登录响应缺少 userId（KeyError: userId）")
            if not pass_token:
                _restore_identity(self.token, saved_identity)
                raise _AuthRejectedError("登录响应缺少 passToken（KeyError: passToken）")

            # 会话交换与凭据字段更新：先换好 serviceToken 再统一提交到内存与磁盘
            try:
                service_token = await asyncio.wait_for(
                    self._securityTokenService(resp["location"], resp["nonce"], resp["ssecurity"]),
                    timeout=25)
            except Exception:
                _restore_identity(self.token, saved_identity)
                raise
            self.token["userId"] = str(resp["userId"])
            self.token["passToken"] = pass_token
            self.token[sid] = (resp["ssecurity"], service_token)

            # 落盘失败不应把“已经登录成功”误判成登录失败并锁 10 分钟
            try:
                _save_auth_and_token(self)
                if self.token_store and Path(
                        getattr(self.token_store, "token_path", str(TOKEN_PATH))) != Path(TOKEN_PATH):
                    self.token_store.save_token(self.token)
            except Exception as e:
                log.warning("登录成功但持久化 token 失败（内存会话仍可用）: %s", e)

            _login_blocked_until = 0.0
            _login_block_reason = ""
            _login_block_kind = ""
            self._bridge_last_login_mono = time.monotonic()
            if fresh_human_login:
                _write_golden(self.token, "密码登录成功")
            elif not GOLDEN_PATH.exists() and use_golden_first is False and offer_pass and offer_pass == pass_token:
                # 老安装首次静默登录成功且与出示票一致时引导一份 golden，避免用意外票覆盖 golden
                _write_golden(self.token, "首次引导")
            return True

        _restore_identity(self.token, saved_identity)
        raise _AuthRejectedError(last_err or "登录失败")

    async def _login(self, sid):
        # 熔断快路径：冷却期内直接拒绝，不发任何请求
        wait = _login_cooldown_remaining()
        if wait > 0:
            raise Exception(
                f"登录已临时熔断 {int(wait)}s（上次失败：{_login_block_reason}）；"
                f"请到 Web 配置页重新扫码登录"
            )
        async with _get_login_lock():
            # 双检：排队期间可能已有并发任务完成登录或触发熔断
            wait = _login_cooldown_remaining()
            if wait > 0:
                raise Exception(
                    f"登录已临时熔断 {int(wait)}s（上次失败：{_login_block_reason}）"
                )
            last_ok = getattr(self, "_bridge_last_login_mono", 0.0)
            if (time.monotonic() - last_ok < _LOGIN_DEDUPE_WINDOW
                    and isinstance(self.token, dict) and self.token.get(sid)
                    and self.token.get("passToken")):
                log.info("登录单飞合并：%ss 内已有成功登录，复用当前会话", int(_LOGIN_DEDUPE_WINDOW))
                return True
            try:
                return await _do_login(self, sid)
            except _AuthRejectedError as e:
                _set_cooldown(_LOGIN_COOLDOWN, str(e), "auth")
                log.error("小米账号登录失败: %s", e)
                return False
            except Exception as e:
                if _is_transient_error(e):
                    _set_cooldown(_LOGIN_NETWORK_COOLDOWN, f"网络异常: {e}", "network")
                    log.warning("小米登录遇到网络/网关异常（%.0fs 后允许重试，不清除凭据）: %s",
                                _LOGIN_NETWORK_COOLDOWN, e)
                else:
                    _set_cooldown(_LOGIN_COOLDOWN, str(e), "auth")
                    log.error("小米账号登录失败: %s", e)
                return False

    async def _mi_request(self, sid, url, data, headers, relogin=True):
        headers["User-Agent"] = self.now_ua
        status = None
        resp = "Login failed"

        def _sess_ok(tok) -> bool:
            sess = tok.get(sid) if isinstance(tok, dict) else None
            return bool(isinstance(tok, dict) and tok.get("userId")
                        and isinstance(sess, (list, tuple)) and len(sess) > 1 and sess[1])

        try:
            need_login = not (self.token and _sess_ok(self.token))
            if need_login:
                if await self.login(sid) is False and not _sess_ok(self.token):
                    raise RuntimeError("登录未完成，且当前无可复用会话（可能处于熔断冷却期）")
            if _sess_ok(self.token):
                cookies = {
                    "userId": str(self.token["userId"]),
                    "serviceToken": self.token[sid][1],
                }
                content = data(self.token, cookies) if callable(data) else data
                method = "GET" if data is None else "POST"
                log.info("%s %s", url, content)
                async with self.session.request(
                    method, url, data=content, cookies=cookies, headers=headers,
                    timeout=aiohttp.ClientTimeout(total=_MI_REQUEST_TIMEOUT),
                ) as r:
                    status = r.status
                    if status == 200:
                        try:
                            resp = await r.json(content_type=None)
                        except (ValueError, aiohttp.ClientError):
                            resp = {"code": -1, "message": "non-json response"}
                        if isinstance(resp, dict):
                            code = resp.get("code")
                            _msg = str(resp.get("message") or resp.get("msg") or "")
                            if code == 0 or code == "0":
                                try:
                                    _mark_session_ok()
                                except Exception:
                                    pass
                                return resp
                            low_msg = _msg.lower()
                            if (code in (401, 403, 70016) or code in ("401", "403", "70016")
                                    or "auth" in low_msg.split()
                                    or "登录验证失败" in _msg or "登录已过期" in _msg
                                    or "service token" in low_msg):
                                status = 401
                    else:
                        resp = await r.text()
                        if status in (401, 403):
                            status = 401
                if status == 401 and relogin:
                    log.warning("Auth error on request %s，先同步磁盘会话再决定是否重登", url)
                    if _reload_token_from_files(self) and _sess_ok(self.token):
                        return await _mi_request(self, sid, url, data, headers, False)
                    # 去掉失效的 micoapi 会话，但保留 passToken/userId/deviceId 供 login 换票
                    self.token = {
                        k: self.token[k]
                        for k in ("userId", "passToken", "deviceId")
                        if self.token and self.token.get(k)
                    } or None
                    return await _mi_request(self, sid, url, data, headers, False)
            else:
                resp = "Login failed"
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError) as e:
            # 网络超时/连接错误直接向上抛，不当作登录态失效、不发掉线邮件
            raise RuntimeError(f"请求小米服务超时或网络异常: {type(e).__name__}: {e}") from e

        # 只有明确的鉴权失败（而非网络超时/限流/业务错误）才标记会话掉线
        if status == 401:
            try:
                was_ok = bridge_state.get("xiaomi_ok") is not False
                _set_xiaomi_health(False, "小米会话鉴权失败：token 已失效且自动重登失败", "会话请求", "session")
                if was_ok:
                    _spawn_task(_notify_xiaomi_offline(
                        load_config(), "小米会话鉴权失败（token 已失效）"), name="notify-xiaomi-offline")
            except Exception:
                pass
        raise Exception(f"Error {url}: {resp}")

    _MiAccount.login = _login
    _MiAccount.mi_request = _mi_request
    _MiAccount._bridge_patched = True
    log.info("已应用 miservice 登录加固补丁")




_patch_miservice_login()

# ──────────────── 运行状态 ────────────────
bridge_state = {
    "poll_error": None,
    "running": False,
    "connected": False,
    "last_command": None,
    "last_command_time": None,
    "command_count": 0,
    "error": None,
    "start_time": None,
    "pending_clarify": None,   # 正在等待用户回答的澄清问题
    # 小米账号登录态健康度（与 bridge_loop 是否在跑无关，专门给面板提示用）
    "xiaomi_ok": None,          # True=最近一次登录/校验成功 / False=失败 / None=还没检测
    "xiaomi_checked_at": None,  # 最近一次检测时间 MM-DD HH:MM:SS
    "xiaomi_checked_ts": None,  # 最近一次检测的 epoch，用于判断“多久没校验过”
    "xiaomi_detail": None,      # 最近一次检测的说明/失败原因（截断）
    "xiaomi_source": None,      # 最近一次检测来源：启动登录/启动复用会话/Token 重登/搜索设备/周期体检/会话请求
    "xiaomi_fail_scope": None,  # 失败类型：login=登录凭据失效 / session=会话鉴权失效
    "xiaomi_session_ok": None,  # 控制链路（micoapi 会话）最近一次请求是否成功
    "xiaomi_session_at": None,  # 控制链路最近一次成功时间 MM-DD HH:MM
    "xiaomi_credentials_verified": None,  # passToken/Cookie/密码是否被真正校验过（复用会话=False）
}

_bridge_task: asyncio.Task | None = None
_bridge_session: aiohttp.ClientSession | None = None
# 运行中的规则解析器：保存意图规则后直接热更新，不必重启桥接器
_active_parser: "IntentParser | None" = None

# 进程内唯一的小米会话（MiNAService）。事件播报、/api/tts 都复用它，
# 只有确实没有可复用会话时才登录。小米每次 serviceLogin 都会轮换 passToken
# 并踢掉其它客户端，反复登录正是「用一阵子就掉登录」的根源。
_live_na: "Any | None" = None
_fallback_session: aiohttp.ClientSession | None = None
_LOGIN_COOLDOWN = 600.0        # 登录失败后的熔断时长（秒）
XIAOMI_STATUS_STALE_SECONDS = 86400  # 登录凭据超过 24h 未被校验 → 面板显示“待确认”
_login_blocked_until = 0.0
_login_block_reason = ""
_login_block_kind = ""           # "" / "auth" / "network"
_LOGIN_NETWORK_COOLDOWN = 30.0
_MI_REQUEST_TIMEOUT = 20.0
_LOGIN_DEDUPE_WINDOW = 5.0
_login_lock: asyncio.Lock | None = None
_background_tasks: set[asyncio.Task] = set()
_config_cache: dict = {"key": None, "cfg": None}
_http_session: aiohttp.ClientSession | None = None
_shared_mina_lock = asyncio.Lock()
_bridge_control_lock = asyncio.Lock()
_bridge_generation = 0
_test_xiaomi_lock = asyncio.Lock()
_update_lock = asyncio.Lock()


# ──────────────── 配置 ────────────────
def load_config() -> dict:
    """读取配置。按 inode+mtime+size 缓存，每次返回深拷贝避免调用方（如脱敏）污染缓存。

    文件损坏（例如外部进程非原子写入）时返回最近一次成功加载的配置，不抛异常也不覆盖用户文件。
    """
    global _config_cache
    try:
        st = CONFIG_PATH.stat()
    except FileNotFoundError:
        default = _default_config()
        save_config(default)
        return copy.deepcopy(default)
    key = (str(CONFIG_PATH), st.st_mtime_ns, st.st_size, st.st_ino)
    if _config_cache.get("key") == key and isinstance(_config_cache.get("cfg"), dict):
        return copy.deepcopy(_config_cache["cfg"])
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            raise ValueError(f"配置根节点不是映射而是 {type(data).__name__}")
    except Exception as e:
        cached = _config_cache.get("cfg")
        if isinstance(cached, dict):
            log.error("读取配置失败，暂时沿用上次有效配置: %s", e)
            return copy.deepcopy(cached)
        log.error("读取配置失败且无缓存可用: %s", e)
        return {}
    _config_cache = {"key": key, "cfg": copy.deepcopy(data)}
    return copy.deepcopy(data)




def save_config(cfg: dict):
    global _config_cache
    if not isinstance(cfg, dict):
        raise ValueError("配置必须是字典")
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.dump(cfg, allow_unicode=True, default_flow_style=False, sort_keys=False)
    _atomic_write_text(CONFIG_PATH, text)
    try:
        st = CONFIG_PATH.stat()
        _config_cache = {
            "key": (str(CONFIG_PATH), st.st_mtime_ns, st.st_size, st.st_ino),
            "cfg": copy.deepcopy(cfg),
        }
    except OSError:
        _config_cache = {"key": None, "cfg": copy.deepcopy(cfg)}




def _default_config() -> dict:
    return {
        "xiaomi": {
            "username": "",
            "password": "",
            "hardware": "L06A",
            "device_did": "",
            "tts_reply": True,
        },
        "homeassistant": {
            "url": "http://homeassistant.local:8123",
            "token": "",
        },
        "openai": {
            "api_base": "https://api.openai.com",
            "api_key": "",
            "model": "gpt-4o-mini",
        },
        "ai_mode": False,
        # ── AI 托管行为（全部在调用点用 cfg.get(key, default) 读取，
        #    即使前端整份覆盖时漏了某个键，运行时也只会静默回落默认值）──
        "ai_fallback": "native",        # native=交给小爱原生 / reply=AI生成回复 / prompt=固定话术
        "ai_fallback_text": "抱歉，我没听懂这个指令，请换个说法。",
        "ai_context_enabled": True,     # 多轮上下文（承接"把它关掉"）
        "ai_context_turns": 4,          # 注入最近几轮对话
        "ai_clarify_enabled": True,     # 缺关键信息时反问
        "ai_clarify_ttl": 30,           # 待澄清问题有效期（秒）
        "ai_device_filter": True,       # 首轮用精简设备清单（miss 时自动全量重试）
        # ── 语音播报行为 ──
        # 接管指令时先打断小爱那句原生回答（比如"没有找到设备…"）再播报。
        # 关掉后不打断：可能与小爱原生回答撞车，导致播报延迟甚至被丢弃，但不会误停音乐。
        "interrupt_native_reply": True,
        # ── 版本更新 ──
        "update_repo": "chenshuhe/xiaoai-ha-bridge",
        "update_proxy": "",             # 访问 GitHub 的代理，形如 http://代理地址:端口（留空=直连）
        # ── 邮件通知（小米账号掉线时提醒）──
        "notify": {
            "email": {
                "enabled": False,
                "smtp_host": "",
                "smtp_port": 465,
                "security": "ssl",      # ssl / starttls / none
                "username": "",
                "password": "",
                "from_addr": "",        # 留空时用 username
                "to_addrs": "",         # 多个收件人用逗号分隔
                "cooldown_minutes": 30, # 同类告警最短间隔，避免刷屏
            },
        },
        # ── 面板访问保护（HTTP Basic Auth，可关闭）──
        "web_auth": {
            "enabled": False,
            "username": "admin",
            "password": "",
        },
        "device_aliases": {},
        "event_monitors": [],
        "poll_interval_seconds": 2,
        "intent_rules": [
            {
                "pattern": "(打开|开)(客厅灯|客厅的灯)",
                "action": {
                    "domain": "light",
                    "service": "turn_on",
                    "entity_id": "light.living_room",
                    "reply": "好的，客厅灯已打开",
                },
            },
            {
                "pattern": "(关闭|关)(客厅灯|客厅的灯)",
                "action": {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.living_room",
                    "reply": "好的，客厅灯已关闭",
                },
            },
            {
                "pattern": "把客厅灯调到{num}[%％]",
                "action": {
                    "domain": "light",
                    "service": "turn_on",
                    "entity_id": "light.living_room",
                    "brightness_pct": "{0}",
                    "reply": "好的，亮度已调整",
                },
            },
            {
                "pattern": "(打开|开)(空调|冷气)",
                "action": {
                    "domain": "climate",
                    "service": "turn_on",
                    "entity_id": "climate.living_room_ac",
                    "reply": "好的，空调已打开",
                },
            },
            {
                "pattern": "(关闭|关)(空调|冷气)",
                "action": {
                    "domain": "climate",
                    "service": "turn_off",
                    "entity_id": "climate.living_room_ac",
                    "reply": "好的，空调已关闭",
                },
            },
            {
                "pattern": "把温度设[到为]?{num}度",
                "action": {
                    "domain": "climate",
                    "service": "set_temperature",
                    "entity_id": "climate.living_room_ac",
                    "temperature": "{0}",
                    "reply": "好的，温度已设置",
                },
            },
            {
                "pattern": "(睡觉|晚安)模式",
                "action": {
                    "domain": "scene",
                    "service": "turn_on",
                    "entity_id": "scene.sleep",
                    "reply": "晚安",
                },
            },
        ],
    }


# ──────────────── 中文数字归一化 ────────────────
# 小爱的语音识别结果经常把阿拉伯数字写成中文（"42" → "四十二"），而
# {num} 会被替换成正则 (\d+)，导致规则匹配不上。这里在匹配前把"数字短语"
# 归一化成阿拉伯数字。
#
# 边界（有意保守）：
#   · 只有"后面紧跟单位"或"前面是动作/数值关键词"时才转换；
#   · "二楼灯""一起""万一""十分满意"这类词不会被改（"楼/起/分"不在单位表里）；
#   · "三点一刻""七点半"这类时间口语不强行转换（点后面跟 刻/分/半 时跳过）；
#   · 规则本身写死中文数字时，parse 会先试归一化文本、再回退原文，不会失效。
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNIT_CHARS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_NUM_CHARS = "零一二两三四五六七八九十百千万"
_CN_NUM_RUN = re.compile(rf"[{_CN_NUM_CHARS}]+(?:点[零一二三四五六七八九]+)?")
# 数字后面紧跟的量词/单位（按长度优先排列，避免"厘米"被"米"抢先）
_CN_UNIT_AFTER = re.compile(
    "(?:" + "|".join([
        "摄氏度", "厘米", "毫米", "毫升", "千克", "千瓦", "分钟", "小时",
        "度", "℃", "%", "％", "秒", "个", "档", "级", "层", "米", "元", "块",
        "岁", "倍", "次", "台", "克", "斤", "升", "瓦", "伏", "安", "天", "周",
        "月", "年",
    ]) + ")"
)
# 数字前面是这些词时也可以安全转换（覆盖"调到四十二"这种没有单位的说法）
_CN_PRE_CTX = re.compile(
    r"(?:" + "|".join([
        "增加到", "减少到", "提高到", "降低到", "设置到", "设置为", "设置成",
        "调到", "调至", "调成", "设到", "设成", "改为", "改成", "开到", "关到",
        "升到", "降到", "高到", "低到", "百分之", "千分之", "万分之", "定时", "延迟", "等待", "间隔",
        "温度", "水温", "湿度", "音量", "亮度", "风速", "风量", "角度", "位置",
        "开度", "档位", "第", "到", "为", "等于", "约", "大概",
    ]) + r")\s*$"
)


def _cn_num_to_int(text: str) -> int | None:
    """把纯中文整数转换为 int，例如 四十二→42、一百零五→105、两→2。"""
    if not text:
        return None
    total = 0       # 已结算的"万"以上部分
    section = 0     # 当前 section（万以下）
    number = 0
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
        elif ch in _CN_UNIT_CHARS:
            unit = _CN_UNIT_CHARS[ch]
            if number == 0:
                number = 1
            if unit == 10000:
                total += (section + number) * unit
                section = 0
            else:
                section += number * unit
            number = 0
        else:
            return None
    return total + section + number


def _cn_num_to_number(text: str) -> int | float | None:
    """支持整数与"一点五"这类小数；无法解析返回 None。"""
    if "点" in text:
        left, right = text.split("点", 1)
        left_val = _cn_num_to_int(left) if left else 0
        if left_val is None:
            return None
        digits = "".join(str(_CN_DIGITS[c]) for c in right if c in _CN_DIGITS)
        if not digits:
            return None
        val = float(f"{left_val}.{digits}")
        return int(val) if val.is_integer() else val
    return _cn_num_to_int(text)


def _normalize_chinese_numerals(text: str) -> str:
    """把数字语境下的中文数字归一化成阿拉伯数字；非数字语境原样保留。"""
    if not text or not any(ch in text for ch in _CN_NUM_CHARS):
        return text

    def repl(m: re.Match) -> str:
        raw = m.group(0)
        start, end = m.span()
        after = text[end:]
        # "百分之五十 / 千分之五"里的"百/千"是固定搭配，不能单独转成 100/1000
        if after.startswith("分之"):
            return raw
        # 时间口语"三点一刻""三点五分"不转换，避免 3.1 刻这种误解
        if "点" in raw and after[:1] in ("刻", "分", "半"):
            return raw
        has_unit = bool(_CN_UNIT_AFTER.match(after))
        has_pre = bool(_CN_PRE_CTX.search(text[:start]))
        if not (has_unit or has_pre):
            return raw
        val = _cn_num_to_number(raw)
        return raw if val is None else str(val)

    return _CN_NUM_RUN.sub(repl, text)


# ──────────────── 意图解析 ────────────────
class IntentParser:
    def __init__(self, rules: list[dict]):
        self._rules: list[dict] = []
        self._regex_cache: dict[str, Any] = {}
        self._warned_patterns: set[str] = set()
        self.rules = rules

    @property
    def rules(self) -> list[dict]:
        return self._rules

    @rules.setter
    def rules(self, value: list[dict]):
        self._rules = value if isinstance(value, list) else []
        self._regex_cache.clear()

    def _compile(self, rule: dict):
        pattern_raw = rule.get("pattern") if isinstance(rule, dict) else None
        if not isinstance(pattern_raw, str) or not pattern_raw:
            return None
        cached = self._regex_cache.get(pattern_raw, None)
        if cached is not None:
            return cached if cached is not False else None
        try:
            compiled = re.compile(pattern_raw.replace("{num}", r"(\d+(?:\.\d+)?)"), re.IGNORECASE)
        except re.error as e:
            self._regex_cache[pattern_raw] = False
            if pattern_raw not in self._warned_patterns:
                self._warned_patterns.add(pattern_raw)
                log.error("忽略非法正则规则（不影响其他规则）: %s (%s)", pattern_raw[:80], e)
            return None
        self._regex_cache[pattern_raw] = compiled
        return compiled

    def parse(self, text: str) -> dict | None:
        original = (text or "").strip()
        normalized = _normalize_chinese_numerals(original)
        # 先试归一化文本；没匹配再回退原文，保证写死中文数字的老规则不失效
        candidates = [normalized] if normalized == original else [normalized, original]
        for candidate in candidates:
            for rule in self.rules:
                try:
                    action = self._match_rule(rule, candidate)
                except Exception as e:
                    # 单条规则字段缺失/格式异常不能中断整批语音指令
                    p = str(rule.get("pattern", ""))[:80] if isinstance(rule, dict) else str(rule)
                    if p not in self._warned_patterns:
                        self._warned_patterns.add(p)
                        log.error("规则解析异常已跳过（%s）: %s", p, e)
                    action = None
                if action is not None:
                    if candidate != original:
                        log.info("🔢 中文数字归一化后匹配: %s → %s", original, normalized)
                    return action
        return None

    def _match_rule(self, rule: dict, text: str) -> dict | None:
        compiled = self._compile(rule)
        if compiled is None:
            return None
        m = compiled.search(text)
        if not m:
            return None
        raw_action = rule.get("action")
        if not isinstance(raw_action, dict):
            return None
        action = dict(raw_action)
        groups = m.groups()
        for key, val in action.items():
            if isinstance(val, str):
                for i, g in enumerate(groups):
                    val = val.replace(f"{{{i}}}", g or "")
                # reply 是给人听的文案，原样保留（但要先替换 {0} 占位符），
                # 不能被 "开/关" 这类词转成布尔值
                action[key] = val if key == "reply" else self._convert_value(val, key)
        return action

    # 这些参数在 HA 里是布尔值；其它参数（如 climate 的 swing_mode="on"）
    # 的 "on/off" 是枚举字符串，不能一律转成 True/False
    _BOOL_KEYS = {"oscillating", "is_volume_muted"}

    @classmethod
    def _convert_value(cls, val: str, key: str = ""):
        s = (val or "").strip()
        low = s.lower()
        if key in cls._BOOL_KEYS:
            if low in ("true", "on", "yes", "开", "是"):
                return True
            if low in ("false", "off", "no", "关", "否"):
                return False
        elif low in ("true", "false"):
            return low == "true"
        try:
            return int(s)
        except ValueError:
            try:
                return float(s)
            except ValueError:
                return s




# ──────────────── HA 客户端 ────────────────
class HAClient:
    def __init__(self, url: str, token: str, service_timeout: float = 30.0):
        self.base = (url or "").rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            self.service_timeout = max(5.0, float(service_timeout))
        except (TypeError, ValueError):
            self.service_timeout = 30.0

    async def test_connection(self, session: aiohttp.ClientSession) -> bool:
        try:
            async with session.get(
                f"{self.base}/api/", headers=self.headers, timeout=aiohttp.ClientTimeout(total=5)
            ) as r:
                return r.status == 200
        except Exception:
            return False

    async def call_service(
        self, domain: str, service: str, data: dict, session: aiohttp.ClientSession
    ) -> bool:
        domain, service = (domain or "").strip(), (service or "").strip()
        if not re.fullmatch(r"[a-z0-9_]+", domain) or not re.fullmatch(r"[a-z0-9_]+", service):
            log.error("非法的 HA domain/service: %r/%r，已拒绝调用", domain, service)
            return False
        url = f"{self.base}/api/services/{domain}/{service}"
        try:
            async with session.post(
                url, json=data or {}, headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=self.service_timeout),
            ) as r:
                if r.status in (200, 201):
                    return True
                body = (await r.text())[:300]
                log.error("HA 服务调用失败 HTTP %s: %s.%s body=%s",
                          r.status, domain, service, body)
                return False
        except Exception as e:
            log.error("HA 调用异常 %s.%s: %s", domain, service, e)
            return False

    async def create_automation(self, automation_id: str, config: dict,
                                session: aiohttp.ClientSession) -> bool:
        url = f"{self.base}/api/config/automation/config/{automation_id}"
        try:
            async with session.post(url, json=config, headers=self.headers,
                                    timeout=aiohttp.ClientTimeout(total=15)) as r:
                if r.status in (200, 201):
                    return True
                log.error("创建自动化失败 HTTP %s: %s", r.status, (await r.text())[:200])
                return False
        except Exception as e:
            log.error("创建自动化异常: %s", e)
            return False

    async def reload_automations(self, session: aiohttp.ClientSession) -> bool:
        url = f"{self.base}/api/services/automation/reload"
        try:
            async with session.post(url, json={}, headers=self.headers,
                                    timeout=aiohttp.ClientTimeout(total=15)) as r:
                return r.status in (200, 201)
        except Exception as e:
            log.error("重载自动化异常: %s", e)
            return False

    async def list_automation_states(self, session: aiohttp.ClientSession) -> list[dict]:
        url = f"{self.base}/api/states"
        try:
            async with session.get(url, headers=self.headers,
                                   timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    log.warning("获取自动化列表 HTTP %s", r.status)
                    return []
                states = await r.json()
                return [
                    {
                        "entity_id": s["entity_id"],
                        "state": s.get("state", ""),
                        "alias": s.get("attributes", {}).get("friendly_name", ""),
                        "last_triggered": s.get("attributes", {}).get("last_triggered"),
                    }
                    for s in states
                    if s.get("entity_id", "").startswith("automation.xiaoai_bridge_")
                ]
        except Exception as e:
            log.error("获取自动化列表异常: %s", e)
            return []

    async def delete_automation(self, automation_id: str,
                                session: aiohttp.ClientSession) -> bool:
        if not automation_id.startswith(_AUTOMATION_PREFIX):
            return False
        url = f"{self.base}/api/config/automation/config/{automation_id}"
        try:
            async with session.delete(url, headers=self.headers,
                                      timeout=aiohttp.ClientTimeout(total=10)) as r:
                return r.status == 200
        except Exception as e:
            log.error("删除自动化异常: %s", e)
            return False




# ──────────────── 桥接主循环 ────────────────
def _read_json_dict(path) -> dict:
    """读取 JSON 对象文件；不存在/损坏时返回 {}，不抛异常。"""
    try:
        if Path(path).exists():
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception as e:
        log.warning("读取 %s 失败: %s", path, e)
    return {}


def _cookie_pass_token(cookie_text: str) -> str:
    """从 cookie_text 里取出 passToken（只用于判断副本新旧，不落日志）。"""
    try:
        from http.cookies import SimpleCookie
        sc = SimpleCookie()
        sc.load(cookie_text or "")
        return sc["passToken"].value if "passToken" in sc else ""
    except Exception:
        return ""


def _pass_token_from_jar(session) -> str:
    """从 aiohttp 会话的 Cookie 罐里找 passToken。

    小米在某些登录场景只通过 Set-Cookie 下发轮换后的 passToken，body 里没有。
    找不到就返回空串，调用方沿用旧值即可。
    """
    jar = getattr(session, "cookie_jar", None)
    if jar is None:
        return ""
    try:
        for morsel in jar:
            if morsel.key == "passToken" and morsel.value:
                return morsel.value
    except Exception:
        return ""
    return ""


def _has_mina_session(token: dict | None) -> bool:
    """token 里是否带着可复用的 micoapi 会话（ssecurity + serviceToken）。"""
    if not isinstance(token, dict):
        return False
    sess = token.get("micoapi")
    return bool(isinstance(sess, (list, tuple)) and len(sess) > 1 and sess[1])


def _set_token(account, cfg: dict):
    """从 auth.json / cookie_text / .mi.token 恢复 token（参考 xiaomusic set_token）。

    .mi.token 里除了 passToken 还保存着 micoapi 的 (ssecurity, serviceToken)。
    旧实现整份替换 account.token，会把 serviceToken 丢掉，进程重启后只能拿
    passToken 重新登录；而 passToken 经常已被小米轮换/作废（code=70016），
    于是「一重启就掉登录」。现在改成合并：保留 .mi.token 里的会话，
    只覆盖登录身份字段。
    """
    mi_cfg = cfg.get("xiaomi", {})
    token = dict(account.token) if isinstance(account.token, dict) else {}
    # MiAccount 构造时一般已从 .mi.token 读到完整会话；搜索设备用临时
    # token 文件时 account.token 是空的，这里再补读一次。
    for k, v in _read_json_dict(TOKEN_PATH).items():
        token.setdefault(k, v)

    auth = _read_json_dict(AUTH_PATH)
    if auth.get("passToken"):
        for k in ("passToken", "userId", "deviceId"):
            if auth.get(k):
                token[k] = auth[k]
        account.token = token
        log.info("已从 auth.json 恢复 token（passToken=%s… userId=%s，serviceToken=%s）",
                 _tok_hash(token.get("passToken")),
                 "有" if token.get("userId") else "无",
                 "有" if _has_mina_session(token) else "无")
        return

    cookie_text = mi_cfg.get("cookie_text", "")
    if cookie_text:
        from http.cookies import SimpleCookie
        sc = SimpleCookie()
        sc.load(cookie_text)
        cookies_dict = {k: m.value for k, m in sc.items()}
        for k, v in (("passToken", cookies_dict.get("passToken", "")),
                     ("userId", cookies_dict.get("userId", "")),
                     ("deviceId", cookies_dict.get("deviceId", ""))):
            if v:
                token[k] = v
        account.token = token
        log.info("已从 cookie_text 恢复 token（passToken=%s… serviceToken=%s）",
                 _tok_hash(token.get("passToken")),
                 "有" if _has_mina_session(token) else "空")
    elif token:
        account.token = token
        log.info("沿用 .mi.token 中保存的会话（passToken=%s… serviceToken=%s）",
                 _tok_hash(token.get("passToken")),
                 "有" if _has_mina_session(token) else "无")
    else:
        log.warning("本地没有可恢复的 passToken（auth.json / cookie_text 均为空）")


def _save_auth_and_token(account) -> None:
    """登录成功后原子保存 auth.json 和 .mi.token。

    auth.json 采用「合并已有字段」而非整份覆盖，保留扫码写入的 psecurity / pass_o /
    ua / saveTime 等护照档案字段，避免日常静默重登后把 golden 档案削成 3 个字段。
    """
    global _live_na
    if not hasattr(account, 'token') or not isinstance(account.token, dict) or not account.token:
        return
    token_snapshot = dict(account.token)
    prev_pass = _read_json_dict(AUTH_PATH).get("passToken", "")
    try:
        auth_data = _read_json_dict(AUTH_PATH)
        auth_data.update({
            "passToken": token_snapshot.get("passToken", ""),
            "userId": token_snapshot.get("userId", ""),
            "deviceId": token_snapshot.get("deviceId", ""),
        })
        if not auth_data.get("passToken"):
            log.warning("已保存 auth.json，但 passToken 为空（下次登录会失败）")
        else:
            log.info("已保存 auth.json（passToken=%s…）", _tok_hash(auth_data["passToken"]))
            if prev_pass and prev_pass != auth_data["passToken"]:
                log.info("ℹ️ passToken 已轮换（%s… → %s…），旧的 auth/cookie 副本会失效",
                         _tok_hash(prev_pass), _tok_hash(auth_data["passToken"]))
        _atomic_write_json(AUTH_PATH, auth_data)
    except Exception as e:
        log.warning("保存 auth.json 失败: %s", e)
    try:
        _atomic_write_json(TOKEN_PATH, token_snapshot)
        micoapi = token_snapshot.get("micoapi") or []
        log.info("已保存 .mi.token（passToken=%s… serviceToken 长度 %s）",
                 _tok_hash(token_snapshot.get("passToken")),
                 len(micoapi[1]) if isinstance(micoapi, (list, tuple)) and len(micoapi) > 1 and micoapi[1] else 0)
    except Exception as e:
        log.warning("保存 .mi.token 失败: %s", e)

    # 让进程内共用会话立刻用上新凭据，避免「文件是新的、内存还是旧的」
    try:
        if _live_na is not None and getattr(_live_na, "account", None) is not account:
            live = dict(getattr(_live_na.account, "token", None) or {})
            for k, v in token_snapshot.items():
                if v:
                    live[k] = v
            _live_na.account.token = live
    except Exception:
        pass




def _write_golden(token: dict, reason: str) -> None:
    """刷新 golden 登录票（仅人工认证或首次引导调用）。"""
    try:
        if not isinstance(token, dict) or not token.get("passToken"):
            return
        data = _read_json_dict(GOLDEN_PATH)
        data.update({
            "passToken": token.get("passToken", ""),
            "userId": str(token.get("userId") or ""),
            "deviceId": token.get("deviceId", ""),
        })
        _atomic_write_json(GOLDEN_PATH, data)
        log.info("golden 登录票已更新（%s）：%s…", reason, _tok_hash(data["passToken"]))
    except Exception as e:
        log.warning("写 golden 登录票失败: %s", e)




def _load_login_token() -> dict:
    """读取可用登录 token：优先 auth.json，再退回 .mi.token。

    .mi.token 可能被 miservice 在登录异常时删掉，而 auth.json 是桥接器自己
    维护的兜底副本；只读 .mi.token 会让 TTS 在登录失效后彻底没救。
    """
    for path in (AUTH_PATH, TOKEN_PATH):
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("passToken"):
                    return data
        except Exception as e:
            log.warning("读取登录 token 失败 (%s): %s", path, e)
    return {}


def _get_cookie(cfg: dict) -> dict | None:
    """构建用于对话轮询的 Cookie。

    修复：旧实现只要 config.yaml 里存过 cookie_text 就永远优先用它，导致刚换发的新
    serviceToken 被旧 cookie_text 覆盖回 session jar、重登成功后再次 401。现在身份与
    serviceToken 一律优先取最新的 .mi.token / auth.json，cookie_text 只作兜底。
    """
    mi_cfg = cfg.get("xiaomi") or {}
    from http.cookies import SimpleCookie

    cookies: dict[str, str] = {}
    cookie_text = mi_cfg.get("cookie_text") or ""
    if cookie_text:
        try:
            sc = SimpleCookie()
            sc.load(cookie_text)
            cookies.update({k: m.value for k, m in sc.items() if m.value})
        except Exception:
            pass

    token = _read_json_dict(TOKEN_PATH)
    auth = _read_json_dict(AUTH_PATH)
    micoapi = token.get("micoapi")
    if _has_mina_session(token):
        cookies["serviceToken"] = micoapi[1]
        if token.get("userId"):
            cookies["userId"] = str(token["userId"])
    if auth.get("passToken"):
        cookies["passToken"] = str(auth["passToken"])
    elif token.get("passToken"):
        cookies["passToken"] = str(token["passToken"])
    if not cookies.get("userId"):
        uid_fb = token.get("userId") or auth.get("userId")
        if uid_fb:
            cookies["userId"] = str(uid_fb)

    speaker_did = mi_cfg.get("device_id") or mi_cfg.get("device_did") or ""
    if speaker_did:
        cookies["deviceId"] = speaker_did
    elif not cookies.get("deviceId") and token.get("deviceId"):
        cookies["deviceId"] = str(token["deviceId"])
    return cookies or None


def _sync_session_cookies(session: aiohttp.ClientSession, cfg: dict,
                          clear_first: bool = False) -> bool:
    """把最新凭据写进会话 cookie jar，并确保 userprofile.mina.mi.com 能收到。

    修复上游隐蔽 bug：旧写法 `yarl.URL('https://.mina.mi.com/')` 的 host 是字面量
    `.mina.mi.com`（带前导点），aiohttp 按精确主机名存储，导致发往
    `userprofile.mina.mi.com` 时 jar 过滤结果为空，接口报 HTTP 400
    `MissingRequestCookieException: Required cookie 'userId' ... is not present`。
    这里按精确目标主机名逐个注入（SimpleCookie 无 Domain 属性时为 host-only，
    正好精准匹配对应主机）。
    """
    cookies_dict = _get_cookie(cfg)
    if not cookies_dict:
        return False
    if clear_first:
        session.cookie_jar.clear()
    import yarl
    from http.cookies import SimpleCookie
    sc = SimpleCookie()
    for k, v in cookies_dict.items():
        try:
            sc[k] = str(v)
        except Exception:
            pass
    for host in ("account.xiaomi.com", "userprofile.mina.mi.com",
                 "api2.mina.mi.com", "mina.mi.com"):
        session.cookie_jar.update_cookies(sc, yarl.URL(f"https://{host}/"))
    return True




def _has_xiaomi_credentials(cfg: dict) -> bool:
    """是否具备可用的登录凭据（账号密码 / cookie_text / auth.json / .mi.token 任一）。

    扫码登录只写 auth.json / .mi.token / cookie_text，不写账号密码，
    所以不能用"账号密码非空"来判定用户是否完成配置。

    口径有意收紧：落盘文件里**必须含非空 passToken** 才算数。
    只有 deviceId 的 .mi.token 放行没有意义——_set_token 和登录尝试 1/2 都只认
    passToken，提前放行只会把"配置错误"变成"运行期反复登录失败"。
    """
    mi = cfg.get("xiaomi") or {}
    if (mi.get("username") or "") and (mi.get("password") or ""):
        return True
    if (mi.get("cookie_text") or "").strip():
        return True
    for path in (AUTH_PATH, TOKEN_PATH):
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("passToken"):
                    return True
        except Exception:
            pass
    return False


def _drop_live_mina() -> None:
    """丢弃内存里的活动会话，下次使用时从 .mi.token / auth.json 重建。"""
    global _live_na
    _live_na = None


def _reload_token_from_files(account) -> bool:
    """把磁盘上最新的登录凭据合并进 account.token，返回关键字段是否变化。"""
    token = dict(getattr(account, "token", None) or {})
    before = {k: token.get(k) for k in ("passToken", "micoapi")}
    disk = _read_json_dict(TOKEN_PATH)
    for k, v in disk.items():
        if v is not None and v != "":
            token[k] = v
    if _has_mina_session(disk):
        token["micoapi"] = disk["micoapi"]
    auth = _read_json_dict(AUTH_PATH)
    for k in ("passToken", "userId", "deviceId"):
        if auth.get(k):
            token[k] = auth[k]
    account.token = token
    return before != {k: token.get(k) for k in ("passToken", "micoapi")}




def _refresh_live_token(cfg: dict) -> None:
    """把磁盘上的最新凭据合并回进程内共用会话。

    修复：旧实现 passToken 用 auth.json 新值覆盖、micoapi 却用 setdefault 保留内存旧值，
    拼出「新 passToken + 旧 serviceToken」的混搭组合，重试必败。现在 micoapi 也同步
    磁盘最新会话；若两边 passToken 对不上则保持同一来源的成对凭据。
    """
    global _live_na
    if _live_na is None:
        return
    account = getattr(_live_na, "account", None)
    if account is None:
        return
    token = dict(getattr(account, "token", None) or {})
    disk = _read_json_dict(TOKEN_PATH)
    auth = _read_json_dict(AUTH_PATH)
    for k, v in disk.items():
        if v is not None and v != "":
            token[k] = v
    if _has_mina_session(disk):
        token["micoapi"] = disk["micoapi"]
    auth_pass = auth.get("passToken") or ""
    disk_pass = disk.get("passToken") or ""
    if auth_pass and (not disk_pass or auth_pass == disk_pass):
        token["passToken"] = auth_pass
        if auth.get("userId"):
            token["userId"] = auth["userId"]
        if auth.get("deviceId"):
            token["deviceId"] = auth["deviceId"]
    account.token = token




async def _shared_mina(cfg: dict):
    """返回进程内共用的小米会话（MiNAService），单飞创建避免并发重复登录。"""
    global _live_na, _fallback_session
    from miservice import MiAccount, MiNAService

    if _live_na is not None and _has_mina_session(getattr(getattr(_live_na, "account", None), "token", None)):
        return _live_na

    async with _shared_mina_lock:
        if _live_na is not None and _has_mina_session(
                getattr(getattr(_live_na, "account", None), "token", None)):
            return _live_na

        if _bridge_session is not None and not _bridge_session.closed:
            session = _bridge_session
        else:
            if _fallback_session is None or _fallback_session.closed:
                _fallback_session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=30))
            session = _fallback_session

        mi_cfg = cfg.get("xiaomi", {}) or {}
        account = MiAccount(session, mi_cfg.get("username") or "",
                            mi_cfg.get("password") or "", str(TOKEN_PATH))
        _set_token(account, cfg)
        if not isinstance(account.token, dict):
            account.token = {}
        if not _has_mina_session(account.token) and account.token.get("passToken"):
            if _login_cooldown_remaining() <= 0:
                try:
                    await account.login("micoapi")
                except Exception as e:
                    log.warning("共用会话登录暂不可用（%s）", e)
        na = MiNAService(account)
        if _has_mina_session(account.token):
            _live_na = na
        return na




# ──────────────── 邮件通知（小米账号掉线提醒） ────────────────
# 只在“登录态彻底失效、需要人工重新扫码”时发信，且有冷却时间，避免重启/重试刷屏。
_notify_cooldown: dict[str, float] = {}


def _email_cfg(cfg: dict) -> dict:
    """取出并规整邮件通知配置。"""
    raw = ((cfg.get("notify") or {}).get("email") or {})
    def _as_int(v, default=0):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return default

    out = {
        "enabled": bool(raw.get("enabled")),
        "smtp_host": (raw.get("smtp_host") or "").strip(),
        "smtp_port": _as_int(raw.get("smtp_port")),
        "security": (raw.get("security") or "ssl").strip().lower(),
        "username": (raw.get("username") or "").strip(),
        "password": raw.get("password") or "",
        "from_addr": (raw.get("from_addr") or "").strip(),
        "to_addrs": (raw.get("to_addrs") or "").strip(),
        "cooldown_minutes": _as_int(raw.get("cooldown_minutes"), 30),
    }
    if not out["smtp_port"]:
        out["smtp_port"] = 465 if out["security"] == "ssl" else 587
    if not out["from_addr"]:
        out["from_addr"] = out["username"]
    return out


def _split_addrs(text: str) -> list[str]:
    return [a.strip() for a in re.split(r"[,;，；\s]+", text or "") if a.strip()]


def _send_email_sync(email: dict, subject: str, body: str) -> None:
    """同步发信（在线程里跑，避免阻塞事件循环）。失败抛异常由调用方记录。"""
    import smtplib
    import ssl as _ssl
    from email.header import Header
    from email.message import EmailMessage
    from email.utils import formataddr

    msg = EmailMessage()
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header("小爱 HA 桥接", "utf-8")), email["from_addr"]))
    msg["To"] = ", ".join(_split_addrs(email["to_addrs"]))
    msg.set_content(body, charset="utf-8")

    host, port = email["smtp_host"], email["smtp_port"]
    timeout = 20
    if email["security"] == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=timeout,
                                  context=_ssl.create_default_context())
    else:
        server = smtplib.SMTP(host, port, timeout=timeout)
    try:
        if email["security"] == "starttls":
            server.starttls(context=_ssl.create_default_context())
        if email["username"]:
            server.login(email["username"], email["password"])
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


async def _send_email(email: dict, subject: str, body: str) -> bool:
    if not email.get("smtp_host") or not _split_addrs(email.get("to_addrs", "")):
        log.warning("邮件通知未配置完整（SMTP 服务器 / 收件人），跳过发送")
        return False
    try:
        await asyncio.to_thread(_send_email_sync, email, subject, body)
        log.info("📧 邮件已发送：%s → %s", subject, email.get("to_addrs"))
        return True
    except Exception as e:
        log.error("📧 邮件发送失败：%s", e)
        return False


async def _notify_xiaomi_offline(cfg: dict, reason: str) -> bool:
    """小米账号掉线时发邮件提醒。同一类告警受 cooldown_minutes 限制。"""
    email = _email_cfg(cfg)
    if not email["enabled"]:
        return False
    now = time.time()
    cooldown = max(email["cooldown_minutes"], 0) * 60
    if now - _notify_cooldown.get("xiaomi_offline", 0) < cooldown:
        log.info("小米账号掉线提醒在冷却期内，本次跳过（原因：%s）", reason)
        return False
    body = (
        "小爱同学 → Home Assistant 桥接器检测到小米账号登录态失效。\n\n"
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"原因：{reason}\n\n"
        "影响：语音指令无法再被桥接器获取，小爱会退回原生回答。\n"
        "处理：打开配置面板（默认 http://<服务器IP>:47521）→ 小米账号 → 生成二维码，"
        "用米家 App 重新扫码登录。\n"
    )
    ok = await _send_email(
        email, "【小爱桥接】小米账号已掉线，请重新扫码登录", body)
    if ok:
        _notify_cooldown["xiaomi_offline"] = now
    return ok


async def _get_latest_ask_from_xiaoai(session: aiohttp.ClientSession, device_id: str,
                                      hardware: str, last_ts: int) -> tuple[list[dict], int, bool]:
    """HTTP API 方式获取最新对话。返回 (records, last_ts, need_relogin)。

    修复：
    - 用 async with 管理响应，非 200 分支也会释放连接，避免反复 5xx 时连接泄漏；
    - 401/403/70016 立即返回 need_relogin，不在函数内叠加重试；
    - 非 JSON / data 字段损坏不抛出整批异常；临时网络异常最多短退避重试 1 次。
    """
    cookies = {"deviceId": device_id}
    bridge_state["poll_error"] = None
    for attempt in range(2):
        try:
            url = LATEST_ASK_API.format(hardware=hardware, timestamp=str(last_ts))
            timeout = aiohttp.ClientTimeout(total=15)
            async with session.get(url, timeout=timeout, cookies=cookies) as r:
                if r.status in (401, 403):
                    return [], last_ts, True
                if r.status != 200:
                    log.debug("HTTP 轮询返回 %s", r.status)
                    bridge_state["poll_error"] = f"HTTP {r.status}"
                    return [], last_ts, False
                try:
                    data = await r.json(content_type=None)
                except Exception:
                    log.warning("HTTP 轮询返回非 JSON 内容")
                    bridge_state["poll_error"] = "non-json"
                    return [], last_ts, False
            if not isinstance(data, dict):
                bridge_state["poll_error"] = "invalid-json-shape"
                return [], last_ts, False
            code = data.get("code")
            if code in (401, 403, 70016) or code in ("401", "403", "70016"):
                return [], last_ts, True
            try:
                _mark_session_ok()
            except Exception:
                pass
            d = data.get("data")
            if not d:
                bridge_state["poll_error"] = None
                return [], last_ts, False
            try:
                inner = json.loads(d) if isinstance(d, str) else d
            except (ValueError, TypeError):
                log.warning("HTTP 轮询 data 字段 JSON 解析失败")
                bridge_state["poll_error"] = "inner-json"
                return [], last_ts, False
            if isinstance(inner, dict) and inner.get("code") in (401, 403, 70016, "401", "403", "70016"):
                return [], last_ts, True
            records = inner.get("records", []) if isinstance(inner, dict) else []
            if not isinstance(records, list):
                records = []
            bridge_state["poll_error"] = None
            return records, last_ts, False
        except (asyncio.TimeoutError, TimeoutError, aiohttp.ClientError) as e:
            bridge_state["poll_error"] = f"{type(e).__name__}: {e}"[:150]
            if attempt == 0:
                await asyncio.sleep(0.5)
                continue
            log.warning("HTTP 轮询网络异常: %s", e)
            return [], last_ts, False
        except Exception as e:
            log.warning("HTTP 轮询异常: %s", e)
            bridge_state["poll_error"] = str(e)[:150]
            return [], last_ts, False
    return [], last_ts, False




async def bridge_loop():
    global _bridge_session, _active_parser, _live_na
    cfg = load_config()
    mi_cfg = cfg.get("xiaomi", {}) or {}
    ha_cfg = cfg.get("homeassistant", {}) or {}
    # 本次运行的代次：旧任务退出时不得覆盖新任务的状态或关闭新会话
    my_gen = _bridge_generation

    log.info("🔐 小米凭据来源概览: %s",
             json.dumps(_token_sources_summary(), ensure_ascii=False, separators=(",", ":")))

    if not _has_xiaomi_credentials(cfg):
        if _bridge_generation == my_gen:
            bridge_state["error"] = "小米账号未登录，请打开配置页扫码登录"
            bridge_state["running"] = False
        _set_xiaomi_health(False, "未检测到可用凭据", "启动登录", "login")
        await _notify_xiaomi_offline(cfg, "配置中没有可用的小米账号登录凭据（passToken / cookie）")
        return

    if not ha_cfg.get("token") or not ha_cfg.get("url"):
        if _bridge_generation == my_gen:
            bridge_state["error"] = "Home Assistant 地址或 Token 未配置"
            bridge_state["running"] = False
        return

    try:
        from miservice import MiAccount, MiNAService
    except ImportError:
        if _bridge_generation == my_gen:
            bridge_state["error"] = "缺少依赖: pip install miservice"
            bridge_state["running"] = False
        return

    parser = IntentParser(cfg.get("intent_rules", []))
    _active_parser = parser
    ha = HAClient(ha_cfg["url"], ha_cfg["token"], service_timeout=ha_cfg.get("service_timeout", 30.0))
    poll_interval = _safe_poll_interval(cfg)

    LAST_TS_PATH = CONFIG_PATH.parent / "last_timestamp.json"
    last_timestamp: dict[str, int] = {}
    if LAST_TS_PATH.exists():
        try:
            data = json.loads(LAST_TS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                last_timestamp = {str(k): int(v) for k, v in data.items() if isinstance(v, int)}
        except Exception:
            last_timestamp = {}
    log.info("上次记录时间戳: %s", last_timestamp)

    session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    _bridge_session = session
    account = None
    try:
        from miservice.miaccount import get_random

        account = MiAccount(session, mi_cfg.get("username") or "", mi_cfg.get("password") or "",
                            str(TOKEN_PATH) if TOKEN_PATH.parent.exists() else None)
        _set_token(account, cfg)
        if not isinstance(account.token, dict):
            account.token = {'deviceId': get_random(16).upper()}

        na = None
        logged_in = False
        reused_session = False

        # 尝试0: 复用 .mi.token 里的 micoapi 会话（不触发 serviceLogin）
        if _has_mina_session(account.token):
            log.info("尝试复用已保存的 micoapi 会话（不重新登录）...")
            try:
                candidate_na = MiNAService(account)
                probe_devices = await asyncio.wait_for(candidate_na.device_list(), timeout=25)
                if probe_devices is not None:
                    na = candidate_na
                    logged_in = True
                    reused_session = True
                    log.info("✅ 复用 micoapi 会话成功，跳过 passToken 登录（发现 %d 台设备）",
                             len(probe_devices))
            except Exception as e:
                log.warning("复用 micoapi 会话失败: %s，回退到正常登录流程", e)
                na = None

        # 尝试1: 用 passToken 登录（受单飞锁与熔断保护；熔断期内跳过不发请求）
        if not logged_in and account.token.get('passToken'):
            if _login_cooldown_remaining() > 0:
                log.warning("登录处于冷却期（剩余 %.0fs），跳过启动 passToken 尝试",
                            _login_cooldown_remaining())
            else:
                log.info("尝试 passToken 登录...")
                try:
                    account._bridge_prefer_current_token = True
                    ok = await account.login("micoapi")
                    if ok:
                        logged_in = True
                except Exception as e:
                    log.warning("passToken 登录异常: %s", e)
                finally:
                    account._bridge_prefer_current_token = False

        # 尝试2: Cookie 兜底——用 cookie 里的 passToken 走正规 login 换取真正的 micoapi
        # serviceToken，而不是把浏览器 cookie 的 serviceToken 冒充 micoapi 会话。
        if not logged_in and _login_cooldown_remaining() <= 0:
            cookie_text = mi_cfg.get("cookie_text", "")
            if cookie_text:
                log.info("尝试 Cookie 兜底登录...")
                try:
                    from http.cookies import SimpleCookie
                    sc = SimpleCookie()
                    sc.load(cookie_text)
                    cookies = {k: m.value for k, m in sc.items()}
                    if cookies.get('userId') and cookies.get('passToken'):
                        prev_token = dict(account.token)
                        account.token.update({
                            'deviceId': cookies.get('deviceId') or account.token.get('deviceId'),
                            'userId': str(cookies['userId']),
                            'passToken': cookies['passToken'],
                        })
                        account._bridge_prefer_current_token = True
                        ok = await account.login("micoapi")
                        account._bridge_prefer_current_token = False
                        if ok and _has_mina_session(account.token):
                            na = MiNAService(account)
                            logged_in = True
                            log.info("Cookie 兜底登录成功")
                        else:
                            account.token = prev_token
                    else:
                        log.info("cookie_text 缺少 userId/passToken，跳过 Cookie 兜底")
                except Exception as e:
                    log.warning("Cookie 兜底登录异常: %s", e)
                finally:
                    account._bridge_prefer_current_token = False

        # 尝试3: 纯账号密码配置（本地没有任何 passToken）才允许密码登录
        if (not logged_in and not account.token.get("passToken") and mi_cfg.get("password")
                and _login_cooldown_remaining() <= 0):
            log.info("尝试密码登录（本地没有 passToken，属纯账号密码配置）...")
            try:
                account.token = {"deviceId": (account.token.get("deviceId")
                                              or get_random(16).upper())}
                account._bridge_allow_password = True
                ok = await account.login("micoapi")
                if ok:
                    logged_in = True
            except Exception as e:
                log.warning("密码登录异常: %s", e)
            finally:
                account._bridge_allow_password = False

        if not logged_in:
            if _bridge_generation == my_gen:
                bridge_state["error"] = ("登录失败：小米账号凭据已失效或暂时无法连接。请打开配置页 → 小米账号 → "
                                         "点「生成二维码」重新扫码；若刚触发风控冷却，请稍后再试。")
                bridge_state["running"] = False
                _set_xiaomi_health(False, "启动登录失败：可用会话与凭据登录均未就绪",
                                   "启动登录", "login")
            log.error("❌ 小米启动登录失败；请查看「凭据来源概览」和登录日志")
            if _bridge_generation == my_gen:
                await _notify_xiaomi_offline(cfg, "小米账号登录失败（可用会话与凭据登录均未就绪）")
            return

        _save_auth_and_token(account)
        if reused_session:
            prev_verified = bridge_state.get("xiaomi_credentials_verified") is True
            _set_xiaomi_health(
                True,
                "已有会话可用，登录凭据此前已校验通过" if prev_verified
                else "复用已有会话（登录凭据未单独校验，点「搜索设备」可立即校验）",
                "启动复用会话", verified=prev_verified)
        else:
            _set_xiaomi_health(True, "启动登录成功", "启动登录", verified=True)
        if na is None:
            na = MiNAService(account)
        _live_na = na

        devices = bridge_state.get("devices") if isinstance(bridge_state.get("devices"), list) else []
        detected_hardware = ""
        try:
            devices = await na.device_list() or []
            target = None
            did_cfg = mi_cfg.get("device_did") or mi_cfg.get("device_id")
            if did_cfg:
                target = next((d for d in devices
                               if d.get("deviceID") == did_cfg or d.get("did") == did_cfg), None)
            if target is None and devices:
                target = devices[0]
            if target:
                detected_hardware = target.get("hardware", "") or ""
            bridge_state["devices"] = devices
            if not devices:
                log.warning("未发现小爱音箱设备")
        except Exception as e:
            log.warning("获取设备列表失败: %s，将使用配置中的 device_did / hardware", e)

        target_device_id = ""
        if devices:
            chosen = None
            did_cfg = mi_cfg.get("device_did") or mi_cfg.get("device_id")
            if did_cfg:
                chosen = next((d for d in devices
                               if d.get("deviceID") == did_cfg or d.get("did") == did_cfg), None)
            chosen = chosen or devices[0]
            target_device_id = str(chosen.get("deviceID") or chosen.get("did") or "")

        _sync_session_cookies(session, cfg)

        ha_ok = await ha.test_connection(session)
        bridge_state["connected"] = ha_ok
        if not ha_ok:
            log.warning("Home Assistant 连接失败，请检查地址和 Token")
        log.info("桥接器已启动 | 轮询间隔 %ss | HA %s", poll_interval, "✓" if ha_ok else "✗")
        bridge_state["error"] = None

        last_probe_at = time.monotonic()
        last_ha_probe_at = time.monotonic()
        next_poll_allowed_mono = 0.0
        relogin_fail_streak = 0
        poll_fail_streak = 0
        last_relogin_log_ts = 0.0

        while bridge_state["running"] and _bridge_generation == my_gen:
            try:
                rt_cfg = load_config()
                mi_cfg = rt_cfg.get("xiaomi", {}) or {}
                poll_interval = _safe_poll_interval(rt_cfg)
                # 配置里的 hardware 可能是中文显示名（如“小米sound2max”），不能直接拼进接口 URL；
                # 优先用 device_list 识别出的真实硬件型号代码（如 OH1M）。
                cfg_hw = str(mi_cfg.get("hardware") or "").strip()
                safe_cfg_hw = cfg_hw if re.fullmatch(r"[A-Za-z0-9_]+", cfg_hw or "") else ""
                hardware = detected_hardware or safe_cfg_hw or "L06A"

                # 因轮询 401 触发的重登冷却：冷却期内不再请求轮询接口、不刷重登日志
                now_mono = time.monotonic()
                if now_mono < next_poll_allowed_mono and hardware not in GET_ASK_BY_MINA:
                    await asyncio.sleep(min(max(0.5, next_poll_allowed_mono - now_mono), 30.0))
                    continue

                device_id = (mi_cfg.get("device_id") or target_device_id
                             or mi_cfg.get("device_did"))
                if not device_id and devices:
                    device_id = str(devices[0].get("deviceID") or devices[0].get("did") or "")
                if not device_id:
                    bridge_state["error"] = "未找到可用的音箱设备 device_did"
                    await asyncio.sleep(max(poll_interval, 5.0))
                    continue

                if time.monotonic() - last_probe_at >= 1800 and _login_cooldown_remaining() <= 0:
                    last_probe_at = time.monotonic()
                    try:
                        await asyncio.wait_for(na.device_list(), timeout=25)
                        log.debug("小米会话体检正常")
                    except asyncio.TimeoutError:
                        log.warning("小米会话体检超时（临时网络问题，不改动登录态）")
                    except Exception as e:
                        log.warning("小米会话体检失败: %s", e)

                if time.monotonic() - last_ha_probe_at >= 60:
                    last_ha_probe_at = time.monotonic()
                    bridge_state["connected"] = await ha.test_connection(session)

                cur_ts = int(time.time() * 1000)
                need_relogin = False
                if hardware in GET_ASK_BY_MINA:
                    records = await _get_latest_ask_by_mina(na, device_id)
                    bridge_state["poll_error"] = None
                else:
                    records, _, need_relogin = await _get_latest_ask_from_xiaoai(
                        session, device_id, hardware, cur_ts)

                if need_relogin:
                    # 先同步磁盘（可能别处刚登录写入了新会话），有变化就直接换用会话而不重登
                    old_sess = account.token.get("micoapi") if isinstance(account.token, dict) else None
                    _reload_token_from_files(account)
                    if account.token.get("micoapi") != old_sess and _has_mina_session(account.token):
                        na = MiNAService(account)
                        _live_na = na
                        _sync_session_cookies(session, rt_cfg, clear_first=True)
                        next_poll_allowed_mono = 0.0
                        log.info("检测到磁盘上更新的 micoapi 会话，已直接换用，跳过重新登录")
                        continue

                    if _login_cooldown_remaining() > 0 or time.monotonic() < next_poll_allowed_mono:
                        next_poll_allowed_mono = max(
                            next_poll_allowed_mono,
                            time.monotonic() + max(_login_cooldown_remaining(), 10.0))
                        continue

                    now_mono = time.monotonic()
                    if now_mono - last_relogin_log_ts >= 60:
                        log.warning("对话轮询凭据已过期，尝试用 passToken 重新登录...")
                        last_relogin_log_ts = now_mono
                    ok = False
                    err_text = ""
                    try:
                        account._bridge_prefer_current_token = True
                        ok = bool(await account.login("micoapi"))
                    except Exception as e:
                        err_text = str(e)
                        log.warning("重新登录异常: %s", e)
                    finally:
                        account._bridge_prefer_current_token = False

                    if ok:
                        na = MiNAService(account)
                        _live_na = na
                        _sync_session_cookies(session, rt_cfg, clear_first=True)
                        log.info("重新登录成功")
                        _set_xiaomi_health(True, "会话过期后自动重新登录成功", "会话重登", verified=True)
                        relogin_fail_streak = 0
                        next_poll_allowed_mono = 0.0
                        bridge_state["error"] = None
                    else:
                        relogin_fail_streak += 1
                        cd_left = _login_cooldown_remaining()
                        backoff = min(5.0 * (2 ** min(relogin_fail_streak - 1, 6)), 120.0)
                        pause_for = max(cd_left, backoff)
                        next_poll_allowed_mono = time.monotonic() + pause_for
                        # 区分凭据失效与临时网络失败：网络失败不把面板打成“掉线”
                        if _login_block_kind == "auth" and cd_left > 0:
                            _set_xiaomi_health(
                                False, f"小米登录凭据失效，已进入退避冷却（{int(pause_for)}s 后重试）",
                                "会话重登", "login")
                            bridge_state["error"] = bridge_state["xiaomi_detail"]
                        else:
                            log.warning("会话重登暂未成功（%.0fs 后按退避重试，凭据仍保留）", pause_for)
                        if cd_left > 0 and _login_block_kind == "auth":
                            await _notify_xiaomi_offline(
                                rt_cfg, "会话过期自动重登暂未成功（可能需重新扫码，若频繁出现请查看日志）")
                    continue

                # 临时轮询故障（5xx/网络）做温和退避；正常响应清零
                if bridge_state.get("poll_error"):
                    poll_fail_streak += 1
                    extra_sleep = min(poll_fail_streak * poll_interval, 30.0)
                else:
                    poll_fail_streak = 0
                    extra_sleep = 0.0

                # 小米接口按时间倒序返回最新记录，先按时间正序处理，避免同批新记录互相顶掉
                records = sorted((r for r in (records or []) if isinstance(r, dict)),
                                 key=_record_ts)
                for rec in records or []:
                    # 时间戳去重
                    ts = rec.get("time", rec.get("timestamp_ms", 0))
                    if not ts:
                        log.warning("轮询记录缺少 time 字段, rec keys=%s", list(rec.keys())[:5])
                        continue
                    ts = int(ts)
                    if ts <= last_timestamp.get(device_id, 0):
                        log.debug("跳过旧记录 ts=%s <= last=%s", ts, last_timestamp.get(device_id, 0))
                        continue
                    last_timestamp[device_id] = ts
                    _atomic_write_text(LAST_TS_PATH, json.dumps(last_timestamp, ensure_ascii=False))

                    # 提取用户问题和助手回复
                    query = _extract_query(rec)
                    answer = _extract_answer(rec)
                    if not query:
                        log.debug("跳过空查询记录 ts=%s answer=%s", ts, (answer or '')[:40])
                        continue
                    log.info("🎤 用户: %s", query)
                    if answer:
                        log.info("🤖 小爱: %s", answer)

                    # ── 唤醒词残片：只喊了一声"小爱同学"，不值得走一次 LLM ──
                    if _is_wake_fragment(query):
                        log.info("💤 唤醒词残片，忽略: %s", query)
                        continue

                    # 循环开头拿到的 cfg 是启动快照，这里重新读，让网页改配置能热生效
                    rt_cfg = load_config()

                    # ── 澄清回答：必须抢在智能去重之前 ──
                    # 用户回答"餐厅"时小爱自己也会产生一条回复记录，若先过
                    # _xiaoi_already_handled 就会被短路，追问永远续不上。
                    ttl = float(rt_cfg.get("ai_clarify_ttl", 30) or 30)
                    pending = await _conversation.claim_pending(ttl)
                    forced = pending is not None
                    if pending:
                        bridge_state["pending_clarify"] = None
                        if _is_cancel(query):
                            log.info("🚫 用户取消澄清: %s", query)
                            if mi_cfg.get("tts_reply", True):
                                await _speak(na, device_id, "好的",
                                             interrupt=_interrupt_enabled(rt_cfg))
                            continue
                        clar_actions, _ = await _resolve_clarification(pending, query, rt_cfg)
                        if clar_actions:
                            results = await _execute_actions(
                                clar_actions, ha, na, session,
                                device_id=device_id,
                                tts_reply=mi_cfg.get("tts_reply", True),
                                interrupt_reply=_interrupt_enabled(rt_cfg))
                            await _conversation.record_turn(
                                query, clar_actions, results, _cached_devices())
                            bridge_state["last_command"] = query
                            bridge_state["last_command_time"] = datetime.now().strftime("%H:%M:%S")
                            bridge_state["command_count"] += 1
                            bridge_state["connected"] = True
                            continue
                        log.info("🤔 澄清回答未映射到候选，按新指令重新解析: %s", query)

                    # ── 智能去重：小爱本机能处理的指令不再重复 ──
                    if not forced and await _xiaoi_already_handled(query, answer):
                        log.info("✅ 小爱已原生处理: %s", query)
                        continue

                    # 跳过音乐播放类指令——由 xiaomusic 处理
                    _music_kw = ["播放本地歌曲", "播放音乐", "播放歌曲", "下一首", "上一首",
                                 "暂停音乐", "继续播放", "本地音乐", "开始播放", "停止播放"]
                    # 记一笔"用户想放音乐"。澄清反问会打断播放，之后该不该恢复全靠这个判断
                    # （音箱接口分不清"小爱在说话"和"音乐在放"，盲目恢复会突然放起歌来）
                    if _looks_like_music(query):
                        _mark_music_requested()
                    if any(kw in query for kw in _music_kw):
                        log.info("🎵 音乐指令由 xiaomusic 处理，跳过 HA 桥")
                        continue

                    # ── 解析指令（正则 → AI） ──
                    diag: dict = {}
                    actions = await _parse_and_resolve_actions(
                        query, parser, rt_cfg, device_id=device_id, diag=diag)

                    # 信息不足 → 反问，并记下待答状态
                    if diag.get("clarify"):
                        c = diag["clarify"]
                        # 澄清场景**必然**和小爱的原生回答撞车（它会先说一句"没有发现…"）。
                        # 那句是废话，直接打断再反问，否则等它说完要 5-6 秒
                        if not forced and mi_cfg.get("tts_reply", True):
                            # 桥接器注入的 TTS 不会让小爱进入聆听状态（连续对话也一样，
                            # 那窗口只在小爱自己那轮对话结束后开），所以必须明确告诉用户
                            # 要再喊一次唤醒词——否则用户根本不知道该接话
                            await _speak(na, device_id,
                                         c["question"] + "请先说小爱同学。",
                                         interrupt=_interrupt_enabled(rt_cfg))
                        await _conversation.set_pending({
                            "question": c["question"],
                            "candidates": c["candidates"],
                            "original_query": query,
                            "created_at": time.time(),
                        })
                        bridge_state["pending_clarify"] = _conversation.pending_public()
                        log.info("❓ 已反问，等待用户回答: %s", c["question"])
                        bridge_state["last_command"] = query
                        bridge_state["last_command_time"] = datetime.now().strftime("%H:%M:%S")
                        continue

                    if not actions:
                        log.info("🤷 未匹配任何指令: %s", query)
                        await _handle_ai_fallback(query, rt_cfg, diag, na, device_id, mi_cfg)
                        continue

                    # ── 执行一组动作（支持多步复杂指令） ──
                    results = await _execute_actions(
                        actions, ha, na, session,
                        device_id=device_id,
                        tts_reply=mi_cfg.get("tts_reply", True),
                        interrupt_reply=_interrupt_enabled(rt_cfg))
                    await _conversation.record_turn(
                        query, actions, results, _cached_devices())

                    bridge_state["last_command"] = query
                    bridge_state["last_command_time"] = datetime.now().strftime("%H:%M:%S")
                    bridge_state["command_count"] += 1
                    bridge_state["connected"] = True

                if extra_sleep:
                    await asyncio.sleep(extra_sleep)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("轮询错误: %s", e)
                bridge_state["error"] = str(e)
                await asyncio.sleep(poll_interval)

            await asyncio.sleep(poll_interval)

    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.error("桥接器启动失败: %s", e)
        if _bridge_generation == my_gen:
            bridge_state["error"] = str(e)
    finally:
        # 只清理本代任务自己持有的资源，绝不误关新一代桥接器的会话
        if _bridge_session is session:
            _bridge_session = None
        if _live_na is not None and account is not None and getattr(_live_na, "account", None) is account:
            _live_na = None
        if _bridge_generation == my_gen:
            bridge_state["running"] = False
            bridge_state["connected"] = False
            log.info("桥接器已停止")
        if not session.closed:
            await session.close()




async def _delayed_call_standalone(ha: HAClient, domain: str, service: str,
                                   data: dict, delay_sec: float):
    """独立的延迟执行（用于测试页面），自带 session"""
    log.info("[DEBUG] _delayed_call_standalone 开始: %s/%s, data=%s, delay=%ss", domain, service, data, delay_sec)
    await asyncio.sleep(delay_sec)
    try:
        async with aiohttp.ClientSession() as s:
            ok = await ha.call_service(domain, service, data, s)
            log.info("⏰ 定时任务完成: %s/%s → %s", domain, service, "成功" if ok else "失败")
    except Exception as e:
        log.error("⏰ 定时任务异常: %s", e)


async def _get_latest_ask_by_mina(na, device_id: str) -> list[dict]:
    """Mina 服务方式获取对话（原有逻辑，适配新格式）"""
    try:
        msgs = await na.get_latest_ask(device_id)
        records = []
        for msg in msgs or []:
            answers = msg.get("response", {}).get("answer", [])
            if not answers:
                continue
            records.append({
                "time": msg.get("timestamp_ms", 0),
                "query": answers[0].get("question", ""),
                "answers": answers,
            })
        return records
    except Exception as e:
        log.warning("Mina 轮询异常: %s", e)
        return []


async def _delayed_call(ha: HAClient, domain: str, service: str,
                        data: dict, delay_sec: float, session: aiohttp.ClientSession | None = None):
    """延迟执行 HA 服务调用。

    执行时新建独立短会话，不复用 bridge_loop 的 session（桥接器重启后旧 session 已关闭，
    未完成的延迟任务会因绑定已关闭 session 而必败）。
    """
    try:
        sec = float(delay_sec)
    except (TypeError, ValueError):
        return
    if not (sec > 0 and sec <= 86400):
        return
    log.info("⏰ 定时任务已排定: %.0f 秒后执行 %s/%s", sec, domain, service)
    try:
        await asyncio.sleep(sec)
        async with aiohttp.ClientSession() as s:
            ok = await ha.call_service(domain, service, data, s)
        log.info("⏰ 定时任务完成: %s/%s → %s", domain, service, "成功" if ok else "失败")
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.error("⏰ 定时任务异常: %s", e)




_AUTOMATION_PREFIX = "xiaoai_bridge_"
_WEEKDAY_MAP = {
    "mon": "mon", "tue": "tue", "wed": "wed", "thu": "thu",
    "fri": "fri", "sat": "sat", "sun": "sun",
    "周一": "mon", "周二": "tue", "周三": "wed", "周四": "thu",
    "周五": "fri", "周六": "sat", "周日": "sun",
}


async def _create_ha_automation(
    ha: HAClient, domain: str, service: str, data: dict,
    schedule_time: str, schedule_days: str | None,
    session: aiohttp.ClientSession,
) -> tuple[str, bool]:
    """在 HA 中创建定时自动化"""
    if not re.match(r"^\d{1,2}:\d{2}$", schedule_time):
        return "", False
    # 补齐 HH:MM:SS 格式
    parts = schedule_time.split(":")
    at_time = f"{int(parts[0]):02d}:{int(parts[1]):02d}:00"

    automation_id = f"{_AUTOMATION_PREFIX}{int(time.time())}"
    entity_id = data.get("entity_id", "")

    # 构建 action
    action_item = {"service": f"{domain}.{service}", "target": {"entity_id": entity_id}}
    extra = {k: v for k, v in data.items() if k != "entity_id"}
    if extra:
        action_item["data"] = extra

    config = {
        "alias": f"小爱桥接-{at_time[:5]} {entity_id}",
        "description": "由小爱语音桥接器自动创建",
        "trigger": [{"platform": "time", "at": at_time}],
        "action": [action_item],
        "mode": "single",
    }

    # 星期条件
    days = (schedule_days or "daily").lower().strip()
    if days in ("weekdays", "工作日"):
        config["condition"] = [{"condition": "time", "weekday": ["mon", "tue", "wed", "thu", "fri"]}]
    elif days in ("weekends", "周末"):
        config["condition"] = [{"condition": "time", "weekday": ["sat", "sun"]}]
    elif days not in ("daily", "每天", ""):
        weekdays = []
        for d in re.split(r"[,，、\s]+", days):
            d = d.strip()
            if d in _WEEKDAY_MAP:
                weekdays.append(_WEEKDAY_MAP[d])
        if weekdays:
            config["condition"] = [{"condition": "time", "weekday": weekdays}]

    ok = await ha.create_automation(automation_id, config, session)
    if ok:
        ok = await ha.reload_automations(session)
    return automation_id, ok


def _extract_answer(rec: dict) -> str:
    """从记录中提取小爱助手的回复"""
    answers = rec.get("answers", [])
    if answers:
        return answers[0].get("tts", {}).get("text", "").strip() or ""
    return ""


def _extract_query(rec: dict) -> str:
    """从记录中提取用户问题（兼容两种 API 格式）"""
    # HTTP API 格式: 优先取 query 字段（用户问题）
    q = rec.get("query", "").strip()
    if q:
        return q
    # Mina 格式: answer[0].question
    answers = rec.get("answers", [])
    if answers:
        q = answers[0].get("question", "").strip()
        if q:
            return q
    return ""


# ──────────────── HA WebSocket 事件监听 ────────────────
EVENT_LOG_PATH = Path("logs/event_monitor.log")
_event_logger = logging.getLogger("event_monitor")
_event_logger.setLevel(logging.INFO)
_event_logger.propagate = False  # 已独立写文件，不再冒泡到 root 导致控制台重复打印
if not _event_logger.handlers:
    _event_logger.addHandler(logging.FileHandler(EVENT_LOG_PATH, encoding="utf-8"))

# 事件监听 TTS 只用进程内共用会话（见 _shared_mina），不再单独登录小米账号
_tts_device_id = ""     # 音箱 deviceID
_tts_lock = asyncio.Lock()


async def _xiaomi_tts(text: str) -> bool:
    """用小爱音箱播报文字（复用共用会话，检查业务返回码，失败按刷新凭据重试一次）。"""
    global _tts_device_id
    if not (text or "").strip():
        return False
    cfg = load_config()
    mi_cfg = cfg.get("xiaomi", {}) or {}
    if not _has_xiaomi_credentials(cfg):
        log.error("事件监听 TTS 失败: 小米账号未登录，请扫码登录")
        return False
    async with _tts_lock:
        for attempt in (0, 1):
            try:
                na = await _shared_mina(cfg)
                if not _tts_device_id:
                    device_id = mi_cfg.get("device_id", "") or mi_cfg.get("device_did", "")
                    if not device_id:
                        devices = await asyncio.wait_for(na.device_list(), timeout=20) or []
                        if devices:
                            device_id = str(devices[0].get("deviceID") or devices[0].get("did") or "")
                    _tts_device_id = device_id
                if not _tts_device_id:
                    raise RuntimeError("未找到可用音箱 deviceID")
                ok = await _speak(na, _tts_device_id, text)
                if ok:
                    _event_logger.info("TTS 播报: %s", text)
                    return True
                raise RuntimeError("TTS 返回业务失败")
            except Exception as e:
                if attempt == 0:
                    log.warning("事件 TTS 失败（%s），刷新凭据后重试一次", e)
                    _refresh_live_token(cfg)
                    _tts_device_id = ""
                    continue
                log.error("事件监听 TTS 播报失败: %s", e)
                _event_logger.error("TTS 播报失败: %s", e)
                _tts_device_id = ""
                return False
    return False




class EventMonitorEngine:
    """监听 Home Assistant 的 state_changed 事件，按规则用小爱音箱自动播报。

    改进：
    - auth_ok 后才标记 connected；订阅收到 result 确认才打“已订阅”日志；
    - 规则预索引到内存，按 entity_id O(1) 查找，不在每条 HA 事件里同步解析 YAML；
    - TTS 触发与 WebSocket 读循环解耦，播报慢不会阻塞心跳或堆积过期事件；
    - 认证失败与网络断开分开退避，stop/aclose 完整释放任务和会话。
    """

    def __init__(self):
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._ws = None
        self._trigger_tasks: set[asyncio.Task] = set()
        self._stop = False
        self._retry_delay = 5
        self._last_auth_failed = False
        self._cooldowns: dict = {}
        self._trigger_log: list[dict] = []
        self._rules_by_entity: dict[str, list[dict]] = {}
        self._rules_loaded_at = 0.0
        self.state = {
            "running": False,
            "connected": False,
            "subscribed": False,
            "last_error": None,
            "last_connect_time": None,
            "retry_count": 0,
            "next_reconnect_seconds": None,
        }

    # ── 生命周期 ──
    def start(self):
        if self._task and not self._task.done():
            return
        self._stop = False
        self.state["running"] = True
        self.refresh_rules()
        self._task = asyncio.create_task(self._run(), name="ha-event-monitor")
        log.info("事件监听引擎已启动")

    def stop(self):
        self._stop = True
        self.state["running"] = False
        self.state["connected"] = False
        self.state["subscribed"] = False
        if self._task and not self._task.done():
            self._task.cancel()
        if self._ws is not None:
            try:
                asyncio.get_running_loop().create_task(self._ws.close())
            except Exception:
                pass
        for t in list(self._trigger_tasks):
            t.cancel()
        log.info("事件监听引擎已停止")

    async def aclose(self):
        self.stop()
        if self._task:
            await asyncio.wait({self._task}, timeout=5)
        for t in list(self._trigger_tasks):
            await asyncio.wait({t}, timeout=3)
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # ── 主循环：连接 + 自动重连 ──
    async def _run(self):
        while not self._stop:
            try:
                await self._connect_and_subscribe()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.state["connected"] = False
                self.state["subscribed"] = False
                self.state["last_error"] = str(e)[:200]
                log.warning("事件监听连接异常: %s", e)
                _event_logger.warning("连接异常: %s", e)
            if self._stop:
                break
            delay = self._retry_delay
            if self._last_auth_failed:
                delay = max(delay, 30.0)  # Token 错误不要每 5 秒刷握手
            self.state["retry_count"] += 1
            self.state["next_reconnect_seconds"] = delay
            log.info("事件监听将在 %s 秒后重连 (第 %s 次)", delay, self.state["retry_count"])
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                raise
            self._retry_delay = min(max(self._retry_delay, 5) * 2, 60)

    async def _connect_and_subscribe(self):
        cfg = load_config()
        ha_cfg = cfg.get("homeassistant", {}) or {}
        url = ha_cfg.get("url", "")
        token = ha_cfg.get("token", "")
        if not url or not token:
            self.state["last_error"] = "HA URL 或 Token 未配置"
            log.warning("事件监听: HA 未配置，稍后重试")
            self._retry_delay = max(self._retry_delay, 30.0)
            return

        ws_url = (
            url.replace("https://", "wss://").replace("http://", "ws://").rstrip("/")
            + "/api/websocket"
        )
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self._session = session
        try:
            async with session.ws_connect(
                ws_url, heartbeat=30,
                timeout=aiohttp.ClientWSTimeout(ws_close=10),
            ) as ws:
                self._ws = ws
                await self._auth(ws, token)
                # auth_ok 之后才认为已连接
                self._retry_delay = 5
                self._last_auth_failed = False
                self.state["connected"] = True
                self.state["subscribed"] = False
                self.state["retry_count"] = 0
                self.state["next_reconnect_seconds"] = None
                self.state["last_connect_time"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.state["last_error"] = None
                log.info("✅ 事件监听已连接: %s", ws_url)
                _event_logger.info("已连接: %s", ws_url)

                await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                subscribed_logged = False
                async for msg in ws:
                    if self._stop:
                        break
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            data = json.loads(msg.data)
                        except (ValueError, TypeError):
                            continue
                        mtype = data.get("type")
                        if mtype == "result" and data.get("id") == 1:
                            if data.get("success"):
                                self.state["subscribed"] = True
                                if not subscribed_logged:
                                    subscribed_logged = True
                                    log.info("已订阅 state_changed 事件")
                                    _event_logger.info("已订阅 state_changed 事件")
                            else:
                                raise ConnectionError(f"订阅 state_changed 被拒绝: {data.get('error')}")
                        elif mtype == "event":
                            event = data.get("event", {}) or {}
                            if event.get("event_type") == "state_changed":
                                self._handle_state_changed_sync(event.get("data") or {})
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        log.warning("事件监听 WebSocket 连接关闭: %s", msg.type)
                        break
                self.state["connected"] = False
                self.state["subscribed"] = False
        except Exception as e:
            if "认证失败" in str(e) or "auth" in str(e).lower():
                self._last_auth_failed = True
            raise
        finally:
            self._ws = None
            self.state["connected"] = False
            self.state["subscribed"] = False
            self._session = None
            if not session.closed:
                await session.close()

    @staticmethod
    async def _auth(ws, token: str):
        """HA WebSocket 认证握手（带 10 秒超时，认证未通过绝不返回成功）。"""
        msg = await asyncio.wait_for(ws.receive(), timeout=10)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError(f"WS 握手失败: {msg.type}")
        try:
            data = json.loads(msg.data)
        except (ValueError, TypeError) as e:
            raise ConnectionError("WS 握手返回非 JSON") from e
        if data.get("type") != "auth_required":
            raise ConnectionError(f"意外握手消息: {data.get('type')}")
        await ws.send_json({"type": "auth", "access_token": token})
        msg = await asyncio.wait_for(ws.receive(), timeout=10)
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError(f"认证响应异常: {msg.type}")
        try:
            data = json.loads(msg.data)
        except (ValueError, TypeError) as e:
            raise ConnectionError("认证响应非 JSON") from e
        if data.get("type") != "auth_ok":
            raise ConnectionError(f"HA 认证失败: {data.get('type')} {data.get('message', '')}")

    # ── 事件处理 ──
    def refresh_rules(self, cfg: dict | None = None) -> None:
        if cfg is None:
            cfg = load_config()
        rules = cfg.get("event_monitors", []) or []
        index: dict[str, list[dict]] = {}
        for r in rules:
            if isinstance(r, dict) and r.get("entity_id"):
                index.setdefault(str(r["entity_id"]), []).append(r)
        self._rules_by_entity = index
        self._rules_loaded_at = time.monotonic()

    def _matching_rules(self, entity_id: str, state: str) -> list[dict]:
        if time.monotonic() - self._rules_loaded_at > 5.0:
            # load_config 自带 inode/mtime 缓存，配置没变不会重新解析 YAML
            self.refresh_rules()
        matched = []
        for r in self._rules_by_entity.get(entity_id, ()):
            want = r.get("trigger_state")
            if isinstance(want, bool):
                want = "on" if want else "off"
            if str(want) == str(state):
                matched.append(r)
        return matched

    async def _handle_state_changed(self, data: dict):
        # 兼容外部 async 调用方；主路径直接走同步无阻塞入口
        self._handle_state_changed_sync(data)

    def _handle_state_changed_sync(self, data: dict) -> None:
        entity_id = data.get("entity_id", "")
        new_state = data.get("new_state") or {}
        state = new_state.get("state", "")
        if not entity_id:
            return
        for rule in self._matching_rules(entity_id, state):
            reservation = self._reserve_trigger(rule, state)
            if reservation is not None:
                t = _spawn_task(self._dispatch_trigger(rule, reservation), name="ha-monitor-tts")
                self._trigger_tasks.add(t)
                t.add_done_callback(self._trigger_tasks.discard)

    def _reserve_trigger(self, rule: dict, state: str):
        entity_id = rule.get("entity_id", "")
        trigger_state = rule.get("trigger_state", state)
        if isinstance(trigger_state, bool):
            trigger_state = "on" if trigger_state else "off"
        trigger_state = str(trigger_state)
        try:
            cooldown = max(0, int(rule.get("cooldown_seconds", 60) or 60))
        except (TypeError, ValueError):
            cooldown = 60
        key = (entity_id, trigger_state)
        now = time.monotonic()
        last = self._cooldowns.get(key, -1e9)
        if now - last < cooldown:
            log.info("⏳ 事件监听跳过（冷却中 %ss）: %s=%s", cooldown, entity_id, trigger_state)
            return None
        message = (rule.get("tts_message") or "").strip()
        if not message:
            return None
        # 先占位再播报，防止 TTS 尚未播完时重复触发堆积
        self._cooldowns[key] = now
        return {"key": key, "entity_id": entity_id, "state": trigger_state,
                "message": message}

    async def _trigger(self, rule: dict, state: str):
        reservation = self._reserve_trigger(rule, state)
        if reservation is not None:
            await self._dispatch_trigger(rule, reservation)

    async def _dispatch_trigger(self, rule: dict, reservation: dict) -> None:
        ok = await _xiaomi_tts(reservation["message"])
        self._trigger_log.append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "entity_id": reservation["entity_id"],
            "state": reservation["state"],
            "message": reservation["message"],
            "success": ok,
        })
        if len(self._trigger_log) > 20:
            self._trigger_log.pop(0)
        _event_logger.info("触发播报: %s=%s → %s (%s)",
                           reservation["entity_id"], reservation["state"],
                           reservation["message"], "成功" if ok else "失败")
        log.info("🎙️ 事件触发播报: %s=%s → %s %s",
                 reservation["entity_id"], reservation["state"],
                 reservation["message"], "✓" if ok else "✗")

    def prune_cooldowns(self):
        rules = load_config().get("event_monitors", []) or []
        keys = set()
        for r in rules:
            want = r.get("trigger_state", "")
            if isinstance(want, bool):
                want = "on" if want else "off"
            keys.add((r.get("entity_id"), str(want)))
        for k in list(self._cooldowns):
            if k not in keys:
                self._cooldowns.pop(k, None)
        self.refresh_rules()




# 全局事件监听引擎实例（lifespan 与 API 路由共用）
event_monitor_engine = EventMonitorEngine()


# ──────────────── FastAPI 应用 ────────────────
class _AuthRejectedError(Exception):
    """小米明确拒绝当前凭据（70016 / 401 / 需要短信验证等），不是网络抖动。"""


def _get_login_lock() -> asyncio.Lock:
    global _login_lock
    if _login_lock is None:
        _login_lock = asyncio.Lock()
    return _login_lock


def _login_cooldown_remaining() -> float:
    return max(0.0, _login_blocked_until - time.monotonic())


def _is_transient_error(exc: BaseException | None = None, text: str = "") -> bool:
    """区分临时网络/网关故障与凭据失效。临时故障不应触发长时间登录锁死。"""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError,
                        aiohttp.ClientError, json.JSONDecodeError)):
        return True
    s = (text or str(exc or "")).lower()
    return any(k in s for k in (
        "timeout", "timed out", "cannot connect", "clientconnector",
        "connection reset", "connection refused", "connection aborted",
        "server disconnected", "temporary failure", "ssl", "eof",
        "http 502", "http 503", "http 504", "code=502", "code=503", "code=504",
    ))


def _spawn_task(coro, name: str | None = None) -> asyncio.Task:
    """创建有强引用托管的后台任务，避免被 GC 提前回收或静默吞掉异常。"""
    task = asyncio.create_task(coro, name=name)
    _background_tasks.add(task)

    def _done(t: asyncio.Task):
        _background_tasks.discard(t)
        if t.cancelled():
            return
        try:
            exc = t.exception()
        except Exception as e:  # pragma: no cover - defensive
            exc = e
        if exc is not None:
            log.error("后台任务 %s 异常: %s", t.get_name(), exc)

    task.add_done_callback(_done)
    return task


def _atomic_write_text(path: Path, text: str) -> None:
    """先写同目录临时文件再原子替换，避免并发读到半截 JSON/YAML。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False))


def _write_bridge_text_in_place(path: Path, content: str) -> None:
    """原地写回文件并保持 inode（用于单文件 bind mount 的 bridge.py / index.html）。"""
    data = content.encode("utf-8")
    with open(path, "r+b") as f:
        f.seek(0)
        f.write(data)
        f.truncate()
        f.flush()
        os.fsync(f.fileno())


def _get_http_session() -> aiohttp.ClientSession:
    """面板/AI/HA 查询共用的长连接 HTTP 会话（lifespan 结束时关闭）。"""
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    return _http_session


def _safe_poll_interval(cfg: dict) -> float:
    try:
        v = float(cfg.get("poll_interval_seconds", 2))
    except (TypeError, ValueError):
        return 2.0
    if not (v >= 1.0):  # 同时拦截 NaN
        return 2.0
    return min(v, 60.0)


def _record_ts(rec: dict) -> int:
    try:
        return int(rec.get("time", rec.get("timestamp_ms", 0)) or 0)
    except (TypeError, ValueError):
        return 0


def _validate_rules(rules: list) -> str | None:
    """保存前校验意图规则：非法正则/缺失 action 不允许落盘搞崩运行中的解析。"""
    for i, r in enumerate(rules):
        if not isinstance(r, dict):
            return f"第 {i + 1} 条规则不是对象"
        pat = r.get("pattern")
        if not isinstance(pat, str) or not pat.strip():
            return f"第 {i + 1} 条规则缺少有效的 pattern"
        try:
            re.compile(pat.replace("{num}", r"(\d+(?:\.\d+)?)"), re.IGNORECASE)
        except re.error as e:
            return f"规则「{pat[:40]}」正则无效: {e}"
        action = r.get("action")
        if not isinstance(action, dict) or not action.get("domain") or not action.get("service"):
            return f"规则「{pat[:40]}」的 action 缺少 domain 或 service"
        d, s = str(action["domain"]), str(action["service"])
        if not re.fullmatch(r"[a-z0-9_]+", d) or not re.fullmatch(r"[a-z0-9_]+", s):
            return f"规则「{pat[:40]}」的 domain/service 含有非法字符"
    return None


async def _restart_bridge_after_login() -> dict:
    """扫码/登录成功后让桥接进程重新加载新会话（即使原来处于 running 状态也要重启循环）。"""
    return await start_bridge(force=True)


def _chat_completions_url(api_base: str) -> str:
    """兼容 api_base 已带 /v1 或不带 /v1 两种填法，避免拼出 /v1/v1/chat/completions。"""
    base = (api_base or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    if base.endswith("/v1"):
        return base + "/chat/completions"
    return base + "/v1/chat/completions"


async def _finish_search_devices(devices: list, method: str, diag: dict,
                                 started: float) -> dict:
    _set_xiaomi_health(True, f"{method} 登录成功", "搜索设备", verified=True)
    log.info("✅ [搜索设备] 方式 %s 成功，发现 %d 台设备（%dms）",
             method, len(devices), int((time.time() - started) * 1000))
    # 刚写入的新凭据立即让桥接循环采用，避免桥接循环继续拿被换票的旧会话轮询
    if bridge_state.get("running"):
        await start_bridge(force=True)
    else:
        await start_bridge()
    return {"ok": True, "devices": devices, "method": method,
            "msg": f"登录成功，发现 {len(devices)} 台设备", "diag": diag}

@asynccontextmanager
async def lifespan(app: FastAPI):
    await start_bridge()
    event_monitor_engine.start()
    log.info("Web 配置面板已启动 → http://0.0.0.0:%d", WEB_PORT)
    try:
        yield
    finally:
        await stop_bridge()
        await event_monitor_engine.aclose()
        global _http_session, _fallback_session
        for s in (_http_session, _fallback_session):
            if s is not None and not s.closed:
                await s.close()
        _http_session = None
        _fallback_session = None




app = FastAPI(title="小爱HA桥接器", lifespan=lifespan)


# ──────────────── 面板访问保护（HTTP Basic Auth） ────────────────
# 默认关闭；在「高级设置 → 面板访问保护」里开启后，所有页面与 API 都需要登录。
# 说明：Basic Auth 只是明文口令的 base64，除非前面有 HTTPS，否则同网段可被抓包。
def _panel_auth_ok(header: str | None, web_auth: dict) -> bool:
    if not header or not header.lower().startswith("basic "):
        return False
    try:
        raw = base64.b64decode(header.split(" ", 1)[1].strip()).decode("utf-8")
    except Exception:
        return False
    user, _, pwd = raw.partition(":")
    return (hmac.compare_digest(user, str(web_auth.get("username") or ""))
            and hmac.compare_digest(pwd, str(web_auth.get("password") or "")))


@app.middleware("http")
async def panel_auth_middleware(request: Request, call_next):
    try:
        web_auth = (load_config().get("web_auth") or {})
    except Exception:
        web_auth = {}
    # 没有密码时视为未启用，避免勾了开关却没设密码把面板锁死
    if web_auth.get("enabled") and (web_auth.get("password") or ""):
        if not _panel_auth_ok(request.headers.get("authorization"), web_auth):
            return PlainTextResponse(
                "需要登录：请输入配置面板的用户名和密码",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="XiaoAI HA Bridge", charset="UTF-8"'},
            )
    return await call_next(request)


# 静态文件
static_dir = Path("web/static")
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")


# ──────────────── API 路由 ────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path("web/index.html")
    if html_path.exists():
        return HTMLResponse(html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Web 文件缺失，请确保 web/index.html 存在</h1>")


@app.get("/api/status")
async def get_status():
    uptime = None
    if bridge_state["start_time"]:
        uptime = int(time.time() - bridge_state["start_time"])
    checked = bridge_state.get("xiaomi_checked_ts")
    age = None if not checked else max(0, int(time.time() - checked))
    # 登录凭据超过 24 小时没被真正校验过，面板要提示“待确认”，
    # 避免复用旧会话时一直绿着（passToken 可能早已失效）。
    stale = bool(bridge_state.get("xiaomi_ok") is True and (
        bridge_state.get("xiaomi_credentials_verified") is False
        or (age is not None and age >= XIAOMI_STATUS_STALE_SECONDS)))
    return {**bridge_state, "uptime": uptime,
            "xiaomi_age_seconds": age, "xiaomi_stale": stale}


@app.get("/api/version")
async def get_version():
    return {"version": VERSION}


@app.get("/api/config")
async def get_config():
    cfg = load_config()
    # 脱敏
    if cfg.get("xiaomi", {}).get("password"):
        cfg["xiaomi"]["password"] = "••••••••"
    if cfg.get("homeassistant", {}).get("token"):
        cfg["homeassistant"]["token"] = "••••••••"
    if cfg.get("openai", {}).get("api_key"):
        cfg["openai"]["api_key"] = "••••••••"
    if ((cfg.get("notify") or {}).get("email") or {}).get("password"):
        cfg["notify"]["email"]["password"] = "••••••••"
    if (cfg.get("web_auth") or {}).get("password"):
        cfg["web_auth"]["password"] = "••••••••"
    return cfg


class SaveConfigRequest(BaseModel):
    config: dict[str, Any]


def _merge_login_credentials(cfg: dict, existing: dict) -> None:
    """整份覆盖配置时保护小米登录凭据。

    前端保存任意页面都是把内存里的整份 cfg 提交上来，页面上的副本可能比
    扫码/搜索设备刚写下的凭据旧。以前这里直接覆盖，旧页面一保存就会把
    cookie_text 写回旧值甚至写空，重启后自然登不上小米账号。
    """
    old_mi = existing.get("xiaomi") or {}
    mi = cfg.get("xiaomi")
    if not isinstance(mi, dict):
        cfg["xiaomi"] = dict(old_mi)
        return
    # 明确换了用户名 = 换账号，这时不做保护
    if str(mi.get("username") or "").strip() and \
            str(mi.get("username") or "") != str(old_mi.get("username") or ""):
        return
    for key in ("username", "cookie_text", "device_did", "hardware"):
        if not str(mi.get(key) or "").strip() and str(old_mi.get(key) or "").strip():
            mi[key] = old_mi[key]
    # cookie_text 新旧对账：auth.json 是扫码登录后写下的最新副本，
    # 旧页面提交的 cookie 只有在与服务端现值一致时才允许覆盖。
    auth_pass = _read_json_dict(AUTH_PATH).get("passToken") or ""
    new_ct = str(mi.get("cookie_text") or "")
    old_ct = str(old_mi.get("cookie_text") or "")
    if auth_pass and new_ct != old_ct \
            and _cookie_pass_token(new_ct) != auth_pass \
            and _cookie_pass_token(old_ct) == auth_pass:
        mi["cookie_text"] = old_ct
        log.info("已阻止旧 cookie_text 覆盖当前登录副本（passToken=%s…）", _tok_hash(auth_pass))


@app.post("/api/config")
async def post_config(req: SaveConfigRequest):
    cfg = req.config
    if not isinstance(cfg, dict):
        return JSONResponse({"ok": False, "msg": "配置格式错误"}, status_code=400)
    rules = cfg.get("intent_rules")
    if rules is not None:
        if not isinstance(rules, list):
            return JSONResponse({"ok": False, "msg": "intent_rules 必须是列表"}, status_code=400)
        err = _validate_rules(rules)
        if err:
            return JSONResponse({"ok": False, "msg": err}, status_code=400)
    existing = load_config()
    # 脱敏字段保留原值
    masked = "••••••••"
    for sec, field in (("xiaomi", "password"), ("homeassistant", "token"),
                       ("openai", "api_key")):
        if (cfg.get(sec) or {}).get(field) == masked:
            cfg.setdefault(sec, {})[field] = (existing.get(sec) or {}).get(field, "")
    if (((cfg.get("notify") or {}).get("email") or {}).get("password")) == masked:
        cfg["notify"]["email"]["password"] = (
            ((existing.get("notify") or {}).get("email") or {}).get("password", ""))
    if (cfg.get("web_auth") or {}).get("password") == masked:
        cfg["web_auth"]["password"] = (existing.get("web_auth") or {}).get("password", "")
    # 登录凭据不能被旧页面/空值冲掉（否则重启必掉登录）
    _merge_login_credentials(cfg, existing)
    wa = cfg.get("web_auth") or {}
    if wa.get("enabled") and not (wa.get("password") or "").strip():
        return JSONResponse({"ok": False, "msg": "启用面板访问保护前必须设置密码"}, status_code=400)
    save_config(cfg)
    if rules is not None and _active_parser is not None:
        _active_parser.rules = rules
    event_monitor_engine.refresh_rules(cfg)
    log.info("配置已保存")
    return {"ok": True}




class SaveRulesRequest(BaseModel):
    rules: list[dict[str, Any]]


@app.post("/api/rules")
async def save_rules(req: SaveRulesRequest):
    """只更新 intent_rules，不整份覆盖登录凭据；校验通过后热更新运行中的解析器。"""
    rules = [r for r in req.rules if isinstance(r, dict)] if isinstance(req.rules, list) else []
    err = _validate_rules(rules)
    if err:
        return JSONResponse({"ok": False, "msg": err}, status_code=400)
    cfg = load_config()
    cfg["intent_rules"] = rules
    save_config(cfg)
    if _active_parser is not None:
        _active_parser.rules = rules
    log.info("意图规则已保存（%d 条）%s", len(rules),
             "，已热更新到运行中的桥接器" if _active_parser is not None else "")
    return {"ok": True, "count": len(rules)}




@app.post("/api/bridge/start")
async def start_bridge(force: bool = False):
    global _bridge_task, _bridge_generation, _bridge_session
    async with _bridge_control_lock:
        running_task = _bridge_task and not _bridge_task.done()
        if running_task and not force:
            return {"ok": False, "msg": "桥接器已在运行"}
        # 停止旧任务并等它退出（旧任务 finally 里的清理会被代次检查忽略）
        if running_task:
            _bridge_task.cancel()
            await asyncio.wait({_bridge_task}, timeout=5)
        if _bridge_session is not None and _bridge_session.closed:
            _bridge_session = None
        _bridge_generation += 1
        bridge_state["running"] = True
        bridge_state["connected"] = False
        bridge_state["start_time"] = time.time()
        bridge_state["command_count"] = 0
        bridge_state["error"] = None
        _bridge_task = asyncio.create_task(bridge_loop(), name="xiaoai-bridge-loop")
    log.info("桥接器已启动（代次 %d）", _bridge_generation)
    return {"ok": True}




@app.post("/api/bridge/stop")
async def stop_bridge():
    global _bridge_task, _bridge_generation
    async with _bridge_control_lock:
        _bridge_generation += 1
        bridge_state["running"] = False
        bridge_state["connected"] = False
        task = _bridge_task
        if task and not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=5)
    log.info("桥接器已停止")
    return {"ok": True}




@app.get("/api/logs")
async def get_logs(n: int = 80):
    n = max(1, min(int(n), 200))
    return log_records[-n:]




class TestXiaomiRequest(BaseModel):
    username: str = ""
    password: str = ""
    use_saved: bool = False
    cookie_text: str = ""
    verify: bool = False  # True=强制做一次 passToken/登录校验；False=未校验时才强制、已校验则复用会话


# 70016 错误码的友好提示映射
_ERROR_HINTS = {
    70016: "可能是密码错误、账号被风控拦截，或需要手机验证码验证。建议：①确认密码正确 ②在浏览器中登录 https://account.xiaomi.com 解除风控后再试 ③如账号开启二步验证则暂不支持",
    87001: "需要验证码，请在浏览器中先登录一次小米账号后再试",
}


# ──────────────── 小米登录诊断 ────────────────
# 面板「搜索设备」= 一次全新登录，和正在运行的 bridge_loop 用的内存会话无关。
# 这条路径最容易暴露 token 问题，所以把每一步都记到日志里，并把可操作的提示返回给前端。

def _tok_hash(value: str) -> str:
    """凭据哈希前 8 位；日志里只出现哈希，不出现明文。"""
    return hashlib.sha256((value or "").encode()).hexdigest()[:8] if value else "-"


def _token_sources_summary() -> dict:
    """本地凭据来源概览（存在性 + 哈希前缀 + 关键字段长度），用于排障日志。"""
    mi = (load_config().get("xiaomi") or {})
    out: dict = {
        "auth_json": {"exists": AUTH_PATH.exists()},
        "mi_token": {"exists": TOKEN_PATH.exists()},
        "cookie_text": {"exists": bool((mi.get("cookie_text") or "").strip())},
    }
    try:
        if AUTH_PATH.exists():
            d = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
            out["auth_json"].update({
                "passToken": _tok_hash(d.get("passToken")),
                "userId": bool(d.get("userId")),
                "deviceId": _tok_hash(d.get("deviceId")),
            })
    except Exception as e:
        out["auth_json"]["error"] = str(e)[:120]
    try:
        if TOKEN_PATH.exists():
            d = json.loads(TOKEN_PATH.read_text(encoding="utf-8"))
            micoapi = d.get("micoapi") or []
            out["mi_token"].update({
                "passToken": _tok_hash(d.get("passToken")),
                "has_micoapi": bool(micoapi),
                "serviceToken_len": len(micoapi[1]) if len(micoapi) > 1 and micoapi[1] else 0,
            })
    except Exception as e:
        out["mi_token"]["error"] = str(e)[:120]
    try:
        ct = (mi.get("cookie_text") or "")
        if ct:
            from http.cookies import SimpleCookie
            sc = SimpleCookie()
            sc.load(ct)
            ck = {k: m.value for k, m in sc.items()}
            out["cookie_text"].update({
                "passToken": _tok_hash(ck.get("passToken")),
                "serviceToken_len": len(ck.get("serviceToken") or ""),
                "deviceId": _tok_hash(ck.get("deviceId")),
            })
    except Exception as e:
        out["cookie_text"]["error"] = str(e)[:120]
    # 三份副本是否一致：不一致往往就是"搜索设备掉线、重启掉线"的根因
    ap = (out.get("auth_json") or {}).get("passToken")
    out.setdefault("mi_token", {})["same_as_auth"] = bool(
        ap and out["mi_token"].get("passToken") == ap)
    out.setdefault("cookie_text", {})["same_as_auth"] = bool(
        ap and out["cookie_text"].get("passToken") == ap)
    return out


def _set_xiaomi_health(ok: bool, detail: str = "", source: str | None = None,
                       scope: str | None = None, verified: bool | None = None) -> None:
    """记录小米登录态健康度。

    ok=True 表示“登录凭据校验通过”；启动时复用现有会话只能说明会话还能用，
    不能证明 passToken 仍然有效，因此启动复用应传 detail 标注、source=启动复用会话。
    scope: login=登录凭据失效（需要扫码）；session=控制链路鉴权失效（可尝试重登）。
    """
    ok = bool(ok)
    bridge_state["xiaomi_ok"] = ok
    bridge_state["xiaomi_checked_at"] = datetime.now().strftime("%m-%d %H:%M:%S")
    bridge_state["xiaomi_checked_ts"] = time.time()
    bridge_state["xiaomi_detail"] = (detail or "")[:300]
    if source:
        bridge_state["xiaomi_source"] = source
    bridge_state["xiaomi_fail_scope"] = None if ok else (scope or bridge_state.get("xiaomi_fail_scope"))
    if verified is not None:
        bridge_state["xiaomi_credentials_verified"] = bool(verified)


def _mark_session_ok() -> None:
    """控制链路（micoapi 会话）请求成功。只恢复 session 类失败，不覆盖登录凭据失败。"""
    bridge_state["xiaomi_session_ok"] = True
    bridge_state["xiaomi_session_at"] = datetime.now().strftime("%m-%d %H:%M")
    if bridge_state.get("xiaomi_ok") is False and bridge_state.get("xiaomi_fail_scope") == "session":
        _set_xiaomi_health(True, "小米会话已恢复正常", "会话请求")


def _login_failure_hint(attempts: list[dict], sources: dict) -> str:
    """把登录失败翻译成用户能照着做的提示。"""
    raw = " ".join(str(a.get("error", "")) for a in attempts)
    hints: list[str] = []
    if "70016" in raw or "登录验证失败" in raw:
        hints.append(
            "小米拒绝了保存的 passToken（70016 登录验证失败）。常见原因：passToken 被新的登录"
            "刷新后旧副本失效、同一账号在别处登录或触发风控、扫码登录已过期。"
            "建议重新扫码；如果仍失败，先关闭其它占用同一个小米账号的程序（如 xiaomusic）再试。")
    if "KeyError" in raw or "Exception on login" in raw:
        hints.append(
            "小米登录响应缺少字段（miservice 报 KeyError），通常是 passToken 失效或账号需要安全验证。"
            "请到「实时日志」把 Exception on login 前后 20 行发出来。")
    if any(k in raw for k in ("Cannot connect", "Timeout", "ClientConnector", "SSL")):
        hints.append(
            "连接小米服务器失败。检查设备到 account.xiaomi.com / api2.mina.mi.com 的网络、DNS 或代理"
            "（OpenWrt 上尤其注意分流规则）。")
    ct = sources.get("cookie_text") or {}
    aj = sources.get("auth_json") or {}
    mt = sources.get("mi_token") or {}
    if ct.get("exists") and not ct.get("serviceToken_len"):
        hints.append(
            "本地 cookie_text 里的 serviceToken 为空（扫码登录时常见），Cookie 兜底登录本来就不可用，"
            "只能依赖 passToken。")
    if ct.get("exists") and ct.get("passToken") and aj.get("passToken") and ct.get("passToken") != aj.get("passToken"):
        hints.append(
            "cookie_text 里的 passToken 和 auth.json 不一致（扫码时写入后没有更新），Cookie 兜底会用到过期凭据。"
            "重新扫码可以生成一致的新凭据。")
    if mt.get("passToken") and aj.get("passToken") and mt.get("passToken") != aj.get("passToken"):
        hints.append(
            "auth.json 与 .mi.token 里的 passToken 不一致（历史登录更新过其中一份），用旧副本登录会失败。"
            "重新扫码可让两份重新对齐。")
    if not hints:
        hints.append(
            "请到「实时日志」查看本次搜索设备前后的完整报错（关键词：搜索设备 / passToken / Cookie / "
            "Exception on login），把相关 20 行日志发给开发者。")
    return "\n".join(hints)


@app.post("/api/test/xiaomi")
async def test_xiaomi(req: TestXiaomiRequest):
    started = time.time()
    cfg = load_config()
    mi_cfg = cfg.get("xiaomi", {}) or {}
    masked = "••••••••"
    username = req.username or mi_cfg.get("username") or ""
    password = req.password or mi_cfg.get("password") or ""
    if password == masked or not password:
        password = mi_cfg.get("password") or ""
    cookie_text = (req.cookie_text or mi_cfg.get("cookie_text") or "").strip()
    has_saved = bool(cookie_text) or _has_xiaomi_credentials(cfg)

    sources = _token_sources_summary()
    diag: dict = {"sources": sources, "attempts": []}

    def record(method: str, ok: bool, error: str = "") -> None:
        item: dict = {"method": method, "ok": ok,
                      "ms": int((time.time() - started) * 1000)}
        if error:
            item["error"] = str(error)[:300]
        diag["attempts"].append(item)

    if not (username and password) and not cookie_text and not has_saved:
        _set_xiaomi_health(False, "尚未登录", "测试连接", "login")
        return {"ok": False, "msg": "尚未登录，请先扫码登录",
                "hint": "到「小米账号 → 生成二维码」，用米家 App 扫码登录后再点「搜索设备」。",
                "diag": diag}

    if _test_xiaomi_lock.locked():
        return {"ok": False, "method": "busy", "devices": [], "diag": diag,
                "msg": "上一次设备查询仍在进行中，请稍候再试",
                "hint": "请勿连续点击「搜索设备」，每次点击都会与桥接器共用同一会话。"}
    async with _test_xiaomi_lock:
        # 1) 仅当登录凭据已校验通过（绿色「正常」）时才直接复用会话查设备；
        # 若处于「待确认」(verified=False/None)，必须继续往下做 passToken 校验，
        # 否则用户按提示点「搜索设备」永远只会命中复用分支、永远卡在待确认。
        need_credential_check = req.verify or bridge_state.get("xiaomi_credentials_verified") is not True
        diag["strategy"] = "verify_credentials" if need_credential_check else "reuse_session"
        candidate = _live_na if not need_credential_check else None
        for use_shared in (() if need_credential_check else (False, True)):
            target_na = candidate
            if target_na is None and use_shared:
                try:
                    target_na = await _shared_mina(cfg)
                except Exception as e:
                    record("live_session", False, f"{type(e).__name__}: {e}")
                    target_na = None
            if target_na is None:
                continue
            try:
                devices = await asyncio.wait_for(target_na.device_list(), timeout=20) or []
                record("live_session", True)
                bridge_state["xiaomi_session_ok"] = True
                # 能进入此分支说明此前已通过凭据校验（或显式非强制校验），
                # 查询设备成功不能把 verified=True 降级回 False，否则扫码后前端
                # 自动调 searchDevices() 会在零点几秒内把绿灯又改回「待确认」。
                _set_xiaomi_health(True, "当前会话可用（登录凭据已校验）", "设备查询", verified=True)
                return {"ok": True, "devices": devices, "method": "live_session",
                        "msg": f"复用当前会话成功，发现 {len(devices)} 台设备", "diag": diag}
            except Exception as e:
                record("live_session", False, f"{type(e).__name__}: {e}")
                log.info("复用现有会话查询设备失败: %s", e)
                candidate = None

        # 2) passToken 换 micoapi：统一走带单飞锁与熔断保护的 login()
        if _login_cooldown_remaining() > 0:
            err = f"登录冷却中（剩余 {int(_login_cooldown_remaining())}s）：{_login_block_reason}"
            record("passToken", False, err)
            return {"ok": False, "method": "cooldown", "devices": [], "diag": diag,
                    "msg": "登录接口处于退避冷却中，请稍后自动恢复或重新扫码",
                    "hint": f"{err}\n{_login_failure_hint(diag['attempts'], sources)}"}

        async def _login_with_session(mode: str, token_seed: dict) -> list | None:
            session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
            try:
                from miservice import MiAccount, MiNAService
                account = MiAccount(session, username, password, None)
                account.token = dict(token_seed)
                account._bridge_prefer_current_token = True
                account._bridge_allow_password = (mode == "password")
                ok = await account.login("micoapi")
                if ok and _has_mina_session(account.token):
                    na = MiNAService(account)
                    devices = await asyncio.wait_for(na.device_list(), timeout=20) or []
                    record(mode, True)
                    return devices
                record(mode, False, _login_block_reason or "login 返回 False")
            except Exception as e:
                record(mode, False, f"{type(e).__name__}: {e}")
                log.warning("搜索设备 %s 登录异常: %s", mode, e)
            finally:
                await session.close()
            return None

        token_base = dict(_read_json_dict(TOKEN_PATH))
        auth_now = _read_json_dict(AUTH_PATH)
        if not isinstance(token_base, dict):
            token_base = {}
        for k in ("userId", "deviceId"):
            if auth_now.get(k) and not token_base.get(k):
                token_base[k] = auth_now[k]

        # 优先本地/已存 passToken，再尝试 cookie 里的 passToken，最后（纯密码且无 passToken）才试密码
        tried = []
        if token_base.get("passToken"):
            tried.append("passToken")
            devices = await _login_with_session("passToken", token_base)
            if devices is not None:
                return await _finish_search_devices(devices, "passToken", diag, started)
        if cookie_text:
            from http.cookies import SimpleCookie
            sc = SimpleCookie()
            sc.load(cookie_text)
            cookies = {k: m.value for k, m in sc.items()}
            if cookies.get("passToken") and cookies.get("userId"):
                ct_token = dict(token_base)
                ct_token.update({"userId": str(cookies["userId"]),
                                 "passToken": cookies["passToken"]})
                if cookies.get("deviceId"):
                    ct_token["deviceId"] = cookies["deviceId"]
                tried.append("cookie")
                devices = await _login_with_session("cookie", ct_token)
                if devices is not None:
                    return await _finish_search_devices(devices, "cookie", diag, started)
        if username and password and "passToken" not in tried and "cookie" not in tried:
            if _login_cooldown_remaining() <= 0:
                devices = await _login_with_session(
                    "password", {"deviceId": token_base.get("deviceId", "")})
                if devices is not None:
                    return await _finish_search_devices(devices, "password", diag, started)

        hint = _login_failure_hint(diag["attempts"], sources)
        if need_credential_check and bridge_state.get("xiaomi_ok") is True:
            reason = (_login_block_reason or "").split("，请到")[0].strip()[:80] or "passToken 已失效"
            detail = f"当前会话可用，但自动重登凭据未通过（{reason}），需重新扫码"
            _set_xiaomi_health(True, detail, "凭据校验", verified=False)
            msg = f"登录凭据校验未通过（{reason}）；当前会话仍可用，不影响桥接运行。请重新扫码以恢复自动重登能力。"
        else:
            msg = "未找到有效登录态（可能触发了风控冷却或凭据已失效），请重新扫码登录。"
        return {"ok": False, "devices": [], "method": "failed", "diag": diag,
                "msg": msg, "hint": hint}




# ──────────────── HA 设备列表 ────────────────

@app.get("/api/devices")
async def get_ha_devices():
    """获取 HA 所有可控设备（精简列表，供 AI 使用）"""
    cfg = load_config()
    ha_cfg = cfg.get("homeassistant", {})
    if not ha_cfg.get("token"):
        return {"ok": False, "devices": [], "msg": "HA 未配置"}
    ha_headers = {"Authorization": f"Bearer {ha_cfg['token']}", "Content-Type": "application/json"}
    base = ha_cfg["url"].rstrip("/")
    s = _get_http_session()
    try:
        async with s.get(f"{base}/api/states", headers=ha_headers,
                         timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status != 200:
                return {"ok": False, "devices": [], "msg": f"HA 返回 {r.status}"}
            all_states = await r.json()
    except Exception as e:
        return {"ok": False, "devices": [], "msg": f"无法连接 HA: {e}"}
    if not isinstance(all_states, list):
        return {"ok": False, "devices": [], "msg": "HA 返回格式异常"}

    controllable = _CONTROLLABLE_DOMAINS
    devices = []
    for st in all_states:
        if not isinstance(st, dict):
            continue
        eid = st.get("entity_id", "")
        domain = eid.split(".")[0] if "." in eid else ""
        if domain not in controllable:
            continue
        attrs = st.get("attributes", {}) or {}
        devices.append({"name": attrs.get("friendly_name", eid), "entity_id": eid,
                        "domain": domain, "state": st.get("state", "")})
    aliases = cfg.get("device_aliases", {})
    for d in devices:
        if d["entity_id"] in aliases:
            d["alias"] = aliases[d["entity_id"]]
    devices.sort(key=lambda d: (d["domain"], d["name"]))
    return {"ok": True, "devices": devices, "count": len(devices)}




# ──────────────── 设备别名管理 ────────────────

@app.get("/api/aliases")
async def get_aliases():
    cfg = load_config()
    return {"ok": True, "aliases": cfg.get("device_aliases", {})}


class SaveAliasRequest(BaseModel):
    entity_id: str
    alias: str


@app.post("/api/aliases")
async def save_alias(req: SaveAliasRequest):
    cfg = load_config()
    aliases = cfg.setdefault("device_aliases", {})
    alias = req.alias.strip()
    if alias:
        aliases[req.entity_id] = alias
    else:
        aliases.pop(req.entity_id, None)
    save_config(cfg)
    return {"ok": True}


@app.post("/api/aliases/prune")
async def prune_aliases(dry_run: bool = False):
    """清理指向"HA 里已不存在实体"的失效别名。

    HA 那边重新配对/迁移时实体 ID 会变（例如 light.abc_2 → light.xyz_3），
    旧别名就成了永远匹配不到设备的孤儿：面板上"已配别名"的数量会虚高。
    这里按 HA 当前真实的实体清单做一次对账。dry_run=true 只返回会删哪些，不落盘。
    """
    data = await get_ha_devices()
    if not data.get("ok"):
        return {"ok": False, "msg": data.get("msg", "无法获取 HA 设备列表")}
    valid = {d["entity_id"] for d in data.get("devices", [])}
    cfg = load_config()
    aliases = cfg.get("device_aliases") or {}
    removed = [k for k in list(aliases) if k not in valid]
    if removed and not dry_run:
        for k in removed:
            aliases.pop(k, None)
        cfg["device_aliases"] = aliases
        save_config(cfg)
        log.info("🧹 已清理 %d 个失效别名: %s", len(removed), removed)
    return {"ok": True, "removed": removed, "count": len(removed),
            "remaining": len(aliases), "dry_run": dry_run}


class NotifyTestRequest(BaseModel):
    email: dict[str, Any] | None = None


@app.post("/api/notify/test")
async def notify_test(req: NotifyTestRequest):
    """发送一封测试邮件。允许直接传页面里还没保存的表单值。"""
    cfg = load_config()
    saved = _email_cfg(cfg)
    form = req.email or {}
    email = dict(saved)
    if form:
        for key in ("smtp_host", "smtp_port", "security", "username",
                    "from_addr", "to_addrs", "cooldown_minutes"):
            if form.get(key) not in (None, ""):
                email[key] = form[key]
        if form.get("password") and form.get("password") != "••••••••":
            email["password"] = form["password"]
    try:
        email["smtp_port"] = int(float(email.get("smtp_port") or 0))
    except (TypeError, ValueError):
        email["smtp_port"] = 0
    if not email["smtp_port"]:
        email["smtp_port"] = 465 if email.get("security") == "ssl" else 587
    if not email.get("from_addr"):
        email["from_addr"] = email.get("username", "")
    if not email.get("smtp_host") or not _split_addrs(email.get("to_addrs", "")):
        return {"ok": False, "msg": "请先填写 SMTP 服务器和收件人"}
    ok = await _send_email(
        email, "【小爱桥接】测试邮件",
        "这是一封来自小爱同学 → Home Assistant 桥接器的测试邮件。\n"
        "收到说明邮件通知配置可用；小米账号掉线时会往这个地址发提醒。\n")
    return {"ok": ok, "msg": "测试邮件已发送" if ok else "发送失败，请查看日志（SMTP/授权码/端口）"}


# ──────────────── AI 命令解析 ────────────────

# ──────────────── 智能去重 ────────────────
# 注意：这里是**子串**匹配，新增词必须避免过宽。
# 曾经的 "关闭" 会让小爱已成功执行的回复（"正在关闭窗帘。"）被判为失败，
# 导致桥接器重复执行同一条指令（实测 488 条问答对中 49 条命中误判）。
# 因此只保留**明确表达失败**的短语。
_FAILURE_RESPONSES = [
    "没有找到", "没有听懂", "暂不支持", "我不明白", "无法",
    "不会", "不知道", "没有相关", "小爱没有学会", "没有发现",
    "还不支持", "没有相关的设备", "没有这个", "听不懂", "无能为力",
    "无法关闭", "关闭不了", "关闭失败", "无法打开", "打开不了", "打开失败",
    "没有权限", "换个说法",
]

# 唤醒词残片：用户只喊了一声"小爱同学"就被抓成一条记录，白走一次 LLM。
# 必须 fullmatch，否则会误伤 "小爱同学打开客厅灯"（日志里真实存在）。
_WAKE_FRAGMENT_RE = re.compile(r"^[小晓][爱艾](同学?)?$")


def _is_wake_fragment(text: str) -> bool:
    """判断是否为纯唤醒词残片（去标点后精确匹配）。"""
    cleaned = re.sub(r"[\s。！？!?，,、~～]+", "", text or "")
    return bool(_WAKE_FRAGMENT_RE.fullmatch(cleaned))


async def _xiaoi_already_handled(query: str, answer: str) -> bool:
    """判断小爱本机是否已经处理了这条指令。
    如果小爱回复了非失败类内容，说明它已原生处理，桥接器跳过。
    """
    if not answer:
        return False  # 没有回复 → 桥接器来处理
    # 如果回复包含失败关键词 → 小爱没处理成功
    for kw in _FAILURE_RESPONSES:
        if kw in answer:
            return False
    # 小爱给出了有意义回复 → 已原生处理
    return True


# ──────────────── AI 会话上下文（多轮承接 + 澄清待答） ────────────────

_HISTORY_TTL = 300.0   # 超过这个时间的轮次不再注入 prompt
_HISTORY_MAX = 8       # 内存里最多保留几轮


class ConversationStore:
    """进程内的会话状态：最近几轮对话、最近操作的设备、待澄清的问题。

    bridge_loop 是单个 asyncio 任务，但 /api/test/rule 是并发 handler，
    两边都会读写这里。asyncio 单线程下字段读写本身是原子的，只有
    "读 pending → 判定 → 清除"这种跨 await 的复合操作才需要锁。
    """

    def __init__(self):
        self._lock = asyncio.Lock()
        self._history: list[dict] = []          # 新 → 旧
        self._pending: dict | None = None
        self._last_entity: str = ""
        self._last_name: str = ""
        self._clarify_guard: tuple | None = None  # 防止同一个问题反复追问
        self._clarify_guard_ts: float = 0.0

    # ── 待澄清问题 ──
    async def set_pending(self, pending: dict) -> None:
        async with self._lock:
            self._pending = pending
            self._clarify_guard = (pending.get("original_query"),
                                   tuple(pending.get("candidates", [])))
            self._clarify_guard_ts = time.time()

    async def claim_pending(self, ttl: float) -> dict | None:
        """读取并立即清除（原子操作），已过期则返回 None。"""
        async with self._lock:
            p, self._pending = self._pending, None
        if p and (time.time() - p.get("created_at", 0)) > ttl:
            return None
        return p

    async def clear_pending(self) -> None:
        async with self._lock:
            self._pending = None

    def pending_public(self) -> dict | None:
        """给 /api/status 看的只读快照"""
        p = self._pending
        if not p:
            return None
        return {
            "question": p.get("question", ""),
            "candidates": list(p.get("candidates", [])),
            "age": round(time.time() - p.get("created_at", 0), 1),
        }

    def is_repeat_clarify(self, query: str, candidates: list) -> bool:
        """同一个问题、同一批候选，20 秒内不再追问，避免陷入循环。"""
        key = (query, tuple(candidates))
        return (self._clarify_guard == key
                and (time.time() - self._clarify_guard_ts) < 20)

    # ── 对话历史 ──
    async def record_turn(self, query: str, actions: list[dict],
                          results: list[dict], devices: list[dict]) -> None:
        reply = next((r.get("reply") for r in results if r.get("reply")), "")
        entities = [a.get("entity_id") for a in actions if a.get("entity_id")]
        name_by_id = {d["entity_id"]: d.get("name", "") for d in devices}
        async with self._lock:
            self._history.insert(0, {
                "ts": time.time(),
                "query": query,
                "reply": reply,
                "entities": entities,
            })
            del self._history[_HISTORY_MAX:]
            self._last_entity = entities[0] if entities else ""
            self._last_name = name_by_id.get(self._last_entity, "")

    def snapshot(self, turns: int) -> dict | None:
        """构建给 prompt 用的只读快照，顺带丢弃过期轮次。"""
        now = time.time()
        fresh = [h for h in self._history if now - h["ts"] <= _HISTORY_TTL]
        if len(fresh) != len(self._history):
            self._history = fresh
        turns = max(0, min(int(turns or 0), _HISTORY_MAX))
        if not turns and not self._last_entity:
            return None
        return {
            "turns": [dict(h) for h in fresh[:turns]],
            "last_entity": self._last_entity,
            "last_name": self._last_name,
        }


_conversation = ConversationStore()


def _safe_question(raw: str) -> str:
    """澄清问题会被 TTS 直接念出来，必须保证是一句短问句，不能把 JSON 念出来。"""
    q = (raw or "").strip()
    if not q or len(q) > 60 or not q.endswith(("？", "?")):
        return "您指的是哪一个设备？"
    return q


# ──────────────── 多步动作解析 ────────────────
async def _parse_and_resolve_actions(query: str, parser: IntentParser, cfg: dict,
                                     device_id: str = "",
                                     diag: dict | None = None) -> list[dict]:
    """解析指令，返回动作列表（正则 → AI）。

    device_id 为空表示无状态调用（网页测试页），不读写会话上下文。
    diag 是可选出参，回报 ai_used / clarify / ai_none 等诊断信息。
    返回空列表时，调用方应参考 diag 判断是"非设备指令"还是"没解析出来"。
    """
    d = diag if diag is not None else {}

    # 先试正则
    action = parser.parse(query)
    if action:
        d["ai_used"] = False
        return [action]

    if not (cfg.get("ai_mode") and cfg.get("openai", {}).get("api_key")):
        d["ai_used"] = False
        return []

    ctx = None
    if device_id and cfg.get("ai_context_enabled", True):
        ctx = _conversation.snapshot(cfg.get("ai_context_turns", 4))

    ai_result = await ai_parse_command(query, cfg=cfg, ctx=ctx, diag=d)
    d["ai_used"] = True
    if not ai_result:
        return []

    # 缺关键信息 → 反问澄清
    clarify = ai_result.get("clarify")
    if isinstance(clarify, dict):
        cands = clarify.get("candidates") or []
        if (len(cands) >= 2
                and cfg.get("ai_clarify_enabled", True)
                and not _conversation.is_repeat_clarify(query, cands)):
            d["clarify"] = {
                "question": _safe_question(clarify.get("question")),
                "candidates": list(cands),
                "original_query": query,
            }
            log.info("❓ 需要澄清: %s → 候选 %s", query, cands)
        else:
            d["clarify_rejected"] = True
        return []

    # 多步
    if isinstance(ai_result.get("actions"), list):
        actions = ai_result["actions"]
        log.info("🤖 AI 多步解析: %s → %d 个动作", query, len(actions))
        d["source"] = "ai"
        return actions

    # 单步
    if "domain" in ai_result and "service" in ai_result:
        log.info("🤖 AI 单步解析: %s → %s/%s", query,
                 ai_result.get("domain"), ai_result.get("service"))
        d["source"] = "ai"
        return [ai_result]

    # 明确判定为非设备指令 / 没匹配上
    d["ai_none"] = True
    d["none_reason"] = ai_result.get("reason", "unmatched")
    return []


_AI_DOMAIN_ACTIONS: dict[str, list[str]] = {
    "light": ["turn_on 打开", "turn_off 关闭", "toggle 切换（参数 brightness_pct 亮度%）"],
    "switch": ["turn_on 打开", "turn_off 关闭", "toggle 切换"],
    "climate": ["turn_on 打开", "turn_off 关闭", "set_temperature 设置温度(temperature)",
                "set_hvac_mode 设置模式(hvac_mode: cool/heat/dry/fan_only/auto)",
                "set_fan_mode 设置风速(fan_mode: low/medium/high/auto)",
                "set_swing_mode 设置扫风/风向(swing_mode: on/off/vertical/horizontal)",
                "set_humidity 设置湿度(humidity)"],
    "scene": ["turn_on 激活"],
    "media_player": ["turn_on 打开", "turn_off 关闭", "media_play 播放", "media_pause 暂停",
                     "media_next_track 下一首", "media_previous_track 上一首",
                     "volume_set 设置音量(volume_level 0~1)", "volume_mute 静音(is_volume_muted true/false)"],
    "script": ["turn_on 执行"],
    "automation": ["turn_on 启用", "turn_off 禁用"],
    "input_boolean": ["turn_on 打开", "turn_off 关闭", "toggle 切换"],
    "fan": ["turn_on 打开", "turn_off 关闭", "toggle 切换",
            "set_percentage 设置风量(percentage 0~100)",
            "oscillate 摇头(oscillating true/false)",
            "set_preset_mode 设置模式(preset_mode)"],
    "cover": ["open_cover 打开", "close_cover 关闭", "stop_cover 停止",
              "set_cover_position 调到指定位置(position 0~100)"],
    "lock": ["lock 锁定", "unlock 解锁"],
    "vacuum": ["start 开始清扫", "stop 停止", "pause 暂停", "return_to_base 回充"],
    "button": ["press 按下"],
    "humidifier": ["turn_on 打开", "turn_off 关闭", "toggle 切换",
                   "set_humidity 设置湿度(humidity 0~100)"],
    "water_heater": ["turn_on 打开", "turn_off 关闭", "set_temperature 设置温度(temperature)",
                     "set_operation_mode 设置模式(operation_mode)"],
    "valve": ["open_valve 打开", "close_valve 关闭", "stop_valve 停止",
              "set_valve_position 调到指定位置(position 0~100)"],
    "siren": ["turn_on 打开", "turn_off 关闭", "toggle 切换"],
    "select": ["select_option 选择选项(option)"],
    "input_select": ["select_option 选择选项(option)"],
    "number": ["set_value 设置数值(value)"],
    "input_number": ["set_value 设置数值(value)"],
    "input_button": ["press 按下"],
}


def _build_ai_prompt(query: str, devices: list[dict], aliases: dict,
                     ctx: dict | None = None) -> tuple[str, str]:
    """构建发给 OpenAI 的 system + user prompt"""
    import json as _json
    device_list = []
    for d in devices:
        domain = d["domain"]
        actions = _AI_DOMAIN_ACTIONS.get(domain, [])
        entry = {
            "name": d["name"],
            "id": d["entity_id"],
            "type": domain,
            "state": d["state"],
            "actions": actions,
        }
        cur = _device_cur(d)
        if cur:
            entry["cur"] = cur
        eid = d["entity_id"]
        if eid in aliases:
            alias_val = aliases[eid]
            if isinstance(alias_val, list):
                entry["alias"] = "、".join(alias_val)
            else:
                entry["alias"] = alias_val
        device_list.append(entry)

    system = (
        "你是 Home Assistant 语音助手。根据用户的自然语言指令，从设备列表中选择最匹配的设备并返回操作指令。\n"
        "规则：\n"
        "1. 优先使用设备的 alias（别名）来匹配用户指令\n"
        "2. 如果用户提到房间名(主卧/客厅/餐厅/次卧/厨房/阳台/书房)，优先匹配名称含该房间的设备\n"
        "3. 单步指令（如\"打开客厅灯\"）返回单条 action，格式见旧格式\n"
        "4. 多步/复杂指令（如\"打开餐厅空调温度设置为二十四度\"=打开空调+设置温度）返回 actions 数组：\n"
        '   {\"actions\":[{\"domain\":\"climate\",\"service\":\"turn_on\",\"entity_id\":\"...\",\"reply\":\"好的，已打开餐厅空调\"},{\"domain\":\"climate\",\"service\":\"set_temperature\",\"entity_id\":\"...\",\"temperature\":24,\"reply\":\"温度已设为24度\"}]}\n'
        "5. reply 只填在最后一个 action 或每个明显需要回复的 action 上，中间的可以不填\n"
        "6. 百分比/档位对应的参数：灯 brightness_pct、风扇 percentage（0~100）、"
        "音箱 volume_level（0~1）、湿度 humidity、窗帘/水阀 position（0~100）。"
        "特殊控制：「摇头/摆头」→ fan.oscillate + oscillating；"
        "「扫风/风向」→ climate.set_swing_mode + swing_mode；"
        "「风速/风量」→ climate.set_fan_mode 或 fan.set_percentage；"
        "「模式」→ climate.set_hvac_mode / water_heater.set_operation_mode / fan.set_preset_mode；"
        "「静音」→ media_player.volume_mute + is_volume_muted\n"
        "7. 如果这不是控制设备的指令（闲聊/问答/天气/百科），返回 {\"action\":\"none\",\"reason\":\"non_device\"}；"
        "如果是设备指令但列表里找不到对应设备，返回 {\"action\":\"none\",\"reason\":\"unmatched\"}\n"
        "8. 只返回 JSON，不要任何其他文字。\n"
        "9. 如果用户指令包含定时/计划/每天/每周/每小时/几点/半/分等时间相关词汇（如\"每天七点半打开热水器\"），"
        "这是定时指令，返回格式增加 type、schedule_time、schedule_days 字段：\n"
        "   {\"type\":\"schedule\",\"entity_id\":\"...\",\"domain\":\"...\",\"service\":\"...\","
        "\"schedule_time\":\"07:30\",\"schedule_days\":\"daily\",\"reply\":\"回复文字\"}\n"
        "   - schedule_time 格式为 HH:MM（24小时制）\n"
        "   - schedule_days: \"daily\"=每天, \"weekdays\"=工作日, \"weekends\"=周末, 或具体星期如 \"mon,wed,fri\"\n"
        "   - 普通即时指令不需要 type 字段\n"
        "10. 如果用户指令包含\"分钟后\"、\"分钟之后\"、\"之后\"、\"秒后\"等延迟词汇（如\"三分钟后关闭餐厅空调\"、\"5分钟后关闭左炉灶\"、\"一分钟之后关闭燃气灶\"），"
        "这是延迟执行指令，在 JSON 中增加 delay_minutes 字段（单位：分钟，可以是小数）。注意：\n"
        "   - 把中文数字(一二三)转换为阿拉伯数字(123)\n"
        "   - delay_minutes 放在 JSON 顶层，与 domain/service/entity_id/reply 同级\n"
        "   示例：{\"domain\":\"climate\",\"service\":\"turn_off\",\"entity_id\":\"climate.211106251060256_climate\","
        "\"delay_minutes\":3,\"reply\":\"好的，3分钟后关闭餐厅空调\"}\n"
        "   - 如果用户说\"秒\"而非分钟，自动换算（如\"30秒后\"→delay_minutes=0.5，\"10秒后\"→delay_minutes=0.17）\n"
        "   - \"一分钟之后\"→delay_minutes=1，\"之后\"等同于\"后\"\n"
        "   - 不要给 delay 指令加上 type 字段，它不属于定时自动化\n"
        "11.【承接上一句】用户的话可能是上一轮的延续：\"它/那个/这个\"指代【最近操作设备】；"
        "\"再暗一点/亮一点/大一点/小声点/冷一点/热一点/调高/调低\"是相对调整，"
        "必须参照该设备 cur 字段里的当前值算出目标绝对值再返回，不要反问：\n"
        "   - 灯的亮度：brightness_pct = 当前 ±20（范围 5~100）；当前是 off 就按 30 打开\n"
        "   - 音量：volume_level = 当前 ±0.1（范围 0.1~1.0）；没有当前值时用 0.3\n"
        "   - 温度：temperature = 当前设定值 ±1；没有当前值时用 26\n"
        "   - 风量：fan.set_percentage 的 percentage = 当前 ±20（范围 10~100）；没有当前值时用 50\n"
        "   - 窗帘/水阀位置：position = 当前 ±20（范围 0~100）\n"
        "12.【缺信息时先推断，推不出才反问】用户没说清是哪个设备时：\n"
        "   - 若【最近操作设备】能合理推断（同房间/同类型）→ 直接返回动作，不要反问\n"
        "   - 若同类候选 ≥2 且完全无法推断 → 返回 {\"clarify\":{\"question\":\"口语化中文问句，≤30字，"
        "把候选的房间或名称说出来\",\"candidates\":[\"entity_id1\",\"entity_id2\"]}}\n"
        "   - candidates 必须逐字来自下面的设备列表，2~5 个，不得编造\n"
        "   - 只有 1 个候选时直接执行，不要反问\n"
        "   示例：{\"clarify\":{\"question\":\"您说的是哪个空调？主卧、餐厅还是次卧？\","
        "\"candidates\":[\"climate.208907226818174_climate\",\"climate.211106251060256_climate\"]}}\n"
        "13.【禁止编造】所有 entity_id 必须逐字来自下面的设备列表，不得推测或拼接。\n"
        "14. 设备条目字段：id=entity_id，name=HA 里的名称，type=设备类型，state=当前状态，"
        "cur=当前可调值（灯的 brightness_pct、空调的 temperature/fan_mode、音箱的 volume_level 等），"
        "alias=用户配置的别名（可信度最高），actions=该类型支持的操作。\n"
        "返回格式（单步旧格式）：{\"entity_id\":\"...\",\"domain\":\"...\",\"service\":\"...\",<额外参数>, \"reply\":\"回复文字\"}\n"
        "返回格式（多步新格式）：{\"actions\":[{\"domain\":\"...\",\"service\":\"...\",\"entity_id\":\"...\",...}, {...}]}"
    )

    ctx_lines = []
    if ctx:
        last_entity = ctx.get("last_entity") or ""
        last_name = ctx.get("last_name") or ""
        if last_entity:
            ctx_lines.append(f"【最近操作设备】{last_name}（{last_entity}）")
        for h in (ctx.get("turns") or []):
            ents = "、".join(h.get("entities") or []) or "-"
            line = f"  用户：“{h.get('query', '')}” → 操作了 {ents}"
            if h.get("reply"):
                line += f"，回复“{h['reply']}”"
            ctx_lines.append(line)

    prefix = ""
    if ctx_lines:
        prefix = "【对话上下文】\n" + "\n".join(ctx_lines) + "\n\n"

    # 用紧凑序列化：indent=2 会让同一份设备清单凭空多出两成体积
    user = (f"{prefix}用户指令: {query}\n\n可用设备:\n"
            f"{_json.dumps(device_list, ensure_ascii=False, separators=(',', ':'))}")
    return system, user


# ──────────────── AI 设备清单 / 请求 / 结果校验 ────────────────

_CONTROLLABLE_DOMAINS = {
    "light", "switch", "climate", "scene", "media_player", "script",
    "automation", "input_boolean", "fan", "cover", "lock", "vacuum", "button",
    # 常见但之前缺失的品类：加湿器、热水器、水阀、警报器、选择器、数值
    "humidifier", "water_heater", "valve", "siren",
    "select", "input_select", "number", "input_number", "input_button",
}

# 对"再暗一点"这类相对指令有用的当前值。只带这些，避免 prompt 体积膨胀。
_CUR_ATTRS: dict[str, tuple[str, ...]] = {
    "light": ("brightness",),
    "climate": ("temperature", "hvac_mode", "current_temperature", "fan_mode",
                "swing_mode", "humidity"),
    "media_player": ("volume_level",),
    "fan": ("percentage", "preset_mode", "oscillating"),
    "cover": ("current_position",),
    "humidifier": ("humidity",),
    "water_heater": ("temperature", "operation_mode"),
    "valve": ("current_position",),
}

# 首轮精简清单：这些类型永远保留
_TIER1_DOMAINS = {"light", "climate", "scene", "script", "fan", "cover",
                  "lock", "vacuum", "media_player", "input_boolean",
                  "humidifier", "water_heater", "valve", "siren"}
# 这些类型数量巨大又不常被点名（switch 133 / button 60 / automation 10），
# 只在被关键词或别名命中时才带上；漏掉时靠"全量重试"兜底。
_TIER2_DOMAINS = {"switch", "button", "automation", "select", "input_select",
                  "number", "input_number", "input_button"}
_DEVICE_CAP = 60
_EXTRA_TOKENS = ("空调", "热水器", "洗衣机", "干衣机", "洗碗机", "窗帘", "电脑")

_devices_cache: dict = {"key": None, "ts": 0.0, "devices": None}
_DEVICES_CACHE_TTL = 5.0


def _device_cur(d: dict) -> dict:
    """挑出该设备当前可调值，供模型计算相对调整。"""
    attrs = d.get("attrs") or {}
    out: dict = {}
    for key in _CUR_ATTRS.get(d["domain"], ()):
        val = attrs.get(key)
        if val is None:
            continue
        if key == "brightness":
            try:
                out["brightness_pct"] = round(float(val) / 255 * 100)
            except (TypeError, ValueError):
                continue
        elif key == "volume_level":
            try:
                out[key] = round(float(val), 2)
            except (TypeError, ValueError):
                continue
        else:
            out[key] = val
    return out


def _alias_text(val: Any) -> str:
    if isinstance(val, list):
        return "、".join(str(v) for v in val)
    return str(val or "")


async def _fetch_ha_devices(cfg: dict) -> list[dict] | None:
    """拉取 HA 全部状态并过滤出可控设备。5 秒 TTL 缓存 + 复用长连接会话。"""
    ha_cfg = cfg.get("homeassistant", {})
    base = (ha_cfg.get("url") or "").rstrip("/")
    token = ha_cfg.get("token") or ""
    if not base or not token:
        return None

    cache_key = (base, token)
    now = time.time()
    if (_devices_cache["key"] == cache_key
            and now - _devices_cache["ts"] < _DEVICES_CACHE_TTL
            and _devices_cache["devices"] is not None):
        return _devices_cache["devices"]

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    s = _get_http_session()
    try:
        async with s.get(f"{base}/api/states", headers=headers,
                         timeout=aiohttp.ClientTimeout(total=8)) as r:
            if r.status != 200:
                log.warning("拉取 HA 设备失败: HTTP %s", r.status)
                return None
            all_states = await r.json()
    except Exception as e:
        log.warning("拉取 HA 设备异常: %s", e)
        return None
    if not isinstance(all_states, list):
        return None

    devices = []
    for st in all_states:
        if not isinstance(st, dict):
            continue
        eid = st.get("entity_id", "")
        domain = eid.split(".")[0] if "." in eid else ""
        if domain not in _CONTROLLABLE_DOMAINS:
            continue
        attrs = st.get("attributes", {}) or {}
        devices.append({
            "name": attrs.get("friendly_name", eid), "entity_id": eid, "domain": domain,
            "state": st.get("state", ""), "attrs": attrs,
        })
    _devices_cache.update(key=cache_key, ts=now, devices=devices)
    return devices




def _norm_name(name: str) -> str:
    return re.sub(r"\s+", " ", name or "").strip()


def _query_tokens(query: str) -> set[str]:
    """查询串的 2-gram + 整串 + 少量高频设备名词"""
    q = re.sub(r"\s+", "", query or "")
    tokens = {q} if q else set()
    for i in range(len(q) - 1):
        tokens.add(q[i:i + 2])
    for extra in _EXTRA_TOKENS:
        if extra in q:
            tokens.add(extra)
    return {t for t in tokens if t}


def _dedupe_shadow_entities(devices: list[dict]) -> list[dict]:
    """同一台空调会同时暴露 _climate 和 _thermostat 两个实体，名字几乎一样，
    模型容易二选一选错（"打开空调"实测有 8 个候选）。同设备前缀下优先保留 _climate。"""
    groups: dict[str, list[dict]] = {}
    for d in devices:
        if d["domain"] == "climate":
            groups.setdefault(d["entity_id"].split("_", 1)[0], []).append(d)
    drop: set[str] = set()
    for group in groups.values():
        if len(group) < 2:
            continue
        if any(d["entity_id"].endswith("_climate") for d in group):
            drop.update(d["entity_id"] for d in group
                        if not d["entity_id"].endswith("_climate"))
    if drop:
        log.debug("去重影子实体: %s", sorted(drop))
    return [d for d in devices if d["entity_id"] not in drop]


def _select_devices_for_prompt(query: str, devices: list[dict], aliases: dict,
                               last_entity: str = "") -> list[dict]:
    """首轮用的精简设备清单。体积从 ~22K tokens 降到 ~3K，显著提升小模型的指令遵循。"""
    tokens = _query_tokens(query)
    alias_ids = set(aliases.keys())
    picked = []
    for d in _dedupe_shadow_entities(devices):
        eid = d["entity_id"]
        if (d["domain"] in _TIER1_DOMAINS or eid in alias_ids or eid == last_entity):
            picked.append(d)
            continue
        if d["domain"] in _TIER2_DOMAINS:
            hay = _norm_name(d.get("name", "")) + " " + _norm_name(_alias_text(aliases.get(eid)))
            if any(t in hay for t in tokens):
                picked.append(d)
    if len(picked) > _DEVICE_CAP:
        picked = picked[:_DEVICE_CAP]
    return picked


def _validate_entity(eid: str, valid_ids: set[str], devices: list[dict],
                     aliases: dict) -> str | None:
    """把模型给的 entity_id 校正到真实存在的实体上；幻觉则返回 None。

    这里刻意**不做模糊匹配**：这个家里的设备 ID 高度相似
    （30 个"苏米智能筒射灯Mesh2.0"只差几位数字），近似匹配会把幻觉 ID
    静默改到隔壁房间的另一盏灯上——控制错设备比不执行更糟。
    """
    if not eid:
        return None
    if eid in valid_ids:
        return eid
    # 大小写差异（安全）
    lowered = {v.lower(): v for v in valid_ids}
    if eid.lower() in lowered:
        return lowered[eid.lower()]
    # 别名反向匹配
    for real, val in aliases.items():
        vals = val if isinstance(val, list) else [val]
        if eid in vals:
            return real
    # 名称精确匹配用户给的名字（唯一命中才算）
    hits = [d["entity_id"] for d in devices
            if _norm_name(d.get("name", "")) == _norm_name(eid)]
    if len(hits) == 1:
        return hits[0]
    return None


def _validate_actions(actions: list[dict], valid_ids: set[str],
                      devices: list[dict], aliases: dict) -> list[dict]:
    """剔除/校正动作里的幻觉 entity_id、非法 service，并让 domain 与前缀一致。"""
    out = []
    for a in actions:
        if not isinstance(a, dict):
            continue
        service = a.get("service")
        if not isinstance(service, str) or not re.fullmatch(r"[a-z0-9_]+", service):
            log.warning("⚠ 丢弃缺少合法 service 的 AI 动作: %s", a)
            continue
        fixed = _validate_entity(a.get("entity_id", ""), valid_ids, devices, aliases)
        if not fixed:
            log.warning("⚠ 丢弃幻觉 entity_id: %s（动作 %s/%s）",
                        a.get("entity_id"), a.get("domain") or "?", a.get("service") or "?")
            continue
        a = dict(a)
        a["entity_id"] = fixed
        real_domain = fixed.split(".")[0]
        if a.get("domain") != real_domain:
            if a.get("domain"):
                log.info("🔧 修正 domain: %s → %s", a["domain"], real_domain)
            a["domain"] = real_domain
        out.append(a)
    return out




def _parse_ai_json(content: str) -> dict | None:
    """从模型输出里抠出 JSON 对象（容忍 markdown 包裹与前后缀文字）"""
    text = content.strip()
    if "```" in text:
        parts = text.split("```")
        if len(parts) > 1:
            text = parts[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text, start)
        return obj
    except (json.JSONDecodeError, ValueError):
        pass
    end = text.rfind("}")
    if end > start:
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return None
    return None


def _ai_is_none(result: Any) -> bool:
    """模型这次没给出可执行结果（既不是动作，也不是澄清请求）"""
    if not isinstance(result, dict):
        return True
    if isinstance(result.get("clarify"), dict):
        return False
    if isinstance(result.get("actions"), list) and result["actions"]:
        return False
    return not (result.get("domain") and result.get("service"))


_JSON_MODE_HOSTS = ("api.openai.com", "api.deepseek.com", "api.siliconflow.cn")


async def _ai_chat(cfg: dict, system_prompt: str, user_prompt: str,
                   max_tokens: int = 800, timeout: float = 15.0) -> str | None:
    """调用 OpenAI 兼容的 /chat/completions，复用长连接会话；真正失败返回 None。"""
    oai_cfg = cfg.get("openai", {})
    api_key = oai_cfg.get("api_key", "")
    api_base = (oai_cfg.get("api_base") or "https://api.openai.com").rstrip("/")
    model = oai_cfg.get("model", "gpt-4o-mini")
    url = _chat_completions_url(api_base)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    use_json_mode = any(h in api_base for h in _JSON_MODE_HOSTS)
    s = _get_http_session()

    for attempt in (0, 1):
        body = dict(payload)
        if use_json_mode and attempt == 0:
            body["response_format"] = {"type": "json_object"}
        try:
            async with s.post(url, json=body, headers=headers,
                              timeout=aiohttp.ClientTimeout(total=timeout)) as r:
                if r.status == 400 and use_json_mode and attempt == 0:
                    log.info("AI 不支持 response_format，降级重试")
                    continue
                if r.status != 200:
                    text = await r.text()
                    log.warning("AI API 返回 %s: %s", r.status, text[:300])
                    return None
                try:
                    data = await r.json(content_type=None)
                except Exception:
                    log.warning("AI 返回非 JSON 响应")
                    return None
        except Exception as e:
            log.warning("AI 请求异常: %s", e)
            return None

        if not isinstance(data, dict) or not data.get("choices"):
            log.warning("AI 返回无 choices: %s", list(data.keys()) if isinstance(data, dict) else type(data).__name__)
            return None
        msg = data["choices"][0].get("message", {}) or {}
        content = (msg.get("content") or msg.get("reasoning_content") or "").strip()
        if not content:
            log.warning("AI 返回空内容, msg keys: %s", list(msg.keys()))
            return None
        log.info("AI raw content: %s", content[:200])
        return content
    return None




async def ai_parse_command(query: str, cfg: dict | None = None,
                           ctx: dict | None = None,
                           diag: dict | None = None) -> dict | None:
    """用 LLM 解析用户指令。

    返回：
      - 动作 / 多步 actions / {"clarify": {...}} → 可用的解析结果
      - {"action": "none", "reason": ...}        → 模型明确判定"不是设备指令"或"没匹配上"
      - None                                     → 真正的失败（未配置 / 网络 / API 错误）
    区分后两者是兜底策略的前提：只有"明确判定"才该触发兜底播报。
    """
    cfg = cfg or load_config()
    if not cfg.get("openai", {}).get("api_key"):
        return None
    if not cfg.get("homeassistant", {}).get("token"):
        return None

    devices = await _fetch_ha_devices(cfg)
    if devices is None:
        return None

    aliases = cfg.get("device_aliases", {})
    valid_ids = {d["entity_id"] for d in devices}

    # 首轮用精简清单提准确率；没命中就退回全量，保证不丢能力
    attempts = [devices]
    if cfg.get("ai_device_filter", True):
        slim = _select_devices_for_prompt(query, devices, aliases,
                                          (ctx or {}).get("last_entity", ""))
        if len(slim) < len(devices):
            attempts = [slim, devices]

    result: dict | None = None
    for idx, devs in enumerate(attempts):
        system_prompt, user_prompt = _build_ai_prompt(query, devs, aliases, ctx)
        if diag is not None:
            diag["prompt_chars"] = len(user_prompt)
            diag["prompt_devices"] = len(devs)
        content = await _ai_chat(cfg, system_prompt, user_prompt)
        if content is None:
            return None
        parsed = _parse_ai_json(content)
        if parsed is None:
            log.warning("AI 输出无法解析为 JSON: %s", content[:200])
            return None
        result = parsed
        if not _ai_is_none(parsed):
            break
        # 模型说"这根本不是设备指令"时，给它更多设备也不会改变结论，
        # 直接省下这次全量重试（闲聊类指令不必付 22K token 的代价）
        if parsed.get("reason") == "non_device":
            break
        if idx == 0 and len(attempts) > 1:
            log.info("🔎 精简清单（%d 台）未命中，改用全量（%d 台）重试",
                     len(devs), len(devices))
    assert result is not None

    if _ai_is_none(result):
        return {"action": "none", "reason": result.get("reason", "unmatched")}

    # 澄清：候选必须落在真实设备列表里，否则宁可当没解析出来
    clarify = result.get("clarify")
    if isinstance(clarify, dict):
        cands = [c for c in (clarify.get("candidates") or []) if c in valid_ids]
        dropped = len(clarify.get("candidates") or []) - len(cands)
        if dropped:
            log.warning("⚠ 澄清候选剔除 %d 个幻觉 entity_id", dropped)
        return {"clarify": {"question": clarify.get("question", ""),
                            "candidates": cands}}

    # 动作：校正 entity_id / domain
    if isinstance(result.get("actions"), list):
        return {"actions": _validate_actions(result["actions"], valid_ids, devices, aliases)}
    valid = _validate_actions([result], valid_ids, devices, aliases)
    if not valid:
        return {"action": "none", "reason": "hallucinated"}
    return valid[0]


# ──────────────── 动作执行（主循环与测试页共用） ────────────────

# 这些键是桥接器的元数据，绝不能当成 HA 服务参数发出去
# （例如 reply 漏进去会让 HA 返回 400）
_META_KEYS = {"domain", "service", "reply", "delay_minutes", "type",
              "schedule_time", "schedule_days", "action", "clarify", "reason"}


async def _wait_until_silent(na, device_id: str, timeout: float = 8.0) -> bool:
    """等小爱把当前这句说完。player_get_status 里 status==3 空闲、1 正在播。

    没这一步的话，桥接器的播报会和"小爱自己的回答"撞车——实测撞车时
    remote/ubus 会被阻塞好几秒，然后语音被丢掉（用户什么也听不到）。
    查状态失败时不阻塞，直接放行。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            resp = await na.player_get_status(device_id)
            info = ((resp or {}).get("data") or {}).get("info") or ""
            status = json.loads(info).get("status") if info else None
            if status != 1:
                return True
        except Exception:
            return True
        await asyncio.sleep(0.6)
    log.warning("等待小爱静音超时（%.0fs），仍继续播报", timeout)
    return False


# 最近一次"用户要求放音乐"的时间。
# player_play 恢复的是"上一次播放过的媒体"，而音箱接口分不清"小爱在说话"和"音乐在放"，
# 所以没放歌时盲目恢复会突然放起歌来。用这个时间戳当闸门：只有刚点过音乐才允许恢复。
_music_requested_ts: float = 0.0
_MUSIC_HINT_WINDOW = 3 * 3600.0        # 3 小时内点过音乐就认为可能在放
_MUSIC_HINT_KW = ("音乐", "歌曲", "首歌", "歌单", "下一首", "上一首", "播放本地", "单曲")


def _looks_like_music(text: str) -> bool:
    return any(k in (text or "") for k in _MUSIC_HINT_KW)


def _mark_music_requested() -> None:
    global _music_requested_ts
    _music_requested_ts = time.time()


def _resume_allowed() -> bool:
    """是否允许播报结束后恢复播放。只认"用户确实点过音乐"，宁可少恢复也不误放。"""
    return (time.time() - _music_requested_ts) < _MUSIC_HINT_WINDOW


async def _playback_status(na, device_id: str):
    """当前播放状态：1=在播、3=空闲、2=已停。取不到返回 None。"""
    try:
        resp = await na.player_get_status(device_id)
        info = ((resp or {}).get("data") or {}).get("info") or ""
        return json.loads(info).get("status") if info else None
    except Exception:
        return None


async def _resume_after_speaking(na, device_id: str, budget: float = 20.0) -> None:
    """等桥接器的播报说完，把之前被打断的内容恢复播放。

    音箱的接口分不清"小爱的回答"和"你放的音乐"，所以打断音乐是不可避免的；
    这里在播报结束后调 player_play 把它接回去，代价只是短暂停顿而不是中断整首歌。
    """
    deadline = time.time() + budget
    # 1) 先等我们这条真正开始播（最多 3 秒；没等到就说明被吞了，不必恢复）
    t0 = time.time()
    started = False
    while time.time() - t0 < 3:
        if await _playback_status(na, device_id) == 1:
            started = True
            break
        await asyncio.sleep(0.4)
    if not started:
        log.info("↩ 播报似乎没生效，跳过恢复播放")
        return
    # 2) 再等它播完
    while time.time() < deadline:
        await asyncio.sleep(0.6)
        if await _playback_status(na, device_id) != 1:
            break
    try:
        await na.player_play(device_id)
        log.info("▶ 已恢复被打断的播放")
    except Exception as e:
        log.warning("恢复播放失败: %s", e)


async def _stop_playback(na, device_id: str) -> bool:
    """打断当前正在播的内容（只在真的在播时才动手）。返回是否真的打断了什么。

    澄清场景下小爱总会先说一句"没有发现可以操作的空调…"，等它说完要 5-6 秒；
    直接打断可以让反问基本立刻响起。

    ⚠ 实测这个 stop **连正在播放的音乐一起停**（音箱接口分不清"小爱在说话"
    和"音乐在放"，player_get_status 只返回 status/volume/loop_type）。
    所以调用方拿到 True 后要负责用 _resume_after_speaking 接回去，
    否则用户放歌时喊一句指令，歌就断了。
    """
    try:
        resp = await na.player_get_status(device_id)
        info = ((resp or {}).get("data") or {}).get("info") or ""
        status = json.loads(info).get("status") if info else None
        if status != 1:
            return False                    # 没在播，不需要打断
        await na.player_stop(device_id)
        await asyncio.sleep(0.2)            # 给音箱一点反应时间
        log.info("⏹ 已打断小爱当前播报，改播桥接器的内容")
        return True
    except Exception as e:
        log.warning("打断播报失败（忽略，继续播报）: %s", e)
        return False


async def _speak(na, device_id: str, text: str, *,
                 wait_silent: bool = False, interrupt: bool = False) -> bool:
    """播报文字并**检查小米返回的业务码**。

    miservice 的 ubus_request 不看业务码，HTTP 200 但语音被丢掉是可能的，
    所以这里必须自己判 code，失败重试一次并留下日志——否则出问题完全无从查起。

    interrupt=True 先打断小爱当前播报（快，但可能误停音乐）；
    wait_silent=True 则等它说完（慢，约 5-8 秒，但绝对安全）。
    """
    if not text:
        return False
    stopped_something = False
    if interrupt:
        stopped_something = await _stop_playback(na, device_id)
        if stopped_something and not _resume_allowed():
            # 近期没点过音乐 → 打断的多半就是小爱自己的那句回答，
            # 不能恢复（player_play 会把上一次的媒体放出来，用户会莫名其妙听到歌）
            stopped_something = False
    elif wait_silent:
        await _wait_until_silent(na, device_id)
    for attempt in (1, 2):
        try:
            resp = await na.text_to_speech(device_id, text)
            code = (resp or {}).get("code")
            dcode = ((resp or {}).get("data") or {}).get("code")
            if code == 0 and dcode in (0, None):
                log.info("🎙️ TTS 播报: %s", text)
                if stopped_something:
                    # 打断时可能误停了你正在放的内容，播完接回去
                    asyncio.create_task(_resume_after_speaking(na, device_id))
                return True
            log.warning("TTS 返回异常(第%d次): code=%s data.code=%s resp=%s",
                        attempt, code, dcode, str(resp)[:200])
        except Exception as e:
            log.warning("TTS 请求异常(第%d次): %s", attempt, e)
        if attempt == 1:
            await asyncio.sleep(1.2)
    log.error("⚠ TTS 播报失败（重试后仍不成）: %s", text)
    if stopped_something:
        asyncio.create_task(_resume_after_speaking(na, device_id))
    return False


def _interrupt_enabled(cfg: dict) -> bool:
    """接管指令时是否先打断小爱的原生回答（配置项，默认开）。"""
    return bool(cfg.get("interrupt_native_reply", True))


async def _execute_actions(actions: list[dict], ha: "HAClient", na, session,
                           device_id: str = "", tts_reply: bool = False,
                           delayed_runner=None,
                           interrupt_reply: bool = False) -> list[dict]:
    """执行一组动作并返回每个动作的结果，不修改入参。"""
    runner = delayed_runner or _delayed_call
    results = []
    stopped_before_speak = False
    spoke_once = False

    async def _maybe_interrupt():
        nonlocal stopped_before_speak
        if stopped_before_speak:
            return True
        stopped_before_speak = await _stop_playback(na, device_id)
        if stopped_before_speak and not _resume_allowed():
            stopped_before_speak = False
        return stopped_before_speak

    for idx, action in enumerate(actions):
        if not isinstance(action, dict):
            results.append({"domain": "", "service": "", "ok": False,
                            "reply": "", "kind": "invalid"})
            continue
        domain = str(action.get("domain", "") or "")
        service = str(action.get("service", "") or "")
        reply = action.get("reply", "好的")
        delay = action.get("delay_minutes")
        schedule_type = action.get("type")
        schedule_time = action.get("schedule_time")
        schedule_days = action.get("schedule_days")
        payload = {k: v for k, v in action.items() if k not in _META_KEYS}

        if not re.fullmatch(r"[a-z0-9_]+", domain) or not re.fullmatch(r"[a-z0-9_]+", service):
            log.error("非法的 domain/service，拒绝执行: %r/%r", domain, service)
            results.append({"domain": domain, "service": service, "ok": False,
                            "reply": reply, "kind": "invalid"})
            continue

        if schedule_type == "schedule" and schedule_time:
            automation_id, ok = await _create_ha_automation(
                ha, domain, service, payload, schedule_time, schedule_days, session)
            kind = "schedule"
            reply = (f"好的，已创建定时任务：{schedule_time} {schedule_days or '每天'} {reply}"
                     if ok else "抱歉，创建定时任务失败了")
            if ok:
                log.info("🕐 已创建自动化 %s", automation_id)
        elif delay:
            try:
                delay_sec = float(delay) * 60
            except (ValueError, TypeError):
                delay_sec = 0
            if not math.isfinite(delay_sec) or delay_sec <= 0 or delay_sec > 86400:
                log.warning("非法延时参数 %s（换算后 %s 秒），已忽略", delay, delay_sec)
                results.append({"domain": domain, "service": service, "ok": False,
                                "reply": reply, "kind": "delay"})
                continue
            kind = "delay"
            log.info("⏰ 定时任务: 将在 %s 分钟后执行 %s/%s", delay, domain, service)
            # 任务托管强引用，防 GC 提前回收；_delayed_call 到点自建会话执行
            _spawn_task(runner(ha, domain, service, payload, delay_sec, session),
                        name="delayed-ha-call")
            ok = True
        else:
            kind = "now"
            ok = await ha.call_service(domain, service, payload, session)

        if na is not None and reply and tts_reply:
            tts = reply
            if kind == "now":
                if not ok:
                    tts = f"抱歉，第{idx+1}步操作失败了"
                elif idx < len(actions) - 1:
                    tts += "，继续执行下一步"
            if interrupt_reply and not spoke_once:
                await _maybe_interrupt()
            await _speak(na, device_id, tts)
            spoke_once = True
        results.append({"domain": domain, "service": service, "ok": ok,
                        "reply": reply, "kind": kind})
    if stopped_before_speak:
        _spawn_task(_resume_after_speaking(na, device_id), name="resume-xiaoai")
    return results




def _cached_devices() -> list[dict]:
    """取最近一次拉取的设备快照，不触发网络请求（用于记录设备友好名）。"""
    return _devices_cache.get("devices") or []


_CANCEL_WORDS = {"算了", "不用了", "不弄了", "取消", "没事", "别管了", "不要了", "不用"}


def _is_cancel(text: str) -> bool:
    """用户在回答澄清问题时改主意了"""
    cleaned = re.sub(r"[\s。！？!?，,、~～]+", "", text or "")
    return cleaned in _CANCEL_WORDS


async def _resolve_clarification(pending: dict, query: str,
                                 cfg: dict) -> tuple[list[dict], dict]:
    """把用户对澄清问题的回答解析成动作，entity_id 必须落在候选范围内。"""
    devices = await _fetch_ha_devices(cfg)
    if devices is None:
        return [], {}
    valid_ids = {d["entity_id"] for d in devices}
    cands = [c for c in pending.get("candidates", []) if c in valid_ids]
    if not cands:
        log.warning("⚠ 澄清候选设备已不存在，放弃本次澄清")
        return [], {}

    by_id = {d["entity_id"]: d for d in devices}
    lines = [f"- {by_id[c].get('name', '')}（{c}）" for c in cands]
    system = (
        "用户刚才的指令信息不足，你问了他一个问题。现在他给出了回答，"
        "请判断他选的是哪个设备并给出操作。\n"
        "只返回 JSON：{\"entity_id\":\"...\",\"domain\":\"...\",\"service\":\"...\","
        "\"reply\":\"回复文字\"}\n"
        f"entity_id 必须从这个列表里逐字选择：{cands}\n"
        "如果用户的回答和这些候选都无关（例如他改说了别的指令），返回 {\"action\":\"none\"}\n"
        "只返回 JSON，不要任何其他文字。"
    )
    user = (f"原始指令：{pending.get('original_query', '')}\n"
            f"已问过的问题：{pending.get('question', '')}\n"
            "候选设备：\n" + "\n".join(lines) +
            f"\n\n用户的回答：{query}")

    content = await _ai_chat(cfg, system, user, max_tokens=300, timeout=12)
    if not content:
        return [], {}
    parsed = _parse_ai_json(content)
    if not parsed or _ai_is_none(parsed):
        return [], {}
    actions = parsed["actions"] if isinstance(parsed.get("actions"), list) else [parsed]
    # 只接受候选范围内的实体，越界视为解析失败
    actions = _validate_actions(actions, set(cands), devices, cfg.get("device_aliases", {}))
    if not actions:
        return [], {}
    log.info("✅ 澄清解析: %s → %s", query, [a.get("entity_id") for a in actions])
    return actions, {}


async def _ai_generate_reply(query: str, cfg: dict) -> str | None:
    """闲聊兜底：让模型生成一句可直接念出来的短回复。"""
    system = ("你是一个家庭语音助手。用一句不超过 40 字的中文口语回答用户，"
              "直接给答案，不要客套话，不要 markdown，不要引号。")
    return await _ai_chat(cfg, system, query, max_tokens=120, timeout=10)


async def _handle_ai_fallback(query: str, cfg: dict, diag: dict, na,
                              device_id: str, mi_cfg: dict) -> None:
    """AI 判定"这不是设备指令"时的兜底行为，由 ai_fallback 配置决定。"""
    if not diag.get("ai_used") or not diag.get("ai_none"):
        return  # 没走到 AI，或不是"明确判定"，都不是兜底的触发条件
    if diag.get("none_reason") != "non_device":
        # 是设备指令但没匹配上：交给小爱，别冒出一句莫名其妙的闲聊
        return

    mode = (cfg.get("ai_fallback") or "native").lower()
    if mode == "native":
        log.info("↩ AI 判定非设备指令，交还小爱原生回答")
        return
    if na is None or not mi_cfg.get("tts_reply", True):
        return

    text = cfg.get("ai_fallback_text") or "抱歉，我没听懂这个指令，请换个说法。"
    if mode == "reply":
        generated = await _ai_generate_reply(query, cfg)
        if generated:
            text = generated
    log.info("📢 兜底播报(%s): %s", mode, text)
    await _speak(na, device_id, text, interrupt=_interrupt_enabled(cfg))


# ──────────────── QR 扫码登录（绕过短信验证） ────────────────

def _known_device_id() -> str:
    """沿用已保存的 deviceId；换新设备会让旧 passToken 被小米作废。"""
    for path in (AUTH_PATH, TOKEN_PATH):
        did = str(_read_json_dict(path).get("deviceId") or "")
        if did:
            return did
    try:
        from http.cookies import SimpleCookie
        sc = SimpleCookie()
        sc.load(load_config().get("xiaomi", {}).get("cookie_text") or "")
        return sc["deviceId"].value if "deviceId" in sc else ""
    except Exception:
        return ""


@app.post("/api/qr/login")
async def qr_login_start():
    """发起 QR 扫码登录，返回二维码链接"""
    global _qr_generation
    # 2026-12-28 按 hanxi/xiaomusic 上游 qrcode_login.py(MiJiaAPI.qr_login) 逐步复刻：
    # Android 护照 UA、16 位 [0-9a-zA-Z_-] deviceId、pass_o 假值、Cookie 头式 serviceLogin、
    # 长轮询用全新会话——票的"出身指纹"与 xiaomusic 的 157 天免死锚点同类，服务端分类看这里。
    try:
        import string, random
        hexrand = lambda n: ''.join(random.choices("0123456789ABCDEF", k=n))
        # 沿用已保存的 deviceId（PR #11 的行为），避免换设备导致旧 passToken 被作废
        device_id = _known_device_id() or ''.join(random.choices(
            "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-", k=16))
        pass_o = ''.join(random.choices("0123456789abcdef", k=16))
        _h40a, _h40b, _h32a, _h32b = hexrand(40), hexrand(40), hexrand(32), hexrand(32)
        ua = (f"Android-15-11.0.701-Xiaomi-23046RP50C-OS2.0.212.0.VMYCNXM-"
              f"{_h40a}-CN-{_h32a}-{_h32b}-SmartHome-MI_APP_STORE-{_h40a}|{_h40b}-{pass_o}-64")
        headers = {
            "User-Agent": ua,
            "Connection": "keep-alive",
            "Accept-Encoding": "gzip",
            "Content-Type": "application/x-www-form-urlencoded",
            "Cookie": (f"deviceId={device_id};pass_o={pass_o};passToken=;userId=;cUserId=;uLocale=zh_CN;"),
        }
        s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        # Step 1: serviceLogin?sid=mijia
        url = "https://account.xiaomi.com/pass/serviceLogin?_json=true&sid=mijia&_locale=zh_CN"
        log.info("QR Step1: %s", url[:80])
        try:
            async with s.get(url, headers=headers) as r:
                raw = await r.read()
        except Exception as e:
            await s.close()
            return {"ok": False, "msg": f"无法连接小米服务器: {e}"}

        # 尝试解析响应（去掉可能的 &&& 前缀）
        text = raw.decode("utf-8", errors="replace")
        try:
            service_data = json.loads(text) if text.startswith("{") else json.loads(text[11:])
        except Exception:
            await s.close()
            return {"ok": False, "msg": f"小米返回异常: {text[:200]}"}

        log.info("QR Step1 resp: code=%s", service_data.get("code"))
        if service_data.get("code") == 0:
            await s.close()
            # 上游语义：code==0 = 现存票仍有效，跟随 location 即完成刷新，无需扫码
            return {"ok": False, "msg": "当前登录票仍然有效，无需重新扫码"}

        location = service_data.get("location", "")
        if not location:
            await s.close()
            return {"ok": False, "msg": "无法获取登录入口"}

        # Step 2: 获取二维码
        from urllib.parse import urlencode, urlparse, parse_qs
        location_data = {k: v[0] for k, v in parse_qs(urlparse(location).query).items()}
        location_data.update({
            "theme": "", "bizDeviceType": "", "_hasLogo": "false",
            "_qrsize": "240", "_dc": str(int(time.time() * 1000)),
        })
        login_url = "https://account.xiaomi.com/longPolling/loginUrl"
        full_url = login_url + "?" + urlencode(location_data)
        try:
            # 上游用无 cookie 的裸请求取二维码信息
            bare_headers = {k: v for k, v in headers.items() if k != "Cookie"}
            async with s.get(full_url, headers=bare_headers) as r:
                raw = await r.read()
        except Exception as e:
            await s.close()
            return {"ok": False, "msg": f"获取二维码网络失败: {e}"}

        text = raw.decode("utf-8", errors="replace")
        try:
            login_data = json.loads(text) if text.startswith("{") else json.loads(text[11:])
        except Exception:
            await s.close()
            return {"ok": False, "msg": f"二维码接口返回异常: {text[:200]}"}

        qr_url = login_data.get("qr", login_data.get("loginUrl", ""))
        lp_url = login_data.get("lp", "")
        if not qr_url or not lp_url:
            await s.close()
            return {"ok": False, "msg": "获取二维码失败: " + str(list(login_data.keys()))}

        png = b""
        img_err = ""
        for attempt in (1, 2):
            try:
                async with s.get(qr_url, headers=bare_headers,
                                 timeout=aiohttp.ClientTimeout(total=10)) as img:
                    ctype = img.headers.get("content-type") or ""
                    if img.status == 200 and "image" in ctype:
                        png = await img.read()
                        if png:
                            break
                    img_err = f"HTTP {img.status} {ctype}".strip()
            except Exception as e:
                img_err = str(e)
                log.warning("QR 图片下载失败(第%s次): %s", attempt, e)
        await s.close()

        if not png:
            # 不回退到浏览器直连小米：手机上通常表现为裂图
            return {"ok": False, "msg": f"二维码图片下载失败（{img_err}），请重试"}

        _qr_generation += 1
        _qr_state.clear()
        _qr_state.update({
            "lp_url": lp_url,
            "device_id": device_id,
            "ua": ua,
            "pass_o": pass_o,
            "png": png,
            "ready": True,
            "gen": _qr_generation,
            "hard_fail": 0,
            "created_at": time.time(), "timeout_sec": int(login_data.get("timeout") or 300),
        })
        log.info("QR 登录二维码已生成 png=%s gen=%s", len(png), _qr_generation)
        return {"ok": True, "qr_url": "/api/qr/image", "msg": "请用米家 App 扫描二维码"}
    except Exception as e:
        log.exception("QR 登录异常: %s", e)
        return {"ok": False, "msg": f"QR 登录失败: {e}"}




@app.get("/api/qr/image")
async def qr_login_image():
    png = _qr_state.get("png") or b""
    if not png:
        from starlette.responses import Response
        return Response(status_code=404, content=b"", media_type="image/png",
                        headers={"Cache-Control": "no-store"})
    from starlette.responses import Response
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/qr/poll")
async def qr_login_poll():
    """轮询扫码结果。并发请求不另开长轮询。"""
    if not _qr_state.get("ready"):
        return {"ok": False, "done": False, "msg": "请先点击扫码登录"}
    if _qr_poll_lock.locked():
        return {"ok": True, "done": False, "msg": "等待扫码中..."}
    async with _qr_poll_lock:
        if not _qr_state.get("ready"):
            return {"ok": True, "done": False, "msg": "等待扫码中..."}
        return await _qr_login_poll_once()


async def _qr_login_poll_once():
    global _login_blocked_until, _login_block_reason
    # 轮询可能持续 25s，期间用户可能重新生成二维码。先快照本次票据与代次，
    # 成功写盘前再核对，避免旧码的 passToken 配上新 deviceId。
    snap = dict(_qr_state)
    gen = snap.get("gen")
    lp_url = snap.get("lp_url", "")
    device_id = snap.get("device_id", "")
    headers = {
        "User-Agent": snap.get("ua") or "Mozilla/5.0",
        "Accept-Encoding": "gzip",
        "Content-Type": "application/x-www-form-urlencoded",
        "Connection": "keep-alive",
    }
    # 上游同款：长轮询用全新无 cookie 会话（lp 链接自带票据）
    s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with s.get(lp_url, headers=headers, timeout=timeout) as r:
            raw = await r.read()
            status = r.status
        if status >= 400 or raw.lstrip()[:1] == b"<":
            log.warning("QR poll http %s non-json (%s bytes)", status, len(raw))
            # 偶发 4xx 属正常；连续多次说明二维码大概率已过期或票据被拒。
            if _qr_state.get("gen") == gen:
                _qr_state["hard_fail"] = int(_qr_state.get("hard_fail") or 0) + 1
                if _qr_state["hard_fail"] >= 4:
                    _qr_state["ready"] = False
                    return {"ok": False, "done": True, "expired": True,
                            "msg": "二维码可能已过期，请重新生成"}
            return {"ok": True, "done": False, "msg": "等待扫码中..."}
        text = raw.decode("utf-8", errors="replace")
        try:
            lp_data = json.loads(text) if text.startswith("{") else json.loads(text[11:])
        except Exception:
            log.warning("QR poll unparsed (%s bytes)", len(raw))
            return {"ok": True, "done": False, "msg": "等待扫码中..."}
        if _qr_state.get("gen") == gen:
            _qr_state["hard_fail"] = 0
        # 检查是否扫码成功
        if lp_data.get("psecurity") and lp_data.get("userId"):
            if _qr_state.get("gen") != gen:
                log.info("二维码已刷新，丢弃上一张码的扫码结果")
                return {"ok": True, "done": False, "msg": "等待扫码中..."}
            # Step 3: 跟随 location 回调（sts），并把回调会话里的全部 cookie 吸进票档案
            # —— 上游 qrcode_login.py 的 pass_o/serviceToken 就是这么进 auth.json 的，
            # 这张"全套护照档案"才是 xiaomusic 免死锚点的真正形态。
            callback_url = lp_data.get("location", "")
            if callback_url:
                async with s.get(callback_url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    await r.read()
            auth_data = {}
            for key in ("psecurity", "nonce", "ssecurity", "passToken", "userId", "cUserId"):
                if key in lp_data:
                    auth_data[key] = lp_data[key]
            try:
                auth_data.update({c.key: c.value for c in s.cookie_jar})
            except Exception:
                pass
            auth_data["userId"] = str(auth_data.get("userId", ""))
            auth_data["deviceId"] = device_id
            auth_data["ua"] = snap.get("ua", "")
            auth_data["expireTime"] = int((time.time() + 30 * 86400) * 1000)
            auth_data["saveTime"] = int(time.time() * 1000)
            service_token = auth_data.get("serviceToken", "") or lp_data.get("serviceToken", "")
            auth_data.setdefault("serviceToken", service_token)
            # 先写护照档案供合并保留，再用 passToken 换取真正的 micoapi serviceToken。
            # 绝不把回调 cookie 里的 serviceToken 冒充成 micoapi 票据（会导致扫码后立刻 401 重登）。
            auth_data.setdefault("passToken", lp_data.get("passToken", ""))
            if not auth_data.get("passToken") or not auth_data.get("userId"):
                log.warning("QR 成功回调缺少 passToken/userId，未写入本地凭据")
                return {"ok": False, "done": True, "expired": True, "msg": "扫码票据不完整，请重新扫码"}
            _atomic_write_json(AUTH_PATH, auth_data)
            from miservice import MiAccount
            ex_acct = MiAccount(s, auth_data.get("userId", ""), "", None)
            ex_acct.token = {
                "userId": str(auth_data["userId"]),
                "passToken": auth_data["passToken"],
                "deviceId": device_id,
            }
            ex_acct._bridge_prefer_current_token = True
            ok_mina = False
            try:
                ok_mina = bool(await ex_acct.login("micoapi"))
            except Exception as e:
                log.warning("扫码后初始化 micoapi 会话异常（启动后会继续初始化）: %s", e)
            finally:
                ex_acct._bridge_prefer_current_token = False

            final_pass = ex_acct.token.get("passToken") or auth_data["passToken"]
            auth_data["passToken"] = final_pass
            _atomic_write_json(AUTH_PATH, auth_data)
            token_data = dict(ex_acct.token) if isinstance(ex_acct.token, dict) else {}
            token_data.update({"passToken": final_pass, "userId": str(auth_data["userId"]),
                               "deviceId": device_id})
            if not (ok_mina and _has_mina_session(token_data)):
                token_data.pop("micoapi", None)
            _atomic_write_json(TOKEN_PATH, token_data)
            # 扫码 = 人工认证，golden 快照只在这样的时刻更新
            _write_golden(token_data, "扫码登录")

            micoapi = token_data.get("micoapi")
            svc_for_cookie = micoapi[1] if _has_mina_session(token_data) else service_token
            cfg = load_config()
            cookie_text = f"userId={auth_data['userId']}; passToken={final_pass}; serviceToken={svc_for_cookie}; deviceId={device_id}"
            cfg.setdefault("xiaomi", {})["cookie_text"] = cookie_text
            save_config(cfg)
            global _login_block_kind, _tts_device_id
            _login_blocked_until = 0.0
            _login_block_reason = ""
            _login_block_kind = ""
            _tts_device_id = ""
            _drop_live_mina()
            _set_xiaomi_health(
                True, "扫码登录成功，已建立 micoapi 会话" if ok_mina else "扫码登录成功，正在初始化会话",
                "扫码登录", verified=bool(ok_mina))
            _qr_state.clear()
            log.info("QR 扫码登录成功! userId=%s (micoapi=%s)", auth_data["userId"], ok_mina)
            try:
                await start_bridge(force=True)
            except Exception as e:
                log.warning("扫码成功，但重启桥接失败: %s", e)
            return {"ok": True, "done": True, "msg": f"扫码登录成功! userId={auth_data['userId']}"}
        return {"ok": True, "done": False, "msg": "等待扫码中..."}
    except asyncio.TimeoutError:
        return {"ok": True, "done": False, "msg": "等待扫码中..."}
    except Exception as e:
        if "401" in str(e) or "timeout" in str(e).lower():
            return {"ok": True, "done": False, "msg": "等待扫码中..."}
        log.warning("QR 轮询异常: %s", e)
        return {"ok": False, "done": False, "msg": f"轮询错误: {e}"}
    finally:
        await s.close()




class TestHARequest(BaseModel):
    url: str
    token: str


@app.post("/api/test/ha")
async def test_ha(req: TestHARequest):
    # 前端回显的是脱敏值（••••••••），此时回退到已保存的地址/令牌
    saved = load_config().get("homeassistant", {}) or {}
    url = (req.url or "").strip() or saved.get("url", "")
    token = (req.token or "").strip()
    if not token or token == "••••••••":
        token = saved.get("token", "")
    if not url or not token:
        return {"ok": False, "msg": "请先填写 HA 地址和长期令牌"}
    ha = HAClient(url, token)
    async with aiohttp.ClientSession() as s:
        ok = await ha.test_connection(s)
    return {"ok": ok, "msg": "连接成功" if ok else "连接失败，请检查地址和 Token"}


@app.post("/api/ha/services")
async def get_ha_services(req: TestHARequest):
    saved = load_config().get("homeassistant", {}) or {}
    url = (req.url or "").strip() or saved.get("url", "")
    token = (req.token or "").strip()
    if not token or token == "••••••••":
        token = saved.get("token", "")
    ha = HAClient(url, token)
    async with aiohttp.ClientSession() as s:
        try:
            async with s.get(
                f"{ha.base}/api/services",
                headers=ha.headers,
                timeout=aiohttp.ClientTimeout(total=10)
            ) as r:
                if r.status == 200:
                    services = await r.json()
                    return {"ok": True, "services": services}
                return {"ok": False, "msg": f"请求失败: {r.status}"}
        except Exception as e:
            return {"ok": False, "msg": f"请求异常: {e}"}


class TestRuleRequest(BaseModel):
    text: str
    rules: list[dict]


@app.post("/api/test/rule")
async def test_rule(req: TestRuleRequest):
    """网页"测试规则"卡片。与主循环共用同一套解析/执行逻辑，只是不播报 TTS。

    device_id 留空 = 无状态调用，不读写真实会话上下文（避免测试污染线上记忆）。
    """
    cfg = load_config()
    diag: dict = {}
    actions = await _parse_and_resolve_actions(
        req.text, IntentParser(req.rules), cfg, device_id="", diag=diag)

    source = "📋 规则" if not diag.get("ai_used") else "🤖 AI"

    if diag.get("clarify"):
        c = diag["clarify"]
        return {
            "matched": False, "executed": False, "ai_used": True,
            "clarify": c,
            "msg": f"❓ 需要澄清：{c['question']}（候选 {len(c['candidates'])} 个）",
            "action": None,
        }

    if not actions:
        if diag.get("ai_none"):
            reason = "非设备指令" if diag.get("none_reason") == "non_device" else "未找到对应设备"
        else:
            reason = "未匹配任何规则"
        return {"matched": False, "executed": False, "ai_used": bool(diag.get("ai_used")),
                "msg": reason, "action": None}

    ha_cfg = cfg.get("homeassistant", {})
    ha_url = ha_cfg.get("url", "")
    ha_token = ha_cfg.get("token", "")
    if not ha_url or not ha_token:
        return {"matched": True, "executed": False, "msg": "HA 未配置",
                "action": actions[0], "ai_used": diag.get("ai_used", False)}

    ha = HAClient(ha_url, ha_token)
    try:
        async with aiohttp.ClientSession() as s:
            results = await _execute_actions(
                actions, ha, None, s, tts_reply=False,
                delayed_runner=lambda h, d, sv, data, sec, _sess:
                    _delayed_call_standalone(h, d, sv, data, sec))
    except Exception as e:
        return {"matched": True, "executed": False, "msg": f"HA 调用异常: {e}",
                "action": actions[0], "ai_used": diag.get("ai_used", False)}

    ok_count = sum(1 for r in results if r["ok"])
    steps = len(results)
    kinds = {r["kind"] for r in results}
    if kinds == {"schedule"}:
        msg = f"{source} → 创建定时自动化 {results[0]['reply']}"
    elif "delay" in kinds:
        msg = f"{source} → 已创建延迟任务（{steps} 步），到点后执行"
    else:
        detail = "全部成功" if ok_count == steps else f"{ok_count}/{steps} 步成功"
        msg = f"{source} → {'多步执行：' if steps > 1 else 'HA '}{detail}"

    return {
        "matched": True,
        "executed": ok_count == steps,
        "msg": msg,
        "action": actions[0] if steps == 1 else {"actions": actions},
        "steps": results,
        "ai_used": bool(diag.get("ai_used")),
    }


@app.get("/api/automations")
async def list_automations():
    cfg = load_config()
    ha_cfg = cfg.get("homeassistant", {})
    if not ha_cfg.get("url") or not ha_cfg.get("token"):
        return {"ok": False, "automations": [], "msg": "HA 未配置"}
    ha = HAClient(ha_cfg["url"], ha_cfg["token"])
    async with aiohttp.ClientSession() as s:
        automations = await ha.list_automation_states(s)
    return {"ok": True, "automations": automations, "count": len(automations)}


@app.delete("/api/automations/{automation_id}")
async def delete_automation(automation_id: str):
    cfg = load_config()
    ha_cfg = cfg.get("homeassistant", {})
    if not ha_cfg.get("url") or not ha_cfg.get("token"):
        raise HTTPException(400, "HA 未配置")
    if not automation_id.startswith(_AUTOMATION_PREFIX):
        raise HTTPException(403, "只能删除桥接器创建的自动化")
    ha = HAClient(ha_cfg["url"], ha_cfg["token"])
    async with aiohttp.ClientSession() as s:
        ok = await ha.delete_automation(automation_id, s)
        if ok:
            await ha.reload_automations(s)
    if not ok:
        raise HTTPException(500, "删除失败")
    return {"ok": True}




# ──────────────── 事件监听规则管理 ────────────────
class EventMonitorRule(BaseModel):
    entity_id: str
    trigger_state: str = "on"
    tts_message: str = ""
    cooldown_seconds: int = 60


@app.get("/api/event-monitors")
async def list_event_monitors():
    """列出所有事件监听规则"""
    cfg = load_config()
    rules = cfg.get("event_monitors", []) or []
    return {"ok": True, "count": len(rules), "rules": rules}


@app.post("/api/event-monitors")
async def add_event_monitor(rule: EventMonitorRule):
    """新增事件监听规则（持久化到 config.yaml）"""
    rule.entity_id = rule.entity_id.strip()
    rule.tts_message = rule.tts_message.strip()
    if not rule.entity_id or not rule.tts_message:
        raise HTTPException(400, "entity_id 和 tts_message 不能为空")
    if rule.cooldown_seconds < 0:
        raise HTTPException(400, "cooldown_seconds 不能为负数")
    cfg = load_config()
    rules = cfg.get("event_monitors", []) or []
    new_rule = {
        "entity_id": rule.entity_id,
        "trigger_state": rule.trigger_state,
        "tts_message": rule.tts_message,
        "cooldown_seconds": rule.cooldown_seconds,
    }
    rules.append(new_rule)
    cfg["event_monitors"] = rules
    save_config(cfg)
    event_monitor_engine.prune_cooldowns()
    log.info("已添加事件监听规则: %s=%s → %s",
             rule.entity_id, rule.trigger_state, rule.tts_message)
    return {"ok": True, "count": len(rules), "rules": rules}


@app.delete("/api/event-monitors/{index}")
async def delete_event_monitor(index: int):
    """按序号删除事件监听规则（持久化到 config.yaml）"""
    cfg = load_config()
    rules = cfg.get("event_monitors", []) or []
    if index < 0 or index >= len(rules):
        raise HTTPException(404, "规则不存在")
    removed = rules.pop(index)
    cfg["event_monitors"] = rules
    save_config(cfg)
    event_monitor_engine.prune_cooldowns()
    log.info("已删除事件监听规则: %s", removed.get("entity_id", ""))
    return {"ok": True, "removed": removed, "count": len(rules), "rules": rules}


@app.get("/api/event-monitors/status")
async def event_monitor_status():
    """查看 WebSocket 连接状态与近期触发日志"""
    return {
        "ok": True,
        "state": event_monitor_engine.state,
        "recent_triggers": list(event_monitor_engine._trigger_log),
    }


# ──────────────── TTS 播报 ────────────────
class TTSRequest(BaseModel):
    text: str

@app.post("/api/tts")
async def tts_speak(body: dict):
    text = str((body or {}).get("text", "")).strip()
    if not text:
        return JSONResponse({"ok": False, "msg": "text 不能为空"}, status_code=400)
    cfg = load_config()
    na = _live_na or await _shared_mina(cfg)
    device_id = (body.get("device_id") or cfg.get("xiaomi", {}).get("device_id")
                 or cfg.get("xiaomi", {}).get("device_did") or "")
    try:
        if not device_id:
            devices = await asyncio.wait_for(na.device_list(), timeout=20) or []
            if not devices:
                return JSONResponse({"ok": False, "msg": "未找到小爱音箱设备"}, status_code=400)
            device_id = str(devices[0].get("deviceID") or devices[0].get("did") or "")
        ok = await _speak(na, device_id, text)
        return {"ok": bool(ok), "msg": "播报成功" if ok else "音箱播报返回失败"}
    except Exception as e:
        return JSONResponse({"ok": False, "msg": f"播报失败: {e}"}, status_code=500)




# ──────────────── 版本更新 ────────────────
# 从 GitHub 直接拉取文件覆盖本地（不走 git：容器里没有 git，也没挂载 .git）。
# 前提是 compose 把 bridge.py / web 挂载进了容器，否则写进去的只是容器层，重建就没了。

_UPDATE_RAW = "https://raw.githubusercontent.com/{repo}/master/{path}"
_UPDATE_FILES = ("bridge.py", "web/index.html")


def _parse_version(v: str) -> tuple:
    """'3.11.1' → (3, 11, 1)，非数字部分忽略"""
    nums = [int(x) for x in re.findall(r"\d+", v or "")][:3]
    return tuple(nums + [0] * (3 - len(nums)))


def _code_is_mounted() -> bool:
    """代码文件是否通过 bind mount 挂进容器。

    没挂载的话覆盖 /app/bridge.py 只是改了容器可写层，docker compose 一重建就丢，
    所以这种情况必须让用户走手动更新。
    """
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as f:
            return any(len(p := line.split()) > 1 and p[1] == "/app/bridge.py"
                       for line in f)
    except Exception:
        return False


def _norm_requirements(text: str) -> list[str]:
    """去掉注释/空行/版本号后的依赖名集合，避免格式差异造成误判"""
    out = set()
    for line in (text or "").splitlines():
        line = line.split("#")[0].strip()
        if line:
            out.add(re.split(r"[<>=!~\[;]", line)[0].strip().lower())
    return sorted(out)


async def _fetch_remote(cfg: dict, path: str) -> str | None:
    """下载仓库 master 分支上的文件（走 update_proxy，带缓存穿透避免 raw CDN 返回旧缓存）。"""
    repo = (cfg.get("update_repo") or "").strip() or "chenshuhe/xiaoai-ha-bridge"
    url = _UPDATE_RAW.format(repo=repo, path=path)
    proxy = (cfg.get("update_proxy") or "").strip() or None
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, params={"_": str(int(time.time()))},
                             headers={"Cache-Control": "no-cache"},
                             proxy=proxy, timeout=aiohttp.ClientTimeout(total=30)) as r:
                if r.status != 200:
                    log.warning("更新: %s 返回 HTTP %s", url, r.status)
                    return None
                return await r.text()
    except Exception as e:
        log.warning("更新: 下载 %s 失败: %s", url, e)
        return None




async def _check_update(cfg: dict) -> dict:
    """比对本地与远端版本，并判断能否自动更新"""
    current = VERSION
    remote = await _fetch_remote(cfg, "bridge.py")
    if not remote:
        return {"ok": False, "current": current,
                "msg": "无法访问 GitHub，请检查网络或在下方填写代理"}
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', remote, re.M)
    if not m:
        return {"ok": False, "current": current,
                "msg": "远端 bridge.py 未找到 VERSION，仓库可能已变更"}

    latest = m.group(1)
    has_update = _parse_version(latest) > _parse_version(current)

    # 依赖变化的话，光换代码文件不够，必须重建镜像。
    # 注意这里是三态：True / False / None(没能确认)。
    # 拉不到远端 requirements.txt 时必须当"未知"而不是"没变"——
    # 万一真加了依赖，更新完容器会因 ImportError 起不来，那比不更新糟得多。
    dep_changed: bool | None = None
    remote_req = await _fetch_remote(cfg, "requirements.txt")
    if remote_req is not None:
        try:
            local_req = Path("requirements.txt").read_text(encoding="utf-8")
            dep_changed = _norm_requirements(remote_req) != _norm_requirements(local_req)
        except Exception as e:
            log.warning("更新: 读取本地 requirements.txt 失败: %s", e)
            dep_changed = None

    return {"ok": True, "current": current, "latest": latest,
            "has_update": has_update, "dep_changed": dep_changed,
            "mounted": _code_is_mounted()}


@app.get("/api/update/check")
async def update_check():
    return await _check_update(load_config())


@app.post("/api/update/apply")
async def update_apply():
    """下载新版原地覆盖本地（保持 inode），失败回滚，成功后让进程退出交给 Docker 拉起。"""
    if _update_lock.locked():
        raise HTTPException(409, "已有更新任务正在执行，请勿重复点击")
    async with _update_lock:
        cfg = load_config()
        info = await _check_update(cfg)
        if not info.get("ok"):
            raise HTTPException(400, info.get("msg", "检查更新失败"))
        if not info.get("has_update"):
            return {"ok": True, "restart": False, "msg": f"已是最新版本 v{info['current']}"}
        if not info.get("mounted"):
            raise HTTPException(400, "当前部署未把代码挂载进容器，无法自动更新。"
                                     "请手动执行：git pull && docker compose up -d --build")
        dep = info.get("dep_changed")
        if dep is True:
            raise HTTPException(400, "新版本的依赖有变化，自动更新装不了依赖。"
                                     "请手动执行：git pull && docker compose up -d --build")
        if dep is None:
            raise HTTPException(400, "没能确认新版本的依赖是否变化（网络或代理不稳定），"
                                     "为免更新后起不来，已中止。请稍后重试，或手动执行："
                                     "git pull && docker compose up -d --build")

        latest = info["latest"]
        staged: dict[str, str] = {}
        for rel in _UPDATE_FILES:
            content = await _fetch_remote(cfg, rel)
            if not content:
                raise HTTPException(400, f"下载 {rel} 失败，已中止（未改动任何文件）")
            staged[rel] = content

        new_py = staged["bridge.py"]
        if not re.search(rf'^VERSION\s*=\s*"{re.escape(latest)}"', new_py, re.M):
            raise HTTPException(400, "下载内容与预期版本不符，已中止")
        if "FastAPI" not in new_py or "bridge_loop" not in new_py:
            raise HTTPException(400, "下载内容不像本项目的 bridge.py，已中止")

        import py_compile
        tmpdir = tempfile.mkdtemp(prefix="xiaoai-update-")
        try:
            cand = Path(tmpdir) / "candidate.py"
            cand.write_text(new_py, encoding="utf-8")
            py_compile.compile(str(cand), cfile=str(Path(tmpdir) / "c.pyc"), doraise=True)
        except py_compile.PyCompileError as e:
            raise HTTPException(400, f"下载的 bridge.py 语法校验失败，已中止：{str(e.msg)[:150]}")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        html = staged["web/index.html"]
        if "<html" not in html.lower() or "</html>" not in html.lower():
            raise HTTPException(400, "下载的 index.html 内容异常，已中止")

        prev_contents: dict[str, bytes] = {}
        try:
            for rel in _UPDATE_FILES:
                p = Path(rel)
                prev_contents[rel] = p.read_bytes() if p.exists() else b""
                if p.exists():
                    bak = p.with_name(p.name + f".pre-{VERSION}.bak")
                    shutil.copy2(p, bak)
            for rel, content in staged.items():
                _write_bridge_text_in_place(Path(rel), content)
        except Exception as e:
            for rel, raw in prev_contents.items():
                try:
                    p = Path(rel)
                    if raw and p.exists():
                        with open(p, "r+b") as f:
                            f.seek(0)
                            f.write(raw)
                            f.truncate()
                            f.flush()
                except Exception:
                    pass
            log.error("更新写入失败，已尝试回滚: %s", e)
            raise HTTPException(500, f"写入失败，已回滚到 v{VERSION}：{e}")

    log.info("已更新到 v%s，进程即将退出，由 Docker 重启", latest)
    asyncio.get_running_loop().call_later(1.5, os._exit, 0)
    return {"ok": True, "restart": True, "latest": latest,
            "msg": f"已更新到 v{latest}，正在重启…"}




# ──────────────── 启动 ────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=WEB_PORT, log_level="warning")
