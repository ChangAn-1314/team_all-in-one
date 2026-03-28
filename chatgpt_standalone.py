"""
ChatGPT 单号注册模块 - 精简版
提取自 chatgpt_register 项目的核心逻辑
"""

import base64
import hashlib
import json
import os
import random
import re
import secrets
import string
import threading
import queue
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urlencode, urlparse

from curl_cffi import requests as curl_requests
from email_providers import (
    build_provider,
    supported_providers,
    CloudflareWorkerProvider,
)

REQUEST_TIMEOUT = 20
RETRY_TIMES = 2

_file_lock = threading.Lock()
_sub2api_queue = queue.Queue()
_sub2api_worker_lock = threading.Lock()
_sub2api_worker_started = False


def _load_config():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(base_dir, "config.json")
    cfg = {
        "enable_oauth": True,
        "oauth_required": True,
        "oauth_issuer": "https://auth.openai.com",
        "oauth_client_id": "app_EMoamEEZ73f0CkXaXp7hrann",
        "oauth_redirect_uri": "http://localhost:1455/auth/callback",
        "ak_file": "ak.txt",
        "rk_file": "rk.txt",
        "token_json_dir": "codex_tokens",
        "upload_api_url": "",
        "upload_api_token": "",
        "SUB2API_URL": "",
        "SUB2API_TOKEN": "",
        "enable_sub2api": True,
        "sub2api_api_base": "",
        "sub2api_admin_api_key": "",
        "sub2api_bearer_token": "",
        "sub2api_group_ids": [],
        "sub2api_account_concurrency": 10,
        "sub2api_account_priority": 1,
        "max_retries": 3,
        "retry_backoff": 1,
        "oauth_fallback_retries": 3,
        "oauth_otp_total_timeout": 120,
        "oauth_otp_poll_timeout": 15,
        "oauth_otp_retry_sleep": 1.5,
        "retry_on_registration_disallowed": True,
        "registration_disallowed_backoff": 2,
    }
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return []


def _normalize_model_whitelist(raw):
    models = _as_list(raw)
    uniq = []
    seen = set()
    for model in models:
        if model not in seen:
            seen.add(model)
            uniq.append(model)
    return uniq


_CFG = _load_config()
OAUTH_CLIENT_ID = _CFG.get("oauth_client_id") or "app_EMoamEEZ73f0CkXaXp7hrann"
SUB2API_URL = _CFG.get("SUB2API_URL", "")
SUB2API_TOKEN = _CFG.get("SUB2API_TOKEN", "")
ENABLE_SUB2API = _as_bool(_CFG.get("enable_sub2api", True))
_raw_group_ids = _CFG.get("sub2api_group_ids", [])
_normalized_group_ids = []
if isinstance(_raw_group_ids, (list, tuple)):
    for item in _raw_group_ids:
        try:
            gid = int(item)
        except Exception:
            continue
        if gid > 0:
            _normalized_group_ids.append(gid)
SUB2API_GROUP_IDS = _normalized_group_ids
SUB2API_ACCOUNT_CONCURRENCY = int(_CFG.get("sub2api_account_concurrency", 10) or 10)
SUB2API_ACCOUNT_PRIORITY = int(_CFG.get("sub2api_account_priority", 1) or 1)
SUB2API_MODEL_WHITELIST_OPENAI = _normalize_model_whitelist(
    _CFG.get("sub2api_model_whitelist_openai", [])
)

if not SUB2API_URL:
    base = _CFG.get("sub2api_api_base", "")
    if base:
        SUB2API_URL = base.rstrip("/") + "/api/v1/admin/accounts"
if not SUB2API_TOKEN:
    SUB2API_TOKEN = (
        _CFG.get("sub2api_admin_api_key") or _CFG.get("sub2api_bearer_token") or ""
    )


_CHROME_PROFILES = [
    {
        "impersonate": "chrome120",
        "major": 120,
        "build": 6099,
        "patch_range": (50, 140),
        "sec_ch_ua": '"Chromium";v="120", "Google Chrome";v="120", "Not_A Brand";v="99"',
    },
    {
        "impersonate": "chrome124",
        "major": 124,
        "build": 6367,
        "patch_range": (60, 180),
        "sec_ch_ua": '"Chromium";v="124", "Google Chrome";v="124", "Not_A Brand";v="99"',
    },
    {
        "impersonate": "chrome131",
        "major": 131,
        "build": 6778,
        "patch_range": (69, 205),
        "sec_ch_ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    },
    {
        "impersonate": "chrome133a",
        "major": 133,
        "build": 6943,
        "patch_range": (33, 153),
        "sec_ch_ua": '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"',
    },
    {
        "impersonate": "chrome136",
        "major": 136,
        "build": 7103,
        "patch_range": (48, 175),
        "sec_ch_ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
    },
]


def _random_chrome_version():
    profile = random.choice(_CHROME_PROFILES)
    major = profile["major"]
    build = profile["build"]
    patch = random.randint(*profile["patch_range"])
    full_ver = f"{major}.0.{build}.{patch}"
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{full_ver} Safari/537.36"
    )
    return profile["impersonate"], major, full_ver, ua, profile["sec_ch_ua"]


def _make_trace_headers():
    trace_id = random.randint(10**17, 10**18 - 1)
    parent_id = random.randint(10**17, 10**18 - 1)
    tp = f"00-{uuid.uuid4().hex}-{format(parent_id, '016x')}-01"
    return {
        "traceparent": tp,
        "tracestate": "dd=s:1;o:rum",
        "x-datadog-origin": "rum",
        "x-datadog-sampling-priority": "1",
        "x-datadog-trace-id": str(trace_id),
        "x-datadog-parent-id": str(parent_id),
    }


def _generate_pkce():
    code_verifier = (
        base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode("ascii")
    )
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return code_verifier, code_challenge


def _extract_code_from_url(url: str):
    if not url or "code=" not in url:
        return None
    try:
        return parse_qs(urlparse(url).query).get("code", [None])[0]
    except Exception:
        return None


def _decode_jwt_payload(token: str):
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return {}
        payload = parts[1]
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        decoded = base64.urlsafe_b64decode(payload)
        return json.loads(decoded)
    except Exception:
        return {}


def _save_codex_tokens(
    email: str, tokens: dict, ak_file: str, rk_file: str, token_json_dir: str
):
    access_token = tokens.get("access_token", "")
    refresh_token = tokens.get("refresh_token", "")
    id_token = tokens.get("id_token", "")

    if access_token:
        with _file_lock:
            with open(ak_file, "a", encoding="utf-8") as f:
                f.write(f"{access_token}\n")

    if refresh_token:
        with _file_lock:
            with open(rk_file, "a", encoding="utf-8") as f:
                f.write(f"{refresh_token}\n")

    if not access_token:
        return

    payload = _decode_jwt_payload(access_token)
    auth_info = payload.get("https://api.openai.com/auth", {})
    account_id = auth_info.get("chatgpt_account_id", "")

    exp_timestamp = payload.get("exp")
    expired_str = ""
    if isinstance(exp_timestamp, int) and exp_timestamp > 0:
        from datetime import datetime, timedelta, timezone

        exp_dt = datetime.fromtimestamp(exp_timestamp, tz=timezone(timedelta(hours=8)))
        expired_str = exp_dt.strftime("%Y-%m-%dT%H:%M:%S+08:00")

    from datetime import datetime, timedelta, timezone

    now = datetime.now(tz=timezone(timedelta(hours=8)))
    token_data = {
        "type": "codex",
        "email": email,
        "expired": expired_str,
        "id_token": id_token,
        "account_id": account_id,
        "access_token": access_token,
        "last_refresh": now.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "refresh_token": refresh_token,
    }

    base_dir = os.path.dirname(os.path.abspath(__file__))
    token_dir = (
        token_json_dir
        if os.path.isabs(token_json_dir)
        else os.path.join(base_dir, token_json_dir)
    )
    os.makedirs(token_dir, exist_ok=True)
    token_path = os.path.join(token_dir, f"{email}.json")
    with _file_lock:
        with open(token_path, "w", encoding="utf-8") as f:
            json.dump(token_data, f, ensure_ascii=False)
    return token_path


def _start_sub2api_worker():
    global _sub2api_worker_started
    with _sub2api_worker_lock:
        if _sub2api_worker_started:
            return
        t = threading.Thread(target=_sub2api_worker_loop, daemon=True)
        t.start()
        _sub2api_worker_started = True


def _sub2api_worker_loop():
    while True:
        item = _sub2api_queue.get()
        if item is None:
            _sub2api_queue.task_done()
            break
        try:
            _push_sub2api_payload(item)
        finally:
            _sub2api_queue.task_done()


def _enqueue_sub2api_push(email: str, tokens: dict, log_callback=None):
    if not ENABLE_SUB2API:
        return
    if not SUB2API_URL or not SUB2API_TOKEN:
        if log_callback:
            log_callback("[SUB2API] URL 或 TOKEN 未配置，跳过推送")
        return
    if not (SUB2API_URL.startswith("http://") or SUB2API_URL.startswith("https://")):
        if log_callback:
            log_callback("[SUB2API] URL 缺少协议头(http/https)，跳过推送")
        return
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        if log_callback:
            log_callback("[SUB2API] 缺少 access_token 或 refresh_token，跳过推送")
        return
    _start_sub2api_worker()
    _sub2api_queue.put({"email": email, "tokens": tokens, "log_callback": log_callback})
    if log_callback:
        log_callback(f"[SUB2API] 已入队推送: {email}")


def _push_sub2api_payload(item: dict):
    log_callback = None
    try:
        email = item.get("email", "")
        tokens = item.get("tokens") or {}
        log_callback = item.get("log_callback")
        if not email or not tokens:
            return
        api_payload = _build_codex_account_payload(email, tokens)
        resp = curl_requests.post(
            SUB2API_URL,
            headers={
                "Authorization": f"Bearer {SUB2API_TOKEN}",
                "x-api-key": SUB2API_TOKEN,
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "Referer": SUB2API_URL.replace(
                    "/api/v1/admin/accounts", "/admin/accounts"
                ),
            },
            json=api_payload,
            timeout=30,
        )
        if log_callback:
            log_callback(f"[SUB2API] POST {SUB2API_URL} -> {resp.status_code}")
            if resp.status_code not in (200, 201):
                log_callback(f"[SUB2API] 响应: {resp.text[:300]}")
    except Exception as e:
        if log_callback:
            log_callback(f"[SUB2API 请求失败: {e}")


def _build_default_model_mapping() -> dict:
    return {
        "gpt-3.5-turbo": "gpt-3.5-turbo",
        "gpt-3.5-turbo-0125": "gpt-3.5-turbo-0125",
        "gpt-3.5-turbo-1106": "gpt-3.5-turbo-1106",
        "gpt-3.5-turbo-16k": "gpt-3.5-turbo-16k",
        "gpt-4": "gpt-4",
        "gpt-4-turbo": "gpt-4-turbo",
        "gpt-4-turbo-preview": "gpt-4-turbo-preview",
        "gpt-4o": "gpt-4o",
        "gpt-4o-2024-08-06": "gpt-4o-2024-08-06",
        "gpt-4o-2024-11-20": "gpt-4o-2024-11-20",
        "gpt-4o-mini": "gpt-4o-mini",
        "gpt-4o-mini-2024-07-18": "gpt-4o-mini-2024-07-18",
        "gpt-4.5-preview": "gpt-4.5-preview",
        "gpt-4.1": "gpt-4.1",
        "gpt-4.1-mini": "gpt-4.1-mini",
        "gpt-4.1-nano": "gpt-4.1-nano",
        "o1": "o1",
        "o1-preview": "o1-preview",
        "o1-mini": "o1-mini",
        "o1-pro": "o1-pro",
        "o3": "o3",
        "o3-mini": "o3-mini",
        "o3-pro": "o3-pro",
        "o4-mini": "o4-mini",
        "gpt-5": "gpt-5",
        "gpt-5-2025-08-07": "gpt-5-2025-08-07",
        "gpt-5-chat": "gpt-5-chat",
        "gpt-5-chat-latest": "gpt-5-chat-latest",
        "gpt-5-codex": "gpt-5-codex",
        "gpt-5.3-codex-spark": "gpt-5.3-codex-spark",
        "gpt-5-pro": "gpt-5-pro",
        "gpt-5-pro-2025-10-06": "gpt-5-pro-2025-10-06",
        "gpt-5-mini": "gpt-5-mini",
        "gpt-5-mini-2025-08-07": "gpt-5-mini-2025-08-07",
        "gpt-5-nano": "gpt-5-nano",
        "gpt-5-nano-2025-08-07": "gpt-5-nano-2025-08-07",
        "gpt-5.1": "gpt-5.1",
        "gpt-5.1-2025-11-13": "gpt-5.1-2025-11-13",
        "gpt-5.1-chat-latest": "gpt-5.1-chat-latest",
        "gpt-5.1-codex": "gpt-5.1-codex",
        "gpt-5.1-codex-max": "gpt-5.1-codex-max",
        "gpt-5.1-codex-mini": "gpt-5.1-codex-mini",
        "gpt-5.2": "gpt-5.2",
        "gpt-5.2-2025-12-11": "gpt-5.2-2025-12-11",
        "gpt-5.2-chat-latest": "gpt-5.2-chat-latest",
        "gpt-5.2-codex": "gpt-5.2-codex",
        "gpt-5.2-pro": "gpt-5.2-pro",
        "gpt-5.2-pro-2025-12-11": "gpt-5.2-pro-2025-12-11",
        "gpt-5.4": "gpt-5.4",
        "gpt-5.4-2026-03-05": "gpt-5.4-2026-03-05",
        "gpt-5.3-codex": "gpt-5.3-codex",
        "chatgpt-4o-latest": "chatgpt-4o-latest",
        "gpt-4o-audio-preview": "gpt-4o-audio-preview",
        "gpt-4o-realtime-preview": "gpt-4o-realtime-preview",
    }


def _build_model_mapping_from_whitelist(whitelist: list[str]) -> dict | None:
    if not whitelist:
        return None
    return {model: model for model in whitelist}


def _build_codex_account_payload(email: str, tokens: dict) -> dict:
    access_token = tokens.get("access_token", "")
    refresh_token = tokens.get("refresh_token", "")
    id_token = tokens.get("id_token", "")
    expires_in = tokens.get("expires_in", 863999)

    at_payload = _decode_jwt_payload(access_token) if access_token else {}
    at_auth = at_payload.get("https://api.openai.com/auth", {})
    chatgpt_account_id = at_auth.get("chatgpt_account_id", "")
    chatgpt_user_id = at_auth.get("chatgpt_user_id", "")
    exp_timestamp = at_payload.get("exp", 0)
    expires_at = (
        exp_timestamp
        if isinstance(exp_timestamp, int) and exp_timestamp > 0
        else int(time.time()) + expires_in
    )

    it_payload = _decode_jwt_payload(id_token) if id_token else {}
    it_auth = it_payload.get("https://api.openai.com/auth", {})
    organization_id = it_auth.get("organization_id", "")
    if not organization_id:
        orgs = it_auth.get("organizations", [])
        if orgs:
            organization_id = (orgs[0] or {}).get("id", "")

    group_ids = [2]
    if isinstance(SUB2API_GROUP_IDS, (list, tuple)) and SUB2API_GROUP_IDS:
        group_ids = [
            int(x)
            for x in SUB2API_GROUP_IDS
            if isinstance(x, int) and not isinstance(x, bool)
        ] or [2]

    concurrency = SUB2API_ACCOUNT_CONCURRENCY if SUB2API_ACCOUNT_CONCURRENCY > 0 else 10
    priority = SUB2API_ACCOUNT_PRIORITY if SUB2API_ACCOUNT_PRIORITY > 0 else 1

    model_mapping = _build_model_mapping_from_whitelist(SUB2API_MODEL_WHITELIST_OPENAI)
    if not model_mapping:
        model_mapping = _build_default_model_mapping()

    return {
        "name": email,
        "notes": "",
        "platform": "openai",
        "type": "oauth",
        "credentials": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": expires_in,
            "expires_at": expires_at,
            "client_id": OAUTH_CLIENT_ID,
            "chatgpt_account_id": chatgpt_account_id,
            "chatgpt_user_id": chatgpt_user_id,
            "organization_id": organization_id,
            "model_mapping": model_mapping,
        },
        "extra": {
            "email": email,
            "openai_oauth_responses_websockets_v2_mode": "off",
            "openai_oauth_responses_websockets_v2_enabled": False,
        },
        "proxy_id": None,
        "concurrency": concurrency,
        "priority": priority,
        "rate_multiplier": 1,
        "group_ids": group_ids,
        "expires_at": None,
        "auto_pause_on_expired": True,
    }


def _upload_token_json_to_cpa(
    filepath, upload_api_url, upload_api_token, log_callback=None
):
    if not upload_api_url:
        return
    if not upload_api_token:
        if log_callback:
            log_callback("[CPA] upload_api_token 未设置，跳过上传")
        return
    mp = None
    try:
        from curl_cffi import CurlMime

        filename = os.path.basename(filepath)
        mp = CurlMime()
        mp.addpart(
            name="file",
            content_type="application/json",
            filename=filename,
            local_path=filepath,
        )

        session = curl_requests.Session()
        resp = session.post(
            upload_api_url,
            multipart=mp,
            headers={"Authorization": f"Bearer {upload_api_token}"},
            verify=False,
            timeout=REQUEST_TIMEOUT,
        )
        if 200 <= resp.status_code < 300:
            if log_callback:
                log_callback("[CPA] Token JSON 已上传")
        else:
            if log_callback:
                log_callback(f"[CPA] 上传失败: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        if log_callback:
            log_callback(f"[CPA] 上传异常: {e}")
    finally:
        if mp:
            try:
                mp.close()
            except Exception:
                pass


class SentinelTokenGenerator:
    MAX_ATTEMPTS = 500000
    ERROR_PREFIX = "wQ8Lk5FbGpA2NcR9dShT6gYjU7VxZ4D"

    def __init__(self, device_id=None, user_agent=None):
        self.device_id = device_id or str(uuid.uuid4())
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        )
        self.requirements_seed = str(random.random())
        self.sid = str(uuid.uuid4())

    @staticmethod
    def _fnv1a_32(text: str):
        h = 2166136261
        for ch in text:
            h ^= ord(ch)
            h = (h * 16777619) & 0xFFFFFFFF
        h ^= h >> 16
        h = (h * 2246822507) & 0xFFFFFFFF
        h ^= h >> 13
        h = (h * 3266489909) & 0xFFFFFFFF
        h ^= h >> 16
        h &= 0xFFFFFFFF
        return format(h, "08x")

    def _get_config(self):
        now_str = time.strftime(
            "%a %b %d %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)",
            time.gmtime(),
        )
        perf_now = random.uniform(1000, 50000)
        time_origin = time.time() * 1000 - perf_now
        nav_prop = random.choice(
            [
                "vendorSub",
                "productSub",
                "vendor",
                "maxTouchPoints",
                "scheduling",
                "userActivation",
                "doNotTrack",
                "geolocation",
                "connection",
                "plugins",
                "mimeTypes",
                "pdfViewerEnabled",
                "webkitTemporaryStorage",
                "webkitPersistentStorage",
                "hardwareConcurrency",
                "cookieEnabled",
                "credentials",
                "mediaDevices",
                "permissions",
                "locks",
                "ink",
            ]
        )
        nav_val = f"{nav_prop}-undefined"

        return [
            "1920x1080",
            now_str,
            4294705152,
            random.random(),
            self.user_agent,
            "https://sentinel.openai.com/sentinel/20260124ceb8/sdk.js",
            None,
            None,
            "en-US",
            "en-US,en",
            random.random(),
            nav_val,
            random.choice(
                ["location", "implementation", "URL", "documentURI", "compatMode"]
            ),
            random.choice(
                ["Object", "Function", "Array", "Number", "parseFloat", "undefined"]
            ),
            perf_now,
            self.sid,
            "",
            random.choice([4, 8, 12, 16]),
            time_origin,
        ]

    @staticmethod
    def _base64_encode(data):
        raw = json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
        return base64.b64encode(raw).decode("ascii")

    def _run_check(self, start_time, seed, difficulty, config, nonce):
        config[3] = nonce
        config[9] = round((time.time() - start_time) * 1000)
        data = self._base64_encode(config)
        hash_hex = self._fnv1a_32(seed + data)
        diff_len = len(difficulty)
        if hash_hex[:diff_len] <= difficulty:
            return data + "~S"
        return None

    def generate_token(self, seed=None, difficulty=None):
        seed = seed if seed is not None else self.requirements_seed
        difficulty = str(difficulty or "0")
        start_time = time.time()
        config = self._get_config()

        for i in range(self.MAX_ATTEMPTS):
            result = self._run_check(start_time, seed, difficulty, config, i)
            if result:
                return "gAAAAAB" + result
        return "gAAAAAB" + self.ERROR_PREFIX + self._base64_encode(str(None))

    def generate_requirements_token(self):
        config = self._get_config()
        config[3] = 1
        config[9] = round(random.uniform(5, 50))
        data = self._base64_encode(config)
        return "gAAAAAC" + data


def fetch_sentinel_challenge(session, device_id, flow, user_agent, sec_ch_ua):
    generator = SentinelTokenGenerator(device_id=device_id, user_agent=user_agent)
    req_body = {
        "p": generator.generate_requirements_token(),
        "id": device_id,
        "flow": flow,
    }
    headers = {
        "Content-Type": "text/plain;charset=UTF-8",
        "Referer": "https://sentinel.openai.com/backend-api/sentinel/frame.html",
        "Origin": "https://sentinel.openai.com",
        "User-Agent": user_agent,
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
    }
    try:
        resp = session.post(
            "https://sentinel.openai.com/backend-api/sentinel/req",
            data=json.dumps(req_body),
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
    except Exception:
        return None
    if resp.status_code != 200:
        return None
    try:
        return resp.json()
    except Exception:
        return None


def build_sentinel_token(session, device_id, flow, user_agent, sec_ch_ua):
    challenge = fetch_sentinel_challenge(
        session, device_id, flow, user_agent=user_agent, sec_ch_ua=sec_ch_ua
    )
    if not challenge:
        return None
    c_value = challenge.get("token", "")
    if not c_value:
        return None
    pow_data = challenge.get("proofofwork") or {}
    generator = SentinelTokenGenerator(device_id=device_id, user_agent=user_agent)
    if pow_data.get("required") and pow_data.get("seed"):
        p_value = generator.generate_token(
            seed=pow_data.get("seed"), difficulty=pow_data.get("difficulty", "0")
        )
    else:
        p_value = generator.generate_requirements_token()
    return json.dumps(
        {"p": p_value, "t": "", "c": c_value, "id": device_id, "flow": flow},
        separators=(",", ":"),
    )


def _generate_password(length=16):
    chars = string.ascii_letters + string.digits + "!@#$%^&*()"
    return "".join(random.choice(chars) for _ in range(length))


def _random_name():
    first_names = [
        "James",
        "Mary",
        "John",
        "Patricia",
        "Robert",
        "Jennifer",
        "Michael",
        "Linda",
    ]
    last_names = [
        "Smith",
        "Johnson",
        "Williams",
        "Brown",
        "Jones",
        "Garcia",
        "Miller",
        "Davis",
    ]
    return f"{random.choice(first_names)} {random.choice(last_names)}"


def _random_birthdate():
    year = random.randint(1970, 2000)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _build_provider(provider_name, proxy):
    return build_provider(provider_name, proxy=proxy)


class ChatGPTRegister:
    BASE = "https://chatgpt.com"
    AUTH = "https://auth.openai.com"

    def __init__(self, proxy=None, log_callback=None, provider_name="duckmail"):
        self.proxy = proxy
        self.log_callback = log_callback
        impersonate, _, _, ua, sec_ch_ua = _random_chrome_version()
        self.ua = ua
        self.sec_ch_ua = sec_ch_ua
        self.session = curl_requests.Session(impersonate=impersonate, proxy=proxy)
        self.email_provider = _build_provider(provider_name, proxy)
        if self.email_provider and hasattr(self.email_provider, "config"):
            self.email_provider.config["email_tag"] = "GPT"
        self.device_id = uuid.uuid4().hex
        self.auth_session_logging_id = uuid.uuid4().hex
        self.session.cookies.set("oai-did", self.device_id, domain="chatgpt.com")
        self._callback_url = None
        cfg = _load_config()
        self.enable_oauth = _as_bool(cfg.get("enable_oauth", True))
        self.oauth_required = _as_bool(cfg.get("oauth_required", True))
        self.oauth_issuer = (
            cfg.get("oauth_issuer") or "https://auth.openai.com"
        ).rstrip("/")
        self.oauth_client_id = (
            cfg.get("oauth_client_id") or "app_EMoamEEZ73f0CkXaXp7hrann"
        )
        self.oauth_redirect_uri = (
            cfg.get("oauth_redirect_uri") or "http://localhost:1455/auth/callback"
        )
        self.ak_file = cfg.get("ak_file") or "ak.txt"
        self.rk_file = cfg.get("rk_file") or "rk.txt"
        self.token_json_dir = cfg.get("token_json_dir") or "codex_tokens"
        self.max_retries = int(cfg.get("max_retries", 3) or 3)
        self.retry_backoff = float(cfg.get("retry_backoff", 1) or 1)
        self.oauth_fallback_retries = int(cfg.get("oauth_fallback_retries", 3) or 3)
        self.oauth_otp_total_timeout = int(
            cfg.get("oauth_otp_total_timeout", 120) or 120
        )
        self.oauth_otp_poll_timeout = int(cfg.get("oauth_otp_poll_timeout", 15) or 15)
        self.oauth_otp_retry_sleep = float(cfg.get("oauth_otp_retry_sleep", 1.5) or 1.5)
        self.retry_on_registration_disallowed = _as_bool(
            cfg.get("retry_on_registration_disallowed", True)
        )
        self.registration_disallowed_backoff = float(
            cfg.get("registration_disallowed_backoff", 2) or 2
        )

    def _reset_session(self):
        impersonate, _, _, ua, sec_ch_ua = _random_chrome_version()
        self.ua = ua
        self.sec_ch_ua = sec_ch_ua
        self.session = curl_requests.Session(impersonate=impersonate, proxy=self.proxy)
        self.device_id = uuid.uuid4().hex
        self.auth_session_logging_id = uuid.uuid4().hex
        self.session.cookies.set("oai-did", self.device_id, domain="chatgpt.com")
        self._callback_url = None

    @staticmethod
    def _extract_error_code(resp):
        try:
            data = resp.json()
        except Exception:
            return None
        err = data.get("error") if isinstance(data, dict) else None
        if not isinstance(err, dict):
            return None
        code = err.get("code")
        return code if isinstance(code, str) and code else None

    def _is_tls_error(self, err) -> bool:
        msg = str(err).lower()
        return "tls" in msg or "ssl" in msg or "curl: (35)" in msg or "handshake" in msg

    def _sleep_retry(self, attempt: int):
        try:
            time.sleep(self.retry_backoff * (attempt + 1))
        except Exception:
            pass

    def _has_login_session_cookie(self) -> bool:
        try:
            for cookie in self.session.cookies:
                name = getattr(cookie, "name", None)
                cookie_name = name if isinstance(name, str) and name else str(cookie)
                if cookie_name == "login_session":
                    return True
        except Exception:
            return False
        return False

    def _bootstrap_oauth_session(self, authorize_params: dict) -> str | None:
        headers = {
            "User-Agent": self.ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Upgrade-Insecure-Requests": "1",
            "Referer": f"{self.BASE}/",
        }
        authorize_url = f"{self.oauth_issuer}/oauth/authorize"

        try:
            resp = self.session.get(
                authorize_url,
                params=authorize_params,
                headers=headers,
                allow_redirects=True,
                timeout=REQUEST_TIMEOUT,
            )
            final_url = str(resp.url)
            has_login_session = self._has_login_session_cookie()
            self._log(
                f"[OAuth] /oauth/authorize -> {resp.status_code}, login_session={'ok' if has_login_session else 'missing'}"
            )
        except Exception as e:
            self._log(f"[OAuth] /oauth/authorize 异常: {e}")
            return None

        if not self._has_login_session_cookie():
            oauth2_url = f"{self.oauth_issuer}/api/oauth/oauth2/auth"
            try:
                resp2 = self.session.get(
                    oauth2_url,
                    params=authorize_params,
                    headers=headers,
                    allow_redirects=True,
                    timeout=REQUEST_TIMEOUT,
                )
                final_url = str(resp2.url)
                self._log(
                    f"[OAuth] /api/oauth/oauth2/auth -> {resp2.status_code}, login_session={'ok' if self._has_login_session_cookie() else 'missing'}"
                )
            except Exception as e:
                self._log(f"[OAuth] /api/oauth/oauth2/auth 异常: {e}")
                return None

        if not final_url:
            return None

        return (
            final_url
            if final_url.startswith(self.oauth_issuer)
            else f"{self.oauth_issuer}/log-in"
        )

    def _json_headers(self):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "User-Agent": self.ua,
            "Origin": self.AUTH,
        }
        headers.update(_make_trace_headers())
        return headers

    def _html_headers(self, referer=None):
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": self.ua,
        }
        if referer:
            headers["Referer"] = referer
        headers.update(_make_trace_headers())
        return headers

    def visit_homepage(self):
        url = f"{self.BASE}/"
        self.session.get(url, headers=self._html_headers(), timeout=REQUEST_TIMEOUT)

    def get_csrf(self):
        url = f"{self.BASE}/api/auth/csrf"
        resp = self.session.get(
            url,
            headers={
                "Accept": "application/json",
                "Referer": f"{self.BASE}/",
                "User-Agent": self.ua,
            },
            timeout=REQUEST_TIMEOUT,
        )
        data = resp.json()
        token = data.get("csrfToken", "")
        if not token:
            raise RuntimeError("获取 CSRF 失败")
        return token

    def signin(self, email, csrf_token):
        url = f"{self.BASE}/api/auth/signin/openai"
        params = {
            "prompt": "login",
            "ext-oai-did": self.device_id,
            "auth_session_logging_id": self.auth_session_logging_id,
            "screen_hint": "login_or_signup",
            "login_hint": email,
        }
        form_data = {
            "callbackUrl": f"{self.BASE}/",
            "csrfToken": csrf_token,
            "json": "true",
        }
        resp = self.session.post(
            url,
            params=params,
            data=form_data,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": self.ua,
                "Referer": f"{self.BASE}/",
                "Origin": self.BASE,
            },
            timeout=REQUEST_TIMEOUT,
        )
        self._callback_url = None
        data = resp.json()
        authorize_url = data.get("url", "")
        if authorize_url:
            headers = {"Referer": f"{self.BASE}/", "User-Agent": self.ua}
            sentinel = build_sentinel_token(
                self.session,
                self.device_id,
                flow="authorize_continue",
                user_agent=self.ua,
                sec_ch_ua=self.sec_ch_ua,
            )
            if sentinel:
                self.session.headers.update({"x-guardian-sentinel": sentinel})
            self._callback_url = data.get("callbackUrl")
        if not authorize_url:
            raise RuntimeError("未获取到 authorize URL")
        return authorize_url

    def authorize(self, url):
        resp = self.session.get(
            url,
            headers=self._html_headers(referer=f"{self.BASE}/"),
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
        return str(resp.url)

    def callback(self, url=None):
        target = url or self._callback_url
        if not target:
            return None
        resp = self.session.get(
            target,
            headers=self._html_headers(),
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
        return str(resp.url)

    def _oauth_follow_for_code(
        self, start_url: str, referer: str | None = None, max_hops: int = 16
    ):
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": self.ua,
        }
        if referer:
            headers["Referer"] = referer

        current_url = start_url
        last_url = start_url
        for _ in range(max_hops):
            resp = self.session.get(
                current_url,
                headers=headers,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            )
            last_url = str(resp.url)
            code = _extract_code_from_url(last_url)
            if code:
                return code, last_url
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location", "")
                if not loc:
                    return None, last_url
                if loc.startswith("/"):
                    loc = f"{self.oauth_issuer}{loc}"
                code = _extract_code_from_url(loc)
                if code:
                    return code, loc
                current_url = loc
                headers["Referer"] = last_url
                continue
            return None, last_url
        return None, last_url

    def _oauth_allow_redirect_extract_code(self, url: str, referer: str | None = None):
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Upgrade-Insecure-Requests": "1",
            "User-Agent": self.ua,
        }
        if referer:
            headers["Referer"] = referer
        resp = self.session.get(
            url,
            headers=headers,
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT,
        )
        code = _extract_code_from_url(str(resp.url))
        if code:
            self._log("[OAuth] allow_redirect 命中最终 URL code")
            return code
        for r in getattr(resp, "history", []) or []:
            loc = r.headers.get("Location", "")
            code = _extract_code_from_url(loc) or _extract_code_from_url(str(r.url))
            if code:
                self._log("[OAuth] allow_redirect 命中 history code")
                return code
        return None

    def _decode_oauth_session_cookie(self):
        raw_val = self.session.cookies.get("oai-client-auth-session")
        if not raw_val:
            return None
        candidates = [raw_val]
        try:
            from urllib.parse import unquote

            decoded = unquote(raw_val)
            if decoded != raw_val:
                candidates.append(decoded)
        except Exception:
            pass

        for val in candidates:
            try:
                if (val.startswith('"') and val.endswith('"')) or (
                    val.startswith("'") and val.endswith("'")
                ):
                    val = val[1:-1]
                part = val.split(".")[0] if "." in val else val
                pad = 4 - len(part) % 4
                if pad != 4:
                    part += "=" * pad
                raw = base64.urlsafe_b64decode(part)
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                continue
        return None

    def _oauth_submit_workspace_and_org(self, consent_url: str):
        session_data = self._decode_oauth_session_cookie()
        if not session_data:
            cookie_names = list(self.session.cookies.keys())
            self._log(
                f"[OAuth] 无法解码 oai-client-auth-session, cookies={cookie_names[:12]}"
            )
            return None

        workspaces = session_data.get("workspaces", [])
        if not workspaces:
            self._log("[OAuth] session 中没有 workspace 信息")
            return None

        workspace_id = (workspaces[0] or {}).get("id")
        if not workspace_id:
            self._log("[OAuth] workspace_id 为空")
            return None

        h = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": self.oauth_issuer,
            "Referer": consent_url,
            "User-Agent": self.ua,
            "oai-device-id": self.device_id,
        }
        h.update(_make_trace_headers())

        resp = self.session.post(
            f"{self.oauth_issuer}/api/accounts/workspace/select",
            json={"workspace_id": workspace_id},
            headers=h,
            allow_redirects=False,
            timeout=REQUEST_TIMEOUT,
        )
        self._log(f"[OAuth] workspace/select -> {resp.status_code}")

        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get("Location", "")
            if loc.startswith("/"):
                loc = f"{self.oauth_issuer}{loc}"
            code = _extract_code_from_url(loc)
            if code:
                return code
            code, _ = self._oauth_follow_for_code(loc, referer=consent_url)
            if not code:
                code = self._oauth_allow_redirect_extract_code(loc, referer=consent_url)
            return code

        if resp.status_code != 200:
            self._log(f"[OAuth] workspace/select 失败: {resp.status_code}")
            return None

        try:
            ws_data = resp.json()
        except Exception:
            self._log("[OAuth] workspace/select 响应不是 JSON")
            return None

        ws_next = ws_data.get("continue_url", "")
        orgs = ws_data.get("data", {}).get("orgs", [])
        ws_page = (ws_data.get("page") or {}).get("type", "")
        self._log(
            f"[OAuth] workspace/select page={ws_page or '-'} next={(ws_next or '-')[:140]}"
        )

        org_id = None
        project_id = None
        if orgs:
            org_id = (orgs[0] or {}).get("id")
            projects = (orgs[0] or {}).get("projects", [])
            if projects:
                project_id = (projects[0] or {}).get("id")

        if org_id:
            org_body = {"org_id": org_id}
            if project_id:
                org_body["project_id"] = project_id

            h_org = dict(h)
            if ws_next:
                h_org["Referer"] = (
                    ws_next
                    if ws_next.startswith("http")
                    else f"{self.oauth_issuer}{ws_next}"
                )

            resp_org = self.session.post(
                f"{self.oauth_issuer}/api/accounts/organization/select",
                json=org_body,
                headers=h_org,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            )
            self._log(f"[OAuth] organization/select -> {resp_org.status_code}")
            if resp_org.status_code in (301, 302, 303, 307, 308):
                loc = resp_org.headers.get("Location", "")
                if loc.startswith("/"):
                    loc = f"{self.oauth_issuer}{loc}"
                code = _extract_code_from_url(loc)
                if code:
                    return code
                code, _ = self._oauth_follow_for_code(loc, referer=h_org.get("Referer"))
                if not code:
                    code = self._oauth_allow_redirect_extract_code(
                        loc, referer=h_org.get("Referer")
                    )
                return code

            if resp_org.status_code == 200:
                try:
                    org_data = resp_org.json()
                except Exception:
                    self._log("[OAuth] organization/select 响应不是 JSON")
                    return None

                org_next = org_data.get("continue_url", "")
                org_page = (org_data.get("page") or {}).get("type", "")
                self._log(
                    f"[OAuth] organization/select page={org_page or '-'} next={(org_next or '-')[:140]}"
                )
                if org_next:
                    if org_next.startswith("/"):
                        org_next = f"{self.oauth_issuer}{org_next}"
                    code, _ = self._oauth_follow_for_code(
                        org_next, referer=h_org.get("Referer")
                    )
                    if not code:
                        code = self._oauth_allow_redirect_extract_code(
                            org_next, referer=h_org.get("Referer")
                        )
                    return code

        if ws_next:
            if ws_next.startswith("/"):
                ws_next = f"{self.oauth_issuer}{ws_next}"
            code, _ = self._oauth_follow_for_code(ws_next, referer=consent_url)
            if not code:
                code = self._oauth_allow_redirect_extract_code(
                    ws_next, referer=consent_url
                )
            return code

        return None

    def perform_codex_oauth_login_http(
        self, email: str, password: str, mail_token: str | None = None
    ):
        if not self.enable_oauth:
            return None

        self.session.cookies.set("oai-did", self.device_id, domain=".auth.openai.com")
        self.session.cookies.set("oai-did", self.device_id, domain="auth.openai.com")

        self._log("[OAuth] 开始执行 Codex OAuth 纯协议流程...")

        code_verifier, code_challenge = _generate_pkce()
        state = secrets.token_urlsafe(24)

        authorize_params = {
            "response_type": "code",
            "client_id": self.oauth_client_id,
            "redirect_uri": self.oauth_redirect_uri,
            "scope": "openid profile email offline_access",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        self._log("[OAuth] 1/7 GET /oauth/authorize")
        continue_referer = self._bootstrap_oauth_session(authorize_params)
        if not continue_referer:
            self._log("[OAuth] bootstrap 失败")
            return None
        self._log(f"[OAuth] continue_referer={continue_referer}")

        sentinel_authorize = build_sentinel_token(
            self.session,
            self.device_id,
            flow="authorize_continue",
            user_agent=self.ua,
            sec_ch_ua=self.sec_ch_ua,
        )
        if not sentinel_authorize:
            self._log("[OAuth] authorize_continue 的 sentinel token 获取失败")
            return None

        headers_continue = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": self.oauth_issuer,
            "Referer": continue_referer,
            "User-Agent": self.ua,
            "oai-device-id": self.device_id,
            "openai-sentinel-token": sentinel_authorize,
        }
        headers_continue.update(_make_trace_headers())

        self._log("[OAuth] 2/7 POST /api/accounts/authorize/continue")
        resp_continue = self.session.post(
            f"{self.oauth_issuer}/api/accounts/authorize/continue",
            json={"username": {"kind": "email", "value": email}},
            headers=headers_continue,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        self._log(f"[OAuth] /authorize/continue -> {resp_continue.status_code}")
        if resp_continue.status_code == 400 and "invalid_auth_step" in (
            resp_continue.text or ""
        ):
            self._log("[OAuth] invalid_auth_step，重新 bootstrap...")
            continue_referer = self._bootstrap_oauth_session(authorize_params)
            if not continue_referer:
                return None
            headers_continue["Referer"] = continue_referer
            headers_continue.update(_make_trace_headers())
            resp_continue = self.session.post(
                f"{self.oauth_issuer}/api/accounts/authorize/continue",
                json={"username": {"kind": "email", "value": email}},
                headers=headers_continue,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
            )
            self._log(
                f"[OAuth] /authorize/continue(重试) -> {resp_continue.status_code}"
            )
        if resp_continue.status_code != 200:
            return None

        continue_data = resp_continue.json()
        continue_url = continue_data.get("continue_url", "")
        page_type = (continue_data.get("page") or {}).get("type", "")
        self._log(
            f"[OAuth] continue page={page_type or '-'} next={(continue_url or '-')[:140]}"
        )

        sentinel_pwd = build_sentinel_token(
            self.session,
            self.device_id,
            flow="password_verify",
            user_agent=self.ua,
            sec_ch_ua=self.sec_ch_ua,
        )
        if not sentinel_pwd:
            self._log("[OAuth] password_verify 的 sentinel token 获取失败")
            return None

        headers_verify = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": self.oauth_issuer,
            "Referer": f"{self.oauth_issuer}/log-in/password",
            "User-Agent": self.ua,
            "oai-device-id": self.device_id,
            "openai-sentinel-token": sentinel_pwd,
        }
        headers_verify.update(_make_trace_headers())

        self._log("[OAuth] 3/7 POST /api/accounts/password/verify")
        resp_verify = self.session.post(
            f"{self.oauth_issuer}/api/accounts/password/verify",
            json={"password": password},
            headers=headers_verify,
            timeout=REQUEST_TIMEOUT,
            allow_redirects=False,
        )
        self._log(f"[OAuth] /password/verify -> {resp_verify.status_code}")
        if resp_verify.status_code != 200:
            return None

        verify_data = resp_verify.json()
        continue_url = verify_data.get("continue_url", "") or continue_url
        page_type = (verify_data.get("page") or {}).get("type", "")
        self._log(
            f"[OAuth] verify page={page_type or '-'} next={(continue_url or '-')[:140]}"
        )

        need_oauth_otp = (
            page_type == "email_otp_verification"
            or "email-verification" in (continue_url or "")
            or "email-otp" in (continue_url or "")
        )
        if need_oauth_otp:
            self._log("[OAuth] 4/7 检测到邮箱 OTP 验证")
            if not mail_token:
                self._log("[OAuth] 缺少 mail_token，无法执行 OTP 校验")
                return None
            headers_otp = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": self.oauth_issuer,
                "Referer": f"{self.oauth_issuer}/email-verification",
                "User-Agent": self.ua,
                "oai-device-id": self.device_id,
            }
            headers_otp.update(_make_trace_headers())
            tried_codes = set()
            otp_deadline = time.time() + self.oauth_otp_total_timeout
            otp_success = False
            while time.time() < otp_deadline and not otp_success:
                code = self.email_provider.wait_for_otp(
                    mail_token,
                    timeout=self.oauth_otp_poll_timeout,
                    stop_event=None,
                )
                if not code:
                    time.sleep(self.oauth_otp_retry_sleep)
                    continue
                if code in tried_codes:
                    time.sleep(self.oauth_otp_retry_sleep)
                    continue
                tried_codes.add(code)

                resp_otp = self.session.post(
                    f"{self.oauth_issuer}/api/accounts/email-otp/validate",
                    json={"code": code},
                    headers=headers_otp,
                    timeout=REQUEST_TIMEOUT,
                    allow_redirects=False,
                )
                self._log(f"[OAuth] /email-otp/validate -> {resp_otp.status_code}")
                if resp_otp.status_code == 200:
                    otp_success = True
                    otp_data = resp_otp.json()
                    continue_url = otp_data.get("continue_url", "") or continue_url
                    page_type = (otp_data.get("page") or {}).get(
                        "type", ""
                    ) or page_type
                    break
                time.sleep(self.oauth_otp_retry_sleep)
            if not otp_success:
                self._log("[OAuth] OAuth 阶段 OTP 验证失败")
                return None

        consent_url = continue_url
        if consent_url and consent_url.startswith("/"):
            consent_url = f"{self.oauth_issuer}{consent_url}"
        code = _extract_code_from_url(consent_url) if consent_url else None
        if consent_url:
            self._log(f"[OAuth] consent_url={consent_url[:180]}")
        if not code and consent_url:
            self._log("[OAuth] 5/7 跟随 continue_url 提取 code")
            code, _ = self._oauth_follow_for_code(
                consent_url, referer=f"{self.oauth_issuer}/log-in/password"
            )
        consent_hint = (
            ("consent" in (consent_url or ""))
            or ("sign-in-with-chatgpt" in (consent_url or ""))
            or ("workspace" in (consent_url or ""))
            or ("organization" in (consent_url or ""))
            or ("consent" in page_type)
            or ("organization" in page_type)
        )
        if not code and consent_hint:
            if not consent_url:
                consent_url = f"{self.oauth_issuer}/sign-in-with-chatgpt/codex/consent"
            self._log("[OAuth] 6/7 执行 workspace/org 选择")
            code = self._oauth_submit_workspace_and_org(consent_url)

        if not code:
            fallback_consent = f"{self.oauth_issuer}/sign-in-with-chatgpt/codex/consent"
            for retry in range(self.oauth_fallback_retries):
                if retry > 0:
                    self._log(
                        f"[OAuth] 6/7 回退 consent 路径重试 (尝试 {retry + 1}/{self.oauth_fallback_retries})"
                    )
                    time.sleep(0.5)
                else:
                    self._log("[OAuth] 6/7 回退 consent 路径重试")
                code = self._oauth_submit_workspace_and_org(fallback_consent)
                if code:
                    break
                code, _ = self._oauth_follow_for_code(
                    fallback_consent, referer=f"{self.oauth_issuer}/log-in/password"
                )
                if code:
                    break

        if not code:
            self._log("[OAuth] 未获取到 authorization code")
            return None

        self._log("[OAuth] 7/7 POST /oauth/token")
        token_resp = self.session.post(
            f"{self.oauth_issuer}/oauth/token",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": self.ua,
            },
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.oauth_redirect_uri,
                "client_id": self.oauth_client_id,
                "code_verifier": code_verifier,
            },
            timeout=REQUEST_TIMEOUT,
        )
        if token_resp.status_code != 200:
            self._log(
                f"[OAuth] token 交换失败: {token_resp.status_code} {token_resp.text[:200]}"
            )
            return None
        data = token_resp.json()
        if not data.get("access_token"):
            self._log("[OAuth] token 响应缺少 access_token")
            return None
        self._log("[OAuth] Codex Token 获取成功")
        return data

    def _preflight(self):
        try:
            self.session.get(self.BASE, timeout=REQUEST_TIMEOUT)
            self.session.get(self.AUTH, timeout=REQUEST_TIMEOUT)
        except Exception as e:
            self._log(f"[!] 预热失败: {str(e)}")

    def _log(self, msg):
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(msg)

    def register_one(self, stop_event=None, output_path=None):
        for attempt in range(self.max_retries):
            attempt_start = time.time()
            stage_start = attempt_start
            stage_times: dict[str, float] = {}

            def mark_stage(stage: str):
                nonlocal stage_start
                now = time.time()
                stage_times[stage] = round(now - stage_start, 3)
                stage_start = now

            def log_stat(
                result: str,
                reason: str | None = None,
                stage: str | None = None,
                status_code: int | None = None,
            ):
                payload: dict[str, object] = {
                    "result": result,
                    "attempt": attempt + 1,
                    "total_s": round(time.time() - attempt_start, 3),
                }
                if reason:
                    payload["reason"] = reason
                if stage:
                    payload["stage"] = stage
                if status_code is not None:
                    payload["status"] = status_code
                if stage_times:
                    payload["stages"] = stage_times
                self._log(f"[STAT] {json.dumps(payload, ensure_ascii=False)}")

            try:
                if stop_event and stop_event.is_set():
                    self._log("[-] 任务已停止，跳过")
                    return None, None
                if attempt > 0:
                    self._log(f"[!] 重试注册 (尝试 {attempt + 1}/{self.max_retries})")
                    self._sleep_retry(attempt - 1)

                self._preflight()
                mark_stage("preflight")
                email, email_pwd, mail_token = self.email_provider.create_email()
                mail_token_value: str | None = None
                if isinstance(mail_token, dict):
                    mail_token_value = (
                        mail_token.get("email") or mail_token.get("address") or email
                    )
                elif isinstance(mail_token, str):
                    mail_token_value = mail_token
                else:
                    mail_token_value = email
                self._log(f"[+] 创建邮箱: {email}")
                mark_stage("email")

                password = _generate_password()
                name = _random_name()
                birthdate = _random_birthdate()

                self._log(f"[+] 开始注册: {email}")

                self.visit_homepage()
                csrf = self.get_csrf()
                auth_url = self.signin(email, csrf)
                final_url = self.authorize(auth_url)
                final_path = urlparse(final_url).path
                mark_stage("authorize")

                need_otp = False

                if "create-account/password" in final_path:
                    resp = None
                    for _ in range(RETRY_TIMES + 1):
                        resp = self.session.post(
                            f"{self.AUTH}/api/accounts/user/register",
                            json={"username": email, "password": password},
                            headers=self._json_headers(),
                            timeout=REQUEST_TIMEOUT,
                        )
                        if resp.status_code == 200:
                            break

                    if resp is None:
                        self._log("[-] 注册失败: 无响应")
                        log_stat(
                            "fail", reason="register_no_response", stage="register"
                        )
                        return False, email
                    status_code = resp.status_code
                    if status_code != 200:
                        error_code = self._extract_error_code(resp)
                        if (
                            error_code == "registration_disallowed"
                            and self.retry_on_registration_disallowed
                            and attempt < self.max_retries - 1
                        ):
                            self._log("[!] registration_disallowed，准备重试并重置会话")
                            log_stat(
                                "retry",
                                reason="registration_disallowed",
                                stage="register",
                                status_code=status_code,
                            )
                            time.sleep(self.registration_disallowed_backoff)
                            self._reset_session()
                            continue
                        self._log(f"[-] 注册失败: {status_code} {resp.text[:200]}")
                        log_stat(
                            "fail",
                            reason="register_failed",
                            stage="register",
                            status_code=status_code,
                        )
                        return False, email

                    self._log("[+] 发送验证码")
                    self.session.get(
                        f"{self.AUTH}/api/accounts/email-otp/send",
                        timeout=REQUEST_TIMEOUT,
                    )
                    need_otp = True
                    mark_stage("register")
                elif "email-verification" in final_path or "email-otp" in final_path:
                    need_otp = True
                elif "about-you" in final_path:
                    resp = self.session.post(
                        f"{self.AUTH}/api/accounts/create_account",
                        json={"name": name, "birthdate": birthdate},
                        headers=self._json_headers(),
                        timeout=REQUEST_TIMEOUT,
                    )
                    if resp.status_code != 200:
                        error_code = self._extract_error_code(resp)
                        if (
                            error_code == "registration_disallowed"
                            and self.retry_on_registration_disallowed
                            and attempt < self.max_retries - 1
                        ):
                            self._log("[!] registration_disallowed，准备重试并重置会话")
                            log_stat(
                                "retry",
                                reason="registration_disallowed",
                                stage="create_account",
                                status_code=resp.status_code,
                            )
                            time.sleep(self.registration_disallowed_backoff)
                            self._reset_session()
                            continue
                        self._log(
                            f"[-] 创建账号失败: {resp.status_code} {resp.text[:200]}"
                        )
                        log_stat(
                            "fail",
                            reason="create_account_failed",
                            stage="create_account",
                            status_code=resp.status_code,
                        )
                        return False, email
                    self.callback()
                    mark_stage("create_account")
                    log_stat("success", stage="done")
                    return True, email
                elif "callback" in final_path or "chatgpt.com" in final_url:
                    return True, email
                else:
                    self._log(f"[!] 未知跳转: {final_url}")
                    need_otp = True

                if need_otp:
                    self._log("[+] 等待验证码...")
                    otp_code = self.email_provider.wait_for_otp(
                        mail_token, stop_event=stop_event
                    )

                    if not otp_code:
                        self._log("[-] 未收到验证码")
                        log_stat("fail", reason="otp_missing", stage="otp_fetch")
                        return False, email

                    self._log(f"[+] 验证码: {otp_code}")

                    resp = None
                    for _ in range(RETRY_TIMES + 1):
                        resp = self.session.post(
                            f"{self.AUTH}/api/accounts/email-otp/validate",
                            json={"code": otp_code},
                            headers=self._json_headers(),
                            timeout=REQUEST_TIMEOUT,
                        )
                        if resp.status_code == 200:
                            break

                    if resp is None:
                        self._log("[-] 验证码校验失败: 无响应")
                        log_stat("fail", reason="otp_no_response", stage="otp_validate")
                        return False, email
                    status_code = resp.status_code
                    if status_code != 200:
                        self._log(
                            f"[-] 验证码校验失败: {status_code} {resp.text[:200]}"
                        )
                        log_stat(
                            "fail",
                            reason="otp_validate_failed",
                            stage="otp_validate",
                            status_code=status_code,
                        )
                        return False, email
                    mark_stage("otp")

                resp = None
                for _ in range(RETRY_TIMES + 1):
                    resp = self.session.post(
                        f"{self.AUTH}/api/accounts/create_account",
                        json={"name": name, "birthdate": birthdate},
                        headers=self._json_headers(),
                        timeout=REQUEST_TIMEOUT,
                    )
                    if resp.status_code == 200:
                        break

                if resp is None:
                    self._log("[-] 创建账号失败: 无响应")
                    log_stat(
                        "fail", reason="create_no_response", stage="create_account"
                    )
                    return False, email
                status_code = resp.status_code
                if status_code == 200:
                    self._log(f"[✓] 注册成功: {email}")

                    tokens = None
                    oauth_ok = True
                    if self.enable_oauth:
                        self._log("[OAuth] 开始获取 Codex Token...")
                        tokens = self.perform_codex_oauth_login_http(
                            email,
                            password,
                            mail_token=str(mail_token_value)
                            if mail_token_value
                            else None,
                        )
                        oauth_ok = bool(tokens and tokens.get("access_token"))
                        if oauth_ok and isinstance(tokens, dict):
                            token_path = _save_codex_tokens(
                                email,
                                tokens,
                                self.ak_file,
                                self.rk_file,
                                self.token_json_dir,
                            )
                            self._log("[OAuth] Token 已保存")
                            _enqueue_sub2api_push(email, tokens, log_callback=self._log)
                            mark_stage("oauth")
                        else:
                            if self.oauth_required:
                                self._log("[OAuth] 获取失败 (oauth_required=true)")
                                if attempt < self.max_retries - 1:
                                    self._log("[OAuth] 准备重试整个流程")
                                    log_stat(
                                        "retry", reason="oauth_failed", stage="oauth"
                                    )
                                    continue
                                log_stat("fail", reason="oauth_failed", stage="oauth")
                                return False, email
                            self._log("[OAuth] 获取失败，按配置继续")

                    if output_path:
                        dir_name = os.path.dirname(output_path)
                        if dir_name:
                            os.makedirs(dir_name, exist_ok=True)
                        file_path = output_path
                    else:
                        file_path = "registered_accounts.txt"

                    with _file_lock:
                        with open(file_path, "a", encoding="utf-8") as f:
                            f.write(
                                f"{email}----{password}----{email_pwd}----oauth={'ok' if oauth_ok else 'fail'}\n"
                            )

                    log_stat("success", stage="done")
                    return True, email
                else:
                    error_code = self._extract_error_code(resp)
                    if (
                        error_code == "registration_disallowed"
                        and self.retry_on_registration_disallowed
                        and attempt < self.max_retries - 1
                    ):
                        self._log("[!] registration_disallowed，准备重试并重置会话")
                        log_stat(
                            "retry",
                            reason="registration_disallowed",
                            stage="create_account",
                            status_code=status_code,
                        )
                        time.sleep(self.registration_disallowed_backoff)
                        self._reset_session()
                        continue
                    self._log(f"[-] 创建账号失败: {status_code} {resp.text[:200]}")
                    log_stat(
                        "fail",
                        reason="create_account_failed",
                        stage="create_account",
                        status_code=status_code,
                    )
                    return False, email

            except Exception as e:
                if self._is_tls_error(e) and attempt < self.max_retries - 1:
                    self._log(f"[!] TLS/SSL 异常，准备重试: {str(e)[:120]}")
                    log_stat("retry", reason="tls_error", stage="exception")
                    continue
                self._log(f"[-] 异常: {str(e)}")
                log_stat("fail", reason="exception", stage="exception")
                return False, None

        return False, None


def run_batch(
    count,
    workers,
    email_provider,
    proxy,
    log_callback=None,
    stop_event=None,
    progress_callback=None,
    output_path=None,
    upload_api_url=None,
    upload_api_token=None,
    token_json_dir=None,
    email_pool=None,
):
    """批量注册入口"""
    success_count = 0
    fail_count = 0
    done_count = 0
    counter_lock = threading.Lock()

    provider = (email_provider or "duckmail").lower()
    supported = supported_providers()
    if provider not in supported and log_callback:
        log_callback(f"[!] 当前仅支持 {', '.join(supported)}，已忽略 {email_provider}")
        provider = "duckmail"

    _pool_override = (
        email_pool if provider in {"cloudflare", "cf"} and email_pool else None
    )

    def register_task(idx):
        nonlocal success_count, fail_count, done_count
        if stop_event and stop_event.is_set():
            return None
        if log_callback:
            log_callback(f"[{idx}/{count}] 开始任务")

        reg = ChatGPTRegister(
            proxy=proxy, log_callback=log_callback, provider_name=provider
        )
        if _pool_override:
            normalize = getattr(reg.email_provider, "_normalize_pool", None)
            if callable(normalize):
                setattr(reg.email_provider, "address_pool", normalize(_pool_override))
        result, email = reg.register_one(stop_event=stop_event, output_path=output_path)

        with counter_lock:
            done_count += 1
            if result is True:
                success_count += 1
            elif result is False:
                fail_count += 1
            if progress_callback:
                progress_callback(done_count, success_count, fail_count, count)

        if (
            result is True
            and email
            and upload_api_url
            and upload_api_token
            and token_json_dir
        ):
            token_base = (
                token_json_dir
                if os.path.isabs(token_json_dir)
                else os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), token_json_dir
                )
            )
            token_path = os.path.join(token_base, f"{email}.json")
            if os.path.exists(token_path):
                _upload_token_json_to_cpa(
                    token_path, upload_api_url, upload_api_token, log_callback
                )
            else:
                if log_callback:
                    log_callback("[CPA] 未找到 token JSON，跳过上传")

        return result

    if workers == 1:
        for i in range(1, count + 1):
            if stop_event and stop_event.is_set():
                break
            register_task(i)
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = []
            for i in range(1, count + 1):
                if stop_event and stop_event.is_set():
                    break
                futures.append(executor.submit(register_task, i))
            for future in as_completed(futures):
                future.result()

    if log_callback:
        log_callback(f"\n[完成] 成功: {success_count}, 失败: {fail_count}")

    return {"success": success_count, "fail": fail_count}
