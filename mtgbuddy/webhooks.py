import hashlib
import hmac
import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .storage import EventConflict, encode


# Fixture keys and protocol are used exclusively by the loopback simulator.
FIXTURE_KEYS = {"seatalk": b"mtgbuddy-dry-run-seatalk", "recall": b"mtgbuddy-dry-run-recall"}
CALL_END_REASONS = {"host_ended", "removed", "ended_unknown", "user_left", "recording_limit_reached"}
RECORDING_EVENTS = {"recording_allowed", "transcript_ready", "transcript_failed"}
RECALL_TYPES = RECORDING_EVENTS | {"admitted", "recording_requested", "call_ended", "permission_denied", "fatal"}
KNOWN_JOIN_FAILURES = {"meeting_requires_sign_in", "zoom_recording_token_rejected"}
AUTO_RECORDING_CHECK_FAILED = "zoom_recording_callback_unverified"
EMPTY_TRANSCRIPT = "transcript_empty"
RECORDING_FAILURES = {
    AUTO_RECORDING_CHECK_FAILED, "permission_denied", "recording_approval_unverified", "recording_request_rejected",
    "recording_start_rejected", "recording_not_started", "recording_not_started_timeout",
    "trial_time_limit", "waiting_room_timeout", "left_before_recording",
}


def signature(source: str, body: bytes) -> str:
    return hmac.new(FIXTURE_KEYS[source], body, hashlib.sha256).hexdigest()


def required_text(data, field: str, limit: int = 128) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"invalid {field}")
    return value


def _event_time(event, field, result):
    stamp = event.get(field)
    if isinstance(stamp, str) and len(stamp) <= 64:
        try:
            parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                result[field] = parsed.astimezone(timezone.utc).isoformat()
        except (ValueError, OverflowError):
            pass


def validate_event(source: str, event: dict) -> dict:
    if not isinstance(event, dict):
        raise ValueError("expected an event object")
    event_id = required_text(event, "id")
    if source == "seatalk":
        result = {"id": event_id, **{
            field: required_text(event, field, limit)
            for field, limit in (("sender", 128), ("chat", 128), ("chat_type", 32), ("text", 4096))
        }}
        _event_time(event, "occurred_at", result)
        return result

    kind = required_text(event, "type", 32)
    if kind not in RECALL_TYPES:
        raise ValueError("unrecognized fixture event type")
    result = {"id": event_id, "type": kind, "bot_id": required_text(event, "bot_id")}
    if kind in RECORDING_EVENTS:
        result["recording_id"] = required_text(event, "recording_id")
    if kind == "call_ended":
        result["reason"] = required_text(event, "reason", 32)
        if result["reason"] not in CALL_END_REASONS:
            raise ValueError("unrecognized end reason")
        _event_time(event, "ended_at", result)
    if kind == "fatal" and "reason" in event:
        result["reason"] = required_text(event, "reason", 64)
        if result["reason"] not in KNOWN_JOIN_FAILURES:
            raise ValueError("unrecognized join failure")
    if kind == "permission_denied" and isinstance(event.get("reason"), str) and event["reason"] in RECORDING_FAILURES:
        result["reason"] = event["reason"]
        result["stop_capture"] = event.get("stop_capture") is True
        if result["reason"] == "waiting_room_timeout":
            _event_time(event, "ended_at", result)
    if kind == "transcript_failed" and event.get("reason") == EMPTY_TRANSCRIPT:
        result["reason"] = EMPTY_TRANSCRIPT
    if kind == "transcript_ready":
        _event_time(event, "recording_started_at", result)
        result["transcript_id"] = required_text(event, "transcript_id")
        source_segments = event.get("segments")
        if not isinstance(source_segments, list) or not source_segments:
            raise ValueError("expected finalized transcript segments")
        segments = []
        for segment in source_segments:
            if not isinstance(segment, dict):
                raise ValueError("invalid transcript segment")
            start_ms = segment.get("start_ms")
            if type(start_ms) is not int or start_ms < 0:
                raise ValueError("invalid segment timestamp")
            segments.append({
                "id": required_text(segment, "id", 64),
                "speaker": required_text(segment, "speaker"),
                "text": required_text(segment, "text", 1000),
                "start_ms": start_ms,
            })
        if len({segment["id"] for segment in segments}) != len(segments):
            raise ValueError("duplicate segment ID")
        result["segments"] = segments
    return result


class WebhookServer(ThreadingHTTPServer):
    def __init__(self, port, workflow, handler):
        self.workflow = workflow
        self.work_available = threading.Event()
        self.worker_failed = threading.Event()
        super().__init__(("127.0.0.1", port), handler)


class JsonHandler(BaseHTTPRequestHandler):
    def _respond(self, code, result):
        body = encode(result).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        # Processing decisions are recorded in SQLite without logging event bodies.
        pass


class Handler(JsonHandler):
    def do_GET(self):
        if self.path == "/health":
            failed = self.server.worker_failed.is_set()
            self._respond(
                503 if failed else 200,
                {"status": "worker_failed" if failed else "ok", "mode": "dry-run"},
            )
        else:
            self._respond(404, {"error": "unknown route"})

    def do_POST(self):
        source = {"/webhooks/seatalk": "seatalk", "/webhooks/recall": "recall"}.get(self.path)
        if not source:
            self._respond(404, {"error": "unknown route"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= 512_000:
            self._respond(400, {"error": "invalid fixture body size"})
            return
        body = self.rfile.read(length)
        supplied = self.headers.get("X-Mtgbuddy-Signature", "")
        if not hmac.compare_digest(signature(source, body).encode(), supplied.encode()):
            self._respond(401, {"error": "invalid fixture signature"})
            return
        try:
            event = validate_event(source, json.loads(body))
            accepted = self.server.workflow.store.accept(source, event)
        except EventConflict:
            self._respond(409, {"error": "event ID already used"})
            return
        except (ValueError, RecursionError):
            self._respond(400, {"error": "invalid event payload"})
            return
        if accepted:
            self.server.work_available.set()
        self._respond(202, {"status": "accepted" if accepted else "duplicate"})


def work(server, stopping):
    while not stopping.is_set():
        server.work_available.wait(timeout=1)
        server.work_available.clear()
        try:
            while not stopping.is_set() and server.workflow.step():
                pass
        except Exception:
            logging.exception("Processing stopped with unfinished local jobs")
            server.worker_failed.set()
            return


@contextmanager
def running_server(workflow, port=0, *, background=True, handler=Handler):
    with WebhookServer(port, workflow, handler) as server:
        stopping = threading.Event()
        worker = threading.Thread(target=work, args=(server, stopping))
        http = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        http.start()
        if background:
            server.work_available.set()
            worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            http.join()
            if background:
                stopping.set()
                server.work_available.set()
                worker.join()
