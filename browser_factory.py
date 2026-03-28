import os
import random

from pathlib import Path


class BrowserFactory:
    def __init__(self):
        self.driver = None

    def create_driver(
        self,
        proxy_url=None,
        user_agent=None,
        locale=None,
        accept_language=None,
        headless=True,
    ):
        self._clear_proxy_env()
        try:
            return self._create_driver_internal(
                proxy_url, user_agent, locale, accept_language, headless
            )
        finally:
            self._restore_proxy_env()

    def _create_driver_internal(
        self,
        proxy_url=None,
        user_agent=None,
        locale=None,
        accept_language=None,
        headless=True,
    ):
        try:
            import undetected_chromedriver as uc

            options = uc.ChromeOptions()
            if headless:
                options.add_argument("--headless=new")
            common_resolutions = [
                "1920,1080",
                "1366,768",
                "1536,864",
                "1440,900",
                "1280,720",
            ]
            options.add_argument(f"--window-size={random.choice(common_resolutions)}")
            options.add_argument("--start-maximized")
            if locale:
                options.add_argument(f"--lang={locale}")
            if accept_language:
                options.add_argument(f"--accept-lang={accept_language}")
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-web-security")
            options.add_argument("--disable-features=IsolateOrigins,site-per-process")
            options.add_argument("--disable-site-isolation-trials")
            options.add_argument("--enable-webgl")
            options.add_argument(
                "--enable-features=NetworkService,NetworkServiceInProcess"
            )
            options.add_argument("--autoplay-policy=no-user-gesture-required")
            options.add_argument(
                "--force-webrtc-ip-handling-policy=default_public_interface_only"
            )
            options.add_argument("--disable-features=WebRtcHideLocalIpsWithMdns")
            if user_agent:
                options.add_argument(f"--user-agent={user_agent}")
            else:
                options.add_argument(
                    "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                )
            if proxy_url:
                options.add_argument(f"--proxy-server={proxy_url}")
            user_data_dir = Path("./tmp_user_data") / f"ud_{random.randint(1000, 9999)}"
            user_data_dir.mkdir(parents=True, exist_ok=True)
            options.add_argument(f"--user-data-dir={str(user_data_dir)}")
            driver = uc.Chrome(options=options, user_data_dir=str(user_data_dir))
            setattr(driver, "_temp_user_data_dir", str(user_data_dir))
            self._inject_stealth_scripts(driver)
            self._inject_hardware_fingerprint(driver)
            return driver
        except Exception:
            from selenium.webdriver.chrome.options import Options
            from selenium.webdriver.chrome.service import Service as ChromeService
            import selenium.webdriver.chrome.webdriver as chrome_webdriver

            options = Options()
            if headless:
                options.add_argument("--headless=new")
                options.add_argument("--disable-gpu")
            common_resolutions = ["1920,1080", "1366,768", "1536,864", "1440,900"]
            options.add_argument(f"--window-size={random.choice(common_resolutions)}")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-blink-features=AutomationControlled")
            if locale:
                options.add_argument(f"--lang={locale}")
            if accept_language:
                options.add_argument(f"--accept-lang={accept_language}")
            if user_agent:
                options.add_argument(f"--user-agent={user_agent}")
            else:
                options.add_argument(
                    "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                )
            if proxy_url:
                options.add_argument(f"--proxy-server={proxy_url}")
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
            options.add_experimental_option("useAutomationExtension", False)
            service = ChromeService()
            driver = chrome_webdriver.WebDriver(service=service, options=options)
            self._inject_stealth_scripts(driver)
            self._inject_hardware_fingerprint(driver)
            return driver

    _saved_proxy_env = {}

    @classmethod
    def _clear_proxy_env(cls):
        cls._saved_proxy_env = {}
        for env_key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "http_proxy",
            "https_proxy",
            "NO_PROXY",
            "no_proxy",
        ):
            val = os.environ.get(env_key, "")
            if val:
                cls._saved_proxy_env[env_key] = val
                os.environ[env_key] = ""

    @classmethod
    def _restore_proxy_env(cls):
        for env_key, val in cls._saved_proxy_env.items():
            os.environ[env_key] = val
        for env_key in ("NO_PROXY", "no_proxy"):
            current = os.environ.get(env_key, "")
            parts = [item.strip() for item in current.split(",") if item.strip()]
            for host in ["localhost", "127.0.0.1"]:
                if host not in parts:
                    parts.append(host)
            os.environ[env_key] = ",".join(parts)
        cls._saved_proxy_env = {}

    def _inject_stealth_scripts(self, driver):
        if not hasattr(driver, "execute_cdp_cmd"):
            return
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": 'Object.defineProperty(navigator, "webdriver", {get: () => undefined})',
                },
            )
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": "Object.defineProperty(navigator, 'userAgent', {get: () => 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'})",
                },
            )
            driver.execute_cdp_cmd(
                "Network.setUserAgentOverride",
                {
                    "userAgent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
                    "platform": "Windows",
                    "userAgentMetadata": {
                        "brands": [
                            {"brand": "Not.A/Brand", "version": "99"},
                            {"brand": "Chromium", "version": "126"},
                            {"brand": "Google Chrome", "version": "126"},
                        ],
                        "fullVersion": "126.0.0.0",
                        "platform": "Windows",
                        "platformVersion": "10.0.0",
                        "architecture": "x86",
                        "model": "",
                        "mobile": False,
                    },
                },
            )
        except Exception:
            pass

    def _inject_hardware_fingerprint(self, driver):
        if not hasattr(driver, "execute_cdp_cmd"):
            return
        cores = random.choice([4, 8, 12, 16])
        memory = random.choice([4, 8, 16, 32])
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": f"""
Object.defineProperty(navigator, 'hardwareConcurrency', {{get: () => {cores}}});
Object.defineProperty(navigator, 'deviceMemory', {{get: () => {memory}}});
const getParameter = WebGLRenderingContext.prototype.getParameter;
WebGLRenderingContext.prototype.getParameter = function(parameter) {{
  if (parameter === 37445) return 'Intel Inc.';
  if (parameter === 37446) return 'Intel Iris OpenGL Engine';
  return getParameter(parameter);
}};
""",
                },
            )
        except Exception:
            pass


browser_factory = BrowserFactory()


def create_driver(
    proxy_url=None, user_agent=None, locale=None, accept_language=None, headless=True
):
    return browser_factory.create_driver(
        proxy_url, user_agent, locale, accept_language, headless
    )


def cleanup_driver(driver):
    if not driver:
        return
    try:
        driver.quit()
    except Exception:
        pass
    if hasattr(driver, "_temp_user_data_dir"):
        try:
            import shutil
            import time

            time.sleep(1)
            shutil.rmtree(driver._temp_user_data_dir, ignore_errors=True)
        except Exception:
            pass
    try:
        driver.quit = lambda: None
    except Exception:
        pass
