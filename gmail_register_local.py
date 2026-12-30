import argparse
import json
import os
import random
import string
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

from appium import webdriver
from appium.options.android import UiAutomator2Options
from selenium.common.exceptions import StaleElementReferenceException, TimeoutException, WebDriverException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

from task_status import PLAY_STORE_HANDOFF_EXIT

try:
    from config import (
        ACCEPT_TERMS,
        ANDROID_DEVICE,
        APPIUM_SERVER,
        APPIUM_SYSTEM_PORT,
        AUTO_CLEANUP_INSTANCE,
        AUTO_PREPARE_EMULATOR,
        AUTO_START_APPIUM,
        AUTO_STOP_EMULATOR,
        AUTO_SWITCH_NODE,
        BASE_INSTANCE,
        DISPOSABLE_INSTANCE_PREFIX,
        ENABLE_2FA_AFTER_LOGIN,
        ENABLE_TOTP_2FA,
        LDPLAYER_ADB_PORT,
        LDPLAYER_INSTANCE,
        GMAIL_USERNAME_PREFIX,
        KEEP_EMULATOR_ON_MANUAL_HANDOFF,
        PHONE_VERIFICATION_MODE,
        PLAY_STORE_ENTRY,
        PROXY_URL,
        RECAPTCHA_AUTO_SOLVE,
        RECAPTCHA_SOLVE_ROUNDS,
        SECOND_LOGIN_AFTER_SIGNUP,
        SMS_PROVIDER,
        SNAPSHOT_DIR,
        SNAPSHOT_ENABLED,
        SOCKS5_PROXY_URL,
    )
except ImportError:
    ACCEPT_TERMS = False
    ANDROID_DEVICE = ""
    APPIUM_SERVER = "http://127.0.0.1:4723"
    APPIUM_SYSTEM_PORT = ""
    AUTO_CLEANUP_INSTANCE = True
    AUTO_PREPARE_EMULATOR = True
    AUTO_START_APPIUM = True
    AUTO_STOP_EMULATOR = True
    AUTO_SWITCH_NODE = True
    BASE_INSTANCE = "0"
    DISPOSABLE_INSTANCE_PREFIX = "gm-prod-"
    ENABLE_2FA_AFTER_LOGIN = False
    ENABLE_TOTP_2FA = True
    LDPLAYER_ADB_PORT = ""
    LDPLAYER_INSTANCE = "0"
    GMAIL_USERNAME_PREFIX = ""
    KEEP_EMULATOR_ON_MANUAL_HANDOFF = True
    PHONE_VERIFICATION_MODE = "manual"
    PLAY_STORE_ENTRY = True
    PROXY_URL = ""
    RECAPTCHA_AUTO_SOLVE = True
    RECAPTCHA_SOLVE_ROUNDS = 8
    SECOND_LOGIN_AFTER_SIGNUP = True
    SMS_PROVIDER = "hero"
    SNAPSHOT_DIR = ".runtime/environments"
    SNAPSHOT_ENABLED = True
    SOCKS5_PROXY_URL = ""


FIRST_NAMES = [
    "Alex",
    "Casey",
    "Drew",
    "Jordan",
    "Morgan",
    "Riley",
    "Taylor",
]

LAST_NAMES = [
    "Hayes",
    "Lane",
    "Parker",
    "Reed",
    "Stone",
    "Wells",
    "Young",
]

MONTHS = [
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]


MANUAL_HANDOFF_RESULTS = {
    "play_store_manual",
    "phone_verification",
    "manual_verification",
    "terms_waiting_for_user",
    "second_login_manual",
    "second_login_phone_manual",
    "second_login_failed",
    "two_factor_manual",
    "two_factor_phone_manual",
    "security_check_manual",
    "recovery_manual",
}

FLAGGED_REAUTH_RESULTS = {
    "flagged_reauth",
    "account_disabled",
    "second_login_failed",
}


def normalized_text(value: str) -> str:
    """Normalize punctuation variants emitted by Google WebView pages."""
    return (
        value.replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
        .replace("\u00a0", " ")
        .lower()
    )

SECOND_LOGIN_NEEDLES = (
    "sign in again",
    "sign in to continue",
    "enter your password",
    "welcome back",
)

TWO_FACTOR_NEEDLES = (
    "2-step verification",
    "2 factor authentication",
    "two-factor authentication",
    "google authenticator",
    "authenticator app",
    "security key",
    "passkey",
)

SECURITY_CHECK_NEEDLES = (
    "verify it's you",
    "to help keep your account secure",
    "unusual about your activity",
    "suspicious activity",
    "try another way",
    "confirm you're not a robot",
)

RECOVERY_NEEDLES = (
    "recovery email",
    "recovery phone",
    "add phone number",
    "add a recovery",
    "secure your account",
)


@dataclass
class Account:
    username: str
    password: str
    first_name: str
    last_name: str
    month: str
    day: int
    year: int


DEFAULT_STATE_PATH = Path(__file__).with_name(".runstate") / "pending-account.json"
STATE_PATH = DEFAULT_STATE_PATH
COMPLETED_PATH = Path(__file__).with_name(".runstate") / "completed-accounts.jsonl"


def sync_console_account(
    account: Account,
    result: str,
    phone=None,
    completed: bool = False,
    environment_path: str = "",
    proxy_url: str = "",
    fingerprint: dict | None = None,
    sms_provider_name: str = "",
    sms_country: str = "",
    last_verified_at: float | None = None,
) -> None:
    """Mirror registration state into the encrypted console account store."""
    if STATE_PATH != DEFAULT_STATE_PATH:
        return
    try:
        from console_store import STORE

        phone_number = ""
        resolved_provider = sms_provider_name
        resolved_country = sms_country
        if phone:
            raw_phone = str(getattr(phone, "phone", "") or "")
            country_code = str(getattr(phone, "country_code", "") or "")
            phone_number = raw_phone if raw_phone.startswith("+") else f"+{country_code}{raw_phone}"
            resolved_provider = resolved_provider or str(getattr(phone, "provider", "") or "")
            resolved_country = resolved_country or str(getattr(phone, "country", "") or "")
        success = result in {"gmail_opened", "second_login_ok", "two_factor_enabled"}
        raw_instance = os.environ.get("LDPLAYER_INSTANCE") or LDPLAYER_INSTANCE
        STORE.upsert_account(
            {
                "email": f"{account.username}@gmail.com",
                "password": account.password,
                "phone": phone_number,
                "firstName": account.first_name,
                "lastName": account.last_name,
                "birthday": f"{account.month} {account.day}, {account.year}",
                "status": "active" if success or completed else "pending",
                "result": result,
                "source": "registration",
                "instance": int(raw_instance) if str(raw_instance).isdigit() else None,
                "twofaStatus": "phone_enabled" if result == "two_factor_enabled" else "off",
                "twofaMethod": "phone" if result == "two_factor_enabled" else "",
                "proxyUrl": proxy_url,
                "environmentPath": environment_path,
                "environmentFingerprint": fingerprint or {},
                "smsProvider": resolved_provider,
                "smsCountry": resolved_country,
                "lastVerifiedAt": last_verified_at or time.time(),
            }
        )
    except Exception as exc:
        log(f"Could not sync console account store: {exc}")


def save_account_state(account: Account, stage: str, phone=None) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "stage": stage,
        "updated_at": time.time(),
        "account": {
            "username": account.username,
            "password": account.password,
            "first_name": account.first_name,
            "last_name": account.last_name,
            "month": account.month,
            "day": account.day,
            "year": account.year,
        },
    }
    if phone:
        payload["phone"] = {
            "phone": phone.phone,
            "country_code": phone.country_code,
            "activation_id": phone.activation_id,
            "provider": phone.provider,
            "can_receive_multiple": phone.can_receive_multiple,
            "last_code": phone.last_code,
            "country": getattr(phone, "country", ""),
        }
    temp = STATE_PATH.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=True, indent=2), encoding="utf-8")
    temp.replace(STATE_PATH)
    sync_console_account(account, stage, phone)


def load_account_state():
    if not STATE_PATH.is_file():
        return None, None, ""
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        account = Account(**data["account"])
        phone = None
        if data.get("phone"):
            import sms_provider

            phone = sms_provider.SmsNumber(**data["phone"])
        return account, phone, str(data.get("stage") or "")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log(f"Could not load pending account state: {exc}")
        return None, None, ""


def append_completed_account(
    account: Account,
    result: str,
    phone=None,
    environment_path: str = "",
    proxy_url: str = "",
    fingerprint: dict | None = None,
    sms_provider_name: str = "",
    sms_country: str = "",
    last_verified_at: float | None = None,
) -> None:
    COMPLETED_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "email": f"{account.username}@gmail.com",
        "password": account.password,
        "result": result,
        "completed_at": time.time(),
        "proxy_url": proxy_url,
        "environment_path": environment_path,
        "environment_fingerprint": fingerprint or {},
        "sms_provider": sms_provider_name,
        "sms_country": sms_country,
        "last_verified_at": last_verified_at or time.time(),
    }
    with COMPLETED_PATH.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=True) + "\n")
    sync_console_account(
        account,
        result,
        phone,
        completed=True,
        environment_path=environment_path,
        proxy_url=proxy_url,
        fingerprint=fingerprint,
        sms_provider_name=sms_provider_name,
        sms_country=sms_country,
        last_verified_at=last_verified_at,
    )


def log(message: str) -> None:
    print(message, flush=True)


def generate_account(prefix: str = "", password_length: int = 12) -> Account:
    alphabet = string.ascii_lowercase + string.digits
    stem = prefix or "gm" + "".join(random.choice(string.ascii_lowercase) for _ in range(6))
    suffix = "".join(random.choice(alphabet) for _ in range(8))
    username = (stem + suffix)[:28]
    password_length = max(10, min(int(password_length), 64))
    random_source = random.SystemRandom()
    password_chars = [
        random_source.choice(string.ascii_uppercase),
        random_source.choice(string.ascii_lowercase),
        random_source.choice(string.digits),
        random_source.choice("!@#"),
    ]
    password_chars.extend(
        random_source.choice(string.ascii_letters + string.digits + "!@#")
        for _ in range(password_length - len(password_chars))
    )
    random_source.shuffle(password_chars)
    password = "".join(password_chars)
    return Account(
        username=username,
        password=password,
        first_name=random.choice(FIRST_NAMES),
        last_name=random.choice(LAST_NAMES),
        month=random.choice(MONTHS[:5]),
        day=random.randint(1, 28),
        year=random.randint(1985, 2000),
    )


def make_driver(
    server_url: str,
    device_name: str,
    no_reset: bool,
    launch_gmail: bool = True,
    launch_play_store: bool = False,
    system_port: int | None = None,
    skip_server_install: bool = False,
) -> webdriver.Remote:
    options = UiAutomator2Options()
    options.platform_name = "Android"
    options.device_name = "LDPlayer"
    options.set_capability("udid", device_name)
    options.automation_name = "UiAutomator2"
    options.no_reset = no_reset
    options.new_command_timeout = 600
    raw_adb_server_port = (os.environ.get("ANDROID_ADB_SERVER_PORT") or "").strip()
    if raw_adb_server_port.isdigit():
        options.set_capability("adbPort", int(raw_adb_server_port))
    if system_port:
        options.set_capability("systemPort", int(system_port))
        options.set_capability("mjpegServerPort", int(system_port) + 100)
    if launch_play_store:
        options.app_package = "com.android.vending"
        options.app_activity = "com.android.vending.AssetBrowserActivity"
        options.set_capability("appWaitActivity", "com.android.vending.*,*")
        options.set_capability("appWaitDuration", 90000)
    elif launch_gmail:
        options.app_package = "com.google.android.gm"
        options.app_activity = "com.google.android.gm.ConversationListActivityGmail"
        options.set_capability(
            "appWaitActivity",
            ",".join(
                [
                    "com.google.android.gm.ConversationListActivityGmail",
                    "com.google.android.gm.welcome.*",
                    "com.google.android.gm.welcome.WelcomeTourActivity",
                    "com.google.android.gm.welcome.SetupAddressesActivity",
                    "com.google.android.gms.*",
                    "*",
                ]
            ),
        )
        options.set_capability("appWaitDuration", 90000)
    options.set_capability("adbExecTimeout", 90000)
    options.set_capability("uiautomator2ServerInstallTimeout", 90000)
    options.set_capability("uiautomator2ServerLaunchTimeout", 90000)
    options.set_capability("ignoreHiddenApiPolicyError", True)
    options.set_capability("disableWindowAnimation", True)
    options.set_capability("skipLogcatCapture", True)
    options.set_capability("uiautomator2ServerReadTimeout", 90000)
    if skip_server_install:
        options.set_capability("skipServerInstallation", True)
    return webdriver.Remote(server_url, options=options)


def ensure_appium_server(server_url: str) -> None:
    parsed = urlparse(server_url)
    port = parsed.port or 4723
    status_url = f"{parsed.scheme or 'http'}://{parsed.hostname or '127.0.0.1'}:{port}/status"
    try:
        with urlopen(status_url, timeout=3):
            return
    except Exception:
        pass

    script = Path(__file__).with_name("scripts") / "watch_appium.ps1"
    if not script.is_file():
        log(f"Appium is not responding at {status_url}, and watchdog script is missing: {script}")
        return
    raw_adb_server_port = (os.environ.get("ANDROID_ADB_SERVER_PORT") or "5037").strip()
    adb_server_port = int(raw_adb_server_port) if raw_adb_server_port.isdigit() else 5037
    log(f"Appium is not responding at {status_url}; starting watchdog on adb server {adb_server_port}.")
    subprocess.Popen(
        [
            "powershell",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script),
            "-AppiumPort",
            str(port),
            "-AdbServerPort",
            str(adb_server_port),
        ],
        cwd=str(Path(__file__).resolve().parent),
    )
    deadline = time.time() + 45
    while time.time() < deadline:
        try:
            with urlopen(status_url, timeout=3):
                log(f"Appium ready at {status_url}")
                return
        except Exception:
            time.sleep(2)
    log(f"warning: Appium did not become ready at {status_url} within 45s")


def is_element_visible(el) -> bool:
    try:
        rect = el.rect
        return rect.get("width", 0) > 0 and rect.get("height", 0) > 0
    except (StaleElementReferenceException, WebDriverException):
        return False


def visible_texts(driver: webdriver.Remote) -> list[str]:
    last_error: Exception | None = None
    for _ in range(5):
        texts: list[str] = []
        try:
            for el in driver.find_elements(By.XPATH, "//*[@text or @content-desc]"):
                if not is_element_visible(el):
                    continue
                text = (el.get_attribute("text") or el.get_attribute("content-desc") or "").strip()
                if text and text not in texts:
                    texts.append(text)
            return texts
        except WebDriverException as exc:
            last_error = exc
            log(f"retry visible_texts after driver error: {str(exc)[:120]}")
            time.sleep(2)
    if last_error:
        raise last_error
    return []


def manual_handoff_result(texts: list[str]) -> str | None:
    joined = normalized_text("\n".join(texts))
    if any(needle in joined for needle in TWO_FACTOR_NEEDLES):
        return "two_factor_manual"
    if any(needle in joined for needle in SECOND_LOGIN_NEEDLES):
        return "second_login_manual"
    if any(needle in joined for needle in SECURITY_CHECK_NEEDLES):
        return "security_check_manual"
    if any(needle in joined for needle in RECOVERY_NEEDLES):
        return "recovery_manual"
    return None


def log_screen(title: str, texts: list[str]) -> None:
    log(f"\n--- {title} ---")
    log(" | ".join(texts[:80]))


def dump_state(driver: webdriver.Remote, title: str) -> list[str]:
    texts = visible_texts(driver)
    log_screen(title, texts)
    return texts


def find_text(driver: webdriver.Remote, text: str, contains: bool = False):
    last_error: Exception | None = None
    for _ in range(4):
        try:
            if contains:
                needle = xpath_literal(text.lower())
                xpath = (
                    "//*[contains(translate(@text,"
                    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
                    f"{needle}) or contains(translate(@content-desc,"
                    "'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),"
                    f"{needle})]"
                )
            else:
                xpath = f"//*[@text={xpath_literal(text)} or @content-desc={xpath_literal(text)}]"
            els = driver.find_elements(By.XPATH, xpath)
            visible = [el for el in els if is_element_visible(el)]
            if visible:
                return visible[0]
            # Android exposes curly quotes in these Google pages while the
            # codebase often uses straight quotes.  Fall back to normalized
            # in-Python matching to avoid invalid/missed selectors.
            needle = normalized_text(text)
            for el in driver.find_elements(By.XPATH, "//*[@text or @content-desc]"):
                if not is_element_visible(el):
                    continue
                raw = (el.get_attribute("text") or el.get_attribute("content-desc") or "").strip()
                value = normalized_text(raw)
                if not value:
                    continue
                if contains:
                    if needle in value:
                        return el
                elif value == needle:
                    return el
            return None
        except WebDriverException as exc:
            last_error = exc
            log(f"retry find_text after driver error: {str(exc)[:120]}")
            time.sleep(2)
    if last_error:
        raise last_error
    return None


def find_resource_id(driver: webdriver.Remote, resource_id: str):
    last_error: Exception | None = None
    for _ in range(4):
        try:
            xpath = f"//*[@resource-id={xpath_literal(resource_id)}]"
            els = driver.find_elements(By.XPATH, xpath)
            visible = [el for el in els if is_element_visible(el)]
            return visible[0] if visible else None
        except WebDriverException as exc:
            last_error = exc
            log(f"retry find_resource_id after driver error: {str(exc)[:120]}")
            time.sleep(2)
    if last_error:
        raise last_error
    return None


def is_stale_error(exc: Exception) -> bool:
    return isinstance(exc, StaleElementReferenceException) or "stale element reference" in str(exc).lower()


def xpath_literal(value: str) -> str:
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    parts = value.split("'")
    return "concat(" + ", \"'\", ".join(f"'{part}'" for part in parts) + ")"


def click_text(driver: webdriver.Remote, text: str, contains: bool = False, timeout: int = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        el = find_text(driver, text, contains=contains)
        if el:
            try:
                log(f"click: {text}")
                el.click()
                time.sleep(2)
                return True
            except (StaleElementReferenceException, WebDriverException) as exc:
                if not is_stale_error(exc):
                    raise
                time.sleep(1)
        time.sleep(1)
    return False


def tap_text_center(driver: webdriver.Remote, text: str, contains: bool = False, timeout: int = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        el = find_text(driver, text, contains=contains)
        if el:
            rect = el.rect
            x = int(rect["x"] + rect["width"] / 2)
            y = int(rect["y"] + rect["height"] / 2)
            log(f"tap: {text} at {x},{y}")
            driver.execute_script("mobile: clickGesture", {"x": x, "y": y})
            time.sleep(2)
            return True
        time.sleep(1)
    return False


def click_or_tap_text(driver: webdriver.Remote, text: str, contains: bool = False, timeout: int = 20) -> bool:
    before = visible_texts(driver)
    if not click_text(driver, text, contains=contains, timeout=timeout):
        return False
    time.sleep(1)
    after = visible_texts(driver)
    if after != before:
        return True
    return tap_text_center(driver, text, contains=contains, timeout=3)


def click_next(driver: webdriver.Remote, timeout: int = 20) -> bool:
    return click_text(driver, "NEXT", timeout=timeout) or click_text(driver, "Next", timeout=timeout)


def submit_next(driver: webdriver.Remote, timeout: int = 20) -> bool:
    """Advance a Google form even when the soft keyboard covers the Next button."""
    if click_next(driver, timeout=min(timeout, 6)):
        return True
    before = visible_texts(driver)
    try:
        driver.execute_script("mobile: performEditorAction", {"action": "next"})
    except WebDriverException:
        try:
            driver.press_keycode(66)
        except WebDriverException:
            pass
    time.sleep(3)
    if visible_texts(driver) != before:
        return True
    try:
        driver.hide_keyboard()
    except WebDriverException:
        try:
            driver.press_keycode(4)
        except WebDriverException:
            pass
    time.sleep(1)
    return click_next(driver, timeout=max(3, timeout - 6))


def require_page(driver: webdriver.Remote, needles: list[str], title: str, timeout: int = 30) -> list[str]:
    texts = wait_until_any(driver, needles, timeout=timeout)
    joined = "\n".join(texts).lower()
    if not any(needle.lower() in joined for needle in needles):
        dump_state(driver, f"unexpected page while waiting for {title}")
        raise RuntimeError(f"Expected {title}, but none of these were visible: {', '.join(needles)}")
    return texts


def input_by_text_hint(driver: webdriver.Remote, hint: str, value: str, timeout: int = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        el = find_text(driver, hint, contains=True)
        if el:
            log(f"type into {hint}: {mask(value)}")
            el.click()
            time.sleep(0.5)
            el.send_keys(value)
            time.sleep(0.5)
            return True
        time.sleep(1)
    return False


def input_by_resource_id(driver: webdriver.Remote, resource_id: str, value: str, timeout: int = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        el = find_resource_id(driver, resource_id)
        if el:
            log(f"type into {resource_id}: {mask(value)}")
            el.click()
            time.sleep(0.5)
            try:
                el.clear()
            except WebDriverException:
                pass
            el.send_keys(value)
            time.sleep(0.5)
            return True
        time.sleep(1)
    return False


def input_name_fields(driver: webdriver.Remote, first_name: str, last_name: str) -> bool:
    end = time.time() + 25
    while time.time() < end:
        edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
        if edits:
            if len(edits) >= 2:
                return input_edittexts(driver, [first_name, last_name])
            if input_edittext_index(driver, 0, first_name, timeout=3):
                device = driver_device(driver)
                adb_tap(device, x=800, y=330)
                time.sleep(1)
                adb_run(device, "shell", "input", "text", first_name, timeout=15)
                adb_tap(device, x=800, y=460)
                time.sleep(1)
                adb_run(device, "shell", "input", "keyevent", "123", timeout=10)
                for _ in range(20):
                    adb_run(device, "shell", "input", "keyevent", "67", timeout=10)
                adb_run(device, "shell", "input", "text", last_name, timeout=15)
                time.sleep(1)
                return True
        if input_by_resource_id(driver, "firstName", first_name, timeout=3):
            if input_by_resource_id(driver, "lastName", last_name, timeout=3):
                return True
            try:
                driver.hide_keyboard()
            except WebDriverException:
                pass
            time.sleep(1)
            if input_by_resource_id(driver, "lastName", last_name, timeout=3):
                return True
            try:
                driver.press_keycode(61)  # TAB moves to the next field in WebView forms.
            except WebDriverException:
                pass
            time.sleep(1)
            edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
            if len(edits) >= 2:
                return input_edittexts(driver, [first_name, last_name])
            if input_edittext_index(driver, 1, last_name, timeout=3):
                return True
            device = driver_device(driver)
            adb_tap(device, x=1010, y=435)
            time.sleep(1)
            adb_run(device, "shell", "input", "text", last_name, timeout=15)
            time.sleep(1)
            return True
        time.sleep(1)
    return False


def input_edittexts(driver: webdriver.Remote, values: list[str]) -> bool:
    edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
    if len(edits) < len(values):
        return False
    for el, value in zip(edits, values):
        el.click()
        time.sleep(0.4)
        log(f"type: {mask(value)}")
        el.send_keys(value)
        time.sleep(0.4)
    return True


def input_edittext_index(driver: webdriver.Remote, index: int, value: str, timeout: int = 20) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
        if len(edits) > index:
            el = edits[index]
            el.click()
            time.sleep(0.4)
            try:
                el.clear()
            except WebDriverException:
                pass
            log(f"type into edittext[{index}]: {mask(value)}")
            el.send_keys(value)
            time.sleep(0.4)
            return True
        time.sleep(1)
    return False


def mask(value: str) -> str:
    if len(value) >= 8 and any(ch.isdigit() for ch in value):
        return "*" * len(value)
    return value


def wait_until_any(driver: webdriver.Remote, needles: list[str], timeout: int = 60) -> list[str]:
    end = time.time() + timeout
    while time.time() < end:
        texts = visible_texts(driver)
        joined = "\n".join(texts).lower()
        if any(needle.lower() in joined for needle in needles):
            return texts
        time.sleep(2)
    return visible_texts(driver)


def select_spinner_item(driver: webdriver.Remote, field_text: str, item_text: str) -> bool:
    if not click_or_tap_text(driver, field_text, contains=True, timeout=10):
        return False
    time.sleep(1)
    return _select_dropdown_item(driver, item_text)


def select_spinner_by_index(driver: webdriver.Remote, index: int, item_text: str) -> bool:
    spinners = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.Spinner") if is_element_visible(el)]
    if len(spinners) <= index:
        return False
    spinners[index].click()
    time.sleep(1)
    return _select_dropdown_item(driver, item_text)


def birthday_gender_spinner(driver: webdriver.Remote):
    # In the Google WebView the ID belongs to a wrapper, and Gender is a hint.
    xpath = (
        "//*[@resource-id='gender']//android.widget.Spinner"
        " | //android.widget.Spinner[@resource-id='gender' or starts-with(@hint, 'Gender')]"
    )
    for el in driver.find_elements(By.XPATH, xpath):
        if is_element_visible(el):
            return el
    # Some WebViews only expose the two spinners in form order (Month, Gender).
    spinners = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.Spinner") if is_element_visible(el)]
    return spinners[1] if len(spinners) == 2 else None


def ensure_birthday_gender(driver: webdriver.Remote) -> bool:
    def value(field) -> str:
        return normalized_text(field.get_attribute("text") or "").strip() if field else ""

    def option(d):
        xpath = "//android.widget.ListView//*[@text='Rather not say' or @content-desc='Rather not say']"
        return next((el for el in d.find_elements(By.XPATH, xpath) if is_element_visible(el)), None)

    def selected(d) -> bool:
        # The open menu also contains the desired text. Read the field itself.
        return value(birthday_gender_spinner(d)) == "rather not say" and not option(d)

    wait = WebDriverWait(driver, 2, poll_frequency=0.25, ignored_exceptions=(StaleElementReferenceException,))
    tapped = False
    for attempt in range(1, 4):
        try:
            field = wait.until(birthday_gender_spinner)
            current = value(field)
            item = option(driver)
            if current in {"female", "male", "custom"}:
                # Preserve a prior selection, but never submit an unexpected tap.
                return not tapped and not item
            if not item:
                if current == "rather not say":
                    return True
                field.click()
                item = wait.until(option)
            tapped = True
            driver.execute_script("mobile: clickGesture", {"elementId": item.id})
            wait.until(selected)
            log("[birthday] 已确认性别选项生效")
            return True
        except (StaleElementReferenceException, TimeoutException):
            log(f"[birthday] 未确认性别选项（第 {attempt}/3 次）")
    return False


def submit_birthday_page(driver: webdriver.Remote, account: Account) -> None:
    def birthday_filled(values: list[str]) -> bool:
        # A missing day such as 1 must not match the year 1988.
        return (
            account.month in values
            and str(account.year) in values
            and (str(account.day) in values or f"{account.day:02d}" in values)
        )

    texts = require_page(
        driver, ["Basic information", "birthday", "gender", "Module load failure"], "birthday page", timeout=45
    )
    log_screen("birthday page", texts)
    if any("module load failure" in text.lower() for text in texts):
        raise RuntimeError("Google 页面模块加载失败，请检查模拟器网络后重试。")
    if account.month not in texts and not select_spinner_item(driver, "Month", account.month):
        if not select_spinner_by_index(driver, 0, account.month):
            raise RuntimeError("Could not select birth month")
    if not birthday_filled(texts):
        for attempt in range(1, 4):
            if input_birthday_with_keycodes(driver, account.day, account.year):
                time.sleep(1)
                texts = dump_state(driver, "birthday after keycode input")
                if birthday_filled(texts):
                    log(f"[birthday] 日期已填好（第 {attempt}/3 次）")
                    break
        else:
            raise RuntimeError("基本信息页未能确认出生年月日，未点击下一步。")
    try:
        if driver.is_keyboard_shown():
            driver.hide_keyboard()
    except WebDriverException:
        pass
    if not ensure_birthday_gender(driver):
        raise RuntimeError("基本信息页未能确认性别（Gender）选项，未点击下一步。请在模拟器中检查下拉框。")
    if not submit_next(driver, timeout=20):
        raise RuntimeError("Could not submit the birthday page")


def input_birthday_with_keycodes(driver: webdriver.Remote, day: int, year: int) -> bool:
    """Fill the two WebView birthday inputs with Appium key events."""
    edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
    if len(edits) < 2:
        return False
    keymap = {
        "0": 7,
        "1": 8,
        "2": 9,
        "3": 10,
        "4": 11,
        "5": 12,
        "6": 13,
        "7": 14,
        "8": 15,
        "9": 16,
    }
    try:
        for index, value in ((0, str(day)), (1, str(year))):
            rect = edits[index].rect
            x = int(rect["x"] + rect["width"] / 2)
            y = int(rect["y"] + rect["height"] / 2)
            driver.execute_script("mobile: clickGesture", {"x": x, "y": y})
            time.sleep(0.8)
            for _ in range(12):
                driver.press_keycode(67)
                time.sleep(0.05)
            for char in value:
                driver.press_keycode(int(keymap[char]))
                time.sleep(0.1)
            time.sleep(0.5)
        return True
    except WebDriverException as exc:
        log(f"[birthday] keycode input failed: {exc}")
        return False


def _select_dropdown_item(driver: webdriver.Remote, item_text: str) -> bool:
    """Scroll an open Android dropdown until item_text is visible, then select it."""
    for step in range(25):
        try:
            driver.execute_script(
                "mobile: scroll",
                {
                    "strategy": "-android uiautomator",
                    "selector": f'new UiSelector().text("{item_text}")',
                    "maxSwipes": 20,
                },
            )
            time.sleep(1)
        except WebDriverException:
            pass
        el = find_text(driver, item_text, contains=False)
        if el:
            rect = el.rect
            x = int(rect["x"] + rect["width"] / 2)
            y = int(rect["y"] + rect["height"] / 2)
            if y < 120:
                log(f"dropdown item {item_text} is above viewport; scroll down")
                try:
                    driver.swipe(500, 350, 500, 800, 400)
                except WebDriverException:
                    driver.press_keycode(19)
                time.sleep(1)
                continue
            if y > 780:
                log(f"dropdown item {item_text} is below viewport; scroll up")
                try:
                    driver.swipe(500, 820, 500, 380, 400)
                except WebDriverException:
                    driver.press_keycode(20)
                time.sleep(1)
                continue
            log(f"tap dropdown item: {item_text} at {x},{y}")
            try:
                driver.execute_script("mobile: clickGesture", {"x": x, "y": y})
                time.sleep(1)
                return True
            except WebDriverException:
                pass

        scrollables = [
            el
            for el in driver.find_elements(By.XPATH, "//*[@scrollable='true']")
            if is_element_visible(el)
        ]
        area = None
        if scrollables:
            candidate = max(scrollables, key=lambda el: el.size["height"] * el.size["width"])
            rect = candidate.rect
            if rect["width"] > 100 and rect["height"] > 100:
                area = (
                    int(rect["x"] + rect["width"] / 2),
                    int(rect["y"] + rect["height"] * 0.8),
                    int(rect["x"] + rect["width"] / 2),
                    int(rect["y"] + rect["height"] * 0.2),
                )
        if area is None:
            area = (500, 820, 500, 420)
        log(f"swipe dropdown list to find: {item_text}")
        try:
            driver.swipe(area[0], area[1], area[2], area[3], 500)
        except WebDriverException:
            driver.press_keycode(20)
        if step >= 10:
            adb_swipe_up(start_y=850, end_y=200)
        time.sleep(1)
    return False


def click_button(driver: webdriver.Remote, text: str, timeout: int = 20) -> bool:
    return click_or_tap_text(driver, text, contains=False, timeout=timeout)


def click_create_account_personal(driver: webdriver.Remote) -> bool:
    def advanced_to_signup() -> bool:
        joined = "\n".join(visible_texts(driver))
        return (
            "Enter your name" in joined
            or "First name" in joined
            or "Create a Google Account" in joined
            or "Create your Google Account" in joined
            or "Basic information" in joined
        )

    for attempt in range(1, 4):
        if advanced_to_signup():
            return True
        for _ in range(15):
            loading = "\n".join(visible_texts(driver)).lower()
            if not any(
                needle in loading
                for needle in ("checking info", "checking information", "loading", "indeterminate")
            ):
                break
            time.sleep(2)
        el = find_text(driver, "Create account") or find_text(driver, "Create account", contains=True)
        if not el:
            time.sleep(1)
            continue
        log(f"open Create account menu (attempt {attempt})")
        rect = el.rect
        cx = int(rect["x"] + rect["width"] / 2)
        cy = int(rect["y"] + rect["height"] / 2)
        driver.execute_script("mobile: clickGesture", {"x": cx, "y": cy})
        time.sleep(4)
        wait_until_any(
            driver,
            ["For my personal use", "Personal use", "For me", "For work"],
            timeout=5,
        )
        for label in ("For my personal use", "Personal use", "For me", "For work"):
            if click_or_tap_text(driver, label, contains=True, timeout=2):
                time.sleep(2)
                if advanced_to_signup():
                    return True
                break
        time.sleep(2)
        try:
            driver.press_keycode(20)  # DPAD_DOWN selects the first menu item.
            time.sleep(0.6)
            driver.press_keycode(66)  # ENTER
        except Exception as exc:
            log(f"press_keycode failed: {exc}")
        time.sleep(2.5)
        if advanced_to_signup():
            return True
        log("menu select did not advance, retrying...")
    return False


def proceed_gmail_onboarding(driver: webdriver.Remote) -> None:
    for _ in range(12):
        texts = dump_state(driver, "gmail onboarding")
        joined = "\n".join(texts)
        if "Update your device to stay secure" in joined and "Dismiss" in texts:
            click_text(driver, "Dismiss", timeout=5)
        elif "Welcome to Gmail" in joined and "SKIP" in texts:
            click_text(driver, "SKIP", timeout=5)
        elif "Welcome to Gmail" in joined and "Next" in texts:
            click_text(driver, "Next", timeout=5)
        elif "GOT IT" in texts:
            click_text(driver, "GOT IT", timeout=5)
        elif "OK" in texts and "Please add at least one email address." in joined:
            click_text(driver, "OK", timeout=5)
        elif "Add an email address" in texts:
            click_text(driver, "Add an email address", timeout=5)
        elif "Google" in texts:
            click_text(driver, "Google", timeout=5)
            wait_until_any(driver, ["Sign in", "Create account", "Checking info"], timeout=60)
            return
        elif "Create account" in joined or "Sign in" in joined:
            return
        elif "Basic information" in joined or "Enter your name" in joined:
            return
        else:
            break


class PlayStoreHandoff(RuntimeError):
    """The store is already open on a profile. Leave it untouched."""


def is_play_store_home(texts: list[str]) -> bool:
    labels = {normalized_text(text).strip(" .。") for text in texts}
    profile = {"账号和设置", "帐号和设置", "帳戶和設定", "account and settings"}
    search = {
        "在 google play 中搜索", "搜索应用和游戏", "搜尋應用程式和遊戲",
        "search google play", "search apps & games", "search apps and games", "search games",
    }
    return bool(labels & profile) and (
        bool(labels & search) or {"游戏", "应用"} <= labels or {"games", "apps"} <= labels
    )


def proceed_play_store_onboarding(driver: webdriver.Remote) -> None:
    """Open Google Play Store and advance to the Google account creation page."""
    try:
        driver.execute_script(
            "mobile: startActivity",
            {
                "component": "com.android.vending/.AssetBrowserActivity",
            },
        )
        time.sleep(5)
    except Exception as exc:
        log(f"Appium start_activity for Play Store failed; will retry in loop: {exc}")
    signin_stuck = 0
    previous = None
    for _ in range(14):
        texts = visible_texts(driver)
        if any("DF-DFERH-01" in text for text in texts):
            log_screen("play store onboarding", texts)
            raise RuntimeError("Google Play 检索信息失败（DF-DFERH-01）。任务已停止，请先检查商店首页。")
        if any("无法完成更新" in text for text in texts):
            log_screen("play store onboarding", texts)
            raise RuntimeError("Google Play 无法完成更新。任务已停止，请先在模拟器中检查商店。")
        if is_play_store_home(texts):
            raise PlayStoreHandoff(
                "Google Play 已进入商店首页，未打开注册页。请在模拟器右上角的“账号和设置”中核对当前账号。"
                "本次未创建新账号，批次已结束。"
            )
        if texts != previous:
            log_screen("play store onboarding", texts)
            previous = texts
        joined = "\n".join(texts)
        if any(marker in joined for marker in ("Create account", "Enter your name", "First name", "Basic information")):
            return
        if "Sign in" in joined:
            signin_stuck += 1
            if signin_stuck >= 5:
                log("Play Store Sign in did not open Google sign-up; using direct Google sign-up page")
                device = driver_device(driver)
                adb_run(
                    device,
                    "shell",
                    "am",
                    "start",
                    "-a",
                    "android.intent.action.VIEW",
                    "-d",
                    "https://accounts.google.com/signup/v2/webcreateaccount?flowName=GlifWebSignIn",
                    "-n",
                    "com.android.chrome/org.chromium.chrome.browser.ChromeTabbedActivity",
                    timeout=20,
                )
                time.sleep(8)
                for _ in range(5):
                    texts = dump_state(driver, "direct google sign-up")
                    joined = "\n".join(texts)
                    if any(
                        marker in joined
                        for marker in ("Create account", "Enter your name", "First name", "Basic information")
                    ):
                        return
                    time.sleep(3)
                raise RuntimeError("Direct Google sign-up page did not open")
            if click_text(driver, "Sign in", timeout=5):
                time.sleep(3)
                continue
            time.sleep(2)
            continue
        if "Home screen" in joined or "Search games" in joined:
            try:
                driver.execute_script(
                    "mobile: startActivity",
                    {
                        "component": "com.android.vending/.AssetBrowserActivity",
                    },
                )
                time.sleep(4)
            except Exception:
                pass
            continue
        if any(marker in texts for marker in ("AGREE", "ACCEPT", "Continue", "NEXT")):
            click_first_text(driver, ("AGREE", "ACCEPT", "Continue", "NEXT"), timeout=5)
            time.sleep(1)
            continue
        time.sleep(2)
    raise RuntimeError("未能从 Google Play 打开注册页，请在模拟器中检查当前页面。")


def complete_post_phone_flow(driver: webdriver.Remote, accept_terms: bool) -> str:
    terms_clicked = False
    services_clicked = False
    personalization_clicked = False
    reauth_attempts = 0
    for _ in range(30):
        texts = dump_state(driver, "post-phone flow")
        joined = "\n".join(texts).lower()

        handoff = manual_handoff_result(texts)
        if handoff:
            return handoff

        if "conversationlistactivitygmail" in driver.current_activity.lower():
            return "gmail_opened"

        if "review your account info" in joined:
            click_next(driver, timeout=10)
            continue

        if "confirm settings" in joined and "confirm" in joined:
            click_first_text(driver, ("Confirm", "OK"), timeout=5)
            time.sleep(5)
            continue

        if "terms of service" in joined and "decline" in joined:
            if click_button(driver, "Accept", timeout=10):
                time.sleep(5)
                continue

        if (
            "privacy and terms" in joined
            and "customize your google experience" not in joined
            and "more options" not in joined
        ):
            if not accept_terms:
                return "terms_waiting_for_user"
            if terms_clicked or "loading" in joined or "indeterminate" in joined:
                time.sleep(5)
                continue
            for _ in range(30):
                adb_swipe_up(start_y=850, end_y=200)
                time.sleep(0.5)
            scroll_webview_to_bottom(driver, text="I agree")
            # Only the exact bottom button may be clicked.  A broad contains
            # match also selects the "I agree to the Terms of Service" link in
            # the body and keeps the page stuck at the top.
            tap_bottom_agreement(
                driver,
                "privacy and terms",
                ("I agree", "I AGREE"),
            )
            terms_clicked = True
            time.sleep(5)
            continue

        if "customize your google experience" in joined:
            if personalization_clicked:
                time.sleep(3)
                continue
            for _ in range(40):
                adb_swipe_up(start_y=850, end_y=200)
                time.sleep(0.35)
            scroll_webview_to_bottom(driver, text="I agree")
            tap_bottom_agreement(
                driver,
                "customize your google experience",
                ("I agree", "I AGREE"),
            )
            personalization_clicked = True
            time.sleep(5)
            continue

        if "show me personalized recommendations in search services" in joined:
            if personalization_clicked:
                time.sleep(3)
                continue
            if click_or_tap_text(
                driver,
                "Don't show me personalized recommendations in Search services",
                contains=True,
                timeout=10,
            ):
                time.sleep(3)
                continue

        if "save my youtube history in my google account" in joined:
            if personalization_clicked:
                time.sleep(3)
                continue
            if click_or_tap_text(
                driver,
                "Don't save my YouTube History in my Google Account",
                contains=True,
                timeout=10,
            ):
                time.sleep(3)
                continue

        if "google services" in joined:
            if services_clicked or "loading" in joined or "indeterminate" in joined:
                time.sleep(5)
                continue
            scroll_webview_to_bottom(driver, text="ACCEPT")
            tap_bottom_agreement(
                driver,
                "google services",
                ("ACCEPT", "I agree"),
            )
            services_clicked = True
            time.sleep(5)
            continue

        if "take me to gmail" in joined:
            click_button(driver, "TAKE ME TO GMAIL", timeout=10)
            continue

        if "authentication is required" in joined and "try again" in joined:
            reauth_attempts += 1
            if reauth_attempts >= 2:
                log("Play Store requires reauthentication right after signup; rejecting flagged account")
                return "flagged_reauth"
            if click_button(driver, "Try again", timeout=10):
                time.sleep(5)
                continue

        if ("session ended" in joined or "you're not signed in" in joined) and "try again" in joined:
            log("Google sign-up session expired; pressing Try again")
            if click_button(driver, "Try again", timeout=10):
                time.sleep(5)
                continue

        if "enhanced ad privacy" in joined:
            if tap_bottom_agreement(
                driver,
                "enhanced ad privacy",
                ("Got it", "OK", "Accept", "More"),
            ):
                time.sleep(3)
                continue

        if "add another email address" in joined and any("@gmail.com" in text for text in texts):
            click_button(driver, "TAKE ME TO GMAIL", timeout=10)
            continue

        if "this may take a few moments" in joined or "loading" in joined:
            time.sleep(5)
            continue

        if any("phone number" in text.lower() or "verification code" in text.lower() for text in texts):
            return "phone_verification"

        time.sleep(2)

    return "unknown_post_phone_step"


def post_login_manual_check(driver: webdriver.Remote, seconds: int = 30) -> str:
    end = time.time() + seconds
    result = "gmail_opened"
    while time.time() < end:
        texts = dump_state(driver, "post-login check")
        handoff = manual_handoff_result(texts)
        if handoff:
            return handoff
        joined = "\n".join(texts).lower()
        if "take me to gmail" in joined:
            click_button(driver, "TAKE ME TO GMAIL", timeout=5)
        elif "add another email address" in joined and any("@gmail.com" in text for text in texts):
            click_button(driver, "TAKE ME TO GMAIL", timeout=5)
        elif "open navigation drawer" in joined or "compose" in joined or "search in mail" in joined:
            result = "gmail_opened"
        time.sleep(3)
    return result


PHONE_REJECT_NEEDLES = [
    "couldn't verify",
    "could not verify",
    "can't be used",
    "cannot be used",
    "this phone number cannot",
    "invalid",
    "wrong number",
    "try another",
    "too many",
    "problem verifying",
    "enter a valid",
]

PHONE_CODE_NEEDLES = [
    "verification code",
    "enter the code",
    "enter code",
    "6-digit code",
    "enter the 6",
    "g-",
    "confirm you're not a robot",
    "we sent",
    "sent a text",
]

POST_PHONE_SUCCESS_NEEDLES = [
    "Review your account info",
    "Privacy and Terms",
    "Google services",
    "TAKE ME TO GMAIL",
]


def return_to_phone_entry(driver: webdriver.Remote) -> bool:
    def phone_field_visible() -> bool:
        joined = normalized_text("\n".join(visible_texts(driver)))
        return "phone number" in joined and not any(needle in joined for needle in PHONE_CODE_NEEDLES)

    if not phone_field_visible():
        try:
            driver.back()
        except WebDriverException:
            driver.press_keycode(4)

    end = time.time() + 12
    while time.time() < end:
        if phone_field_visible():
            edits = [
                el
                for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText")
                if is_element_visible(el)
            ]
            if edits:
                try:
                    edits[0].clear()
                except WebDriverException:
                    pass
            return True
        time.sleep(1)
    return False


def enter_phone_number(driver: webdriver.Remote, full_number: str) -> bool:
    """Fill the phone-entry field with an international number (+CC...).
    Best-effort: tries the visible EditText first, then common hints."""
    if input_edittext_index(driver, 0, full_number, timeout=10):
        return True
    for hint in ("Phone number", "phone number", "Phone"):
        if input_by_text_hint(driver, hint, full_number, timeout=5):
            return True
    return False


def auto_phone_verification(
    driver: webdriver.Remote,
    accept_terms: bool,
    max_number_tries: int = 5,
    lease_holder: list | None = None,
) -> str:
    """Complete Google phone verification using the firefox.fun SMS provider
    (hero-sms fallback). Returns a post-phone flow result on success, or
    'phone_verification' if it exhausts attempts so manual handling still works."""
    import sms_provider

    if not sms_provider.configured():
        log("Auto phone verification requested but SMS provider is not configured; falling back to manual.")
        return "phone_verification"

    for attempt in range(1, max_number_tries + 1):
        number = None
        try:
            number = sms_provider.request_number()
        except sms_provider.SmsProviderError as exc:
            log(f"[sms] request_number failed (attempt {attempt}): {exc}")
            time.sleep(3)
            continue

        # hero returns a full number already carrying the country code; firefox
        # returns national digits + a separate country_code.
        if number.country_code:
            full_number = f"+{number.country_code}{number.phone}"
        else:
            full_number = number.phone if number.phone.startswith("+") else f"+{number.phone}"
        log(f"[sms] using {full_number} (provider={number.provider}, id={number.activation_id})")

        try:
            if not enter_phone_number(driver, full_number):
                dump_state(driver, "phone entry (no field found)")
                sms_provider.release(number.activation_id, number.provider)
                return "phone_verification"

            click_next(driver, timeout=20)
            texts = wait_until_any(
                driver,
                PHONE_CODE_NEEDLES + PHONE_REJECT_NEEDLES,
                timeout=60,
            )
            joined = "\n".join(texts).lower()

            if any(needle in joined for needle in PHONE_REJECT_NEEDLES):
                dump_state(driver, f"phone number rejected (attempt {attempt})")
                sms_provider.release(number.activation_id, number.provider)
                # Clear the field for the next number before retrying.
                edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
                if edits:
                    try:
                        edits[0].clear()
                    except WebDriverException:
                        pass
                time.sleep(2)
                continue

            if not any(needle in joined for needle in PHONE_CODE_NEEDLES):
                dump_state(driver, "unexpected page after submitting phone")
                sms_provider.release(number.activation_id, number.provider)
                return "phone_verification"

            code = sms_provider.get_code(number.activation_id, number.provider, max_wait=180, interval=5)
            if not code:
                log("[sms] no code received before timeout; releasing and retrying.")
                sms_provider.release(number.activation_id, number.provider)
                if not return_to_phone_entry(driver):
                    return "phone_verification"
                time.sleep(2)
                continue

            if not input_edittext_index(driver, 0, code, timeout=15):
                if not input_by_text_hint(driver, "code", code, timeout=10):
                    dump_state(driver, "code entry (no field found)")
                    sms_provider.release(number.activation_id, number.provider)
                    return "phone_verification"
            click_next(driver, timeout=20) or click_button(driver, "Verify", timeout=10)
            number.last_code = str(code)

            texts = wait_until_any(
                driver,
                POST_PHONE_SUCCESS_NEEDLES + PHONE_REJECT_NEEDLES,
                timeout=90,
            )
            joined = "\n".join(texts).lower()
            if any(needle in joined for needle in PHONE_REJECT_NEEDLES):
                dump_state(driver, f"phone rejected after SMS code (attempt {attempt})")
                sms_provider.release(number.activation_id, number.provider)
                if not return_to_phone_entry(driver):
                    return "phone_verification"
                time.sleep(2)
                continue

            if lease_holder is not None:
                lease_holder.clear()
                lease_holder.append(number)
            else:
                sms_provider.release(number.activation_id, number.provider)
            return complete_post_phone_flow(driver, accept_terms=accept_terms)
        except WebDriverException as exc:
            log(f"[sms] WebDriver error during phone verification: {exc}")
            if number:
                sms_provider.release(number.activation_id, number.provider)
            return "phone_verification"

    log("[sms] exhausted phone number attempts; falling back to manual verification.")
    return "phone_verification"


EMAIL_OR_PHONE_TITLE = "use an email address or phone number"
NO_EMAIL_OR_PHONE_LINK = "Don't have an email address or phone number?"
GMAIL_ADDRESS_MARKERS = ("create an email address", "gmail address", "how you'll sign in")


def signup_page_text(texts: list[str]) -> str:
    # WebView can wrap the heading across lines and use curly apostrophes.
    return " ".join(normalized_text(" ".join(texts)).split())


def wait_for_gmail_address_page(driver: webdriver.Remote, timeout: int = 90) -> list[str]:
    """Select the no-existing-contact option once, then wait for the address form."""
    deadline = time.monotonic() + timeout
    clicked = False
    while True:
        texts = visible_texts(driver)
        joined = signup_page_text(texts)
        if "please select your gender" in joined:
            raise RuntimeError("基本信息页仍提示请选择性别（Please select your gender），请在模拟器中检查。")
        if "module load failure" in joined:
            raise RuntimeError("Google 页面模块加载失败，请检查模拟器网络后重试。")
        if EMAIL_OR_PHONE_TITLE in joined:
            if not clicked:
                if not click_text(driver, NO_EMAIL_OR_PHONE_LINK, timeout=10):
                    raise RuntimeError("未找到“没有邮箱或手机号？”链接，请检查模拟器页面。")
                clicked = True
                log("[signup] 已点击“没有邮箱或手机号？”，等待 Gmail 地址页面")
        elif any(marker in joined for marker in GMAIL_ADDRESS_MARKERS):
            log_screen("gmail address page", texts)
            return texts
        if time.monotonic() >= deadline:
            log_screen("unexpected page while waiting for Gmail address page", texts)
            if clicked:
                raise RuntimeError("点击“没有邮箱或手机号？”后未进入 Gmail 地址页面，请检查模拟器页面。")
            raise RuntimeError("等待 Gmail 地址页面超时，请检查模拟器页面。")
        time.sleep(2)


def create_account_flow(
    driver: webdriver.Remote,
    account: Account,
    stop_after_create_account: bool = False,
    wait_phone_verification: bool = False,
    accept_terms: bool = False,
    auto_phone: bool = False,
    lease_holder: list | None = None,
    resume_from_screen: bool = False,
) -> str:
    texts = dump_state(driver, "sign-in stage")
    joined = signup_page_text(texts)
    at_name = resume_from_screen and any(
        marker in joined for marker in ("enter your name", "create your google account")
    )
    at_birthday = resume_from_screen and any(
        marker in joined for marker in ("enter your birthday and gender", "basic information")
    )
    at_gmail = resume_from_screen and any(
        marker in joined for marker in (EMAIL_OR_PHONE_TITLE, *GMAIL_ADDRESS_MARKERS)
    )
    at_password = resume_from_screen and any(
        marker in joined for marker in ("create a strong password", "show password")
    )
    if not (at_name or at_birthday or at_gmail or at_password):
        wait_until_any(
            driver,
            ["Create account", "Forgot email", "Enter your name", "First name", "Sign in - Google Accounts"],
            timeout=60,
        )
        texts = dump_state(driver, "google sign-in")
        joined = "\n".join(texts)
        if "Create account" in joined or "Forgot email" in joined or "Sign in" in joined:
            if not click_create_account_personal(driver):
                raise RuntimeError("Could not open Create account / For my personal use on Google sign-in page")
            if stop_after_create_account:
                dump_state(driver, "after create account")
                return "stopped_after_create_account"
        at_name = True

    if not (at_birthday or at_gmail or at_password):
        require_page(driver, ["First name", "Enter your name", "Basic information"], "name or birthday page", timeout=45)
        texts = dump_state(driver, "name page")
        if "First name" in "\n".join(texts) or "Enter your name" in "\n".join(texts):
            if not input_name_fields(driver, account.first_name, account.last_name):
                dump_state(driver, "name page (input failed)")
                raise RuntimeError("Could not fill required name fields")
            if not submit_next(driver, timeout=20):
                raise RuntimeError("Could not submit the name page")

    if not (at_gmail or at_password):
        submit_birthday_page(driver, account)

    if not at_password:
        texts = wait_for_gmail_address_page(driver)
        desired = f"{account.username}@gmail.com"
        if any(desired == text for text in texts):
            click_text(driver, desired, timeout=10)
        elif find_text(driver, "Create your own Gmail address", contains=True):
            click_or_tap_text(driver, "Create your own Gmail address", contains=True, timeout=10)
            wait_until_any(driver, ["Gmail address", "Username", "How you'll sign in"], timeout=20)
            time.sleep(1)
            if not input_edittext_index(driver, 0, account.username, timeout=10):
                if not input_by_text_hint(driver, "Gmail address", account.username, timeout=5):
                    if not input_by_text_hint(driver, "Username", account.username, timeout=5):
                        input_edittexts(driver, [account.username])
        elif "how you'll sign in" in signup_page_text(texts) or any("@gmail.com" in text for text in texts):
            if not input_edittext_index(driver, 0, account.username, timeout=10):
                if not input_by_text_hint(driver, "Gmail address", account.username, timeout=5):
                    input_by_text_hint(driver, "Username", account.username, timeout=5)
        else:
            candidate = next((text for text in texts if text.endswith("@gmail.com")), "")
            if not candidate:
                raise RuntimeError("Could not find or enter a Gmail address")
            account.username = candidate.removesuffix("@gmail.com")
            click_text(driver, candidate, timeout=10)
        if not submit_next(driver, timeout=20):
            raise RuntimeError("Could not submit the Gmail address page")

    require_page(driver, ["Create a strong password", "Password", "Show password"], "password page", timeout=90)
    dump_state(driver, "password page")
    edits = [el for el in driver.find_elements(By.CLASS_NAME, "android.widget.EditText") if is_element_visible(el)]
    if len(edits) >= 2:
        if not input_edittexts(driver, [account.password, account.password]):
            raise RuntimeError("Could not fill password fields")
    elif not input_edittext_index(driver, 0, account.password, timeout=10):
        if not input_by_text_hint(driver, "Password", account.password, timeout=10):
            raise RuntimeError("Could not fill password")
        input_by_text_hint(driver, "Confirm", account.password, timeout=5)
    if not submit_next(driver, timeout=20):
        raise RuntimeError("Could not submit the password page")

    texts = wait_until_any(
        driver,
        ["Verify your phone number", "Get a verification code", "phone number", "Confirm you're not a robot", "Skip"],
        timeout=90,
    )
    texts = dump_state(driver, "after password")
    if any("phone number" in text.lower() or "verification code" in text.lower() for text in texts):
        if auto_phone:
            result = auto_phone_verification(
                driver,
                accept_terms=accept_terms,
                lease_holder=lease_holder,
            )
            if result != "phone_verification":
                return result
            if not wait_phone_verification:
                return "phone_verification"
        if not wait_phone_verification:
            return "phone_verification"
        log("Waiting for manual phone/SMS verification to complete...")
        wait_until_any(
            driver,
            ["Review your account info", "Privacy and Terms", "Google services", "TAKE ME TO GMAIL"],
            timeout=900,
        )
        return complete_post_phone_flow(driver, accept_terms=accept_terms)
    if any("Skip" == text or "Skip" in text for text in texts):
        return "optional_phone_or_recovery"
    return complete_post_phone_flow(driver, accept_terms=accept_terms)


def resume_registration_flow(
    driver: webdriver.Remote,
    accept_terms: bool,
    auto_phone: bool = False,
    lease_holder: list | None = None,
    account: Account | None = None,
    adb_port: int | None = None,
) -> str:
    texts = dump_state(driver, "resume registration")
    joined = signup_page_text(texts)
    if "terms of service" in joined and "decline" in joined:
        if click_button(driver, "Accept", timeout=10):
            time.sleep(5)
            texts = dump_state(driver, "resume after Play Store TOS")
            joined = signup_page_text(texts)
    if account is not None and adb_port is not None:
        import ldplayer as emulator

        email = f"{account.username}@gmail.com"
        if email in emulator.account_names(adb_port):
            if any(
                marker in joined
                for marker in (
                    "google services",
                    "privacy and terms",
                    "take me to gmail",
                    "review your account info",
                )
            ):
                log(f"Account {email} exists but signup setup is unfinished; finishing setup first")
                return complete_post_phone_flow(driver, accept_terms=accept_terms)
            log(f"Account {email} already exists; skipping signup UI and going to 2FA")
            return "second_login_ok"
    if "session ended" in joined and "try again" in joined:
        log("Google session expired during sign-up; pressing Try again")
        if click_button(driver, "Try again", timeout=10):
            time.sleep(6)
            texts = dump_state(driver, "resume after session retry")
            joined = signup_page_text(texts)
    if (
        account is not None
        and any(
            marker in joined
            for marker in (
                "sign in - google accounts",
                "create account",
                "forgot email",
                "enter your name",
                "create your google account",
                "enter your birthday and gender",
                "basic information",
                EMAIL_OR_PHONE_TITLE,
                *GMAIL_ADDRESS_MARKERS,
                "create a strong password",
                "show password",
            )
        )
    ):
        log("Resuming account creation from the current Google sign-up page")
        return create_account_flow(
            driver,
            account,
            stop_after_create_account=False,
            wait_phone_verification=False,
            accept_terms=accept_terms,
            auto_phone=auto_phone,
            lease_holder=lease_holder,
            resume_from_screen=True,
        )
    if "create a strong password" in joined and account is not None:
        log("Resuming from password page; retyping password and continuing to phone verification")
        if not input_edittext_index(driver, 0, account.password, timeout=10):
            return "phone_verification"
        click_next(driver, timeout=15)
        texts = wait_until_any(
            driver,
            ["phone number", "verification code", "Review your account info", "Privacy and Terms"],
            timeout=40,
        )
        joined = "\n".join(texts).lower()
        if "phone number" in joined:
            if auto_phone:
                return auto_phone_verification(
                    driver,
                    accept_terms=accept_terms,
                    lease_holder=lease_holder,
                )
            return "phone_verification"
        return complete_post_phone_flow(driver, accept_terms=accept_terms)
    at_phone_entry = "phone number" in joined and any(
        marker in joined for marker in ("verification code", "confirm you're not a robot", "verify")
    )
    if at_phone_entry and auto_phone:
        return auto_phone_verification(
            driver,
            accept_terms=accept_terms,
            lease_holder=lease_holder,
        )
    if at_phone_entry:
        return "phone_verification"
    return complete_post_phone_flow(driver, accept_terms=accept_terms)


def phone_full_number(phone) -> str:
    if not phone:
        return ""
    raw = f"{phone.country_code}{phone.phone}" if phone.country_code else str(phone.phone)
    return raw if raw.startswith("+") else f"+{raw}"


def adb_run(device: str, *args: str, timeout: int = 30) -> tuple[bool, str]:
    adb_path = os.environ.get("ADB_PATH") or "adb"
    try:
        proc = subprocess.run(
            [adb_path, "-s", device, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)


def adb_swipe_up(device: str | None = None, start_y: int = 800, end_y: int = 300) -> bool:
    """Swipe up using ADB, which is reliable inside Google WebView pages."""
    target = device or os.environ.get("ANDROID_DEVICE") or "emulator-5554"
    ok, _ = adb_run(
        target,
        "shell",
        "input",
        "swipe",
        "450",
        str(start_y),
        "450",
        str(end_y),
        "500",
        timeout=15,
    )
    time.sleep(1)
    return ok


def adb_tap(device: str | None = None, x: int = 1170, y: int = 850) -> bool:
    """Tap a screen coordinate through ADB, bypassing WebView accessibility limits."""
    target = device or os.environ.get("ANDROID_DEVICE") or "emulator-5554"
    ok, _ = adb_run(
        target,
        "shell",
        "input",
        "tap",
        str(x),
        str(y),
        timeout=15,
    )
    time.sleep(1)
    return ok


def adb_input_text(device: str | None = None, text: str = "") -> bool:
    """Type into the currently focused WebView field through ADB."""
    target = device or os.environ.get("ANDROID_DEVICE") or "emulator-5554"
    ok, _ = adb_run(
        target,
        "shell",
        "input",
        "text",
        text,
        timeout=15,
    )
    time.sleep(0.5)
    return ok


def adb_clear_focused(device: str | None = None, max_chars: int = 64) -> None:
    """Clear the currently focused input field with ADB key events."""
    target = device or os.environ.get("ANDROID_DEVICE") or "emulator-5554"
    adb_run(target, "shell", "input", "keyevent", "123", timeout=10)
    for _ in range(max_chars):
        adb_run(target, "shell", "input", "keyevent", "67", timeout=10)
    time.sleep(0.4)


def driver_device(driver: webdriver.Remote) -> str:
    for key in ("udid", "deviceUDID", "deviceName"):
        value = driver.capabilities.get(key)
        if value:
            return str(value)
    return os.environ.get("ANDROID_DEVICE") or "emulator-5554"


def tap_bottom_agreement(
    driver: webdriver.Remote,
    page_marker: str,
    labels: tuple[str, ...] = ("I agree", "ACCEPT"),
) -> bool:
    """Click a bottom agreement button, including a blind ADB tap fallback."""
    for label in labels:
        try:
            if click_button(driver, label, timeout=3):
                return True
        except WebDriverException:
            pass
    for x, y in ((1178, 800), (1180, 800), (1170, 800), (1150, 800), (1200, 800)):
        adb_tap(x=x, y=y)
        time.sleep(2)
        try:
            joined = "\n".join(visible_texts(driver)).lower()
        except WebDriverException:
            joined = ""
        if page_marker not in joined:
            return True
    return False


def scroll_webview_to_bottom(driver: webdriver.Remote, text: str = "I agree") -> bool:
    """Scroll the active Google WebView to the bottom via JavaScript."""
    try:
        original = driver.current_context
    except WebDriverException:
        original = "NATIVE_APP"
    try:
        webviews = [ctx for ctx in driver.contexts if str(ctx).lower().startswith("webview")]
        if not webviews:
            return False
        driver.switch_to.context(webviews[0])
        for _ in range(4):
            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            time.sleep(1)
        try:
            driver.switch_to.context(original)
        except WebDriverException:
            driver.switch_to.context("NATIVE_APP")
        return True
    except WebDriverException:
        try:
            driver.switch_to.context(original)
        except WebDriverException:
            pass
    try:
        scrollables = driver.find_elements(By.XPATH, "//*[@scrollable='true']")
        for el in scrollables:
            try:
                driver.execute_script(
                    "mobile: scroll",
                    {
                        "elementId": el.id,
                        "strategy": "-android uiautomator",
                        "selector": f'new UiSelector().text("{text}")',
                        "maxSwipes": 50,
                    },
                )
                time.sleep(1)
                return True
            except WebDriverException:
                continue
    except WebDriverException:
        pass

    try:
        for el in driver.find_elements(By.CLASS_NAME, "android.webkit.WebView"):
            driver.execute_script(
                "mobile: scroll",
                {
                    "elementId": el.id,
                    "strategy": "-android uiautomator",
                    "selector": f'new UiSelector().text("{text}")',
                    "maxSwipes": 50,
                },
            )
            time.sleep(1)
            break
        for _ in range(30):
            try:
                driver.execute_script(
                    "mobile: swipe",
                    {
                        "startX": 800,
                        "startY": 850,
                        "endX": 800,
                        "endY": 150,
                        "duration": 300,
                    },
                )
            except WebDriverException:
                break
            time.sleep(0.3)
        return True
    except WebDriverException:
        return False


def adb_ui_nodes(device: str) -> list[dict[str, str]]:
    adb_run(device, "shell", "uiautomator", "dump", "--compressed", "/sdcard/_gmail.xml", timeout=25)
    ok, raw = adb_run(device, "exec-out", "cat", "/sdcard/_gmail.xml", timeout=15)
    if not ok or not raw.startswith("<?xml"):
        return []
    try:
        return [dict(node.attrib) for node in ET.fromstring(raw).iter("node")]
    except ET.ParseError:
        return []


def adb_node_center(node: dict[str, str]) -> tuple[int, int] | None:
    values = [int(value) for value in __import__("re").findall(r"\d+", node.get("bounds", ""))]
    if len(values) != 4:
        return None
    return (values[0] + values[2]) // 2, (values[1] + values[3]) // 2


def adb_tap_node(device: str, node: dict[str, str]) -> bool:
    center = adb_node_center(node)
    if not center:
        return False
    ok, _ = adb_run(device, "shell", "input", "tap", str(center[0]), str(center[1]), timeout=10)
    time.sleep(1.5)
    return ok


def adb_find_node(
    nodes: list[dict[str, str]],
    texts: tuple[str, ...] = (),
    resource_ids: tuple[str, ...] = (),
    class_name: str = "",
) -> dict[str, str] | None:
    lowered = tuple(text.lower() for text in texts)
    for node in nodes:
        node_text = (node.get("text") or node.get("content-desc") or "").strip().lower()
        resource_id = node.get("resource-id", "")
        if resource_ids and resource_id not in resource_ids:
            continue
        if class_name and node.get("class") != class_name:
            continue
        if lowered and not any(text == node_text or text in node_text for text in lowered):
            continue
        if adb_node_center(node):
            return node
    return None


def adb_fill_node(device: str, node: dict[str, str], value: str) -> bool:
    if not adb_tap_node(device, node):
        return False
    adb_run(device, "shell", "input", "keyevent", "KEYCODE_MOVE_END", timeout=10)
    adb_run(
        device,
        "shell",
        "sh",
        "-c",
        "i=0; while [ $i -lt 32 ]; do input keyevent KEYCODE_DEL; i=$((i+1)); done",
        timeout=20,
    )
    if value.startswith("+"):
        adb_run(device, "shell", "input", "keyevent", "KEYCODE_PLUS", timeout=10)
        value = value[1:]
    ok, _ = adb_run(device, "shell", "input", "text", value, timeout=15)
    time.sleep(1)
    return ok


def adb_page_state(device: str) -> tuple[list[dict[str, str]], str]:
    nodes = adb_ui_nodes(device)
    texts = []
    for node in nodes:
        text = (node.get("text") or node.get("content-desc") or "").strip()
        if text and text not in texts:
            texts.append(text)
    return nodes, "\n".join(texts).lower()


def adb_wait_phone_state(device: str, timeout: int = 75) -> tuple[str, list[dict[str, str]]]:
    end = time.time() + timeout
    while time.time() < end:
        nodes, joined = adb_page_state(device)
        if any(needle in joined for needle in PHONE_REJECT_NEEDLES):
            return "rejected", nodes
        if any(needle.lower() in joined for needle in POST_PHONE_SUCCESS_NEEDLES):
            return "success", nodes
        has_phone = any(node.get("resource-id") == "phoneNumberId" for node in nodes)
        if not has_phone and any(
            marker in joined for marker in ("enter the code", "verification code", "6-digit code", "we sent")
        ):
            return "code", nodes
        time.sleep(2)
    return "timeout", adb_ui_nodes(device)


def adb_auto_phone_verification(
    device: str,
    lease_holder: list | None = None,
    max_number_tries: int = 5,
) -> str:
    import sms_provider

    for attempt in range(1, max_number_tries + 1):
        nodes, joined = adb_page_state(device)
        phone_field = adb_find_node(nodes, resource_ids=("phoneNumberId",), class_name="android.widget.EditText")
        if not phone_field:
            log(f"[adb-sms] phone field not found on attempt {attempt}: {joined[:160]}")
            return "phone_verification"
        try:
            number = sms_provider.request_number(prefer_multi=True)
        except sms_provider.SmsProviderError as exc:
            log(f"[adb-sms] number request failed: {exc}")
            continue
        full_number = phone_full_number(number)
        log(f"[adb-sms] trying {full_number} ({number.provider}, attempt {attempt})")
        if not adb_fill_node(device, phone_field, full_number):
            sms_provider.release(number.activation_id, number.provider)
            continue
        nodes = adb_ui_nodes(device)
        next_button = adb_find_node(nodes, texts=("Next", "Send", "Verify"))
        if not next_button or not adb_tap_node(device, next_button):
            sms_provider.release(number.activation_id, number.provider)
            continue

        state, nodes = adb_wait_phone_state(device)
        if state == "rejected":
            log(f"[adb-sms] Google rejected {full_number}; switching number")
            sms_provider.release(number.activation_id, number.provider)
            continue
        if state != "code":
            sms_provider.release(number.activation_id, number.provider)
            if state == "success":
                return "phone_verified"
            continue

        code = sms_provider.get_code(number.activation_id, number.provider, max_wait=180, interval=5)
        if not code:
            sms_provider.release(number.activation_id, number.provider)
            continue
        code_field = adb_find_node(nodes, class_name="android.widget.EditText")
        if not code_field or not adb_fill_node(device, code_field, str(code)):
            sms_provider.release(number.activation_id, number.provider)
            continue
        nodes = adb_ui_nodes(device)
        verify_button = adb_find_node(nodes, texts=("Next", "Verify", "Continue"))
        if not verify_button or not adb_tap_node(device, verify_button):
            sms_provider.release(number.activation_id, number.provider)
            continue
        state, _ = adb_wait_phone_state(device, timeout=90)
        if state == "rejected":
            log(f"[adb-sms] Google rejected {full_number} after the SMS code; switching number")
            sms_provider.release(number.activation_id, number.provider)
            nodes, _ = adb_page_state(device)
            if not any(node.get("resource-id") == "phoneNumberId" for node in nodes):
                adb_run(device, "shell", "input", "keyevent", "KEYCODE_BACK", timeout=10)
                time.sleep(2)
            continue
        if state == "success":
            number.last_code = str(code)
            if lease_holder is not None:
                lease_holder.clear()
                lease_holder.append(number)
            return "phone_verified"
        sms_provider.release(number.activation_id, number.provider)
    return "phone_verification"


def adb_complete_post_phone_flow(device: str, accept_terms: bool) -> str:
    for _ in range(50):
        nodes, joined = adb_page_state(device)
        ok, activity = adb_run(device, "shell", "dumpsys", "activity", "activities", timeout=15)
        if ok and "conversationlistactivitygmail" in activity.lower():
            return "gmail_opened"
        if any(marker in joined for marker in ("search in mail", "compose", "open navigation drawer")):
            return "gmail_opened"
        if "privacy and terms" in joined:
            if not accept_terms:
                return "terms_waiting_for_user"
            button = adb_find_node(nodes, texts=("I agree",))
            if button:
                adb_tap_node(device, button)
            else:
                adb_run(device, "shell", "input", "swipe", "450", "1400", "450", "350", "700", timeout=10)
            time.sleep(3)
            continue
        if "google services" in joined:
            button = adb_find_node(nodes, texts=("ACCEPT",))
            if button:
                adb_tap_node(device, button)
            else:
                adb_run(device, "shell", "input", "swipe", "450", "1400", "450", "350", "700", timeout=10)
            time.sleep(3)
            continue
        for labels in (("Next",), ("TAKE ME TO GMAIL",), ("GOT IT",)):
            button = adb_find_node(nodes, texts=labels)
            if button:
                adb_tap_node(device, button)
                break
        else:
            if any(marker in joined for marker in ("verify it's you", "captcha", "security key", "passkey")):
                return "manual_verification"
            time.sleep(2)
    return "unknown_post_phone_step"


def enter_sms_code(driver: webdriver.Remote, code: str) -> bool:
    if input_edittext_index(driver, 0, code, timeout=15):
        return True
    return input_by_text_hint(driver, "code", code, timeout=10)


def wait_for_new_sms(phone, timeout: int = 180) -> str | None:
    if not phone:
        return None
    import sms_provider

    code = sms_provider.get_code(
        phone.activation_id,
        phone.provider,
        max_wait=timeout,
        interval=5,
        since=phone.last_code or None,
    )
    if code:
        phone.last_code = str(code)
    return code


def click_first_text(driver: webdriver.Remote, labels: tuple[str, ...], timeout: int = 3) -> bool:
    for label in labels:
        if click_or_tap_text(driver, label, contains=True, timeout=timeout):
            return True
    return False


def solve_recaptcha_cdp(adb_port: int, timeout: int = 180) -> bool:
    """Solve Google reCAPTCHA through the Chrome DevTools channel."""
    if not RECAPTCHA_AUTO_SOLVE:
        return False
    try:
        import captcha_solver

        captcha_solver.ensure_chrome_debug(adb_port=adb_port)
        # Preload the local recognizer while the challenge page is still
        # loading, otherwise the first solve would spend minutes inside the
        # challenge deadline and let the token expire.
        captcha_solver._load_recognizer()
        return captcha_solver.solve_and_click_next(
            port=9222,
            timeout=timeout,
            use_external=True,
        )
    except Exception as exc:
        log(f"[captcha] CDP solver error: {exc}")
        return False


def solve_gms_webview_captcha(
    driver: webdriver.Remote,
    adb_port: int,
    timeout: int = 240,
) -> bool:
    """Solve reCAPTCHA inside the GMS WebView via screenshots and local models."""
    try:
        import gms_captcha

        def click(x: int, y: int) -> bool:
            try:
                driver.execute_script("mobile: clickGesture", {"x": int(x), "y": int(y)})
                return True
            except WebDriverException:
                device = driver_device(driver)
                return adb_tap(device, x=x, y=y)

        return gms_captcha.solve_gms_captcha(
            adb_port,
            timeout=timeout,
            click=click,
            debug_dir=".runtime/models",
        )
    except Exception as exc:
        log(f"[gms-captcha] solver error: {exc}")
        return False


def second_login_flow(driver: webdriver.Remote, account: Account, adb_port: int, phone=None) -> str:
    """Sign into Gmail after the Android account was removed from the device."""
    email = f"{account.username}@gmail.com"
    current_package = ""
    try:
        current_package = driver.current_package or ""
    except WebDriverException:
        pass
    # Preserve an in-progress Google security WebView when resuming. Relaunching
    # Gmail here invalidates a reCAPTCHA that was just completed.
    if "com.google.android.gms" not in current_package:
        try:
            driver.activate_app("com.google.android.gm")
            time.sleep(4)
            current_package = driver.current_package or current_package
        except WebDriverException:
            pass
    if current_package != "com.google.android.gm" and "com.google.android.gms" not in current_package:
        adb_run(
            f"127.0.0.1:{adb_port}",
            "shell",
            "am",
            "start",
            "-n",
            "com.google.android.gm/com.google.android.gm.ConversationListActivityGmail",
            timeout=20,
        )
        time.sleep(4)
    try:
        import ldplayer as emulator

        if email in emulator.account_names(adb_port):
            try:
                driver.activate_app("com.google.android.gm")
            except WebDriverException:
                pass
            proceed_gmail_onboarding(driver)
            return "second_login_ok"
    except Exception:
        pass

    proceed_gmail_onboarding(driver)
    texts = dump_state(driver, "second login: account")
    joined = normalized_text("\n".join(texts))
    login_or_challenge = (
        "sign in",
        "email or phone",
        "forgot email",
        "checking info",
        "password",
        "verification code",
        "enter the code",
        "verify it's you",
        "phone number",
    )
    if not any(marker in joined for marker in login_or_challenge):
        texts = wait_until_any(driver, list(login_or_challenge), timeout=90)
        joined = normalized_text("\n".join(texts))
    if "checking info" in joined:
        texts = wait_until_any(driver, ["Email or phone", "Forgot email", "Sign in"], timeout=90)
        joined = normalized_text("\n".join(texts))

    if "email or phone" in joined or "forgot email" in joined or "sign in" in joined:
        if not input_edittext_index(driver, 0, email, timeout=15):
            if not input_by_text_hint(driver, "Email or phone", email, timeout=10):
                return "second_login_manual"
        click_next(driver, timeout=20)

    password_sent = False
    phone_sent = False
    code_sent = False
    for _ in range(45):
        texts = dump_state(driver, "second login")
        joined = normalized_text("\n".join(texts))

        try:
            import ldplayer as emulator

            if email in emulator.account_names(adb_port):
                if "google services" not in joined and "take me to gmail" not in joined:
                    try:
                        driver.activate_app("com.google.android.gm")
                    except WebDriverException:
                        pass
                    proceed_gmail_onboarding(driver)
                    return "second_login_ok"
        except Exception:
            pass

        # Gmail can render its shell before Android AccountManager has committed
        # the account. Completion is confirmed only by account_names() above.

        if "couldn't sign you in" in joined or "wrong password" in joined or "invalid password" in joined:
            return "second_login_failed"

        # Google 风控直接封号(注册/二登被判为 bot):终态,无需人工/保号。
        if "account has been disabled" in joined or "account was disabled" in joined:
            log("Google disabled this account (flagged as bot/policy violation).")
            return "account_disabled"

        if "enter your password" in joined or ("password" in joined and "show password" in joined):
            if password_sent:
                return "second_login_failed"
            if not input_edittext_index(driver, 0, account.password, timeout=15):
                if not input_by_text_hint(driver, "Password", account.password, timeout=10):
                    return "second_login_manual"
            click_next(driver, timeout=20)
            password_sent = True
            continue

        if "google services" in joined:
            if click_button(driver, "ACCEPT", timeout=5):
                time.sleep(5)
                continue
            adb_swipe_up()
            click_button(driver, "ACCEPT", timeout=5)
            continue

        if "take me to gmail" in joined:
            click_button(driver, "TAKE ME TO GMAIL", timeout=5)
            continue

        # Google may ask to confirm the registered number before sending a code.
        if "verify your phone number" in joined and "continue" in joined:
            if click_first_text(driver, ("Continue",), timeout=5):
                time.sleep(3)
                continue

        asks_for_phone = (
            "phone number" in joined
            and any(key in joined for key in ("verify", "confirm", "verification code", "robot"))
            and "enter the code" not in joined
        )
        if asks_for_phone:
            if not phone:
                return "second_login_phone_manual"
            if not phone_sent:
                if not enter_phone_number(driver, phone_full_number(phone)):
                    return "second_login_phone_manual"
                click_next(driver, timeout=20) or click_button(driver, "Send", timeout=5)
                phone_sent = True
                continue

        is_code_page = any(
            key in joined
            for key in ("enter the code", "verification code", "6-digit code", "we sent a code", "text message")
        ) and not asks_for_phone
        if is_code_page:
            if not phone:
                return "second_login_phone_manual"
            if code_sent:
                time.sleep(3)
                continue
            code = wait_for_new_sms(phone)
            if not code:
                return "second_login_phone_manual"
            if not enter_sms_code(driver, code):
                return "second_login_phone_manual"
            click_next(driver, timeout=20) or click_button(driver, "Verify", timeout=10)
            code_sent = True
            continue

        if any(key in joined for key in ("get a verification code", "send a text", "text message")):
            if click_first_text(driver, ("Get a verification code", "Send a text", "Text message", "Text")):
                continue

        if "skip" in joined and any(key in joined for key in ("recovery", "phone", "account security")):
            click_first_text(driver, ("Skip", "Not now"))
            continue

        if any(key in joined for key in ("confirm you're not a robot", "recaptcha", "i'm not a robot")):
            log("reCAPTCHA detected; trying GMS WebView auto-solver")
            if solve_gms_webview_captcha(driver, adb_port):
                time.sleep(5)
                continue
            log("GMS WebView solver did not complete; trying Chrome CDP fallback")
            if solve_recaptcha_cdp(adb_port):
                time.sleep(5)
                continue
            log("reCAPTCHA auto-solve failed; requires manual completion in LDPlayer")
            return "second_login_manual"
        if any(key in joined for key in ("captcha", "security key", "passkey")):
            return "second_login_manual"
        if "verify it's you" in joined and not phone:
            return "second_login_manual"
        time.sleep(3)

    return "second_login_manual"


def open_play_store_account_center(driver: webdriver.Remote, timeout: int = 30) -> bool:
    """Open Google Play Store and land on the Google Account management page."""
    try:
        driver.execute_script(
            "mobile: startActivity",
            {"component": "com.android.vending/.AssetBrowserActivity"},
        )
    except Exception as exc:
        log(f"[2fa] Play Store start failed: {exc}")
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        texts = dump_state(driver, "play store account center")
        joined = "\n".join(texts).lower()
        if "manage your google account" in joined:
            if click_text(driver, "Manage your Google Account", timeout=10, contains=True):
                time.sleep(5)
                return True
        if "account and settings." in joined:
            if click_text(driver, "Account and settings.", timeout=10, contains=True):
                time.sleep(4)
                continue
        if (
            "finish signing in" in joined
            or "authentication is required" in joined
            or "sign in - google accounts" in joined
            or "verify it's you" in joined
            or "confirm you're not a robot" in joined
        ):
            log("[2fa] Play Store account center requires reauthentication")
            return False
        time.sleep(3)
    return False


def open_gms_security_settings(
    driver: webdriver.Remote,
    adb_port: int,
    account: Account,
    timeout: int = 30,
) -> bool:
    """Open the native GMS Security settings for the already-signed-in account.

    This intentionally avoids Play Store or a browser sign-in.  If GMS asks for
    a password or a reCAPTCHA here, the account is already flagged and must not
    be kept in the success pool.
    """
    import ldplayer as emulator

    email = f"{account.username}@gmail.com"
    ok, out, err = emulator.adb_sh(
        adb_port,
        "am",
        "start",
        "-a",
        "com.google.android.gms.accountsettings.SECURITY_SETTINGS",
        "-n",
        "com.google.android.gms/.accountsettings.ui.AccountPreferencesActivity",
        "--es",
        "account_name",
        email,
        "--es",
        "accountType",
        "com.google",
        timeout=20,
    )
    if not ok:
        log(f"[2fa] Could not open GMS Security settings: {(out or err)[:160]}")
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        texts = dump_state(driver, "gms security settings")
        joined = normalized_text("\n".join(texts))
        if any(
            marker in joined
            for marker in (
                "sign in - google accounts",
                "verify it's you",
                "enter your password",
                "email or phone",
                "confirm you're not a robot",
                "authentication is required",
            )
        ):
            log("[2fa] GMS Security settings requires reauthentication; account is flagged")
            return False
        if any(
            marker in joined
            for marker in (
                "security",
                "two-step verification",
                "2-step verification",
                "account preferences",
            )
        ):
            return True
        time.sleep(3)
    log("[2fa] Timed out waiting for GMS Security settings")
    return False


def open_gms_account_settings(
    driver: webdriver.Remote,
    adb_port: int,
    account: Account,
    timeout: int = 30,
) -> bool:
    """Open native GMS account details via the exported MY_ACCOUNT activity."""
    import ldplayer as emulator

    email = f"{account.username}@gmail.com"
    ok, out, err = emulator.adb_sh(
        adb_port,
        "am",
        "start",
        "-a",
        "com.google.android.gms.accountsettings.MY_ACCOUNT",
        "-n",
        "com.google.android.gms/.accountsettings.ui.AccountDetailsActivity",
        "--es",
        "account_name",
        email,
        "--es",
        "accountType",
        "com.google",
        timeout=20,
    )
    if not ok:
        log(f"[2fa] Could not open GMS account details: {(out or err)[:160]}")
        return False
    deadline = time.time() + timeout
    while time.time() < deadline:
        texts = dump_state(driver, "gms account details")
        joined = normalized_text("\n".join(texts))
        if any(
            marker in joined
            for marker in (
                "sign in - google accounts",
                "verify it's you",
                "enter your password",
                "email or phone",
                "confirm you're not a robot",
                "authentication is required",
                "finish signing in",
            )
        ):
            log("[2fa] GMS account details requires reauthentication; account is flagged")
            return False
        if any(
            marker in joined
            for marker in (
                "manage your google account",
                "security",
                "two-step verification",
                "2-step verification",
                "personal info",
                "privacy",
            )
        ):
            return True
        time.sleep(3)
    log("[2fa] Timed out waiting for GMS account details")
    return False


def enable_phone_2fa(
    driver: webdriver.Remote,
    adb_port: int,
    account: Account,
    phone=None,
    lease_holder: list | None = None,
    via_play_store: bool = False,
) -> str:
    """Best-effort Google 2-Step Verification setup using the retained phone lease."""
    import ldplayer as emulator
    import sms_provider

    if via_play_store:
        if not open_play_store_account_center(driver):
            log("[2fa] Play Store account center unavailable or required reauthentication")
            return "flagged_reauth"
    if not via_play_store:
        if not open_gms_account_settings(driver, adb_port, account):
            log("[2fa] GMS Security settings unavailable; rejecting flagged/reauth account")
            return "flagged_reauth"

    password_sent = False
    phone_sent = False
    code_sent = False
    if not phone and lease_holder:
        phone = lease_holder[0]
    for _ in range(50):
        texts = dump_state(driver, "2FA setup")
        joined = normalized_text("\n".join(texts))
        if any(key in joined for key in ("2-step verification is on", "2-step verification on")):
            return "two_factor_enabled"

        if any(
            marker in joined
            for marker in (
                "verify it's you",
                "confirm you're not a robot",
                "i'm not a robot",
                "sign in again",
                "enter your password",
                "email or phone",
                "authentication is required",
                "recovery email",
                "recovery phone",
            )
        ):
            log("[2fa] Account asked for reauthentication or CAPTCHA before 2FA; marking flagged")
            return "flagged_reauth"

        if "authentication is required" in joined and "try again" in joined:
            if click_button(driver, "Try again", timeout=10):
                time.sleep(5)
                continue

        if "something went wrong" in joined and "restart" in joined:
            if click_button(driver, "Restart", timeout=10):
                log("[2fa] Google sign-in error page appeared; restarting sign-in flow")
                password_sent = False
                phone_sent = False
                code_sent = False
                time.sleep(6)
                continue

        if "got it" in joined or "enhanced ad privacy" in joined:
            if tap_bottom_agreement(
                driver,
                "got it",
                ("Got it", "OK", "More"),
            ):
                time.sleep(3)
                continue

        if "continue as" in joined:
            if click_or_tap_text(driver, "Continue as", contains=True, timeout=10):
                time.sleep(5)
                continue

        if (
            "myaccount.google.com" in joined
            and "two-step" in joined
            and "2-step verification" not in joined
            and "security" not in joined
            and "sign in - google accounts" not in joined
            and "choose an account" not in joined
            and "continue as" not in joined
            and "email or phone" not in joined
        ):
            if click_or_tap_text(driver, "Reload this page", contains=True, timeout=3):
                time.sleep(5)
                continue

        if "manage your google account" in joined and "signed in to google as" in joined:
            if click_button(driver, "Manage your Google Account", timeout=10):
                time.sleep(5)
                continue

        if "finish signing in" in joined or "something went wrong and you need to sign in again" in joined:
            if click_button(driver, "Sign in", timeout=10):
                time.sleep(5)
                continue

        if (
            ("verify it’s you" in joined or "verify it's you" in joined)
            and "please sign in again" in joined
        ):
            driver.execute_script("mobile: clickGesture", {"x": 1185, "y": 461})
            time.sleep(3)
            continue

        if "security" in joined and "two-step verification" not in joined:
            if click_button(driver, "Security", timeout=5):
                time.sleep(5)
                continue

        if (
            "2-step verification" in joined
            and "2-step verification is on" not in joined
            and "two-step verification is on" not in joined
        ):
            if click_first_text(
                driver,
                (
                    "2-Step Verification",
                    "2-step verification",
                    "Turn on 2-Step Verification",
                    "Enable 2-Step Verification",
                    "Get started",
                ),
                timeout=5,
            ):
                time.sleep(5)
                continue

        if "can't sign in" in joined or "sign in again" in joined:
            if click_button(driver, "Sign in again", timeout=10):
                time.sleep(5)
                continue

        if "email or phone" in joined or "forgot email" in joined:
            if input_edittext_index(driver, 0, f"{account.username}@gmail.com", timeout=10):
                click_next(driver, timeout=15)
                time.sleep(3)
                continue

        if "enter your password" in joined or ("password" in joined and "show password" in joined):
            if password_sent:
                return "two_factor_manual"
            if not input_edittext_index(driver, 0, account.password, timeout=15):
                return "two_factor_manual"
            click_next(driver, timeout=15)
            password_sent = True
            continue

        if any(key in joined for key in ("get started", "start setup")):
            click_first_text(driver, ("Get started", "Start setup"), timeout=5)
            continue

        if "phone number" in joined and "verification code" not in joined:
            if not phone:
                try:
                    phone = sms_provider.request_number()
                    if lease_holder is not None:
                        lease_holder.clear()
                        lease_holder.append(phone)
                    log(f"[2fa] acquired SMS number {phone.full_number} for 2FA setup")
                except sms_provider.SmsProviderError as exc:
                    log(f"[2fa] could not acquire SMS number: {exc}")
                    return "two_factor_phone_manual"
            if not phone:
                return "two_factor_phone_manual"
            if not phone_sent:
                if not enter_phone_number(driver, phone_full_number(phone)):
                    return "two_factor_phone_manual"
                click_first_text(driver, ("Next", "Send", "Continue"), timeout=5)
                phone_sent = True
                continue

        if any(key in joined for key in ("enter the code", "verification code", "6-digit code")):
            if not phone and lease_holder:
                phone = lease_holder[0]
            if not phone:
                return "two_factor_phone_manual"
            if not code_sent:
                code = wait_for_new_sms(phone)
                if not code or not enter_sms_code(driver, code):
                    return "two_factor_phone_manual"
                click_first_text(driver, ("Next", "Verify", "Continue"), timeout=5)
                code_sent = True
                continue

        if any(key in joined for key in ("turn on", "enable")):
            if click_first_text(driver, ("Turn on", "Enable"), timeout=5):
                time.sleep(5)
                continue

        if any(key in joined for key in ("try another way", "security key", "passkey", "authenticator")):
            return "two_factor_manual"
        time.sleep(3)
    return "two_factor_manual"


def main() -> int:
    import ldplayer as emulator

    run_started_at = time.time()
    parser = argparse.ArgumentParser(description="Drive Gmail account signup locally.")
    parser.add_argument("--server", default=APPIUM_SERVER)
    parser.add_argument("--device", default=ANDROID_DEVICE)
    parser.add_argument("--prefix", default=GMAIL_USERNAME_PREFIX)
    parser.add_argument("--password-length", type=int, default=12)
    parser.add_argument("--instance", default=LDPLAYER_INSTANCE)
    parser.add_argument("--adb-port", type=int, default=int(LDPLAYER_ADB_PORT) if str(LDPLAYER_ADB_PORT).isdigit() else None)
    parser.add_argument("--system-port", type=int, default=int(APPIUM_SYSTEM_PORT) if str(APPIUM_SYSTEM_PORT).isdigit() else None)
    parser.add_argument("--no-reset", action="store_true", default=True)
    parser.add_argument("--no-prepare-emulator", action="store_true", help="Skip LDPlayer startup and connection checks.")
    parser.add_argument(
        "--startup-cleanup", nargs="+", choices=emulator.STARTUP_CLEANUP_CHOICES, default=(),
        help="Clean selected local data once after Android boots and before opening apps.",
    )
    parser.add_argument("--no-switch-node", action="store_true", help="Skip Clash node switching before a fresh run.")
    parser.add_argument("--keep-emulator", action="store_true", help="Do not close the LDPlayer instance after this run.")
    parser.add_argument("--stop-after-create-account", action="store_true")
    parser.add_argument(
        "--wait-phone-verification",
        action="store_true",
        help="Wait up to 15 minutes for manual phone/SMS verification, then continue.",
    )
    parser.add_argument(
        "--resume-after-phone",
        action="store_true",
        help="Attach to the current screen and continue after manual phone/SMS verification.",
    )
    parser.add_argument(
        "--resume-security",
        action="store_true",
        help="Resume a pending second-login or 2FA security stage from .runstate.",
    )
    parser.add_argument(
        "--auto-phone",
        action="store_true",
        default=(PHONE_VERIFICATION_MODE == "auto"),
        help="Automatically complete phone verification. Prefers a multi-SMS sms-man lease, "
        "then falls back to firefox.fun or hero-sms.",
    )
    parser.add_argument(
        "--second-login",
        action=argparse.BooleanOptionalAction,
        default=SECOND_LOGIN_AFTER_SIGNUP,
        help="Remove the new Android account and sign in again inside LDPlayer (default: enabled).",
    )
    parser.add_argument(
        "--enable-2fa",
        action="store_true",
        default=ENABLE_2FA_AFTER_LOGIN,
        help="After a successful second login, explicitly opt in to phone-based Google 2-Step Verification.",
    )
    parser.add_argument(
        "--accept-terms",
        action="store_true",
        default=ACCEPT_TERMS,
        help="Click I agree on Privacy and Terms and ACCEPT on Google services.",
    )
    parser.add_argument(
        "--via-play-store",
        action="store_true",
        default=PLAY_STORE_ENTRY,
        help="Start account creation from Google Play Store instead of Gmail.",
    )
    parser.add_argument(
        "--snapshot-after",
        action=argparse.BooleanOptionalAction,
        default=SNAPSHOT_ENABLED,
        help="Backup the full LDPlayer environment after a completed account.",
    )
    parser.add_argument("--snapshot-dir", default=SNAPSHOT_DIR)
    parser.add_argument("--base-instance", default=BASE_INSTANCE)
    parser.add_argument("--disposable-prefix", default=DISPOSABLE_INSTANCE_PREFIX)
    parser.add_argument("--sms-provider", default=SMS_PROVIDER)
    parser.add_argument("--proxy-url", default=(SOCKS5_PROXY_URL or PROXY_URL))
    args = parser.parse_args()
    if not 10 <= args.password_length <= 64:
        parser.error("--password-length must be between 10 and 64")
    if args.auto_phone:
        args.accept_terms = True
    if args.enable_2fa:
        # The account is already logged in after signup. 2FA is set through the
        # native GMS Security settings, so no logout/re-login is needed.
        args.second_login = False

    instance = args.instance or emulator.default_instance()
    instance_index = emulator.instance_index(instance)
    adb_port = args.adb_port or emulator.parse_adb_port(args.device) or emulator.default_adb_port(instance_index)
    os.environ["LDPLAYER_INSTANCE"] = str(instance_index)
    os.environ["SMS_PROVIDER"] = args.sms_provider
    os.environ["ANDROID_DEVICE"] = emulator.udid(adb_port)
    args.device = os.environ["ANDROID_DEVICE"]
    proxy_url = (args.proxy_url or "").strip()
    bridge = None
    if proxy_url and not os.environ.get("SOCKS_BRIDGE_PORT"):
        from proxy_bridge import ProxyBridge

        bridge = ProxyBridge.start(proxy_url)
        os.environ["SOCKS_BRIDGE_PORT"] = str(bridge.port)
    run_registered = False
    emulator_prepared = False
    result = ""

    account = None
    retained_phone = None
    pending_stage = ""
    if args.resume_after_phone or args.resume_security:
        account, retained_phone, pending_stage = load_account_state()
        log(f"Resuming from the current emulator screen (saved stage: {pending_stage or 'unknown'}).")
        if args.resume_security and account is None:
            log(f"No pending account state found at {STATE_PATH}")
            return 1

    driver = None
    appium_preinstalled = False
    lease_holder = [retained_phone] if retained_phone else []
    try:
        if args.resume_after_phone or args.resume_security:
            log("Skipping emulator preparation while resuming an in-progress flow.")
        elif AUTO_PREPARE_EMULATOR and not args.no_prepare_emulator:
            if adb_port is None:
                raise RuntimeError("Could not determine adb port from --device; pass --adb-port explicitly.")
            try:
                import coordinator

                run_registered = True
                is_first = coordinator.begin_task(instance)
            except Exception as exc:
                is_first = True
                log(f"Run-state marker unavailable; continuing without coordination: {exc}")
            if AUTO_SWITCH_NODE and not args.no_switch_node:
                if is_first:
                    try:
                        import proxy_switch

                        proxy_switch.switch_random_node(log=log)
                    except Exception as exc:
                        log(f"Node switch error ignored: {exc}")
                else:
                    log("Another local Gmail run is active; keeping the current Clash node.")
            args.device = emulator.prepare_instance(instance, adb_port, cleanup=tuple(args.startup_cleanup))
            emulator_prepared = True
        elif AUTO_SWITCH_NODE and not args.no_switch_node and not args.resume_after_phone and not args.resume_security:
            try:
                import proxy_switch

                proxy_switch.switch_random_node(log=log)
            except Exception as exc:
                log(f"Node switch error ignored: {exc}")

        if adb_port is not None:
            bridge_port = os.environ.get("SOCKS_BRIDGE_PORT", "").strip()
            if bridge_port.isdigit():
                emulator.set_android_proxy(adb_port, int(bridge_port))
                log(f"Android global proxy set to {emulator.android_proxy_host()}:{bridge_port}")

        if AUTO_START_APPIUM:
            ensure_appium_server(args.server)

        if emulator_prepared and adb_port is not None:
            emulator.install_appium_packages(adb_port)
            appium_preinstalled = emulator.appium_server_packages_ready(adb_port)
            if not appium_preinstalled:
                log("warning: Appium server packages are missing before session; Appium may try its bundled installer.")

        try:
            driver = make_driver(
                args.server,
                args.device,
                args.no_reset,
                launch_gmail=not (args.resume_after_phone or args.resume_security),
                launch_play_store=args.via_play_store and not (args.resume_after_phone or args.resume_security),
                system_port=args.system_port,
                skip_server_install=appium_preinstalled,
            )
        except WebDriverException as exc:
            message = str(exc).lower()
            retryable_appium = any(
                needle in message
                for needle in (
                    "uiautomator2",
                    "instrumentation",
                    "failed to install",
                    "socket hang up",
                    "cannot be proxied",
                    "appium settings app",
                )
            )
            if not (emulator_prepared and adb_port is not None and retryable_appium):
                raise
            log("Appium session init failed; reinstalling Appium server packages and retrying once.")
            args.device = emulator.ensure_instance(instance, adb_port, wait_boot=True)
            emulator.install_appium_packages(adb_port)
            time.sleep(2)
            for _ in range(2):
                args.device = emulator.ensure_instance(instance, adb_port, wait_boot=True)
                if emulator.appium_server_packages_ready(adb_port):
                    break
                log("Appium server packages are missing after reconnect; reinstalling.")
                emulator.install_appium_packages(adb_port)
                time.sleep(2)
            if not emulator.appium_server_packages_ready(adb_port):
                log("warning: Appium server packages still missing before retry session.")
            driver = make_driver(
                args.server,
                args.device,
                args.no_reset,
                launch_gmail=not (args.resume_after_phone or args.resume_security),
                launch_play_store=args.via_play_store and not (args.resume_after_phone or args.resume_security),
                system_port=args.system_port,
                skip_server_install=True,
            )
        if args.resume_security:
            if account is None or adb_port is None:
                raise RuntimeError("Pending account state and adb port are required to resume security flow")
            if pending_stage.startswith("two_factor"):
                result = enable_phone_2fa(
                    driver,
                    adb_port,
                    account,
                    retained_phone,
                    lease_holder,
                    via_play_store=False,
                )
            elif pending_stage == "second_login_remove_account":
                driver.quit()
                driver = None
                email = f"{account.username}@gmail.com"
                if email in emulator.account_names(adb_port):
                    if not emulator.remove_account_for_relogin(adb_port, email):
                        result = "second_login_manual"
                    else:
                        result = "second_login"
                else:
                    result = "second_login"
                if result == "second_login":
                    save_account_state(account, "second_login", retained_phone)
                    driver = make_driver(
                        args.server,
                        args.device,
                        args.no_reset,
                        launch_gmail=True,
                        system_port=args.system_port,
                        skip_server_install=True,
                    )
                    result = second_login_flow(driver, account, adb_port, retained_phone)
            else:
                result = second_login_flow(driver, account, adb_port, retained_phone)
        elif args.resume_after_phone:
            result = resume_registration_flow(
                driver,
                accept_terms=args.accept_terms,
                auto_phone=args.auto_phone or PHONE_VERIFICATION_MODE == "auto",
                lease_holder=lease_holder,
                account=account,
                adb_port=adb_port,
            )
        else:
            # Never replace an existing pending account just to inspect the entry screen.
            if args.via_play_store:
                proceed_play_store_onboarding(driver)
            else:
                proceed_gmail_onboarding(driver)
            account = generate_account(args.prefix, args.password_length)
            save_account_state(account, "signup")
            log(f"Generated account: {account.username}@gmail.com")
            if args.auto_phone:
                log("The script will auto-complete phone verification and final terms pages.")
                log(f"SMS provider: {args.sms_provider} primary, with other configured providers as fallback.")
                log("CAPTCHA and any additional Google security checks still require manual handling.")
            elif args.wait_phone_verification:
                log("The script will wait at phone/SMS/CAPTCHA verification and continue after you complete it manually.")
            else:
                log("The script will stop at phone/SMS/CAPTCHA verification.")
            result = create_account_flow(
                driver,
                account,
                stop_after_create_account=args.stop_after_create_account,
                wait_phone_verification=args.wait_phone_verification,
                accept_terms=args.accept_terms,
                auto_phone=args.auto_phone or PHONE_VERIFICATION_MODE == "auto",
                lease_holder=lease_holder,
            )
        if (
            account
            and adb_port is not None
            and f"{account.username}@gmail.com" in emulator.account_names(adb_port)
            and result not in {"gmail_opened", "second_login_ok", "two_factor_enabled"}
            and result not in {
                "two_factor_manual",
                "two_factor_phone_manual",
                "security_check_manual",
                "recovery_manual",
                "second_login_manual",
                "account_disabled",
            }
        ):
            log("Android account already registered; treating registration as complete")
            result = "second_login_ok"
        if result == "gmail_opened":
            result = post_login_manual_check(driver)

        retained_phone = lease_holder[0] if lease_holder else retained_phone
        if account and result == "gmail_opened" and args.second_login and not args.enable_2fa:
            if adb_port is None:
                raise RuntimeError("Android second login requires an adb port")
            save_account_state(account, "second_login_remove_account", retained_phone)
            driver.quit()
            driver = None
            email = f"{account.username}@gmail.com"
            log(f"Starting Android second login for {email}")
            if not emulator.remove_account_for_relogin(adb_port, email):
                result = "second_login_manual"
            else:
                save_account_state(account, "second_login", retained_phone)
                driver = make_driver(
                    args.server,
                    args.device,
                    args.no_reset,
                    launch_gmail=True,
                    system_port=args.system_port,
                    skip_server_install=True,
                )
                result = second_login_flow(driver, account, adb_port, retained_phone)

        if account and result in {"gmail_opened", "second_login_ok"} and args.enable_2fa:
            if adb_port is None:
                raise RuntimeError("2FA setup requires an adb port")
            save_account_state(account, "two_factor", retained_phone)
            result = enable_phone_2fa(
                driver,
                adb_port,
                account,
                retained_phone,
                lease_holder,
                via_play_store=False,
            )

        completed_results = {
            "gmail_opened",
            "second_login_ok",
            "two_factor_enabled",
        }
        snapshot_path = ""
        fingerprint: dict = {}
        if (
            account
            and result in completed_results
            and args.snapshot_after
            and emulator_prepared
            and adb_port is not None
        ):
            log("Completing account; backing up the full LDPlayer environment...")
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = None
            try:
                snapshot_path = emulator.snapshot_environment(instance, args.snapshot_dir)
                fingerprint = emulator.device_fingerprint(adb_port)
                log(f"Environment snapshot saved: {snapshot_path}")
            except Exception as exc:
                log(f"Environment snapshot failed (account remains usable): {exc}")
        if account and result in completed_results:
            append_completed_account(
                account,
                result,
                retained_phone,
                environment_path=snapshot_path,
                proxy_url=proxy_url,
                fingerprint=fingerprint,
                sms_provider_name=args.sms_provider,
            )
            try:
                STATE_PATH.unlink(missing_ok=True)
            except OSError:
                pass
        elif account:
            save_account_state(account, result, retained_phone)
        log(f"\nResult: {result}")
        if account:
            log(f"Email: {account.username}@gmail.com")
            log(f"Password: {account.password}")
        if result == "phone_verification":
            log("Please complete phone verification manually in the emulator, then continue from the UI.")
            log("After verification, run again with --resume-after-phone. Add --accept-terms if you want the script to finish the consent pages.")
        elif result == "manual_verification":
            log("Google is asking for an additional manual verification step. Complete it in the emulator, then re-run with --resume-after-phone.")
        elif result == "terms_waiting_for_user":
            log("Privacy and Terms is waiting for confirmation. Re-run with --resume-after-phone --accept-terms to continue.")
        elif result == "account_disabled":
            log("Google DISABLED this account during second-login verification (flagged as bot/policy).")
            log("This is Google's risk engine, not a script failure. The SMS lease was released and no")
            log("handoff is kept. To improve survival: residential proxy, aged/warmed device, avoid")
            log("high-risk SMS country pools, and space out registrations.")
        elif result in FLAGGED_REAUTH_RESULTS:
            log("Account rejected because GMS required reauthentication/CAPTCHA before 2FA.")
            log("The account is not written to the success pool and its SMS lease was released.")
        elif result in MANUAL_HANDOFF_RESULTS:
            log("Manual handoff required in the emulator; it will stay open for the security step.")
            log("After finishing it manually, re-run with --resume-security to continue from the saved account state.")
        try:
            log_file = Path("logs") / f"task-{account.username if account else 'unknown'}-{int(run_started_at)}.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            log_file.write_text(
                "\n".join(
                    [
                        f"email={account.username + '@gmail.com' if account else ''}",
                        f"result={result}",
                        f"finished_at={time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(run_started_at))}",
                    ]
                ),
                encoding="utf-8",
            )
            from console_store import STORE

            STORE.save_task(
                {
                    "id": f"cli-{instance_index}-{int(run_started_at)}",
                    "instance": instance_index,
                    "state": result,
                    "prefix": account.username if account else "",
                    "proxyUrl": proxy_url,
                    "snapshotPath": snapshot_path,
                    "total": 1,
                    "completed": 1 if result in completed_results else 0,
                    "failed": 1 if result not in completed_results else 0,
                    "startedAt": run_started_at,
                    "finishedAt": time.time(),
                    "exitCode": 0,
                    "logFile": str(log_file),
                }
            )
        except Exception as exc:
            log(f"Could not record task history: {exc}")
        return 0
    except PlayStoreHandoff as exc:
        result = "play_store_manual"
        log(f"[需人工处理] 实例 {instance_index}：{exc}")
        return PLAY_STORE_HANDOFF_EXIT
    except WebDriverException as exc:
        retained_phone = lease_holder[0] if lease_holder else retained_phone
        if account:
            save_account_state(account, result or "webdriver_error", retained_phone)
        log(f"Appium/WebDriver error: {exc}")
        return 2
    except Exception as exc:
        retained_phone = lease_holder[0] if lease_holder else retained_phone
        if account:
            save_account_state(account, result or "error", retained_phone)
        log(f"Error: {exc}")
        return 1
    finally:
        retained_phone = lease_holder[0] if lease_holder else retained_phone
        if driver:
            try:
                driver.quit()
            except Exception:
                pass
        if run_registered:
            try:
                import coordinator

                coordinator.end_task(instance)
            except Exception:
                pass
        if retained_phone and result not in MANUAL_HANDOFF_RESULTS:
            try:
                import sms_provider

                sms_provider.release(retained_phone.activation_id, retained_phone.provider)
            except Exception as exc:
                log(f"Could not release retained SMS lease: {exc}")
        keep_for_handoff = (
            result in MANUAL_HANDOFF_RESULTS
            and KEEP_EMULATOR_ON_MANUAL_HANDOFF
        )
        if keep_for_handoff:
            log("Keeping emulator open for manual handoff.")
        if emulator_prepared and AUTO_STOP_EMULATOR and not args.keep_emulator and not keep_for_handoff:
            try:
                emulator.stop_instance(instance, adb_port)
            except Exception as exc:
                log(f"Could not stop emulator: {exc}")
        if bridge:
            bridge.stop()


if __name__ == "__main__":
    # The console reads the worker's redirected output as UTF-8 on Windows.
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
