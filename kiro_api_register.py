from __future__ import annotations

import random
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import requests


def _log(log_callback, msg: str):
    if log_callback:
        log_callback(msg)


def _generate_fingerprint() -> str:
    chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+/="
    return "ECdITeCs:" + "".join(random.choice(chars) for _ in range(500))


def _generate_ubid() -> str:
    return (
        f"{random.randint(100, 999)}-"
        f"{random.randint(0, 9999999):07d}-"
        f"{random.randint(0, 9999999):07d}"
    )


def _browser_data(
    event_type: str,
    page_name: Optional[str],
    fingerprint: str,
    visitor_id: str,
    ubid: str,
    started_at: float,
) -> Dict[str, Any]:
    attrs: Dict[str, Any] = {
        "fingerprint": fingerprint,
        "eventTimestamp": datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "timeSpentOnPage": str(max(0, int((time.time() - started_at) * 1000))),
        "eventType": event_type,
        "ubid": ubid,
        "visitorId": visitor_id,
    }
    if page_name:
        attrs["pageName"] = page_name
    return {"attributes": attrs, "cookies": {}}


def register_builder_id_api(
    *,
    email: str,
    password: str,
    full_name: str,
    mail_token: dict | str | None,
    proxy: Optional[str] = None,
    log_callback=None,
) -> bool:
    base_url = "https://profile.aws.amazon.com"
    session = requests.Session()
    session.headers.update(
        {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        }
    )
    session.trust_env = False
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}

    fingerprint = _generate_fingerprint()
    visitor_id = str(uuid.uuid4())
    ubid = _generate_ubid()
    started_at = time.time()

    def _post(path: str, payload: Dict[str, Any], referer: str):
        resp = session.post(
            f"{base_url}{path}",
            json=payload,
            headers={
                "Origin": base_url,
                "Referer": referer,
                "Content-Type": "application/json; charset=UTF-8",
                "Accept": "application/json, text/plain, */*",
                "User-Agent": session.headers["User-Agent"],
            },
            timeout=30,
        )
        if not resp.ok:
            raise RuntimeError(f"API {path} HTTP {resp.status_code} {resp.text[:200]}")
        return resp.json() if resp.text else {}

    try:
        _log(log_callback, "[API] /api/start")
        start_payload = {
            "workflowID": "EMAIL_PASSWORD_SIGN_UP",
            "browserData": _browser_data(
                "PageLoad",
                "EMAIL_COLLECTION",
                fingerprint,
                visitor_id,
                ubid,
                started_at,
            ),
        }
        start_data = _post("/api/start", start_payload, f"{base_url}/")
        workflow_state = start_data.get("workflowState")
        if not workflow_state:
            raise RuntimeError(f"workflowState 缺失: {start_data}")

        _log(log_callback, "[API] /api/send-otp")
        otp_payload = {
            "workflowState": workflow_state,
            "email": email,
            "browserData": _browser_data(
                "PageSubmit",
                "EMAIL_COLLECTION",
                fingerprint,
                visitor_id,
                ubid,
                started_at,
            ),
        }
        _post("/api/send-otp", otp_payload, f"{base_url}/")

        otp_code = None
        token: Optional[str]
        if isinstance(mail_token, dict):
            token = mail_token.get("email") or mail_token.get("address")
        elif isinstance(mail_token, str):
            token = mail_token
        else:
            token = None
        if not token:
            token = email

        _log(log_callback, "[API] 等待邮箱 OTP...")
        from email_providers import _extract_verification_code

        if isinstance(token, str):
            from email_providers import CloudflareWorkerProvider

            provider = CloudflareWorkerProvider(
                config={
                    "cloudflare_worker_url": "https://humming.dpdns.org",
                    "cloudflare_domain": "humming.dpdns.org",
                }
            )
            otp_code = provider.wait_for_otp(token, timeout=120)

        if not otp_code:
            raise RuntimeError("未获取到 OTP")

        _log(log_callback, f"[API] OTP: {otp_code}")
        create_payload = {
            "workflowState": workflow_state,
            "userData": {
                "email": email,
                "password": password,
                "fullName": full_name,
            },
            "otpCode": otp_code,
            "browserData": _browser_data(
                "PageSubmit",
                "EMAIL_VERIFICATION",
                fingerprint,
                visitor_id,
                ubid,
                started_at,
            ),
        }
        _log(log_callback, "[API] /api/create-identity")
        create_data = _post("/api/create-identity", create_payload, f"{base_url}/")
        if not create_data.get("registrationCode"):
            raise RuntimeError(f"registrationCode 缺失: {create_data}")
        return True
    except Exception as e:
        _log(log_callback, f"[API] 注册失败: {e}")
        return False
