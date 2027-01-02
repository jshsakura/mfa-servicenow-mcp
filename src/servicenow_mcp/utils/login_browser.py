"""Which browser this server drives, defined in one place.

Playwright's bundled Chromium is the default. ``SERVICENOW_BROWSER_CHANNEL``
names another entry of ``BROWSERS``; login, the debug window, setup, the install
probe and sn_health all read the entry instead of testing the variable.

To support another browser, add one ``Browser`` entry. ``engine`` is the
Playwright attribute that launches it. The debug window speaks CDP, so an entry
on a non-Chromium engine serves login only and the window refuses by name.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

BROWSER_ENV_VAR = "SERVICENOW_BROWSER_CHANNEL"


class BrowserConfigError(RuntimeError):
    """The configured browser is unknown, not installed, or cannot do this job."""


@dataclass(frozen=True)
class Browser:
    name: str
    label: str
    engine: str = "chromium"
    # What `playwright install <build>` downloads; None for a browser that the
    # user installs, which is then found through ``executables``.
    playwright_build: Optional[str] = None
    executables: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)

    @property
    def speaks_cdp(self) -> bool:
        return self.engine == "chromium"

    def find_executable(self) -> str:
        """Path of the installed browser. Raises naming every place checked."""
        platform = "linux" if sys.platform.startswith("linux") else sys.platform
        candidates = [os.path.expandvars(p) for p in self.executables.get(platform, ())]
        for path in candidates:
            if os.path.isfile(path):
                return path
        raise BrowserConfigError(
            f"{self.label} ({BROWSER_ENV_VAR}={self.name}) is not installed. "
            f"Looked in: {', '.join(candidates) or 'no known location on ' + platform}. "
            f"Install it, or unset {BROWSER_ENV_VAR} to use the bundled Chromium."
        )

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
        ),
    )
}


def _configured_name() -> str:
    return (os.environ.get(BROWSER_ENV_VAR) or "").strip().lower()


def selected_browser() -> Browser:
    """The configured browser. An unknown name raises; it never means the default."""
    name = _configured_name()
    if not name:
        return BUNDLED_CHROMIUM
    browser = BROWSERS.get(name)
    if browser is None:
        raise BrowserConfigError(
            f"{BROWSER_ENV_VAR}={name!r} is not a supported browser. "
            f"Use one of: {', '.join(BROWSERS)}, or unset it for the bundled Chromium."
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
    name = _configured_name()
    return f"{name}." if name in BROWSERS and name != BUNDLED_CHROMIUM.name else ""
