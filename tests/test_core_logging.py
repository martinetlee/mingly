"""Diagnostic logging in the HTTP layer: request middleware and the
unhandled-error handler."""

import logging

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from backend.api import request_log
from backend.api.request_log import RequestLogMiddleware
from backend.api.router import _unhandled_error_handler

SECRET_QUERY = "token=hunter2-secret-value"


def _app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(Exception, _unhandled_error_handler)

    @app.get("/api/items/{item_id}")
    async def item(item_id: int):
        if item_id == 500:
            return JSONResponse({"detail": "boom"}, status_code=500)
        return {"id": item_id}

    @app.get("/api/crash")
    async def crash():
        raise RuntimeError("kaboom")

    app.add_middleware(RequestLogMiddleware)
    return app


@pytest.fixture
def client():
    with TestClient(_app(), raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(autouse=True)
def _debug(caplog):
    caplog.set_level(logging.DEBUG, logger="backend")


def _records(caplog, name: str, level: int) -> list:
    return [r for r in caplog.records if r.name == name and r.levelno == level]


def test_500_response_logs_warning_with_route_template_and_no_query(client, caplog):
    r = client.get(f"/api/items/500?{SECRET_QUERY}")
    assert r.status_code == 500
    warnings = _records(caplog, "backend.api.request_log", logging.WARNING)
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert "GET /api/items/{item_id} -> 500" in msg
    assert "hunter2" not in caplog.text and "token=" not in caplog.text and "?" not in msg


def test_ok_request_logs_debug_only(client, caplog):
    assert client.get(f"/api/items/7?{SECRET_QUERY}").status_code == 200
    assert not _records(caplog, "backend.api.request_log", logging.WARNING)
    debug = _records(caplog, "backend.api.request_log", logging.DEBUG)
    assert [r.getMessage().split(" in ")[0] for r in debug] == ["HTTP GET /api/items/{item_id} -> 200"]
    assert "hunter2" not in caplog.text


def test_unmatched_path_logs_path_without_query(client, caplog):
    assert client.get(f"/api/nope?{SECRET_QUERY}").status_code == 404
    debug = _records(caplog, "backend.api.request_log", logging.DEBUG)
    assert debug and "GET /api/nope -> 404" in debug[0].getMessage()
    assert "hunter2" not in caplog.text


def test_unhandled_exception_logs_traceback_with_route(client, caplog):
    r = client.get(f"/api/crash?{SECRET_QUERY}")
    assert r.status_code == 500
    errors = _records(caplog, "backend.api.router", logging.ERROR)
    assert len(errors) == 1
    assert "GET /api/crash" in errors[0].getMessage()
    assert errors[0].exc_info is not None and errors[0].exc_info[0] is RuntimeError
    warnings = _records(caplog, "backend.api.request_log", logging.WARNING)
    assert len(warnings) == 1 and "GET /api/crash -> 500" in warnings[0].getMessage()
    assert "hunter2" not in caplog.text


def test_slow_request_logs_warning(client, caplog, monkeypatch):
    monkeypatch.setattr(request_log, "SLOW_REQUEST_MS", 0.0)
    assert client.get("/api/items/1").status_code == 200
    warnings = _records(caplog, "backend.api.request_log", logging.WARNING)
    assert len(warnings) == 1 and warnings[0].getMessage().startswith("Slow request: HTTP GET /api/items/{item_id}")
