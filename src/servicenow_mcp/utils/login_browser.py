"""Which browser this server drives, defined in one place.

``SERVICENOW_BROWSER_CHANNEL`` names an entry of ``BROWSERS``. Without it the
bundled Chromium is used when this machine has one; otherwise an installed Edge
or Chrome, the user's default browser first; and when there is none, Chromium
again, which is then downloaded. Login, the debug window, setup, the install
probe and sn_health all read the entry instead of testing the variable.

To support another browser, add one ``Browser`` entry. ``engine`` is the
Playwright attribute that launches it. The debug window speaks CDP, so an entry
on a non-Chromium engine serves login only and the window refuses by name.
"""

from __future__ import annotations

import functools
import importlib.util
import logging
import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

BROWSER_ENV_VAR = "SERVICENOW_BROWSER_CHANNEL"


class BrowserConfigError(RuntimeError):
    """The configured browser is unknown, not installed, or cannot do this job."""


def _platform() -> str:
    return "linux" if sys.platform.startswith("linux") else sys.platform


@dataclass(frozen=True)
class Browser:
    name: str
    label: str
    engine: str = "chromium"
    # What `playwright install <build>` downloads; None for a browser that the
    # user installs, which is then found through ``executables``.
    playwright_build: Optional[str] = None
    executables: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    # How each platform names it as the default browser, in lower case.
    default_ids: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    @property
    def speaks_cdp(self) -> bool:
        return self.engine == "chromium"

    def find_executable(self) -> str:
        """Path of the installed browser. Raises naming every place checked."""
        platform = _platform()
        candidates = [os.path.expandvars(p) for p in self.executables.get(platform, ())]
        for path in candidates:
            if os.path.isfile(path):
                return path
        raise BrowserConfigError(
            f"{self.label} is not installed. "
            f"Looked in: {', '.join(candidates) or 'no known location on ' + platform}. "
            f"Install it, or set {BROWSER_ENV_VAR}=chromium to use the bundled Chromium."
        )

    @property
    def installed(self) -> bool:
        try:
            return bool(self.find_executable())
        except BrowserConfigError:
            return False

    def launch_options(self) -> Dict[str, Any]:
        """Extra Playwright launch arguments; none for a Playwright build.

        The path goes along with the channel so login opens the same binary the
        debug window does, not whichever one Playwright's own lookup finds.
        """
        if self.playwright_build:
            return {}
        return {"channel": self.name, "executable_path": self.find_executable()}


BUNDLED_CHROMIUM = Browser("chromium", "Playwright Chromium", playwright_build="chromium")

BROWSERS: Dict[str, Browser] = {
    browser.name: browser
    for browser in (
        BUNDLED_CHROMIUM,
        Browser(
            "msedge",
            "Microsoft Edge",
            executables={
                "darwin": ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",),
                "win32": (
                    r"%PROGRAMFILES(X86)%\Microsoft\Edge\Application\msedge.exe",
                    r"%PROGRAMFILES%\Microsoft\Edge\Application\msedge.exe",
                    r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
                ),
                "linux": ("/opt/microsoft/msedge/msedge", "/usr/bin/microsoft-edge"),
            },
            default_ids={
                "darwin": ("com.microsoft.edgemac",),
                "win32": ("msedgehtm",),
                "linux": ("microsoft-edge.desktop", "com.microsoft.edge.desktop"),
            },
        ),
        Browser(
            "chrome",
            "Google Chrome",
            executables={
                "darwin": ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",),
                "win32": (
                    r"%PROGRAMFILES%\Google\Chrome\Application\chrome.exe",
                    r"%PROGRAMFILES(X86)%\Google\Chrome\Application\chrome.exe",
                    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
                ),
                "linux": ("/opt/google/chrome/chrome", "/usr/bin/google-chrome"),
            },
            default_ids={
                "darwin": ("com.google.chrome",),
                "win32": ("chromehtml",),
                "linux": ("google-chrome.desktop", "com.google.chrome.desktop"),
            },
        ),
    )
}


def _configured_name() -> str:
    return (os.environ.get(BROWSER_ENV_VAR) or "").strip().lower()


def _has_bundled_chromium() -> bool:
    """Whether Playwright has downloaded a Chromium here, of any version.

    Any version counts: after a Playwright upgrade only the old build is on disk,
    and that user's login is in the Chromium profile. Moving them to another
    browser would ask them to sign in again. A folder we cannot read counts too.
    """
    root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or ""
    if root == "0":  # Playwright's own spelling for "inside the package"
        spec = importlib.util.find_spec("playwright")
        if spec is None or not spec.origin:
            return False
        root = os.path.join(os.path.dirname(spec.origin), "driver", "package", ".local-browsers")
    elif not root:
        home = os.path.expanduser("~")
        cache = {
            "win32": os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local"),
            "darwin": os.path.join(home, "Library", "Caches"),
        }.get(_platform()) or os.environ.get("XDG_CACHE_HOME", os.path.join(home, ".cache"))
        root = os.path.join(cache, "ms-playwright")
    try:
        return any(name.startswith("chromium-") for name in os.listdir(root))
    except FileNotFoundError:
        return False
    except OSError as exc:
        logger.debug("Could not read %s, keeping the bundled Chromium: %s", root, exc)
        return True


def _default_browser_id() -> str:
    """What the platform calls the user's default browser; "" when unknown."""
    try:
        if sys.platform == "win32":
            import winreg

            path = r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                # A per-user Chrome adds a suffix: ChromeHTML.ABC123
                return str(winreg.QueryValueEx(key, "ProgId")[0]).split(".")[0].lower()
        if sys.platform == "darwin":
            path = os.path.expanduser(
                "~/Library/Preferences/com.apple.LaunchServices/"
                "com.apple.launchservices.secure.plist"
            )
            with open(path, "rb") as handle:
                handlers = plistlib.load(handle).get("LSHandlers", [])
            for handler in handlers:
                if handler.get("LSHandlerURLScheme") == "https":
                    return str(handler.get("LSHandlerRoleAll", "")).lower()
            return ""
        out = subprocess.run(
            ["xdg-settings", "get", "default-web-browser"],
            capture_output=True,
            text=True,
            timeout=3,
            stdin=subprocess.DEVNULL,
        )
        return out.stdout.strip().lower()
    except Exception as exc:  # noqa: BLE001 - only the order of preference depends on it
        logger.debug("Could not read the default browser: %s", exc)
        return ""


@functools.lru_cache(maxsize=1)
def _automatic_browser() -> Browser:
    """The browser when none is configured. Decided once per process: the profile
    follows from it, so it must not change under a session that is signed in."""
    if _has_bundled_chromium():
        return BUNDLED_CHROMIUM
    installed = [b for b in BROWSERS.values() if not b.playwright_build and b.installed]
    if not installed:
        return BUNDLED_CHROMIUM
    default = _default_browser_id()
    chosen = next(
        (b for b in installed if default in b.default_ids.get(_platform(), ())), installed[0]
    )
    logger.info("No bundled Chromium on this machine; using %s.", chosen.label)
    return chosen


_automatic_rejected = False


def reject_automatic_browser() -> None:
    """The browser we picked by ourselves does not start: use the bundled Chromium
    for the rest of this process. A browser the user configured is kept."""
    global _automatic_rejected
    if not _configured_name() and _automatic_browser() is not BUNDLED_CHROMIUM:
        logger.warning("%s did not start; using the bundled Chromium.", _automatic_browser().label)
        _automatic_rejected = True


def selected_browser() -> Browser:
    """The browser to use. An unknown name raises; it never means the default."""
    name = _configured_name()
    if not name:
        return BUNDLED_CHROMIUM if _automatic_rejected else _automatic_browser()
    browser = BROWSERS.get(name)
    if browser is None:
        raise BrowserConfigError(
            f"{BROWSER_ENV_VAR}={name!r} is not a supported browser. "
            f"Use one of: {', '.join(BROWSERS)}, or unset it to choose automatically."
        )
    return browser


def browser_engine(playwright: Any) -> Any:
    """The Playwright browser type (``playwright.chromium``, …) to launch."""
    return getattr(playwright, selected_browser().engine)


def profile_prefix() -> str:
    """Goes in front of a profile directory's key; "" for the bundled Chromium.

    Two browsers must not open one profile: a newer one upgrades it and the older
    one then refuses it, and each encrypts cookies with its own key. The dot
    cannot occur in a key, so the prefix can be taken off again. An unknown name
    gets "" because naming a path is not where that error belongs.
    """
    try:
        browser = selected_browser()
    except BrowserConfigError:
        return ""
    return "" if browser is BUNDLED_CHROMIUM else f"{browser.name}."
