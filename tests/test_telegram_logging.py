"""Telegram diagnostics and logging helpers."""

import asyncio
import json
import logging

import pytest

from backend.telegram import client as tg_client
from backend.telegram import sync as tg_sync
from backend.telegram.connector import TelegramConnector


def test_diagnostics_without_client_is_a_json_dict(monkeypatch):
    monkeypatch.setattr(tg_client, "_client", None)
    d = TelegramConnector().diagnostics()
    assert isinstance(d, dict)
    assert "diagnostics_error" not in d
    assert d["client_exists"] is False
    assert "runtime_state" in d and "last_update_received_age_s" in d
    json.dumps(d, default=str)


def test_diagnostics_never_raises(monkeypatch):
    def boom():
        raise RuntimeError("broken")

    monkeypatch.setattr(tg_client, "get_client", boom)
    d = TelegramConnector().diagnostics()
    assert d == {"diagnostics_error": "RuntimeError('broken')"}


class _Handle:
    def __init__(self, done):
        self._done = done

    def done(self):
        return self._done


class _FakeSender:
    _user_connected = True
    _reconnecting = False
    _ping = 123
    _pending_state = {1: object(), 2: object()}
    _send_loop_handle = _Handle(False)
    _recv_loop_handle = _Handle(True)

    def _transport_connected(self):
        return True


class _FakeClient:
    _sender = _FakeSender()
    _updates_handle = _Handle(False)
    _keepalive_handle = None
    _updates_error = None
    _event_handler_tasks = set()

    def is_connected(self):
        return True


def test_diagnostics_reads_telethon_internals_and_degrades(monkeypatch):
    monkeypatch.setattr(tg_client, "_client", _FakeClient())
    d = TelegramConnector().diagnostics()
    assert d["client_connected"] is True
    assert d["sender_transport_connected"] is True
    assert d["ping_outstanding"] is True
    assert d["pending_requests"] == 2
    assert d["send_queue"] is None  # attribute missing → None, not an error
    assert d["update_loop_running"] is True
    assert d["keepalive_running"] is None
    assert d["sender_send_loop_running"] is True
    assert d["sender_recv_loop_running"] is False
    assert d["updates_error"] is None
    assert d["last_request_age_s"] is None


def test_diagnostics_attribute_names_exist_in_installed_telethon():
    """The private names diagnostics() reads exist on a real (unconnected) client."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    async def make():
        return TelegramClient(StringSession(), 1, "0" * 32)

    c = asyncio.new_event_loop().run_until_complete(make())
    for name in ("_sender", "_updates_handle", "_keepalive_handle", "_updates_error", "_updates_queue",
                 "_event_handler_tasks", "_last_request"):
        assert hasattr(c, name), name
    for name in ("_transport_connected", "_reconnecting", "_ping", "_pending_state", "_send_queue",
                 "_send_loop_handle", "_recv_loop_handle", "_user_connected"):
        assert hasattr(c._sender, name), name
    assert hasattr(c._sender._send_queue, "_deque")


@pytest.mark.asyncio
async def test_logged_handler_records_failure_and_keeps_name(caplog):
    async def on_new_message(event):
        raise ValueError("bad")

    wrapped = tg_sync._logged("new_message", on_new_message)
    assert wrapped.__name__ == "on_new_message"
    before = tg_sync.handler_failures

    class Ev:
        chat_id = 5
        message = type("M", (), {"id": 9})()

    with caplog.at_level(logging.DEBUG, logger="backend.telegram.sync"):
        await wrapped(Ev())
    assert tg_sync.handler_failures == before + 1
    assert "chat=5 msg=9" in caplog.text


def test_note_update_sets_age():
    tg_sync._note_update()
    age = tg_sync.last_update_age_seconds()
    assert age is not None and age < 5


@pytest.mark.asyncio
async def test_catch_all_raw_handler_stamps_any_update():
    class Client:
        def __init__(self):
            self.handlers = []

        def add_event_handler(self, cb, builder):
            self.handlers.append((cb, builder))

    c = Client()
    handlers = tg_sync.register_event_handlers(c)
    assert len(handlers) == 6
    on_any = dict((cb.__name__, cb) for cb, _ in handlers)["on_any_update"]
    before = tg_sync.updates_received

    class UpdateReadHistoryInbox:  # an update kind no other handler takes
        pass

    await on_any(UpdateReadHistoryInbox())
    assert tg_sync.updates_received == before + 1
    assert tg_sync.last_update_age_seconds() < 5
