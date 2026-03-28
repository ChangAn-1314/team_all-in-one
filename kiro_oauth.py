import base64
import hashlib
import secrets
import cbor2
import requests
from urllib.parse import urlparse, parse_qs
import time
import os
from selenium.webdriver.common.by import By

KIRO_WEB_PORTAL = "https://app.kiro.dev"
KIRO_REDIRECT_URI = "https://app.kiro.dev/signin/oauth"


class KiroOAuthClient:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/cbor",
                "Accept": "application/cbor",
                "smithy-protocol": "rpc-v2-cbor",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            }
        )

    @staticmethod
    def generate_code_verifier() -> str:
        random_bytes = secrets.token_bytes(32)
        return base64.urlsafe_b64encode(random_bytes).decode("utf-8").rstrip("=")

    @staticmethod
    def generate_code_challenge(verifier: str) -> str:
        digest = hashlib.sha256(verifier.encode("utf-8")).digest()
        return base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")

    @staticmethod
    def generate_state() -> str:
        import uuid

        return str(uuid.uuid4())

    def initiate_login(self, idp: str = "BuilderId") -> dict:
        state = self.generate_state()
        code_verifier = self.generate_code_verifier()
        code_challenge = self.generate_code_challenge(code_verifier)
        url = f"{KIRO_WEB_PORTAL}/service/KiroWebPortalService/operation/InitiateLogin"
        request_data = {
            "idp": idp,
            "redirectUri": KIRO_REDIRECT_URI,
            "codeChallenge": code_challenge,
            "codeChallengeMethod": "S256",
            "state": state,
        }
        body = cbor2.dumps(request_data)
        response = self.session.post(url, data=body)
        if not response.ok:
            raise Exception(
                f"InitiateLogin failed ({response.status_code}): {response.text}"
            )
        resp_data = cbor2.loads(response.content)
        redirect_url = resp_data.get("redirectUrl")
        if not redirect_url:
            raise Exception("No redirectUrl in InitiateLogin response")
        return {
            "authorize_url": redirect_url,
            "state": state,
            "code_verifier": code_verifier,
            "redirect_uri": KIRO_REDIRECT_URI,
            "idp": idp,
        }

    def exchange_token(
        self, idp: str, code: str, code_verifier: str, redirect_uri: str, state: str
    ) -> dict:
        url = f"{KIRO_WEB_PORTAL}/service/KiroWebPortalService/operation/ExchangeToken"
        request_data = {
            "idp": idp,
            "code": code,
            "codeVerifier": code_verifier,
            "redirectUri": redirect_uri,
            "state": state,
        }
        body = cbor2.dumps(request_data)
        response = self.session.post(url, data=body)
        if not response.ok:
            try:
                error_data = cbor2.loads(response.content)
                error_msg = str(error_data)
            except Exception:
                error_msg = response.text
            raise Exception(
                f"ExchangeToken failed ({response.status_code}): {error_msg}"
            )
        cookies = {}
        for cookie_header in response.headers.get("Set-Cookie", "").split(","):
            if "=" in cookie_header:
                parts = cookie_header.strip().split(";")[0]
                if "=" in parts:
                    name, value = parts.split("=", 1)
                    cookies[name.strip()] = value.strip()
        for c in response.cookies:
            cookies[c.name] = c.value

        resp_data = cbor2.loads(response.content)
        refresh_token = cookies.get("RefreshToken") or cookies.get("SessionToken")
        return {
            "access_token": resp_data.get("accessToken") or cookies.get("AccessToken"),
            "csrf_token": resp_data.get("csrfToken"),
            "refresh_token": refresh_token or resp_data.get("refreshToken"),
            "session_token": cookies.get("SessionToken"),
            "expires_in": resp_data.get("expiresIn"),
            "profile_arn": resp_data.get("profileArn"),
            "idp": cookies.get("Idp", idp),
        }

    def get_user_info(self, access_token: str, idp: str = "BuilderId") -> dict:
        url = f"{KIRO_WEB_PORTAL}/service/KiroWebPortalService/operation/GetUserInfo"
        request_data = {"origin": "KIRO_IDE"}
        body = cbor2.dumps(request_data)
        response = self.session.post(
            url,
            data=body,
            headers={
                "Content-Type": "application/cbor",
                "Accept": "application/cbor",
                "smithy-protocol": "rpc-v2-cbor",
                "authorization": f"Bearer {access_token}",
                "cookie": f"Idp={idp}; AccessToken={access_token}",
            },
        )
        if not response.ok:
            raise Exception(
                f"GetUserInfo failed ({response.status_code}): {response.text}"
            )
        return cbor2.loads(response.content)


def get_user_info(access_token: str, idp: str = "BuilderId") -> dict:
    client = KiroOAuthClient()
    return client.get_user_info(access_token, idp=idp)


def perform_kiro_oauth_in_browser(driver, email: str, password: str, mail_client=None):
    print("\n" + "=" * 50)
    print("🔐 开始 Kiro OAuth 登录流程...")
    print("=" * 50)

    def _save_screenshot(name: str):
        try:
            os.makedirs("kiro_screenshots", exist_ok=True)
            driver.save_screenshot(os.path.join("kiro_screenshots", name))
        except Exception:
            pass

    def _extract_code_from_url(url: str):
        if "code=" not in url:
            return None, None
        params = parse_qs(urlparse(url).query)
        return params.get("code", [None])[0], params.get("state", [None])[0]

    def _find_visible(selectors):
        for selector in selectors:
            try:
                if selector.startswith("//"):
                    el = driver.find_element("xpath", selector)
                else:
                    el = driver.find_element("css selector", selector)
                if el and el.is_displayed():
                    return el
            except Exception:
                continue
        return None

    def _find_in_shadow(selectors):
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        for selector in selectors:
            if selector.startswith("//"):
                continue
            try:
                el = driver.execute_script(
                    "const sel = arguments[0];"
                    "const rootNodes = [document];"
                    "const queue = [document.documentElement];"
                    "while (queue.length) {"
                    "  const node = queue.shift();"
                    "  if (node && node.shadowRoot) rootNodes.push(node.shadowRoot);"
                    "  if (node && node.children) queue.push(...node.children);"
                    "}"
                    "for (const root of rootNodes) {"
                    "  try {"
                    "    const found = root.querySelector(sel);"
                    "    if (found && found.offsetParent !== null) return found;"
                    "  } catch (e) {}"
                    "}"
                    "return null;",
                    selector,
                )
                if el:
                    return el
            except Exception:
                continue
        return None

    def _dump_signin_dom(prefix: str):
        try:
            os.makedirs("kiro_screenshots", exist_ok=True)
            driver.switch_to.default_content()
        except Exception:
            return

        try:
            time.sleep(2)
        except Exception:
            pass

        def _dump_inputs(path: str):
            try:
                inputs = driver.execute_script(
                    "return Array.from(document.querySelectorAll('input')).map(i => ({"
                    "type: i.getAttribute('type') || '',"
                    "name: i.getAttribute('name') || '',"
                    "id: i.id || '',"
                    "placeholder: i.getAttribute('placeholder') || '',"
                    "ariaLabel: i.getAttribute('aria-label') || '',"
                    "autocomplete: i.getAttribute('autocomplete') || '',"
                    "valueLen: (i.value || '').length,"
                    "outerHTML: i.outerHTML ? i.outerHTML.slice(0, 200) : ''"
                    "}));"
                )
                fields = [
                    "type",
                    "name",
                    "id",
                    "placeholder",
                    "ariaLabel",
                    "autocomplete",
                    "valueLen",
                    "outerHTML",
                ]
                with open(path, "w", encoding="utf-8") as f:
                    for item in inputs or []:
                        row = []
                        for key in fields:
                            value = item.get(key, "") if isinstance(item, dict) else ""
                            if isinstance(value, str):
                                value = value.replace("\t", " ").replace("\n", " ")
                            row.append(str(value))
                        f.write("\t".join(row) + "\n")
            except Exception:
                pass

        try:
            with open(
                os.path.join("kiro_screenshots", f"{prefix}_main.html"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write(driver.page_source)
        except Exception:
            pass

        _dump_inputs(os.path.join("kiro_screenshots", f"{prefix}_inputs.txt"))

        try:
            shadow_dump = driver.execute_script(
                "const dumps = [];"
                "const queue = [document.documentElement];"
                "let idx = 0;"
                "while (queue.length) {"
                "  const node = queue.shift();"
                "  if (node && node.shadowRoot) {"
                "    dumps.push({index: idx++, tag: node.tagName, html: node.shadowRoot.innerHTML});"
                "  }"
                "  if (node && node.children) queue.push(...node.children);"
                "}"
                "return dumps;"
            )
            with open(
                os.path.join("kiro_screenshots", f"{prefix}_shadow.txt"),
                "w",
                encoding="utf-8",
            ) as f:
                for item in shadow_dump or []:
                    tag = item.get("tag")
                    html = item.get("html") or ""
                    f.write(f"## shadowRoot {tag}\n")
                    f.write(html)
                    f.write("\n\n")
        except Exception:
            pass

        try:
            frames = driver.find_elements("tag name", "iframe")
            for idx, frame in enumerate(frames):
                try:
                    driver.switch_to.default_content()
                    driver.switch_to.frame(frame)
                    html = driver.page_source
                    with open(
                        os.path.join(
                            "kiro_screenshots",
                            f"{prefix}_iframe_{idx}.html",
                        ),
                        "w",
                        encoding="utf-8",
                    ) as f:
                        f.write(html)
                    _dump_inputs(
                        os.path.join(
                            "kiro_screenshots",
                            f"{prefix}_iframe_{idx}_inputs.txt",
                        )
                    )
                except Exception:
                    continue
                finally:
                    try:
                        driver.switch_to.default_content()
                    except Exception:
                        pass
        except Exception:
            pass

    def _wait_for_inputs(selectors, timeout=30):
        start = time.time()
        while time.time() - start < timeout:
            el = _find_visible_in_frames(selectors)
            if el:
                return el
            time.sleep(1)
        return None

    def _find_visible_in_frames(selectors):
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        el = _find_visible(selectors)
        if el:
            return el
        el = _find_in_shadow(selectors)
        if el:
            return el
        frames = driver.find_elements("tag name", "iframe")
        for frame in frames:
            try:
                driver.switch_to.frame(frame)
                el = _find_visible(selectors)
                if el:
                    return el
                el = _find_in_shadow(selectors)
                if el:
                    return el
            except Exception:
                pass
            try:
                driver.switch_to.default_content()
            except Exception:
                pass
        return None

    def _click_form_button(input_el, keywords):
        try:
            form = input_el.find_element(By.XPATH, "ancestor::form")
            buttons = form.find_elements(By.CSS_SELECTOR, "button")
        except Exception:
            buttons = driver.find_elements(By.CSS_SELECTOR, "button")

        for btn in buttons:
            try:
                if not btn.is_displayed():
                    continue
                data_id = (btn.get_attribute("data-id") or "").lower()
                if data_id.startswith("awsccc"):
                    continue
                text = (btn.text or "").strip()
                if text:
                    lowered = text.lower()
                    if any(key in lowered for key in keywords):
                        btn.click()
                        return True
            except Exception:
                continue

        for btn in buttons:
            try:
                if not btn.is_displayed():
                    continue
                data_id = (btn.get_attribute("data-id") or "").lower()
                if data_id.startswith("awsccc"):
                    continue
                if (btn.get_attribute("type") or "").lower() == "submit":
                    btn.click()
                    return True
            except Exception:
                continue
        try:
            form = input_el.find_element(By.XPATH, "ancestor::form")
            driver.execute_script(
                "if (arguments[0].requestSubmit) { arguments[0].requestSubmit(); } else { arguments[0].submit(); }",
                form,
            )
            return True
        except Exception:
            return False
        return False

    try:
        client = KiroOAuthClient()
        init_result = client.initiate_login("BuilderId")

        authorize_url = init_result["authorize_url"]
        code_verifier = init_result["code_verifier"]
        expected_state = init_result["state"]
        idp = init_result["idp"]

        print(f"\n📌 授权 URL: {authorize_url[:80]}...")
        driver.get(authorize_url)
        time.sleep(3)

        _save_screenshot("kiro_oauth_start.png")

        current_url = driver.current_url
        print(f"当前页面: {current_url}")
        if "signin.aws" in current_url:
            _dump_signin_dom("kiro_oauth_signin")

        code, returned_state = _extract_code_from_url(current_url)
        if code and "app.kiro.dev/signin/oauth" in current_url:
            print("✅ 检测到已有授权码，直接交换 Token...")
            token_result = client.exchange_token(
                idp=idp,
                code=code,
                code_verifier=code_verifier,
                redirect_uri=KIRO_REDIRECT_URI,
                state=returned_state or expected_state,
            )
            print("\n✅ Kiro Token 获取成功!")
            return token_result

        try:
            time.sleep(3)
            email_selectors = [
                "input[placeholder*='username@example']",
                "input[placeholder*='example.com']",
                "input[name='email']",
                "input[type='email']",
                "input[type='text']",
                "#resolving_input",
                "#username",
                ".aws-signin-textfield",
                "input[autocomplete='username']",
                "input[autocomplete='email']",
                "input[aria-label*='email']",
                "#awsui-input-0",
                "input[data-testid='username-input']",
                "input[placeholder*='mail']",
                "input[placeholder*='Email']",
                "//input[@name='email']",
                "//input[@type='email']",
                "//input[contains(@placeholder, 'example')]",
            ]
            email_input = _wait_for_inputs(email_selectors, timeout=20)
            if email_input:
                email_input.clear()
                email_input.send_keys(email)
                print(f"✅ 已填写邮箱: {email}")
                time.sleep(1)

                clicked = _click_form_button(
                    email_input,
                    ["continue", "next", "sign in", "login", "继续", "下一步"],
                )
                if clicked:
                    print("✅ 已点击继续按钮")
                    time.sleep(3)
                    _save_screenshot("kiro_oauth_after_email.png")
            else:
                print("⚠️  未找到邮箱输入框")
                if "signin.aws" in driver.current_url:
                    _dump_signin_dom("kiro_oauth_no_email")
        except Exception as e:
            print(f"⚠️  邮箱填写异常 (可能已登录): {e}")

        try:
            time.sleep(2)
            password_selectors = [
                "input[type='password']",
                "input[name='password']",
                "#password",
                "input[autocomplete='current-password']",
                "input[aria-label*='password']",
                "#awsui-input-1",
                "//input[@type='password']",
            ]
            password_input = _wait_for_inputs(password_selectors, timeout=20)
            if password_input:
                password_input.clear()
                password_input.send_keys(password)
                print("✅ 已填写密码")
                time.sleep(1)

                clicked = _click_form_button(
                    password_input,
                    ["sign in", "login", "continue", "next", "继续", "登录"],
                )
                if clicked:
                    print("✅ 已点击登录按钮")
                    time.sleep(5)
                    _save_screenshot("kiro_oauth_after_password.png")
                else:
                    print("⚠️ 未找到登录按钮")
            else:
                print("⚠️  未找到密码输入框，可能已登录或不需要密码")
        except Exception as e:
            print(f"⚠️  密码填写异常: {e}")

        try:
            time.sleep(3)
            verify_indicators = [
                "Verify your identity",
                "验证码",
                "verification code",
            ]
            page_source = driver.page_source
            needs_verification = any(
                indicator in page_source for indicator in verify_indicators
            )

            if needs_verification:
                print("📧 检测到需要邮箱验证码...")
                if not mail_client:
                    raise Exception("需要验证码但未提供邮件客户端")

                verification_code = mail_client.wait_for_code(email, timeout=120)
                if verification_code:
                    print(f"✅ 收到验证码: {verification_code}")
                    code_selectors = [
                        "input[placeholder*='digit']",
                        "input[placeholder*='6-digit']",
                        "input[type='text']",
                        "//input[contains(@placeholder, 'digit')]",
                        "//input[@type='text']",
                    ]
                    code_input = _find_visible_in_frames(code_selectors)
                    if code_input:
                        code_input.clear()
                        code_input.send_keys(verification_code)
                        print("✅ 已填写验证码")
                        time.sleep(1)

                        try:
                            continue_btn = _find_visible_in_frames(
                                [
                                    "//button[contains(., '继续') or contains(., 'Continue')]",
                                    "//button[@type='submit']",
                                ]
                            )
                            if continue_btn:
                                continue_btn.click()
                                print("✅ 已点击继续按钮")
                                time.sleep(5)
                                _save_screenshot("kiro_oauth_after_otp.png")
                        except Exception as e:
                            print(f"⚠️ 点击继续失败: {e}")
                        password_wait = _wait_for_inputs(
                            [
                                "input[type='password']",
                                "input[name='password']",
                                "input[autocomplete='current-password']",
                                "input[aria-label*='password']",
                                "#awsui-input-1",
                                "//input[@type='password']",
                            ],
                            timeout=20,
                        )
                        if password_wait:
                            password_inputs = []
                            try:
                                form = password_wait.find_element(
                                    By.XPATH, "ancestor::form"
                                )
                                password_inputs = form.find_elements(
                                    By.CSS_SELECTOR, "input[type='password']"
                                )
                            except Exception:
                                password_inputs = driver.find_elements(
                                    By.CSS_SELECTOR, "input[type='password']"
                                )

                            if password_inputs:
                                for idx, pwd_input in enumerate(password_inputs):
                                    try:
                                        pwd_input.clear()
                                        pwd_input.send_keys(password)
                                    except Exception:
                                        if idx == 0:
                                            password_wait.clear()
                                            password_wait.send_keys(password)
                                if len(password_inputs) > 1:
                                    print("✅ 已填写密码与确认密码")
                                else:
                                    print("✅ 已填写密码")
                            else:
                                password_wait.clear()
                                password_wait.send_keys(password)
                                print("✅ 已填写密码")

                            try:
                                form = password_wait.find_element(
                                    By.XPATH, "ancestor::form"
                                )
                                checkboxes = form.find_elements(
                                    By.CSS_SELECTOR, "input[type='checkbox']"
                                )
                                for checkbox in checkboxes:
                                    data_id = (
                                        checkbox.get_attribute("id") or ""
                                    ).lower()
                                    if data_id.startswith("awsccc"):
                                        continue
                                    if not checkbox.is_selected():
                                        checkbox.click()
                            except Exception:
                                pass

                            print("✅ 验证码后进入密码页，已填写密码")
                            time.sleep(1)
                            clicked = _click_form_button(
                                password_wait,
                                [
                                    "sign in",
                                    "login",
                                    "continue",
                                    "next",
                                    "继续",
                                    "登录",
                                ],
                            )
                            if clicked:
                                print("✅ 验证码后已点击登录按钮")
                                time.sleep(5)
                                _save_screenshot("kiro_oauth_after_password.png")
                                try:
                                    form = password_wait.find_element(
                                        By.XPATH, "ancestor::form"
                                    )
                                    driver.execute_script(
                                        "if (arguments[0].requestSubmit) { arguments[0].requestSubmit(); } else { arguments[0].submit(); }",
                                        form,
                                    )
                                except Exception:
                                    pass
                                time.sleep(5)
                                if "signin.aws" in driver.current_url:
                                    _dump_signin_dom(
                                        "kiro_oauth_after_password_no_redirect"
                                    )
                        else:
                            if "signin.aws" in driver.current_url:
                                _dump_signin_dom("kiro_oauth_after_otp_no_password")
                    else:
                        print("⚠️ 未找到验证码输入框")
                else:
                    print("❌ 未能获取验证码")
        except Exception as e:
            print(f"⚠️  验证码处理异常: {e}")

        print("⏳ 等待重定向到 Kiro...")
        max_wait = 60
        start = time.time()
        builder_id_clicked = False

        while time.time() - start < max_wait:
            current_url = driver.current_url

            code, returned_state = _extract_code_from_url(current_url)
            if code and "app.kiro.dev/signin/oauth" in current_url:
                print(f"✅ 成功重定向到 Kiro!")
                token_result = client.exchange_token(
                    idp=idp,
                    code=code,
                    code_verifier=code_verifier,
                    redirect_uri=KIRO_REDIRECT_URI,
                    state=returned_state or expected_state,
                )
                print("\n✅ Kiro Token 获取成功!")
                return token_result

            if (
                "app.kiro.dev/signin" in current_url
                and "oauth" not in current_url
                and "code=" not in current_url
                and not builder_id_clicked
            ):
                print("📌 检测到 Kiro 登录选择页面，尝试点击 Builder ID...")
                try:
                    time.sleep(2)
                    selectors = [
                        "//button[contains(., 'Builder ID')]",
                        "//button[contains(@class, 'signInButton')][contains(., 'Builder')]",
                        "//span[contains(., 'Builder ID')]/ancestor::button",
                        "//div[contains(., 'Builder ID')]/ancestor::button",
                    ]
                    btn = _find_visible_in_frames(selectors)
                    if btn:
                        btn.click()
                        print("✅ 已点击 Builder ID 按钮")
                        builder_id_clicked = True
                        time.sleep(3)
                        _save_screenshot("kiro_oauth_builder_clicked.png")
                    if not builder_id_clicked:
                        try:
                            btn = driver.find_element(
                                "css selector", "button[data-variant='secondary']"
                            )
                            if "Builder" in btn.text:
                                btn.click()
                                print("✅ 已点击 Builder ID 按钮 (CSS)")
                                builder_id_clicked = True
                                time.sleep(3)
                                _save_screenshot("kiro_oauth_builder_clicked.png")
                        except Exception:
                            pass
                except Exception as e:
                    print(f"⚠️  点击 Builder ID 失败: {e}")

            if "consent" in current_url.lower() or "authorize" in current_url.lower():
                try:
                    allow_btn = _find_visible(
                        ["//button[contains(., 'Allow') or contains(., 'Authorize')]"],
                    )
                    if allow_btn:
                        allow_btn.click()
                        print("✅ 已点击授权按钮")
                        time.sleep(3)
                        _save_screenshot("kiro_oauth_after_consent.png")
                except Exception:
                    pass

            time.sleep(2)

        print("❌ 等待重定向超时")
        return None

    except Exception as e:
        print(f"❌ Kiro OAuth 失败: {e}")
        return None
