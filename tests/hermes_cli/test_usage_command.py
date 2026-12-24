"""``hermes usage`` — the non-interactive /usage surface (issue #33094).

Drives the real ``hermes`` argparse entrypoint; only the network fetch is replaced with a snapshot
(``agent.account_usage.fetch_account_usage`` is what ``cmd_usage`` reads at call time).
"""

import json
import sys
from datetime import datetime, timezone, UTC
from unittest.mock import patch

from agent.account_usage import AccountUsageSnapshot, AccountUsageWindow
from hermes_cli import main as hermes_main

_SNAPSHOT = AccountUsageSnapshot(
    provider="openai-codex", source="usage_api", fetched_at=datetime(2026, 9, 19, 12, 0, tzinfo=UTC),
    plan="Plus",
    windows=(
        AccountUsageWindow(label="Session", used_percent=37.0, reset_at=datetime(2026, 9, 19, 21, 0, tzinfo=UTC)),
        AccountUsageWindow(label="Weekly", used_percent=12.5, reset_at=None),
    ),
    details=("You have 1 reset banked - use /usage reset to activate",),
)


def _run(argv, fetch):
    with patch.object(hermes_main, "_plugin_cli_discovery_needed", return_value=False), \
         patch("agent.account_usage.fetch_account_usage", fetch), \
         patch.object(sys, "argv", ["hermes", *argv]):
        try:
            hermes_main.main()
        except SystemExit as exc:
            return int(exc.code or 0)
    return 0


def test_hermes_usage_json_is_one_stable_document(capsys):
    calls = []

    def fetch(provider, **kwargs):
        calls.append(provider)
        return _SNAPSHOT

    assert _run(["usage", "--json", "--provider", "openai-codex"], fetch) == 0
    out, err = capsys.readouterr()
    doc = json.loads(out)
    assert calls == ["openai-codex"] and err == ""
    assert doc["provider"] == "openai-codex" and doc["plan"] == "Plus"
    assert doc["fetched_at"] == "2026-09-19T12:00:00+00:00"
    assert doc["windows"] == [
        {"label": "Session", "used_percent": 37.0, "resets_at": "2026-09-19T21:00:00+00:00", "detail": None},
        {"label": "Weekly", "used_percent": 12.5, "resets_at": None, "detail": None},
    ]
    assert doc["details"] == ["You have 1 reset banked - use /usage reset to activate"]
    assert set(doc) == {"provider", "source", "title", "plan", "fetched_at", "windows", "details", "unavailable_reason"}


def test_hermes_usage_without_credential_exits_nonzero_with_one_stderr_line(capsys):
    # fetch_account_usage returns None when no credential resolves (or the fetch fails) — script-friendly failure.
    assert _run(["usage", "--json", "--provider", "openai-codex"], lambda provider, **kw: None) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.count("\n") == 1 and "openai-codex" in err


def test_hermes_usage_names_and_logs_the_http_status_of_a_rejected_fetch(capsys, caplog, monkeypatch):
    # #154150: a 401 is no longer indistinguishable from a missing credential, and it is logged.
    import httpx

    from agent import account_usage

    request = httpx.Request("GET", "https://api.anthropic.com/api/oauth/usage")

    def rejected(_base_url, _api_key, _attempt):
        raise httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request))

    monkeypatch.setitem(account_usage._USAGE_FETCHERS, "anthropic", rejected)
    with patch.object(hermes_main, "_plugin_cli_discovery_needed", return_value=False), \
         patch.object(sys, "argv", ["hermes", "usage", "--json", "--provider", "anthropic"]), \
         caplog.at_level("WARNING", logger="agent.account_usage"):
        try:
            hermes_main.main()
            code = 0
        except SystemExit as exc:
            code = int(exc.code or 0)
    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert err.count("\n") == 1 and "the fetch failed: HTTPStatusError: HTTP 401 Unauthorized" in err
    assert any("HTTP 401" in record.getMessage() for record in caplog.records)


def _codex_pool_home(tmp_path, monkeypatch, **bench):
    """A home whose Codex pool holds one device-code login benched by ``bench``; returns ``(home, token)``."""
    import base64
    import time

    def _b64(payload):
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=").decode()

    token = f"{_b64({'alg': 'none'})}.{_b64({'exp': int(time.time()) + 86400})}.sig"
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {"openai-codex": [{
        "id": "e0", "label": "device_code", "auth_type": "oauth", "source": "device_code", "priority": 0,
        "access_token": token, "refresh_token": "r", "last_status": "exhausted",
        "last_error_reset_at": time.time() + 3 * 86400, **bench}]}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-cli"))
    return home, token


def _run_usage(*flags):
    with patch.object(hermes_main, "_plugin_cli_discovery_needed", return_value=False), \
         patch.object(sys, "argv", ["hermes", "usage", "--provider", "openai-codex", *flags]):
        try:
            hermes_main.main()
        except SystemExit as exc:
            return int(exc.code or 0)
    return 0


def _usage_fetch_warnings(caplog):
    return [r for r in caplog.records if r.levelno >= 30 and "Account usage fetch failed" in r.getMessage()]


def test_hermes_usage_names_a_benched_codex_pool_not_a_missing_credential(tmp_path, capsys, caplog, monkeypatch):
    # A configured row that cannot be used now (here: benched by a rejected login) is "unavailable",
    # never "no credential", and an expected cooldown is not logged as a WARNING on every background refresh.
    _codex_pool_home(tmp_path, monkeypatch, last_error_code=401, last_error_reason="unauthorized")

    code = _run_usage()

    out, err = capsys.readouterr()
    assert code == 1 and out == ""
    assert "no credential is configured" not in err
    assert "every configured credential is cooling down or disabled" in err
    assert not _usage_fetch_warnings(caplog)


def test_hermes_usage_reads_the_windows_of_a_login_in_a_usage_limit_cooldown(tmp_path, capsys, caplog, monkeypatch):
    # A login benched by a usage limit is still signed in and the usage endpoint answers for it: that is
    # when its reset times matter. The read lifts nothing: the row stays benched.
    import httpx

    home, token = _codex_pool_home(tmp_path, monkeypatch, last_error_code=429, last_error_reason="usage_limit_reached")
    requests = []

    def _usage_endpoint(request):
        requests.append(request)
        return httpx.Response(200, json={"plan_type": "plus", "rate_limit": {
            "primary_window": {"used_percent": 100, "reset_at": 1798848000},
            "secondary_window": {"used_percent": 62, "reset_at": 1799020800}}})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(_usage_endpoint), timeout=kwargs.get("timeout")))

    code = _run_usage("--json")

    out, err = capsys.readouterr()
    assert code == 0 and err == ""
    assert [(w["label"], w["used_percent"]) for w in json.loads(out)["windows"]] == [("Session", 100.0), ("Weekly", 62.0)]
    assert requests and {r.headers["Authorization"] for r in requests} == {f"Bearer {token}"}
    assert all(r.url.path == "/backend-api/wham/usage" for r in requests)
    row = json.loads((home / "auth.json").read_text())["credential_pool"]["openai-codex"][0]
    assert (row["last_status"], row["last_error_code"]) == ("exhausted", 429)
    assert not _usage_fetch_warnings(caplog)
