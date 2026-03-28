import sys
import types


def _stub_module(name, attrs=None):
    mod = types.ModuleType(name)
    if attrs:
        for key, value in attrs.items():
            setattr(mod, key, value)
    return mod


def pytest_sessionstart(session):
    try:
        import curl_cffi  # noqa: F401
    except Exception:
        stub_requests = types.SimpleNamespace(
            post=lambda *args, **kwargs: None,
            Session=lambda *args, **kwargs: None,
        )
        sys.modules.setdefault(
            "curl_cffi", _stub_module("curl_cffi", {"requests": stub_requests})
        )

    try:
        import selenium  # noqa: F401
    except Exception:
        selenium = _stub_module("selenium")
        webdriver = _stub_module("selenium.webdriver")
        chrome = _stub_module("selenium.webdriver.chrome")
        chrome_options = _stub_module(
            "selenium.webdriver.chrome.options", {"Options": object}
        )
        chrome_webdriver = _stub_module(
            "selenium.webdriver.chrome.webdriver", {"WebDriver": object}
        )
        remote = _stub_module("selenium.webdriver.remote")
        remote_webdriver = _stub_module(
            "selenium.webdriver.remote.webdriver", {"WebDriver": object}
        )
        common = _stub_module("selenium.webdriver.common")
        common_by = _stub_module("selenium.webdriver.common.by", {"By": object})
        common_keys = _stub_module("selenium.webdriver.common.keys", {"Keys": object})
        common_actions = _stub_module(
            "selenium.webdriver.common.action_chains", {"ActionChains": object}
        )
        support = _stub_module("selenium.webdriver.support")
        support_ui = _stub_module(
            "selenium.webdriver.support.ui", {"WebDriverWait": object}
        )
        support_ec = _stub_module(
            "selenium.webdriver.support.expected_conditions", {"EC": object}
        )
        exceptions = _stub_module(
            "selenium.common.exceptions",
            {
                "TimeoutException": Exception,
                "StaleElementReferenceException": Exception,
            },
        )

        sys.modules.update(
            {
                "selenium": selenium,
                "selenium.webdriver": webdriver,
                "selenium.webdriver.chrome": chrome,
                "selenium.webdriver.chrome.options": chrome_options,
                "selenium.webdriver.chrome.webdriver": chrome_webdriver,
                "selenium.webdriver.remote": remote,
                "selenium.webdriver.remote.webdriver": remote_webdriver,
                "selenium.webdriver.common": common,
                "selenium.webdriver.common.by": common_by,
                "selenium.webdriver.common.keys": common_keys,
                "selenium.webdriver.common.action_chains": common_actions,
                "selenium.webdriver.support": support,
                "selenium.webdriver.support.ui": support_ui,
                "selenium.webdriver.support.expected_conditions": support_ec,
                "selenium.common.exceptions": exceptions,
            }
        )
