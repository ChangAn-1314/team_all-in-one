import os
import random
import string
import threading
import queue
from typing import Callable, Optional
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.webdriver import WebDriver as ChromeDriver
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, StaleElementReferenceException
from email_providers import build_provider, supported_providers
from multilang import lang_selector
from kiro_api_register import register_builder_id_api
from kiro_oauth import perform_kiro_oauth_in_browser, get_user_info
from aws_sso_oidc import perform_aws_sso_oidc_auto, AWSSSOOIDCClient
from browser_factory import create_driver, cleanup_driver

ProgressCallback = Callable[[int, int, int, int], None]

_file_lock = threading.Lock()
_sub2api_queue = queue.Queue()
_sub2api_worker_lock = threading.Lock()
_sub2api_worker_started = False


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


def _build_model_mapping_from_whitelist(whitelist: list[str]) -> dict | None:
    if not whitelist:
        return None
    return {model: model for model in whitelist}


def _build_default_model_mapping() -> dict:
    return {
        "claude-3-5-sonnet-20241022": "claude-3-5-sonnet-20241022",
        "claude-3-5-haiku-20240307": "claude-3-5-haiku-20240307",
        "claude-3-opus-20240229": "claude-3-opus-20240229",
        "claude-sonnet-4-5": "claude-sonnet-4-5",
        "claude-sonnet-4-5-thinking": "claude-sonnet-4-5-thinking",
        "claude-opus-4-6-thinking": "claude-opus-4-6-thinking",
        "claude-opus-4-6": "claude-opus-4-6",
        "claude-haiku-4-5": "claude-haiku-4-5",
        "claude-haiku-4-5-20251001": "claude-haiku-4-5-20251001",
    }


def _probe_gateway_messages(aws_sso_token: dict, log_callback=None) -> dict:
    import requests

    gateway_url = os.environ.get("KIRO_GATEWAY_PROBE_URL") or os.environ.get(
        "GATEWAY_PROBE_URL"
    )
    if not gateway_url:
        gateway_url = "http://127.0.0.1:8000"
    gateway_url = gateway_url.rstrip("/")

    api_key = (
        os.environ.get("KIRO_GATEWAY_PROBE_API_KEY")
        or os.environ.get("GATEWAY_PROBE_API_KEY")
        or os.environ.get("PROXY_API_KEY")
        or "my-super-secret-password-123"
    )
    model = (
        os.environ.get("KIRO_GATEWAY_PROBE_MODEL")
        or os.environ.get("GATEWAY_PROBE_MODEL")
        or "claude-sonnet-4-20250514"
    )
    timeout = int(
        os.environ.get("KIRO_GATEWAY_PROBE_TIMEOUT")
        or os.environ.get("GATEWAY_PROBE_TIMEOUT")
        or "120"
    )
    max_tokens = int(
        os.environ.get("KIRO_GATEWAY_PROBE_MAX_TOKENS")
        or os.environ.get("GATEWAY_PROBE_MAX_TOKENS")
        or "16"
    )

    headers = {
        "x-api-key": api_key,
        "Authorization": f"Bearer {api_key}",
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }

    def _resolve_model():
        try:
            resp = requests.get(
                f"{gateway_url}/v1/models", headers=headers, timeout=timeout
            )
            if resp.ok:
                data = resp.json() if resp.text else {}
                if isinstance(data, dict):
                    for item in data.get("data", []):
                        if isinstance(item, dict) and item.get("id"):
                            return str(item["id"])
        except Exception:
            pass
        return model

    payload = {
        "model": _resolve_model(),
        "max_tokens": max(1, max_tokens),
        "messages": [{"role": "user", "content": "health check"}],
        "stream": False,
    }
    resp = requests.post(
        f"{gateway_url}/v1/messages", headers=headers, json=payload, timeout=timeout
    )
    if resp.status_code != 200:
        body_preview = (resp.text or "").strip().replace("\n", " ")[:500]
        raise Exception(
            f"/v1/messages 探活失败 (HTTP {resp.status_code}): {body_preview}"
        )
    return {"status_code": resp.status_code, "model": payload["model"]}


def _refresh_aws_sso_token_for_probe(aws_sso_token: dict) -> dict:
    if not aws_sso_token:
        raise Exception("AWS SSO token 缺失")
    refresh_token = aws_sso_token.get("refresh_token")
    client_id = aws_sso_token.get("client_id")
    client_secret = aws_sso_token.get("client_secret")
    if not (refresh_token and client_id and client_secret):
        raise Exception("AWS SSO 凭据不完整，无法执行 refresh 探活")
    region = str(aws_sso_token.get("region") or "us-east-1")
    oidc_client = AWSSSOOIDCClient(region=region)
    refreshed = oidc_client.refresh_token(
        client_id=str(client_id),
        client_secret=str(client_secret),
        refresh_token=str(refresh_token),
    )
    updated = dict(aws_sso_token)
    updated["region"] = region
    updated["provider"] = updated.get("provider") or "BuilderId"
    updated["access_token"] = refreshed.access_token
    updated["refresh_token"] = refreshed.refresh_token or refresh_token
    updated["expires_in"] = refreshed.expires_in
    updated["refreshed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return updated


def _sub2api_worker_loop():
    while True:
        item = _sub2api_queue.get()
        if item is None:
            _sub2api_queue.task_done()
            break
        try:
            _push_kiro_to_sub2api(**item)
        finally:
            _sub2api_queue.task_done()


def _start_sub2api_worker():
    global _sub2api_worker_started
    with _sub2api_worker_lock:
        if _sub2api_worker_started:
            return
        t = threading.Thread(target=_sub2api_worker_loop, daemon=True)
        t.start()
        _sub2api_worker_started = True


def _enqueue_sub2api_push(
    email: str,
    kiro_token: dict,
    sub2api_url: str,
    sub2api_token: str,
    sub2api_group_ids: list,
    sub2api_account_concurrency: int = 1,
    sub2api_account_priority: int = 1,
    model_whitelist: Optional[list] = None,
    log_callback=None,
):
    _start_sub2api_worker()
    token_snapshot = {
        "access_token": kiro_token.get("access_token", ""),
        "refresh_token": kiro_token.get("refresh_token", ""),
        "expires_in": kiro_token.get("expires_in"),
        "profile_arn": kiro_token.get("profile_arn"),
        "idp": kiro_token.get("idp", ""),
    }
    _sub2api_queue.put(
        {
            "email": email,
            "kiro_token": token_snapshot,
            "sub2api_url": sub2api_url,
            "sub2api_token": sub2api_token,
            "sub2api_group_ids": sub2api_group_ids,
            "sub2api_account_concurrency": sub2api_account_concurrency,
            "sub2api_account_priority": sub2api_account_priority,
            "model_whitelist": model_whitelist,
            "log_callback": log_callback,
        }
    )
    if log_callback:
        log_callback(f"[sub2api] 已入队推送: {email}")


def _push_kiro_to_sub2api(
    email: str,
    kiro_token: dict,
    sub2api_url: str,
    sub2api_token: str,
    sub2api_group_ids: list,
    sub2api_account_concurrency: int = 1,
    sub2api_account_priority: int = 1,
    model_whitelist: Optional[list] = None,
    log_callback=None,
):
    if not sub2api_url or not sub2api_token:
        if log_callback:
            log_callback("[sub2api] URL 或 Token 未配置，跳过推送")
        return False

    if not (sub2api_url.startswith("http://") or sub2api_url.startswith("https://")):
        if log_callback:
            log_callback("[sub2api] URL 缺少协议头(http/https)，跳过推送")
        return False

    access_token = kiro_token.get("access_token", "")
    refresh_token = kiro_token.get("refresh_token", "")
    if not access_token or not refresh_token:
        if log_callback:
            log_callback("[sub2api] 缺少 access_token 或 refresh_token，跳过推送")
        return False
    profile_arn = kiro_token.get("profile_arn") or ""
    expires_in = kiro_token.get("expires_in")
    expires_in_val = None
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        expires_in_val = int(expires_in)

    expires_at = ""
    if isinstance(expires_in, (int, float)) and expires_in > 0:
        from datetime import datetime, timedelta, timezone

        exp_dt = datetime.now(tz=timezone.utc) + timedelta(seconds=expires_in)
        expires_at = exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if not isinstance(sub2api_group_ids, (list, tuple)):
        sub2api_group_ids = []
    group_ids = []
    for item in sub2api_group_ids:
        try:
            gid = int(item)
        except Exception:
            continue
        if gid > 0:
            group_ids.append(gid)

    concurrency = int(sub2api_account_concurrency) if sub2api_account_concurrency else 1
    priority = int(sub2api_account_priority) if sub2api_account_priority else 1

    model_mapping = _build_model_mapping_from_whitelist(
        _normalize_model_whitelist(model_whitelist)
    )
    if not model_mapping:
        model_mapping = _build_default_model_mapping()

    payload = {
        "name": f"kiro-{email}",
        "platform": "kiro",
        "type": "kiro-social",
        "credentials": {
            "auth_method": "social",
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "expires_in": expires_in_val,
            "profile_arn": profile_arn,
            "api_region": "us-east-1",
            "auth_region": "us-east-1",
        },
        "concurrency": concurrency,
        "priority": priority,
        "auto_pause_on_expired": True,
        "extra": {
            "email": email,
            "idp": kiro_token.get("idp", ""),
            "profile_arn": profile_arn,
            "aws_sso_refresh_token": kiro_token.get("aws_sso_refresh_token", ""),
            "aws_sso_client_id": kiro_token.get("aws_sso_client_id", ""),
            "aws_sso_client_secret": kiro_token.get("aws_sso_client_secret", ""),
            "aws_sso_region": kiro_token.get("aws_sso_region", ""),
            "gateway_probe_status": kiro_token.get("gateway_probe_status", ""),
            "gateway_probe_error": kiro_token.get("gateway_probe_error", ""),
            "gateway_probe_checked_at": kiro_token.get("gateway_probe_checked_at", ""),
            "gateway_probe_meta": kiro_token.get("gateway_probe_meta", {}),
        },
        "group_ids": group_ids,
    }
    if model_mapping:
        payload["credentials"]["model_mapping"] = model_mapping

    import urllib.request
    import urllib.error
    import json as _json

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            data = _json.dumps(payload).encode("utf-8")
            base = sub2api_url.rstrip("/")
            if base.endswith("/api/v1/admin/accounts"):
                url = base
            else:
                url = f"{base}/api/v1/admin/accounts"
            req = urllib.request.Request(
                url,
                data=data,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {sub2api_token}",
                    "x-api-key": sub2api_token,
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                status = resp.status
                body = resp.read().decode("utf-8", errors="replace")[:200]
                if 200 <= status < 300:
                    if log_callback:
                        log_callback(
                            f"[sub2api] Kiro 账号已推送: {email} (HTTP {status})"
                        )
                    return True
                if log_callback:
                    log_callback(f"[sub2api] 推送失败: HTTP {status} {body}")
                return False
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", errors="replace")[:200]
            except Exception:
                pass
            if log_callback:
                log_callback(f"[sub2api] 推送失败: HTTP {e.code} {body}")
        except Exception as e:
            if log_callback:
                log_callback(f"[sub2api] 推送异常: {e}")

        if attempt < max_attempts:
            time.sleep(1.5 * attempt)

    _record_sub2api_failure(email, sub2api_url, sub2api_group_ids)
    return False


def _record_sub2api_failure(email: str, sub2api_url: str, sub2api_group_ids):
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        fail_path = os.path.join(base_dir, "sub2api_failures.txt")
        with _file_lock:
            with open(fail_path, "a", encoding="utf-8") as f:
                f.write(f"{email}\t{sub2api_url}\t{sub2api_group_ids}\n")
    except Exception:
        pass


def _generate_password(length=16):
    chars = string.ascii_letters + string.digits + "!@#$%^&*()"
    return "".join(random.choice(chars) for _ in range(length))


def _random_name():
    first_names = ["James", "Mary", "John", "Patricia", "Robert", "Jennifer"]
    last_names = ["Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia"]
    return f"{random.choice(first_names)} {random.choice(last_names)}"


class KiroRegister:
    def __init__(self, headless=True, proxy=None, log_callback=None):
        self.headless = headless
        self.proxy = proxy
        self.log_callback = log_callback
        self.email_provider = build_provider("duckmail", proxy=proxy)
        if self.email_provider and hasattr(self.email_provider, "config"):
            self.email_provider.config["email_tag"] = "GPT"

    def _log(self, msg):
        if self.log_callback:
            self.log_callback(msg)
        else:
            print(msg)

    def _create_driver(self):
        ua_pool = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        ]
        user_agent = random.choice(ua_pool)
        locale = "en-US"
        accept_language = "en-US,en;q=0.9"
        return create_driver(
            proxy_url=self.proxy,
            user_agent=user_agent,
            locale=locale,
            accept_language=accept_language,
            headless=self.headless,
        )

    def _save_screenshot(self, driver: WebDriver, name: str):
        try:
            os.makedirs("kiro_screenshots", exist_ok=True)
            driver.save_screenshot(os.path.join("kiro_screenshots", name))
        except Exception:
            pass

    def _human_delay(self, min_sec=0.5, max_sec=2.0):
        if random.random() < 0.15:
            time.sleep(random.uniform(2.5, 5.0))
        time.sleep(random.uniform(min_sec, max_sec))

    def _human_type(self, element, text):
        speed_factor = random.uniform(0.7, 1.3)
        for char in text:
            element.send_keys(char)
            delay = random.uniform(0.04, 0.15) * speed_factor
            if random.random() < 0.05:
                delay += random.uniform(0.2, 0.5)
            time.sleep(delay)

    def _safe_input(self, wait, selector, value, max_retries=3):
        last_err = None
        for _ in range(max_retries):
            try:
                element = wait.until(EC.presence_of_element_located(selector))
                element.click()
                self._human_delay(0.3, 0.8)
                element.clear()
                self._human_type(element, value)
                return True
            except StaleElementReferenceException as e:
                last_err = e
                self._human_delay(1, 2)
            except Exception as e:
                last_err = e
        if last_err:
            raise last_err
        return False

    def register_one(
        self,
        stop_event=None,
        output_path=None,
        register_mode="api_fallback_browser",
        sub2api_url="",
        sub2api_token="",
        sub2api_group_ids=None,
        sub2api_account_concurrency=1,
        sub2api_account_priority=1,
        model_whitelist=None,
        enable_sub2api=False,
    ):
        driver: Optional[WebDriver] = None
        try:
            if stop_event and stop_event.is_set():
                self._log("[-] 任务已停止，跳过")
                return None
            email, email_pwd, mail_token = self.email_provider.create_email()
            self._log(f"[+] 创建邮箱: {email}")

            password = _generate_password()
            name = _random_name()

            mode = (register_mode or "api_fallback_browser").lower()
            if mode in {"api", "api_fallback_browser"}:
                self._log(
                    "[API] 阶段: /api/start -> /api/send-otp -> /api/create-identity"
                )
                api_ok = register_builder_id_api(
                    email=email,
                    password=password,
                    full_name=name,
                    mail_token=mail_token,
                    proxy=self.proxy,
                    log_callback=self._log,
                )
                if api_ok:
                    self._log(f"[✓] API 注册成功: {email}")
                    if output_path:
                        os.makedirs(os.path.dirname(output_path), exist_ok=True)
                        file_path = output_path
                    else:
                        file_path = "registered_accounts.txt"

                    with _file_lock:
                        with open(file_path, "a", encoding="utf-8") as f:
                            f.write(f"{email}----{password}----{email_pwd}----kiro\n")

                    return True
                if mode == "api":
                    self._log("[API] 失败且未启用浏览器回退")
                    return False

            if mode == "browser" or mode == "api_fallback_browser":
                self._log(
                    "[Browser] 阶段: builder.aws.com/start -> 表单 -> OTP -> 密码"
                )
            driver = self._create_driver()
            if not driver:
                self._log("[-] 浏览器启动失败")
                return False
            self._log(f"[+] 打开注册页面")

            driver.get("https://builder.aws.com/start")
            time.sleep(3)
            self._save_screenshot(driver, "step1_builder_start.png")
            self._log(f"[Browser] URL: {driver.current_url}")
            self._log(f"[Browser] 标题: {driver.title}")
            try:
                os.makedirs("kiro_screenshots", exist_ok=True)
                with open(
                    os.path.join("kiro_screenshots", "step1_builder_start.html"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(driver.page_source)
                body_text = driver.execute_script(
                    "return document.body ? document.body.innerText : ''"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_builder_start.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(body_text or "")
                button_texts = driver.execute_script(
                    "return Array.from(document.querySelectorAll('button')).map(b => (b.innerText || '').trim()).filter(Boolean).slice(0, 50)"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_builder_buttons.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write("\n".join(button_texts))
                link_candidates = driver.execute_script(
                    "return Array.from(document.querySelectorAll('a')).map(a => ({text: (a.innerText||'').trim(), href: a.href || ''})).filter(x => x.href).slice(0, 100)"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_builder_links.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    for item in link_candidates:
                        text = (item.get("text") or "").strip()
                        href = (item.get("href") or "").strip()
                        if text or href:
                            f.write(f"{text}\t{href}\n")
            except Exception:
                pass

            wait = WebDriverWait(driver, 30)

            def _find_first(selectors, clickable=False, timeout=30):
                last_err = None
                for by, value in selectors:
                    try:
                        if clickable:
                            el = WebDriverWait(driver, timeout).until(
                                EC.element_to_be_clickable((by, value))
                            )
                        else:
                            el = WebDriverWait(driver, timeout).until(
                                EC.presence_of_element_located((by, value))
                            )
                        if el:
                            return el
                    except Exception as e:
                        last_err = e
                        continue
                if last_err:
                    raise last_err
                raise TimeoutException("Element not found")

            def _human_click(element):
                try:
                    driver.execute_script("arguments[0].click();", element)
                except Exception:
                    ActionChains(driver).move_to_element(element).click().perform()

            def _click_continue(max_attempts=5, baseline_url=None):
                base_url = baseline_url or driver.current_url
                base_title = driver.title
                for attempt in range(max_attempts):
                    self._log(f"[Browser] 点击继续 (尝试 {attempt + 1}/{max_attempts})")
                    try:
                        btn = _find_first(
                            [
                                lang_selector.get_by_xpath("continue", "button"),
                                (By.XPATH, "//button[contains(., 'Continue')]"),
                                (By.XPATH, "//button[contains(., '继续')]"),
                                (By.XPATH, "//button[contains(., 'Next')]"),
                                (By.XPATH, "//button[@type='submit']"),
                                (
                                    By.CSS_SELECTOR,
                                    "[data-testid='test-primary-button']",
                                ),
                                (By.CSS_SELECTOR, "button[type='submit']"),
                            ],
                            clickable=True,
                        )
                    except Exception:
                        time.sleep(2)
                        continue

                    try:
                        driver.execute_script("arguments[0].scrollIntoView(true);", btn)
                    except Exception:
                        pass
                    _human_click(btn)
                    time.sleep(3)
                    current_url = driver.current_url
                    if (
                        current_url != base_url
                        or "verification" in current_url.lower()
                        or "code" in driver.title.lower()
                        or driver.title != base_title
                    ):
                        return True

                    error_found = False
                    for error_xpath in [
                        "//*[contains(text(), 'error processing')]",
                        "//*[contains(text(), 'Error')]",
                        "//*[contains(text(), 'try again')]",
                        "//*[contains(text(), 'Sorry')]",
                        "//*[contains(@class, 'error')]",
                        "//*[contains(@class, 'alert')]",
                        "//div[contains(@role, 'alert')]",
                    ]:
                        try:
                            elements = driver.find_elements(By.XPATH, error_xpath)
                            for el in elements:
                                if el.is_displayed() and el.text.strip():
                                    if "required" in el.text.lower():
                                        continue
                                    error_found = True
                                    break
                            if error_found:
                                break
                        except Exception:
                            continue
                    if error_found:
                        self._log("[Browser] 检测到错误提示，尝试关闭后重试")
                        for close_xpath in [
                            "//button[contains(@aria-label, 'close')]",
                            "//button[contains(@class, 'close')]",
                            "//button[text()='×']",
                            "//button[text()='OK']",
                            "//button[text()='确定']",
                        ]:
                            try:
                                close_btn = driver.find_element(By.XPATH, close_xpath)
                                if close_btn.is_displayed():
                                    close_btn.click()
                                    time.sleep(2)
                                    break
                            except Exception:
                                continue
                        try:
                            driver.find_element(By.TAG_NAME, "body").send_keys(
                                Keys.ESCAPE
                            )
                        except Exception:
                            pass
                        time.sleep(2)
                    else:
                        self._log("[Browser] 页面未变化，继续重试")
                        time.sleep(2)
                return False

            def _try_close_cookie():
                candidates = [
                    "//button[text()='Accept']",
                    "//button[contains(text(), 'Accept')]",
                    "//button[@id='awsccc-cb-btn-accept']",
                    "//button[contains(@class, 'awsccc')]",
                    "//div[@id='awsccc-cs-modalcontent']//button[1]",
                ]
                for xp in candidates:
                    try:
                        btn = driver.find_element(By.XPATH, xp)
                        if btn.is_displayed():
                            driver.execute_script(
                                "window.scrollTo(0, document.body.scrollHeight);"
                            )
                            time.sleep(1)
                            _human_click(btn)
                            time.sleep(2)
                            return True
                    except Exception:
                        continue
                try:
                    driver.find_element(By.TAG_NAME, "body").send_keys(Keys.ESCAPE)
                except Exception:
                    pass
                return False

            _try_close_cookie()
            self._save_screenshot(driver, "step1_cookie_closed.png")
            self._log(f"[Browser] Cookie 后 URL: {driver.current_url}")
            self._log(f"[Browser] Cookie 后标题: {driver.title}")
            try:
                os.makedirs("kiro_screenshots", exist_ok=True)
                with open(
                    os.path.join("kiro_screenshots", "step1_cookie_closed.html"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(driver.page_source)
                body_text = driver.execute_script(
                    "return document.body ? document.body.innerText : ''"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_cookie_closed.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write(body_text or "")
                button_texts = driver.execute_script(
                    "return Array.from(document.querySelectorAll('button')).map(b => (b.innerText || '').trim()).filter(Boolean).slice(0, 50)"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_cookie_buttons.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    f.write("\n".join(button_texts))
                link_candidates = driver.execute_script(
                    "return Array.from(document.querySelectorAll('a')).map(a => ({text: (a.innerText||'').trim(), href: a.href || ''})).filter(x => x.href).slice(0, 100)"
                )
                with open(
                    os.path.join("kiro_screenshots", "step1_cookie_links.txt"),
                    "w",
                    encoding="utf-8",
                ) as f:
                    for item in link_candidates:
                        text = (item.get("text") or "").strip()
                        href = (item.get("href") or "").strip()
                        if text or href:
                            f.write(f"{text}\t{href}\n")
            except Exception:
                pass

            original_url = driver.current_url
            signup_clicked = False
            for _ in range(3):
                self._log(f"[Browser] 尝试点击注册按钮，URL: {driver.current_url}")
                key_texts = lang_selector.get_all_text_variations(
                    "sign_up_with_builder_id"
                )
                found_elements = []
                for text in key_texts:
                    for xp in [
                        f"//span[contains(text(), '{text}')]",
                        f"//*[contains(., '{text}')]",
                    ]:
                        try:
                            elements = driver.find_elements(By.XPATH, xp)
                            for el in elements:
                                if el.is_displayed():
                                    attr_text = (
                                        el.get_attribute("innerText") or ""
                                    ).strip()
                                    if not attr_text:
                                        attr_text = (el.text or "").strip()
                                    if (
                                        attr_text
                                        and "Sign up with Builder ID" not in attr_text
                                    ):
                                        continue
                                    found_elements.append(el)
                        except Exception:
                            continue
                try:
                    target = driver.find_element(
                        By.XPATH,
                        "//*[contains(normalize-space(.), 'Sign up with Builder ID')]",
                    )
                    if target.is_displayed():
                        found_elements.append(target)
                except Exception:
                    pass
                for element in found_elements:
                    target = element
                    if element.tag_name not in ["a", "button"]:
                        parent = element
                        for _ in range(5):
                            try:
                                parent = parent.find_element(By.XPATH, "./..")
                                if parent.tag_name in [
                                    "a",
                                    "button",
                                ] or parent.get_attribute("role") in ["button", "link"]:
                                    target = parent
                                    break
                            except Exception:
                                break
                    try:
                        if hasattr(target, "is_enabled") and not target.is_enabled():
                            continue
                    except Exception:
                        pass
                    _human_click(target)
                    time.sleep(2)
                    if len(driver.window_handles) > 1:
                        try:
                            driver.switch_to.window(driver.window_handles[-1])
                            signup_clicked = True
                            self._log(f"[Browser] 切换到新窗口: {driver.current_url}")
                            break
                        except Exception:
                            pass
                    if driver.current_url != original_url:
                        signup_clicked = True
                        break
                    try:
                        probe = driver.find_elements(
                            By.CSS_SELECTOR,
                            "input[placeholder='username@example.com'], input[type='email'], input[name='email']",
                        )
                        if probe:
                            signup_clicked = True
                            break
                    except Exception:
                        pass
                if signup_clicked:
                    break
                time.sleep(2)
            if not signup_clicked:
                try:
                    href = driver.execute_script(
                        "const el = Array.from(document.querySelectorAll('a,button')).find(e => (e.innerText || '').includes('Sign up with Builder ID')); return el ? (el.getAttribute('href') || el.dataset?.href || '') : '';"
                    )
                    if href:
                        self._log(f"[Browser] 发现注册链接: {href}")
                        driver.get(href)
                        time.sleep(3)
                        signup_clicked = True
                except Exception:
                    pass

            if not signup_clicked:
                for css in [
                    "a[href*='signup']",
                    "a[href*='register']",
                    "button[type='submit']",
                ]:
                    try:
                        els = driver.find_elements(By.CSS_SELECTOR, css)
                        for el in els:
                            if el.is_displayed() and "Builder" in el.text:
                                try:
                                    if (
                                        hasattr(el, "is_enabled")
                                        and not el.is_enabled()
                                    ):
                                        continue
                                except Exception:
                                    pass
                                _human_click(el)
                                time.sleep(2)
                                if len(driver.window_handles) > 1:
                                    try:
                                        driver.switch_to.window(
                                            driver.window_handles[-1]
                                        )
                                        signup_clicked = True
                                        self._log(
                                            f"[Browser] 切换到新窗口: {driver.current_url}"
                                        )
                                        break
                                    except Exception:
                                        pass
                                if driver.current_url != original_url:
                                    signup_clicked = True
                                    break
                                try:
                                    probe = driver.find_elements(
                                        By.CSS_SELECTOR,
                                        "input[placeholder='username@example.com'], input[type='email'], input[name='email']",
                                    )
                                    if probe:
                                        signup_clicked = True
                                        break
                                except Exception:
                                    pass
                        if signup_clicked:
                            break
                    except Exception:
                        continue

            if not signup_clicked:
                for css in [
                    "a[href*='signup']",
                    "a[href*='register']",
                    ".lb-btn-primary",
                    "button[type='submit']",
                ]:
                    try:
                        els = driver.find_elements(By.CSS_SELECTOR, css)
                        for el in els:
                            if el.is_displayed() and "Builder ID" in el.text:
                                _human_click(el)
                                time.sleep(2)
                                if driver.current_url != original_url:
                                    signup_clicked = True
                                    break
                        if signup_clicked:
                            break
                    except Exception:
                        continue

            if not signup_clicked:
                self._log(f"[-] 注册按钮点击失败，URL: {driver.current_url}")
                self._log(f"[-] 注册按钮点击失败，标题: {driver.title}")
                self._log("[-] 无法进入注册页面")
                try:
                    os.makedirs("kiro_screenshots", exist_ok=True)
                    driver.save_screenshot(
                        os.path.join("kiro_screenshots", "debug_failed_click.png")
                    )
                except Exception:
                    pass
                return False

            time.sleep(3)
            self._save_screenshot(driver, "step2_signup_clicked.png")

            if (
                "profile.aws.amazon.com" in driver.current_url
                and "enter-email" in driver.current_url
            ):
                self._log("[Browser] 进入邮箱页，填写邮箱并继续")
                email_input = _find_first(
                    [
                        (By.CSS_SELECTOR, "input[placeholder='username@example.com']"),
                        (By.ID, "email"),
                        (By.NAME, "email"),
                        (By.CSS_SELECTOR, "input[type='email']"),
                    ]
                )
                email_input.click()
                email_input.send_keys(Keys.CONTROL + "a")
                email_input.send_keys(Keys.DELETE)
                email_input.send_keys(email)
                _click_continue(baseline_url=driver.current_url)
                self._save_screenshot(driver, "step3_email_filled.png")

            if (
                "profile.aws.amazon.com" in driver.current_url
                and "enter-name" in driver.current_url
            ):
                self._log("[Browser] 进入姓名页，填写姓名并继续")
                name_input = _find_first(
                    [
                        (By.CSS_SELECTOR, "input[type='text']"),
                        (By.NAME, "fullName"),
                        (By.ID, "fullName"),
                    ]
                )
                name_input.click()
                name_input.send_keys(Keys.CONTROL + "a")
                name_input.send_keys(Keys.DELETE)
                name_input.send_keys(name)
                _click_continue(baseline_url=driver.current_url)
                self._save_screenshot(driver, "step4_name_filled.png")

            email_input = _find_first(
                [
                    (By.CSS_SELECTOR, "input[placeholder='username@example.com']"),
                    (By.ID, "email"),
                    (By.NAME, "email"),
                    (By.CSS_SELECTOR, "input[type='email']"),
                ]
            )
            email_input.click()
            self._safe_input(
                wait,
                (By.CSS_SELECTOR, "input[placeholder='username@example.com']"),
                email,
            )

            _click_continue(baseline_url=driver.current_url)
            time.sleep(3)
            self._save_screenshot(driver, "step3_email_filled_retry.png")

            name_input = _find_first(
                [
                    (By.CSS_SELECTOR, "input[type='text']"),
                    (By.NAME, "fullName"),
                    (By.ID, "fullName"),
                ]
            )
            name_input.click()
            name_input.send_keys(Keys.CONTROL + "a")
            name_input.send_keys(Keys.DELETE)
            self._safe_input(wait, (By.CSS_SELECTOR, "input[type='text']"), name)

            _click_continue(baseline_url=driver.current_url)

            time.sleep(3)
            self._save_screenshot(driver, "step4_name_filled_retry.png")

            self._log(f"[+] 等待验证码输入框...")
            try:
                _find_first(
                    [
                        (By.CSS_SELECTOR, "input[placeholder*='digit']"),
                        (By.ID, "verificationCode"),
                        (By.NAME, "verificationCode"),
                        (By.CSS_SELECTOR, "input[name*='verification']"),
                        (By.CSS_SELECTOR, "input[inputmode='numeric']"),
                    ]
                )
                self._save_screenshot(driver, "step5_otp_ready.png")
            except Exception:
                self._log("[-] 未进入验证码页面，停止等待验证码")
                try:
                    os.makedirs("kiro_screenshots", exist_ok=True)
                    ts = int(time.time())
                    driver.save_screenshot(
                        os.path.join("kiro_screenshots", f"otp_missing_{ts}.png")
                    )
                    self._log(f"[!] 已截图: otp_missing_{ts}.png")
                except Exception:
                    pass
                self._log(f"当前 URL: {driver.current_url}")
                self._log(f"当前标题: {driver.title}")
                return False

            self._log(f"[+] 等待验证码...")
            otp_code = self.email_provider.wait_for_otp(
                mail_token, timeout=180, stop_event=stop_event
            )

            if not otp_code:
                self._log(f"[-] 未收到验证码")
                return False

            self._log(f"[+] 验证码: {otp_code}")

            for _ in range(3):
                try:
                    otp_input = _find_first(
                        [
                            (By.CSS_SELECTOR, "input[placeholder*='digit']"),
                            (By.CSS_SELECTOR, "input[placeholder*='6-digit']"),
                            (By.CSS_SELECTOR, "input[type='text']"),
                            (By.ID, "verificationCode"),
                            (By.NAME, "verificationCode"),
                            (By.CSS_SELECTOR, "input[name*='verification']"),
                            (By.CSS_SELECTOR, "input[inputmode='numeric']"),
                        ],
                        clickable=True,
                    )
                    otp_input.click()
                    otp_input.send_keys(Keys.CONTROL + "a")
                    otp_input.send_keys(Keys.DELETE)
                    self._human_type(otp_input, otp_code)
                    self._save_screenshot(driver, "step5_otp_filled.png")

                    verify_btn = _find_first(
                        [
                            (By.XPATH, "//button[contains(., 'Verify')]"),
                            lang_selector.get_by_xpath("continue", "button"),
                            (By.CSS_SELECTOR, "button[type='submit']"),
                        ],
                        clickable=True,
                    )
                    _human_click(verify_btn)
                    time.sleep(4)
                    page_source = driver.page_source
                    if (
                        "Error" in page_source
                        or "error processing" in page_source
                        or "Sorry" in page_source
                        or "try again" in page_source.lower()
                    ):
                        continue
                    break
                except StaleElementReferenceException:
                    self._log("[Browser] OTP 元素失效，重试")
                    time.sleep(1)
                    continue
                except Exception as e:
                    self._log(f"[Browser] OTP 填写异常: {e}")
                    time.sleep(1)
                    continue

            password_inputs = driver.find_elements(
                By.CSS_SELECTOR, "input[type='password']"
            )
            if password_inputs:
                self._save_screenshot(driver, "step6_before_password.png")
                password_inputs[0].click()
                self._human_type(password_inputs[0], password)
                if len(password_inputs) > 1:
                    password_inputs[1].click()
                    self._human_type(password_inputs[1], password)
                else:
                    for sel in [
                        "input[name='confirmPassword']",
                        "input[placeholder='Confirm password']",
                        "input[placeholder='Re-enter password']",
                        "input[id*='confirm']",
                    ]:
                        try:
                            confirm_input = driver.find_element(By.CSS_SELECTOR, sel)
                            if confirm_input.is_displayed():
                                confirm_input.click()
                                self._human_type(confirm_input, password)
                                break
                        except Exception:
                            continue
                self._save_screenshot(driver, "step6_after_password.png")
                continue_btn = _find_first(
                    [
                        (By.XPATH, "//button[contains(., 'Create AWS Builder ID')]"),
                        (By.CSS_SELECTOR, "[data-testid='test-primary-button']"),
                        lang_selector.get_by_xpath("continue", "button"),
                        (By.CSS_SELECTOR, "button[type='submit']"),
                    ],
                    clickable=True,
                )
                _human_click(continue_btn)
                time.sleep(4)
                self._save_screenshot(driver, "step7_after_submit.png")

            self._log(f"[✓] 注册成功: {email}")
            self._save_screenshot(driver, "final_success.png")

            mail_client = None
            try:
                self._log("[KiroOAuth] 开始")
                from email_providers import ProviderAwareMailClient

                mail_client = ProviderAwareMailClient(
                    provider=self.email_provider,
                    mail_token=mail_token,
                    default_timeout=180,
                )
                kiro_token = perform_kiro_oauth_in_browser(
                    driver, email, password, mail_client=mail_client
                )
                if kiro_token:
                    self._log("[KiroOAuth] Token 获取成功")
                    access_token = kiro_token.get("access_token")
                    if access_token:
                        try:
                            user_info = get_user_info(
                                access_token,
                                kiro_token.get("idp") or "BuilderId",
                            )
                            if isinstance(user_info, dict):
                                kiro_token["user_info"] = user_info
                        except Exception as e:
                            self._log(f"[KiroOAuth] GetUserInfo 失败: {e}")
            except Exception as e:
                self._log(f"[KiroOAuth] 异常: {e}")
                return False

            try:
                self._log("[AWS SSO] 开始")
                aws_sso_token = perform_aws_sso_oidc_auto(
                    driver=driver,
                    email=email,
                    password=password,
                    mail_client=mail_client,
                    region="us-east-1",
                    verify_timeout=180,
                )
                if aws_sso_token:
                    self._log("[AWS SSO] Token 获取成功")
                else:
                    raise Exception("AWS SSO 返回空 token")
            except Exception as e:
                self._log(f"[AWS SSO] 异常: {e}")
                return False

            probe_result = None
            probe_error = ""
            try:
                self._log("[质量门禁] 先执行 refresh 探活")
                refreshed = _refresh_aws_sso_token_for_probe(aws_sso_token)
                aws_sso_token.update(refreshed)
                self._log("[质量门禁] /v1/messages 探活")
                probe_result = _probe_gateway_messages(
                    aws_sso_token, log_callback=self._log
                )
                self._log("[质量门禁] 通过")
            except Exception as e:
                probe_error = str(e)
                self._log(f"[质量门禁] 失败: {e}")
                return False

            kiro_token = kiro_token or {}
            kiro_token["aws_sso_refresh_token"] = aws_sso_token.get("refresh_token", "")
            kiro_token["aws_sso_client_id"] = aws_sso_token.get("client_id", "")
            kiro_token["aws_sso_client_secret"] = aws_sso_token.get("client_secret", "")
            kiro_token["aws_sso_access_token"] = aws_sso_token.get("access_token", "")
            kiro_token["aws_sso_region"] = aws_sso_token.get("region", "us-east-1")
            if probe_result:
                kiro_token["gateway_probe_status"] = "success"
                kiro_token["gateway_probe_checked_at"] = probe_result.get(
                    "checked_at", ""
                )
                kiro_token["gateway_probe_meta"] = probe_result.get("probe_meta", {})
            else:
                kiro_token["gateway_probe_status"] = "failed"
                kiro_token["gateway_probe_error"] = probe_error

            if enable_sub2api and kiro_token.get("access_token"):
                _enqueue_sub2api_push(
                    email=email,
                    kiro_token=kiro_token,
                    sub2api_url=sub2api_url,
                    sub2api_token=sub2api_token,
                    sub2api_group_ids=sub2api_group_ids or [],
                    sub2api_account_concurrency=sub2api_account_concurrency,
                    sub2api_account_priority=sub2api_account_priority,
                    model_whitelist=model_whitelist,
                    log_callback=self._log,
                )

            if output_path:
                os.makedirs(os.path.dirname(output_path), exist_ok=True)
                file_path = output_path
            else:
                file_path = "registered_accounts.txt"

            with _file_lock:
                with open(file_path, "a", encoding="utf-8") as f:
                    f.write(f"{email}----{password}----{email_pwd}----kiro\n")

            if not aws_sso_token or not aws_sso_token.get("refresh_token"):
                self._log("[质量门禁] 缺少 AWS SSO refresh_token，标记失败")
                return False
            if not probe_result:
                self._log("[质量门禁] 探活未通过，标记失败")
                return False

            return True

        except TimeoutException as e:
            if driver:
                try:
                    os.makedirs("kiro_screenshots", exist_ok=True)
                    ts = int(time.time())
                    driver.save_screenshot(
                        os.path.join("kiro_screenshots", f"timeout_{ts}.png")
                    )
                except Exception:
                    pass
            self._log(f"[-] 页面元素等待超时: {str(e)}")
            return False
        except Exception as e:
            self._log(f"[-] 异常: {str(e)}")
            return False
        finally:
            cleanup_driver(driver)


def run_batch(
    count,
    workers,
    email_provider,
    headless,
    proxy,
    register_mode="api_fallback_browser",
    log_callback=None,
    stop_event=None,
    progress_callback=None,
    output_path=None,
    sub2api_url="",
    sub2api_token="",
    sub2api_group_ids=None,
    sub2api_account_concurrency=1,
    sub2api_account_priority=1,
    sub2api_model_whitelist=None,
    enable_sub2api=False,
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

    def register_task(idx):
        nonlocal success_count, fail_count, done_count
        if stop_event and stop_event.is_set():
            return None
        if log_callback:
            log_callback(f"[{idx}/{count}] 开始 Kiro 注册任务")

        reg = KiroRegister(headless=headless, proxy=proxy, log_callback=log_callback)
        reg.email_provider = build_provider(provider, proxy=proxy)
        if reg.email_provider and hasattr(reg.email_provider, "config"):
            reg.email_provider.config["email_tag"] = "GPT"
            if email_pool and provider in {"cloudflare", "cf"}:
                reg.email_provider.config["cloudflare_address_pool"] = list(email_pool)
        result = reg.register_one(
            stop_event=stop_event,
            output_path=output_path,
            register_mode=register_mode,
            sub2api_url=sub2api_url,
            sub2api_token=sub2api_token,
            sub2api_group_ids=sub2api_group_ids or [],
            sub2api_account_concurrency=sub2api_account_concurrency,
            sub2api_account_priority=sub2api_account_priority,
            model_whitelist=sub2api_model_whitelist,
            enable_sub2api=enable_sub2api,
        )

        with counter_lock:
            done_count += 1
            if result is True:
                success_count += 1
            elif result is False:
                fail_count += 1
            if progress_callback:
                progress_callback(done_count, success_count, fail_count, count)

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
