import time
import requests
from dataclasses import dataclass
from enum import Enum
from typing import Optional, Tuple


class DevicePollResult(Enum):
    PENDING = "authorization_pending"
    SLOW_DOWN = "slow_down"
    EXPIRED = "expired_token"
    DENIED = "access_denied"


@dataclass
class ClientRegistration:
    client_id: str
    client_secret: str


@dataclass
class DeviceAuthorizationResponse:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: Optional[str]
    expires_in: int
    interval: int


@dataclass
class TokenResponse:
    access_token: str
    refresh_token: str
    id_token: Optional[str]
    token_type: Optional[str]
    expires_in: int


class AWSSSOOIDCClient:
    BUILDER_ID_ISSUER = "https://oidc.us-east-1.amazonaws.com"
    BUILDER_ID_START_URL = "https://view.awsapps.com/start"

    def __init__(self, region: str = "us-east-1"):
        self.region = region
        self.base_url = f"https://oidc.{region}.amazonaws.com"
        self.session = requests.Session()
        self.session.headers.update(
            {"Content-Type": "application/json", "Accept": "application/json"}
        )

    def register_device_client(
        self, issuer_url: Optional[str] = None
    ) -> ClientRegistration:
        url = f"{self.base_url}/client/register"
        body = {
            "clientName": "Kiro Account Manager",
            "clientType": "public",
            "scopes": [
                "codewhisperer:completions",
                "codewhisperer:analysis",
                "codewhisperer:conversations",
                "codewhisperer:transformations",
                "codewhisperer:taskassist",
            ],
            "grantTypes": [
                "urn:ietf:params:oauth:grant-type:device_code",
                "refresh_token",
            ],
            "issuerUrl": issuer_url or self.BUILDER_ID_ISSUER,
        }
        resp = self.session.post(url, json=body, timeout=30)
        if not resp.ok:
            raise Exception(f"设备客户端注册失败 ({resp.status_code}): {resp.text}")
        data = resp.json()
        return ClientRegistration(
            client_id=data["clientId"],
            client_secret=data["clientSecret"],
        )

    def start_device_authorization(
        self, client_id: str, client_secret: str, start_url: Optional[str] = None
    ) -> DeviceAuthorizationResponse:
        url = f"{self.base_url}/device_authorization"
        body = {
            "clientId": client_id,
            "clientSecret": client_secret,
            "startUrl": start_url or self.BUILDER_ID_START_URL,
        }
        resp = self.session.post(url, json=body, timeout=30)
        if not resp.ok:
            raise Exception(f"设备授权失败 ({resp.status_code}): {resp.text}")
        data = resp.json()
        return DeviceAuthorizationResponse(
            device_code=data["deviceCode"],
            user_code=data["userCode"],
            verification_uri=data["verificationUri"],
            verification_uri_complete=data.get("verificationUriComplete"),
            expires_in=data.get("expiresIn", 600),
            interval=data.get("interval", 5),
        )

    def poll_device_token(
        self, client_id: str, client_secret: str, device_code: str
    ) -> Tuple[Optional[TokenResponse], Optional[DevicePollResult]]:
        url = f"{self.base_url}/token"
        body = {
            "clientId": client_id,
            "clientSecret": client_secret,
            "grantType": "urn:ietf:params:oauth:grant-type:device_code",
            "deviceCode": device_code,
        }
        resp = self.session.post(url, json=body, timeout=30)
        if resp.ok:
            data = resp.json()
            return TokenResponse(
                access_token=data["accessToken"],
                refresh_token=data["refreshToken"],
                id_token=data.get("idToken"),
                token_type=data.get("tokenType"),
                expires_in=data.get("expiresIn", 3600),
            ), None
        try:
            error_data = resp.json()
            error_code = error_data.get("error", "")
            if error_code == "authorization_pending":
                return None, DevicePollResult.PENDING
            if error_code == "slow_down":
                return None, DevicePollResult.SLOW_DOWN
            if error_code == "expired_token":
                return None, DevicePollResult.EXPIRED
            if error_code == "access_denied":
                return None, DevicePollResult.DENIED
            raise Exception(f"设备授权错误: {error_code}")
        except Exception:
            raise Exception(f"轮询 Token 失败 ({resp.status_code}): {resp.text}")

    def refresh_token(
        self, client_id: str, client_secret: str, refresh_token: str
    ) -> TokenResponse:
        url = f"{self.base_url}/token"
        body = {
            "clientId": client_id,
            "clientSecret": client_secret,
            "grantType": "refresh_token",
            "refreshToken": refresh_token,
        }
        resp = self.session.post(url, json=body, timeout=30)
        if not resp.ok:
            if resp.status_code == 401:
                raise Exception("RefreshToken 已过期或无效")
            raise Exception(f"Token 刷新失败 ({resp.status_code}): {resp.text}")
        data = resp.json()
        return TokenResponse(
            access_token=data["accessToken"],
            refresh_token=data.get("refreshToken"),
            id_token=data.get("idToken"),
            token_type=data.get("tokenType"),
            expires_in=data.get("expiresIn", 3600),
        )


def perform_aws_sso_oidc_auto(
    driver,
    email: str,
    password: str,
    mail_client,
    region="us-east-1",
    verify_timeout=120,
):
    client = AWSSSOOIDCClient(region=region)
    reg = client.register_device_client()
    auth = client.start_device_authorization(reg.client_id, reg.client_secret)
    verification_url = auth.verification_uri_complete or auth.verification_uri
    driver.get(verification_url)
    time.sleep(3)

    if not auth.verification_uri_complete:
        try:
            code_input = driver.find_element(
                "css selector", "input[name='user_code'], input#user_code"
            )
            code_input.clear()
            code_input.send_keys(auth.user_code)
            confirm_btn = driver.find_element(
                "css selector", "button[type='submit'], input[type='submit']"
            )
            confirm_btn.click()
            time.sleep(3)
        except Exception:
            pass

    page_source = driver.page_source
    already_logged_in = False
    if (
        "Confirm this code" in page_source
        or "Authorization requested" in page_source
        or ("Allow" in page_source and "access your data" in page_source)
        or "Request approved" in page_source
        or "successfully" in page_source.lower()
    ):
        already_logged_in = True

    if not already_logged_in:
        email_input = None
        try:
            email_input = driver.find_element(
                "css selector",
                "input[placeholder*='example.com'], input[type='email'], input[name='email']",
            )
        except Exception:
            try:
                email_input = driver.find_element(
                    "xpath", "//input[@type='text' or @type='email']"
                )
            except Exception:
                pass

        if email_input:
            email_input.clear()
            email_input.send_keys(email)
            for selector in [
                "//span[contains(text(), '继续')]/parent::button",
                "//span[contains(text(), 'Continue')]/parent::button",
                "//button[contains(text(), '继续')]",
                "//button[contains(text(), 'Continue')]",
                "//button[@type='submit']",
            ]:
                try:
                    btn = driver.find_element("xpath", selector)
                    if btn.is_displayed():
                        btn.click()
                        break
                except Exception:
                    continue
            time.sleep(3)

            try:
                password_input = driver.find_element(
                    "css selector", "input[type='password']"
                )
                password_input.clear()
                password_input.send_keys(password)
                for selector in [
                    "//span[contains(text(), '继续')]/parent::button",
                    "//span[contains(text(), 'Continue')]/parent::button",
                    "//span[contains(text(), 'Sign in')]/parent::button",
                    "//button[contains(text(), '继续')]",
                    "//button[contains(text(), 'Continue')]",
                    "//button[@type='submit']",
                ]:
                    try:
                        btn = driver.find_element("xpath", selector)
                        if btn.is_displayed():
                            btn.click()
                            break
                    except Exception:
                        continue
                time.sleep(3)
            except Exception:
                pass

            page_source = driver.page_source
            if (
                "Verify your identity" in page_source
                or "验证码" in page_source
                or "6-digit" in page_source
            ):
                if not mail_client:
                    raise Exception("需要验证码但未提供邮件客户端")
                time.sleep(3)
                verification_code = mail_client.wait_for_code(
                    email, timeout=verify_timeout
                )
                if verification_code:
                    code_input = driver.find_element(
                        "css selector", "input[type='text'], input[name='code']"
                    )
                    code_input.clear()
                    code_input.send_keys(verification_code)
                    for selector in [
                        "//button[contains(., '验证') or contains(., 'Verify') or contains(., '继续') or contains(., 'Continue')]",
                    ]:
                        try:
                            btn = driver.find_element("xpath", selector)
                            if btn.is_displayed():
                                btn.click()
                                break
                        except Exception:
                            continue
                    time.sleep(3)
                else:
                    raise Exception("无法获取验证码")

    def _click_button(selectors):
        for selector in selectors:
            try:
                btn = driver.find_element("xpath", selector)
                if btn.is_displayed() and btn.is_enabled():
                    btn.click()
                    return True
            except Exception:
                continue
        return False

    def _handle_authorization_pages(max_attempts: int = 10):
        for _ in range(max_attempts):
            time.sleep(2)
            page_source = driver.page_source
            if (
                "Request approved" in page_source
                or "successfully" in page_source.lower()
            ):
                return
            if (
                "Confirm this code" in page_source
                or "Authorization requested" in page_source
            ):
                _click_button(
                    [
                        "//button[contains(text(), 'Confirm and continue')]",
                        "//button[contains(text(), 'Confirm')]",
                        "//span[contains(text(), 'Confirm and continue')]/parent::button",
                        "//span[contains(text(), 'Confirm')]/parent::button",
                        "//button[@type='submit']",
                    ]
                )
                time.sleep(3)
                continue
            if "Allow" in page_source and (
                "access your data" in page_source or "Kiro" in page_source
            ):
                _click_button(
                    [
                        "//button[contains(text(), 'Allow access')]",
                        "//button[contains(text(), 'Allow')]",
                        "//span[contains(text(), 'Allow access')]/parent::button",
                        "//span[contains(text(), 'Allow')]/parent::button",
                        "//button[@data-testid='allow-button']",
                    ]
                )
                time.sleep(3)
                continue

    _handle_authorization_pages()

    start_time = time.time()
    while time.time() - start_time < verify_timeout:
        token, status = client.poll_device_token(
            reg.client_id, reg.client_secret, auth.device_code
        )
        if token:
            return {
                "refresh_token": token.refresh_token,
                "client_id": reg.client_id,
                "client_secret": reg.client_secret,
                "access_token": token.access_token,
                "region": region,
                "provider": "BuilderId",
            }
        if status == DevicePollResult.SLOW_DOWN:
            time.sleep(auth.interval + 2)
        else:
            time.sleep(auth.interval)
    return None
