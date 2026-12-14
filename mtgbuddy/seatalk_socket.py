"""Receive SeaTalk events on an authenticated outbound connection."""
import json
import logging
import os
import threading
import time
from uuid import uuid4

from .storage import encode


URL = "wss://ws-openapi.haiserve.com/ws/bot"
MAX_FRAME = 1024 * 1024
LOG = logging.getLogger(__name__)


class ConnectionRejected(Exception):
    pass


def _send(connection, command, **header):
    connection.send(encode({"cmd": command, "header": {"rid": uuid4().hex, **header}}))


def _frame(raw):
    if not isinstance(raw, str) or not 0 < len(raw) <= MAX_FRAME:
        raise ConnectionError("unexpected SeaTalk frame size or type")
    try:
        frame = json.loads(raw)
    except (ValueError, RecursionError):
        raise ConnectionError("unreadable SeaTalk frame") from None
    if not isinstance(frame, dict) or not isinstance(frame.get("cmd"), str):
        raise ConnectionError("invalid SeaTalk frame")
    return frame


def receive_session(connection, workflow, timeout_error, stop, wake, on_connected=None):
    config = workflow.config
    _send(connection, "register", app_id=config.app_id, app_secret=config.app_secret)
    response = _frame(connection.recv())
    header = response.get("header")
    token = header.get("token") if isinstance(header, dict) else None
    if response["cmd"] != "register":
        raise ConnectionError("unexpected SeaTalk registration frame")
    if response.get("code", 0) != 0 or not isinstance(token, str) or not token:
        raise ConnectionRejected("SeaTalk rejected WebSocket registration")
    settings = response.get("data")
    proposed = settings.get("heartbeat_interval") if isinstance(settings, dict) else None
    interval = float(proposed) if type(proposed) in (int, float) and 0 < proposed <= 120 else 15.0
    connection.settimeout(min(3, interval))
    last_seen = time.monotonic()
    next_ping = last_seen + interval
    print("SeaTalk WebSocket registered", flush=True)
    if on_connected:
        on_connected()
    while not stop.is_set():
        now = time.monotonic()
        if now - last_seen > max(75, interval * 2):
            raise ConnectionError("SeaTalk heartbeat timed out")
        if now >= next_ping:
            _send(connection, "ping", token=token)
            next_ping = now + interval
        try:
            frame = _frame(connection.recv())
        except timeout_error:
            continue
        last_seen = time.monotonic()
        if frame["cmd"] == "kick":
            raise ConnectionError("SeaTalk replaced this connection")
        if frame["cmd"] != "event":
            continue
        meta = frame.get("header")
        callback_id = meta.get("callback_id") if isinstance(meta, dict) else None
        if not isinstance(callback_id, str) or not 1 <= len(callback_id) <= 512:
            raise ConnectionError("SeaTalk event missing callback ID")
        status, _, queued = workflow.receive_authenticated_event(frame.get("data"))
        if status >= 500:
            raise ConnectionError("SeaTalk event could not be persisted")
        _send(connection, "ack", token=token, callback_id=callback_id)
        if queued:
            wake.set()


def _connection_status(path, state):
    draft = path.with_suffix(".tmp")
    fd = os.open(draft, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(encode({"pid": os.getpid(), "state": state}))
    draft.replace(path)


def serve(workflow):
    try:
        import websocket
    except ImportError:
        raise ValueError("install websocket-client to use SeaTalk WebSocket mode") from None

    stop, wake, failed = threading.Event(), threading.Event(), threading.Event()

    def process():
        try:
            if getattr(workflow, "private_intent", False):
                workflow.run_workers(stop, wake)
                return
            while not stop.is_set():
                wake.wait(1)
                wake.clear()
                while not stop.is_set() and workflow.step():
                    pass
        except Exception:
            LOG.error("SeaTalk worker stopped while processing local jobs")
            failed.set()
            stop.set()

    worker = threading.Thread(target=process, name="seatalk-project-worker")
    worker.start()
    delay = 1
    health = workflow.workflow_store.path.parent / "seatalk-connection.json"
    try:
        while not stop.is_set():
            connection = None
            started = time.monotonic()
            _connection_status(health, "connecting")
            try:
                connection = websocket.create_connection(URL, timeout=15, redirect_limit=0)
                receive_session(connection, workflow, websocket.WebSocketTimeoutException, stop, wake,
                                on_connected=lambda: _connection_status(health, "connected"))
            except (OSError, websocket.WebSocketException) as error:
                _connection_status(health, "disconnected")
                if time.monotonic() - started > 30:
                    delay = 1
                LOG.warning("SeaTalk WebSocket disconnected (%s); reconnecting in %ss", type(error).__name__, delay)
                stop.wait(delay)
                delay = min(30, delay * 2)
            finally:
                if connection is not None:
                    connection.close(timeout=1)
    finally:
        stop.set()
        wake.set()
        worker.join()
        _connection_status(health, "stopped")
    if failed.is_set():
        raise RuntimeError("SeaTalk worker failed")
