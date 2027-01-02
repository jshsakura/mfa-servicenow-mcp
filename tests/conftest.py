"""Shared pytest fixtures for ServiceNow MCP tests.

Provides common mock objects (config, auth_manager, mock_response) used across
40+ test files, eliminating per-file boilerplate.
"""

import json
from unittest.mock import MagicMock

import pytest

from servicenow_mcp.auth.auth_manager import AuthManager
from servicenow_mcp.tools.sn_api import invalidate_query_cache
from servicenow_mcp.utils.config import AuthConfig, AuthType, BasicAuthConfig, ServerConfig

# ---------------------------------------------------------------------------
# Autouse: clear query cache between tests to prevent cross-test pollution
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_query_cache():
    """Clear sn_api query cache + Batch API availability verdicts between tests."""
    from servicenow_mcp.tools.sn_batch import reset_batch_support_cache

    invalidate_query_cache()
    reset_batch_support_cache()
    yield
    invalidate_query_cache()
    reset_batch_support_cache()


@pytest.fixture(autouse=True)
def _bundled_chromium_is_present(monkeypatch):
    """Which browser is picked depends on what the machine has installed, and a CI
    runner has Chrome. Tests get the bundled Chromium unless they say otherwise."""
    from servicenow_mcp.utils import login_browser

    monkeypatch.setattr(login_browser, "_has_bundled_chromium", lambda: True)
    monkeypatch.setattr(login_browser, "_automatic_rejected", False)
    login_browser._automatic_browser.cache_clear()
    yield
    login_browser._automatic_browser.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_workspace_roots(tmp_path, monkeypatch):
    """Redirect the download-root auto-registry to a per-test file.

    Download tests exercise _resolve_scope_root / download_portal_sources,
    which record roots — without this they would write to the REAL user state
    (~/.mfa_servicenow_mcp/download_roots.json) and leak tmp paths into it.
    """
    from servicenow_mcp.utils import workspace_roots

    state = tmp_path / "_workspace_roots_state" / "download_roots.json"
    monkeypatch.setattr(workspace_roots, "_state_file", lambda: state)


@pytest.fixture(autouse=True)
def _reset_window_slots():
    """Forget which debug window this process leased: a lease is per process,
    and pytest is one process running many tests against many cache dirs."""
    from servicenow_mcp.browser import window_slot

    window_slot._held.clear()
    window_slot._owned.clear()
    window_slot._also.clear()
    window_slot._shared.clear()
    window_slot._leases.clear()
    window_slot.set_call_window(None)
    yield
    window_slot._held.clear()
    window_slot._owned.clear()
    window_slot._also.clear()
    window_slot._shared.clear()
    window_slot._leases.clear()
    window_slot.set_call_window(None)


@pytest.fixture(autouse=True)
def _record_origin_customer(request, monkeypatch):
    """Pushes read the record's package live to ask before editing ServiceNow's
    own records. Push tests mock the record reads they care about and would
    otherwise feed that extra read whatever their fixture returns, so it is
    pinned to "customer" here; the verdict itself is tested where it is the
    subject (marker: real_record_origin)."""
    if request.node.get_closest_marker("real_record_origin"):
        return
    from servicenow_mcp.utils import record_origin

    monkeypatch.setattr(
        record_origin,
        "record_origin",
        lambda *_a, **_kw: {"verdict": record_origin.CUSTOMER, "package": "global"},
    )


@pytest.fixture(autouse=True)
def _isolate_deploy_ledger(tmp_path, monkeypatch):
    """Redirect the deploy-XML dir registry to a per-test file.

    Every export_record_xml test records the dir it wrote to; without this they
    would leak tmp paths into the REAL
    ~/.mfa_servicenow_mcp/xml_dirs.json and make the sn_health deployments
    snapshot scan a previous run's directories.
    """
    from servicenow_mcp.utils import deploy_ledger

    state = tmp_path / "_deploy_ledger_state" / "xml_dirs.json"
    monkeypatch.setattr(deploy_ledger, "_state_file", lambda: state)


@pytest.fixture(autouse=True)
def _isolate_update_set_approvals(tmp_path, monkeypatch):
    """Redirect G11's approval store to a per-test file, never the REAL
    ~/.mfa_servicenow_mcp/update_set_approvals.json."""
    from servicenow_mcp.policies import write_guards

    monkeypatch.setattr(
        write_guards, "_approvals_file", lambda: tmp_path / "_g11" / "approvals.json"
    )
    write_guards._CONFIRMED_UPDATE_SETS._memory.clear()


@pytest.fixture(autouse=True)
def _isolate_write_journal(tmp_path, monkeypatch):
    """Redirect the write journal to a per-test dir — confirmed-write tests
    must never append to the REAL ~/.mfa_servicenow_mcp/write_journal/."""
    from servicenow_mcp.utils import write_journal

    monkeypatch.setattr(write_journal, "_journal_dir", lambda: tmp_path / "_write_journal")


@pytest.fixture(autouse=True)
def _no_display_hold(monkeypatch):
    """No test may start a real caffeinate; the original stays on ``.real``."""
    from servicenow_mcp.browser import keep_awake

    stub = MagicMock()
    stub.real = keep_awake._spawn
    monkeypatch.setattr(keep_awake, "_spawn", stub)
    monkeypatch.setattr(keep_awake, "_held", None)


@pytest.fixture(autouse=True)
def _isolate_auth_cache(tmp_path, monkeypatch, request):
    """Redirect the auth cache root — session JSON, login locks, Chromium
    profiles — to a per-test dir.

    Without this every AuthManager built in a test resolves the REAL
    ``~/.mfa_servicenow_mcp/``, which costs three separate things:

    - **Cross-test leakage.** A manager that saves a session leaves a file the
      NEXT test's manager adopts through ``_maybe_adopt_sibling_session_update``
      (a fresh manager starts at mtime 0, so any file on disk reads as a newer
      sibling write). Tests then fail on the previous test's cookies, and only
      in combination — each one passes alone, which is the worst way for a
      suite to break.
    - **Writes into the user's real state.** Fixture instances are fake, but
      ``session_example_service-now_com.json`` lands beside the real ones.
    - **Real browsers.** Anything that escapes its Playwright mocks launches
      Chromium into a profile under this root and navigates to the fixture
      URL — and ``example.service-now.com`` resolves, so that is a live page
      load on someone else's instance from a unit test run.

    Autouse, because the tests that need this are exactly the ones that would
    not think to ask for it. Tests OF the resolver itself opt out with
    ``@pytest.mark.real_cache_dir`` — they patch ``Path.home`` and assert on
    what ``_get_cache_dir`` returns, so stubbing it would test the stub.
    """
    if request.node.get_closest_marker("real_cache_dir"):
        return

    real = AuthManager._get_cache_dir

    def _cache_dir(self):
        # Only the HOME-derived default is redirected. A test that configures
        # user_data_dir is saying where the cache goes, and several assert on
        # exactly that — swallowing the configured branch here would break them
        # and, worse, would stop testing the resolver people actually override.
        if self.config.browser and self.config.browser.user_data_dir:
            return real(self)
        return str(tmp_path / "_auth_cache")

    monkeypatch.setattr(AuthManager, "_get_cache_dir", _cache_dir)


# ---------------------------------------------------------------------------
# Reusable fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def mock_config() -> ServerConfig:
    """A valid ServerConfig with basic auth for unit tests."""
    return ServerConfig(
        instance_url="https://test.service-now.com",
        auth=AuthConfig(
            type=AuthType.BASIC,
            basic=BasicAuthConfig(username="admin", password="password"),
        ),
    )


@pytest.fixture()
def mock_auth(mock_config) -> MagicMock:
    """A MagicMock specced to AuthManager with basic-auth headers."""
    auth = MagicMock(spec=AuthManager)
    auth.get_headers.return_value = {
        "Authorization": "Basic YWRtaW46cGFzc3dvcmQ=",
        "Content-Type": "application/json",
    }
    return auth


# ---------------------------------------------------------------------------
# Helper function (importable, not a fixture)
# ---------------------------------------------------------------------------


def make_mock_response(data, *, status_code=200, headers=None):
    """Create a mock ``requests.Response``-like object.

    Importable helper for tests that need to build responses inline:

        from conftest import make_mock_response
    """
    mock = MagicMock()
    mock.json.return_value = data
    mock.status_code = status_code
    mock.raise_for_status = MagicMock()
    mock.content = json.dumps(data).encode("utf-8")
    mock.headers = headers or {}
    return mock


@pytest.fixture(autouse=True)
def _forget_resolved_columns():
    """Clear the schema memo between tests.

    ``utils/query_fields`` keeps a process-global map of (instance, table) ->
    columns, because a table's schema does not change during a session. Across
    TESTS it very much does: one test resolves `incident` to a two-column mock
    schema, and the next one's perfectly ordinary query is then reported as
    naming columns that do not exist. Each passes alone and they fail in
    combination, which is the worst way for a suite to break.
    """
    from servicenow_mcp.utils.query_fields import forget_columns

    forget_columns()
    yield
    forget_columns()


# Choice lists as a stock instance carries them (values/labels measured live).
# Writes to a choice column resolve against sys_choice first; a module whose
# fixtures script make_request call-by-call opts in with
# `pytestmark = pytest.mark.usefixtures("live_choices")` so that read is
# answered here instead of consuming one of its scripted responses.
STOCK_CHOICES = {
    ("change_request", "state"): [
        ("-5", "New"),
        ("-4", "Assess"),
        ("-3", "Authorize"),
        ("-2", "Scheduled"),
        ("-1", "Implement"),
        ("0", "Review"),
        ("3", "Closed"),
        ("4", "Canceled"),
    ],
    ("change_request", "type"): [
        ("standard", "Standard"),
        ("normal", "Normal"),
        ("emergency", "Emergency"),
    ],
    ("change_request", "risk"): [
        ("1", "Very High"),
        ("2", "High"),
        ("3", "Moderate"),
        ("4", "Low"),
    ],
    ("change_request", "impact"): [("1", "1 - High"), ("2", "2 - Medium"), ("3", "3 - Low")],
    ("incident", "state"): [
        ("1", "New"),
        ("2", "In Progress"),
        ("3", "On Hold"),
        ("6", "Resolved"),
        ("7", "Closed"),
        ("8", "Canceled"),
    ],
    ("incident", "priority"): [
        ("1", "1 - Critical"),
        ("2", "2 - High"),
        ("3", "3 - Moderate"),
        ("4", "4 - Low"),
        ("5", "5 - Planning"),
    ],
    ("incident", "impact"): [("1", "1 - High"), ("2", "2 - Medium"), ("3", "3 - Low")],
    ("incident", "urgency"): [("1", "1 - High"), ("2", "2 - Medium"), ("3", "3 - Low")],
    ("incident", "close_code"): [
        ("Solution provided", "Solution provided"),
        ("Workaround provided", "Workaround provided"),
        ("Duplicate", "Duplicate"),
        ("User error", "User error"),
    ],
}


@pytest.fixture()
def live_choices(monkeypatch):
    def rows(config, auth_manager, table, element):
        return [{"value": v, "label": lbl} for v, lbl in STOCK_CHOICES.get((table, element), [])]

    monkeypatch.setattr("servicenow_mcp.services.choices._choice_rows", rows)
    return STOCK_CHOICES
