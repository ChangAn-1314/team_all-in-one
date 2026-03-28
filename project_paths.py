from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
ARTIFACTS_DIR = PROJECT_ROOT / "artifacts"
LOGS_DIR = ARTIFACTS_DIR / "logs"
SCREENSHOTS_DIR = ARTIFACTS_DIR / "screenshots"
ACCOUNTS_FILE = PROJECT_ROOT / "accounts.json"


def ensure_artifact_directories() -> None:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)


def build_screenshot_path(filename: str) -> Path:
    ensure_artifact_directories()
    if not filename:
        return SCREENSHOTS_DIR
    return SCREENSHOTS_DIR / filename
