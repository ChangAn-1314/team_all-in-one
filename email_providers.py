import json
import os
import random
import re
import string
import time
import threading
from urllib.parse import quote

from curl_cffi import requests as curl_requests

REQUEST_TIMEOUT = 20

_cf_pool_lock = threading.Lock()
_cf_pool_index = [0]


def _load_config():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(base_dir, "config.json")
    cfg = {
        "gptmail_api_key": "",
        "gptmail_base": "https://mail.chatgpt.org.uk",
        "npcmail_api_key": "",
        "npcmail_base": "https://dash.xphdfs.me",
        "npcmail_domain": "",
        "cmail_api_key": "",
        "cmail_base": "",
        "cmail_domain": "",
        "cmail_expiry_days": 7,
        "duckmail_api_base": "https://api.duckmail.sbs",
        "mailtm_api_base": "https://api.mail.tm",
        "cloudflare_worker_url": "",
        "cloudflare_domain": "",
        "cloudflare_address_pool": [],
        "cloudflare_use_plus": True,
        "cloudflare_plus_length": 6,
    }
    if os.path.exists(config_path):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def _extract_verification_code(email_content: str):
    if not email_content:
        return None
    html_code = re.search(
        r"<div[^>]*class=\"code\"[^>]*>(\d{6})</div>",
        email_content,
        re.IGNORECASE,
    )
    if html_code:
        return html_code.group(1)
    patterns = [
        r"Verification\s+code:?\s*(\d{6})",
        r"code is\s*(\d{6})",
        r"Verification\s+code:+\s*(\d{6})",
        r"代码为[:：]?\s*(\d{6})",
        r"验证码[:：]?\s*(\d{6})",
        r">\s*(\d{6})\s*<",
        r"(?<![#&])\b(\d{6})\b",
    ]
    for pattern in patterns:
        matches = re.findall(pattern, email_content, re.IGNORECASE)
        for code in matches:
            if code == "177010":
                continue
            return code
    return None


from typing import Optional


class BaseEmailProvider:
    def __init__(self, proxy=None, config=None):
        self.proxy = proxy
        self.config = config or _load_config()

    def create_email(self):
        raise NotImplementedError

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        raise NotImplementedError

    def wait_for_code(self, email_address: Optional[str] = None, timeout: int = 120):
        return None


class ProviderAwareMailClient:
    def __init__(
        self, provider: BaseEmailProvider, mail_token, default_timeout: int = 120
    ):
        self.provider = provider
        self.mail_token = mail_token
        self.default_timeout = default_timeout

    def wait_for_code(
        self, email_address: Optional[str] = None, timeout: Optional[int] = None
    ):
        resolved_timeout = self.default_timeout if timeout is None else timeout
        if email_address is not None:
            result = self.provider.wait_for_code(
                email_address, timeout=resolved_timeout
            )
            if result:
                return result
        return self.provider.wait_for_otp(self.mail_token, timeout=resolved_timeout)


class DuckMailProvider(BaseEmailProvider):
    def __init__(self, proxy=None, config=None):
        super().__init__(proxy=proxy, config=config)
        self.api_base = (
            self.config.get("duckmail_api_base") or "https://api.duckmail.sbs"
        ).rstrip("/")
        self.session = curl_requests.Session(impersonate="chrome120", proxy=proxy)
        self._processed_ids = set()

    def create_email(self):
        chars = string.ascii_lowercase + string.digits
        local = "".join(random.choice(chars) for _ in range(12))
        tag = (self.config.get("email_tag") or "").strip()
        if tag:
            local = f"{local}{tag}"
        email = f"{local}@duckmail.sbs"
        password = "".join(random.choice(chars) for _ in range(12))

        resp = self.session.post(
            f"{self.api_base}/api/emails",
            json={"username": local, "domain": "duckmail.sbs", "password": password},
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code not in (200, 201):
            raise RuntimeError(f"DuckMail 创建邮箱失败: {resp.status_code}")

        token_resp = self.session.post(
            f"{self.api_base}/api/auth/login",
            json={"username": email, "password": password},
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        token_data = token_resp.json()
        mail_token = token_data.get("token", "")
        if not mail_token:
            raise RuntimeError("DuckMail 获取 token 失败")
        return email, password, mail_token

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        start = time.time()
        while time.time() - start < timeout:
            if stop_event and stop_event.is_set():
                return None
            resp = self.session.get(
                f"{self.api_base}/api/emails",
                headers={"Authorization": f"Bearer {mail_token}"},
                timeout=REQUEST_TIMEOUT,
            )
            messages = resp.json()
            if messages:
                msg_id = messages[0].get("id")
                if msg_id in self._processed_ids:
                    time.sleep(3)
                    continue
                self._processed_ids.add(msg_id)
                detail_resp = self.session.get(
                    f"{self.api_base}/api/emails/{msg_id}",
                    headers={"Authorization": f"Bearer {mail_token}"},
                    timeout=REQUEST_TIMEOUT,
                )
                content = detail_resp.json().get("body", "")
                code = _extract_verification_code(content)
                if code:
                    return code
            time.sleep(3)
        return None


class MailTmProvider(BaseEmailProvider):
    def __init__(self, proxy=None, config=None):
        super().__init__(proxy=proxy, config=config)
        self.api_base = (
            self.config.get("mailtm_api_base") or "https://api.mail.tm"
        ).rstrip("/")
        self.session = curl_requests.Session(impersonate="chrome120", proxy=proxy)
        self._processed_ids = set()

    def _pick_domain(self):
        resp = self.session.get(f"{self.api_base}/domains", timeout=REQUEST_TIMEOUT)
        data = resp.json()
        items = data.get("hydra:member") or data.get("member") or []
        for item in items:
            domain = item.get("domain")
            if domain:
                return domain
        raise RuntimeError("MailTM 无可用域名")

    def create_email(self):
        chars = string.ascii_lowercase + string.digits
        local = "".join(random.choice(chars) for _ in range(10))
        tag = (self.config.get("email_tag") or "").strip()
        if tag:
            local = f"{local}{tag}"
        domain = self._pick_domain()
        email = f"{local}@{domain}"
        password = "".join(random.choice(chars) for _ in range(12))

        res = self.session.post(
            f"{self.api_base}/accounts",
            json={"address": email, "password": password},
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        if res.status_code not in (200, 201):
            raise RuntimeError(f"MailTM 创建账号失败: {res.status_code}")

        token_res = self.session.post(
            f"{self.api_base}/token",
            json={"address": email, "password": password},
            headers={"Content-Type": "application/json"},
            timeout=REQUEST_TIMEOUT,
        )
        token_data = token_res.json()
        mail_token = token_data.get("token", "")
        if not mail_token:
            raise RuntimeError("MailTM 获取 token 失败")
        return email, password, mail_token

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        start = time.time()
        headers = {"Authorization": f"Bearer {mail_token}"}
        while time.time() - start < timeout:
            if stop_event and stop_event.is_set():
                return None
            resp = self.session.get(
                f"{self.api_base}/messages", headers=headers, timeout=REQUEST_TIMEOUT
            )
            data = resp.json()
            items = data.get("hydra:member") or data.get("member") or []
            if items:
                msg_id = items[0].get("id")
                if msg_id:
                    if msg_id in self._processed_ids:
                        time.sleep(3)
                        continue
                    self._processed_ids.add(msg_id)
                    detail = self.session.get(
                        f"{self.api_base}/messages/{msg_id}",
                        headers=headers,
                        timeout=REQUEST_TIMEOUT,
                    ).json()
                    content = detail.get("text") or detail.get("html") or ""
                    code = _extract_verification_code(content)
                    if code:
                        return code
            time.sleep(3)
        return None


class GPTMailProvider(BaseEmailProvider):
    def __init__(self, proxy=None, config=None):
        super().__init__(proxy=proxy, config=config)
        self.api_key = self.config.get("gptmail_api_key") or ""
        self.api_base = (
            self.config.get("gptmail_base") or "https://mail.chatgpt.org.uk"
        ).rstrip("/")
        self.session = curl_requests.Session(impersonate="chrome120", proxy=proxy)
        self._processed_ids = set()

    def create_email(self):
        if not self.api_key:
            raise RuntimeError("GPTMail API Key 未配置")
        max_retries = 5
        chars = string.ascii_lowercase + string.digits
        for attempt in range(max_retries):
            tag = (self.config.get("email_tag") or "").strip()
            prefix = "t" + "".join(random.choices(chars, k=10))
            if tag:
                prefix = f"{prefix}{tag}"
            res = self.session.post(
                f"{self.api_base}/api/generate-email",
                json={"prefix": prefix},
                headers={"X-API-Key": self.api_key},
                timeout=REQUEST_TIMEOUT,
            )
            if res.status_code == 200:
                data = res.json()
                if data.get("success") and data.get("data", {}).get("email"):
                    email = data["data"]["email"]
                    password = "".join(random.choice(chars) for _ in range(12))
                    return email, password, {"provider": "gptmail", "email": email}
            time.sleep(1)
        raise RuntimeError("GPTMail 创建邮箱失败")

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        token = mail_token
        if isinstance(mail_token, dict):
            token = mail_token.get("email")
        if not token:
            return None
        start = time.time()
        while time.time() - start < timeout:
            if stop_event and stop_event.is_set():
                return None
            res = self.session.get(
                f"{self.api_base}/api/emails",
                params={"email": token},
                headers={"X-API-Key": self.api_key},
                timeout=REQUEST_TIMEOUT,
            )
            if res.status_code == 200:
                data = res.json()
                msgs = (
                    data.get("data", {}).get("emails", [])
                    if data.get("success")
                    else []
                )
                if msgs:
                    first = msgs[0]
                    msg_id = (
                        first.get("id") or first.get("@id") or first.get("message_id")
                    )
                    if msg_id and msg_id in self._processed_ids:
                        time.sleep(3)
                        continue
                    if msg_id:
                        self._processed_ids.add(msg_id)
                    inline = (
                        first.get("text") or first.get("html") or first.get("raw") or ""
                    )
                    code = _extract_verification_code(inline)
                    if code:
                        return code
                    if msg_id:
                        detail = self.session.get(
                            f"{self.api_base}/api/email/{msg_id}",
                            headers={"X-API-Key": self.api_key},
                            timeout=REQUEST_TIMEOUT,
                        ).json()
                        content = (
                            detail.get("text")
                            or detail.get("html")
                            or detail.get("content")
                            or ""
                        )
                        code = _extract_verification_code(content)
                        if code:
                            return code
            time.sleep(3)
        return None


class NPCMailProvider(BaseEmailProvider):
    def __init__(self, proxy=None, config=None):
        super().__init__(proxy=proxy, config=config)
        self.api_key = (
            self.config.get("npcmail_api_key") or self.config.get("cmail_api_key") or ""
        ).strip()
        self.api_base = (
            self.config.get("npcmail_base") or self.config.get("cmail_base") or ""
        ).rstrip("/")
        self.domain = (
            self.config.get("npcmail_domain") or self.config.get("cmail_domain") or ""
        ).strip()
        try:
            self.expiry_days = int(self.config.get("cmail_expiry_days") or 7)
        except Exception:
            self.expiry_days = 7
        self.session = curl_requests.Session(impersonate="chrome120", proxy=proxy)

    def create_email(self):
        if not self.api_key or not self.api_base:
            raise RuntimeError("NPCmail API 配置不完整")
        payload: dict[str, object] = {
            "count": 1,
            "expiryDays": int(self.expiry_days),
        }
        if self.domain:
            payload["domain"] = str(self.domain)
        res = self.session.post(
            f"{self.api_base}/api/public/batch-create-emails",
            json=payload,
            headers={"X-API-Key": self.api_key},
            timeout=REQUEST_TIMEOUT,
        )
        if res.status_code != 200:
            raise RuntimeError(f"NPCmail HTTP {res.status_code}: {res.text[:200]}")
        data = res.json()
        emails = data.get("emails") or []
        if not data.get("success") or not emails:
            raise RuntimeError(f"NPCmail response error: {res.text[:200]}")
        created = emails[0]
        address = (created.get("address") or "").strip()
        if not address:
            raise RuntimeError("NPCmail 创建邮箱成功但未返回 address")
        pin_code = (created.get("pin_code") or "").strip()
        return (
            address,
            pin_code,
            {
                "provider": "npcmail",
                "address": address,
                "pin_code": pin_code,
            },
        )

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        token = mail_token
        if isinstance(mail_token, dict):
            token = mail_token.get("address")
        if not token:
            return None
        start = time.time()
        while time.time() - start < timeout:
            if stop_event and stop_event.is_set():
                return None
            res = self.session.post(
                f"{self.api_base}/api/public/extract-codes",
                json={"addresses": [token]},
                headers={"X-API-Key": self.api_key},
                timeout=REQUEST_TIMEOUT,
            )
            if res.status_code == 200:
                data = res.json()
                if isinstance(data, list) and data:
                    code = (data[0] or {}).get("code")
                    if code:
                        return str(code)
            time.sleep(3)
        return None


class CloudflareWorkerProvider(BaseEmailProvider):
    def __init__(self, proxy=None, config=None):
        super().__init__(proxy=proxy, config=config)
        self.worker_url = (self.config.get("cloudflare_worker_url") or "").strip()
        self.domain = (self.config.get("cloudflare_domain") or "").strip()
        self.address_pool = self._normalize_pool(
            self.config.get("cloudflare_address_pool") or []
        )
        self.use_plus = self._as_bool(self.config.get("cloudflare_use_plus", True))
        try:
            self.plus_length = int(self.config.get("cloudflare_plus_length", 6) or 6)
        except Exception:
            self.plus_length = 6
        self.session = curl_requests.Session(impersonate="chrome120", proxy=proxy)

    @staticmethod
    def _as_bool(value) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}

    def _normalize_pool(self, pool):
        normalized: list[dict[str, str]] = []
        for entry in pool:
            if isinstance(entry, dict):
                prefix = str(entry.get("prefix") or "").strip()
                domain = str(entry.get("domain") or "").strip()
                if domain:
                    normalized.append({"prefix": prefix, "domain": domain})
                continue
            if not isinstance(entry, str):
                continue
            text = entry.strip()
            if not text:
                continue
            if "(" in text:
                text = text.split("(", 1)[0].strip()
            if "@" in text:
                prefix, domain = text.split("@", 1)
                prefix = prefix.strip()
                domain = domain.strip()
                if domain:
                    normalized.append({"prefix": prefix, "domain": domain})
                continue
            normalized.append({"prefix": "", "domain": text})
        return normalized

    def _next_pool_entry(self):
        if not self.address_pool:
            return None
        with _cf_pool_lock:
            idx = _cf_pool_index[0]
            _cf_pool_index[0] = (idx + 1) % len(self.address_pool)
        return self.address_pool[idx]

    def _require_config(self):
        if not self.worker_url:
            raise RuntimeError("Cloudflare Worker URL 未配置")
        if not self.domain:
            raise RuntimeError("Cloudflare Domain 未配置")

    def _normalize_url(self):
        url = self.worker_url.rstrip()
        if url.endswith("/"):
            return url
        return url

    def create_email(self):
        self._require_config()
        chars = string.ascii_lowercase + string.digits
        pool_entry = self._next_pool_entry()
        if pool_entry:
            prefix = (pool_entry.get("prefix") or "").strip().rstrip("+")
            domain = pool_entry.get("domain") or self.domain
            if not domain:
                raise RuntimeError("Cloudflare Domain 未配置")
            if not prefix:
                prefix = "".join(random.choice(chars) for _ in range(8))
            if self.use_plus:
                suffix = "".join(random.choice(chars) for _ in range(self.plus_length))
                local = f"{prefix}+{suffix}"
            else:
                local = prefix
            email = f"{local}@{domain}"
            return email, "", {"provider": "cloudflare", "email": email}

        local = "".join(random.choice(chars) for _ in range(12))
        tag = (self.config.get("email_tag") or "").strip()
        if tag:
            local = f"{local}{tag}"
        email = f"{local}@{self.domain}"
        return email, "", {"provider": "cloudflare", "email": email}

    def wait_for_otp(self, mail_token, timeout=120, stop_event=None):
        token = mail_token
        if isinstance(mail_token, dict):
            token = mail_token.get("email")
        if not token:
            return None
        start = time.time()
        url = self._normalize_url()
        while time.time() - start < timeout:
            if stop_event and stop_event.is_set():
                return None
            try:
                res = self.session.get(
                    url,
                    params={"email": token},
                    timeout=REQUEST_TIMEOUT,
                )
                if res.status_code == 200:
                    try:
                        data = res.json()
                    except Exception:
                        data = None
                    if isinstance(data, dict):
                        code = (
                            data.get("oobCode")
                            or data.get("awsCode")
                            or data.get("code")
                        )
                        if code:
                            return str(code)
                    else:
                        code = _extract_verification_code(res.text)
                        if code:
                            return code

                debug_res = self.session.get(
                    url,
                    params={"email": token, "debug": "1"},
                    timeout=REQUEST_TIMEOUT,
                )
                if debug_res.status_code == 200:
                    try:
                        debug_data = debug_res.json()
                    except Exception:
                        debug_data = None
                    if isinstance(debug_data, dict):
                        raw = (
                            debug_data.get("raw")
                            or debug_data.get("text")
                            or debug_data.get("content")
                            or ""
                        )
                        code = _extract_verification_code(raw)
                        if code:
                            return code
                    else:
                        code = _extract_verification_code(debug_res.text)
                        if code:
                            return code
            except Exception:
                pass
            time.sleep(3)
        return None


def build_provider(name: str, proxy=None, config=None):
    key = (name or "").strip().lower()
    if key in {"cloudflare", "cf"}:
        return CloudflareWorkerProvider(proxy=proxy, config=config)
    if key in {"npcmail", "cmail"}:
        return NPCMailProvider(proxy=proxy, config=config)
    if key in {"gptmail"}:
        return GPTMailProvider(proxy=proxy, config=config)
    if key in {"mailtm"}:
        return MailTmProvider(proxy=proxy, config=config)
    return DuckMailProvider(proxy=proxy, config=config)


def supported_providers():
    return ["duckmail", "mailtm", "gptmail", "npcmail", "cloudflare"]
