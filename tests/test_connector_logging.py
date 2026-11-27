"""Connector diagnostics() (the Developer Mode heartbeat) and the log
scrubbing of channel output: diagnostics must be cheap, never raise and carry
no content; signal-cli lines never reach the log with numbers or uuids."""

import json
import logging
from unittest.mock import AsyncMock, patch

import pytest

from backend.connectors.gmail.api import _log_path
from backend.connectors.gmail.calendar_sync import cal_ref
from backend.connectors.gmail.connector import GmailConnector
from backend.connectors.signal.connector import SignalConnector
from backend.connectors.signal.rpc import scrub_line
from backend.connectors.sms.connector import SmsConnector

CONNECTORS = [
    lambda: GmailConnector(None),
    lambda: GmailConnector(7),
    lambda: SignalConnector(None),
    lambda: SignalConnector(3),
    lambda: SmsConnector(),
]


@pytest.mark.parametrize("make", CONNECTORS)
def test_diagnostics_of_unstarted_connector(make):
    c = make()
    d = c.diagnostics()
    assert isinstance(d, dict) and d
    assert "diagnostics_error" not in d
    json.dumps(d)  # the heartbeat serializes it


def test_expected_keys():
    assert {"last_poll_at_age_s", "last_poll_ok", "last_error_kind", "poll_task_running",
            "consecutive_failures", "calendar_last_sync_age_s"} <= set(GmailConnector(1).diagnostics())
    assert {"signal_cli_pid", "signal_cli_alive", "last_envelope_age_s", "rpc_pending",
            "receive_task_running"} <= set(SignalConnector(1).diagnostics())
    assert {"last_poll_age_s", "last_rowid", "poll_task_running", "last_error_kind"} <= set(SmsConnector().diagnostics())


@pytest.mark.parametrize("make", CONNECTORS)
def test_diagnostics_never_raise(make):
    c = make()
    # Corrupt internal state: diagnostics reports instead of raising
    for attr in ("_task", "_supervisor", "_last_poll_at", "_last_envelope_at", "_rpc", "_queue"):
        if hasattr(c, attr):
            setattr(c, attr, object())
    d = c.diagnostics()
    assert isinstance(d, dict)
    assert "diagnostics_error" in d


def test_signal_lines_are_scrubbed():
    line = "WARN Manager - Failed for +15550001111 / bbbbbbbb-0000-4000-8000-000000000002"
    safe = scrub_line(line)
    assert safe is not None
    assert "+1555" not in safe and "bbbbbbbb" not in safe
    assert scrub_line('Envelope {"body": "hello there"}') is None


def test_google_endpoint_paths_hide_ids_and_queries():
    path = _log_path("https://www.googleapis.com/calendar/v3/calendars/someone%40example.com/events?pageToken=abc")
    assert path == "/calendars/*/events"
    assert _log_path("https://gmail.googleapis.com/gmail/v1/users/me/threads/18c?format=full") == "/threads/18c"
    assert cal_ref("primary") == "primary"
    assert "@" not in cal_ref("someone@example.com")


@pytest.mark.asyncio
async def test_gmail_state_transition_is_logged(caplog):
    c = GmailConnector(5)
    with patch("backend.connectors.gmail.connector.ws_manager.broadcast", new=AsyncMock()), \
            caplog.at_level(logging.DEBUG, logger="backend.connectors"):
        await c._set_state("unauthorized", "Sign in again: invalid_grant")
    rec = [r for r in caplog.records if "state stopped -> unauthorized" in r.getMessage()]
    assert rec and rec[0].levelno == logging.WARNING
