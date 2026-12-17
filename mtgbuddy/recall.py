"""Tokyo Recall adapter for private team meetings and single-session tests."""
import json
import math
import os
import re
import ssl
import stat
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPSConnection, HTTPException
from secrets import token_urlsafe
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from .storage import encode


HOST = "ap-northeast-1.recall.ai"
CAPTURE_SECONDS = 600
PROCESSING_SECONDS = 900
HOST_APPROVAL_WAITING_ROOM_SECONDS = 60
TEAM_WAIT_SECONDS = 600
DEFAULT_BOT_NAME = "Aparecium · Meeting notes"
HOST_APPROVAL_WAIT_SECONDS = 45
MAX_HOST_APPROVAL_WAIT_SECONDS = 120
HOST_APPROVAL_CAPTURE_SECONDS = 60
S3_HOST = re.compile(r"(?:[a-z0-9.-]+\.)?s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com")
ZOOM_HOST = re.compile(r"(?:[a-z0-9-]{1,63}\.)*zoom\.us(?::443)?", re.ASCII | re.IGNORECASE)
PERSONAL_ROOM = re.compile(r"/my/[a-zA-Z][a-zA-Z0-9.]{4,39}/?")
EMBEDDED_PASSWORD = re.compile(r"pwd=[A-Za-z0-9._~%+=/-]+")


class RecallError(Exception):
    def __init__(self, reason: str, *, transient=False):
        super().__init__(reason)
        self.transient = transient


@dataclass(frozen=True)
class RecallApproval:
    id: str
    url: str
    until: datetime
    employee_code: str = ""

    def allows(self, url):
        return url == self.url and datetime.now(timezone.utc) < self.until


def load_recall_profile(path):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 8192:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        identifier = data["approval_id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", identifier):
            raise ValueError
        until = datetime.fromisoformat(data["dispatch_before"].replace("Z", "+00:00"))
        if until.utcoffset() is None:
            raise ValueError
        employee_code = data.get("employee_code", "")
        if "employee_code" in data and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", employee_code):
            raise ValueError
        link = zoom_invitation(data["zoom_url"])
        client = RecallClient(data["api_key"], recording_limit_seconds=data.get("recording_limit_seconds"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise ValueError("请提供本人可读的 Recall 授权配置，包含有效的单场派会批准与凭据。") from None
    return RecallApproval(identifier, resolve_zoom_invitation(link), until, employee_code), client


def zoom_invitation(value: str, *, numeric_only=False) -> str:
    """Validate a user-supplied invite without fetching the room or following links."""
    if not isinstance(value, str) or len(value) > 1024 or re.search(r"[\s\x00-\x1f\x7f\\#]", value):
        raise ValueError("请检查 Zoom 参会链接。")
    try:
        url = urlsplit(value)
    except ValueError:
        raise ValueError("请检查 Zoom 参会链接。") from None
    if url.scheme == "https" and ZOOM_HOST.fullmatch(url.netloc) and len(url.hostname) <= 253:
        if re.fullmatch(r"/j/[0-9]{9,11}", url.path):
            return value
        if not numeric_only and PERSONAL_ROOM.fullmatch(url.path):
            if not url.query or EMBEDDED_PASSWORD.fullmatch(url.query):
                return value
    raise ValueError("请发 Zoom 会议邀请或个人会议室链接。")


def zoom_url(value: str) -> str:
    """Only numeric meeting URLs may reach Recall and Zoom recording callbacks."""
    return zoom_invitation(value, numeric_only=True)


def is_personal_room(value: str) -> bool:
    if "/my/" not in value:
        return False
    try:
        return urlsplit(zoom_invitation(value)).path.startswith("/my/")
    except ValueError:
        return False


class RoomUnavailable(ValueError):
    """An alias could not be read. Invalid or contradictory destinations never use this path."""


def _room_location(source):
    deadline = time.monotonic() + 4
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        connection = HTTPSConnection(source.hostname, timeout=min(2.5, remaining))
        try:
            # No credentials or cookies. Retry only the read, never a dispatch.
            connection.request("GET", source.path.rstrip("/"), headers={"Accept": "text/html"})
            response = connection.getresponse()
            location = response.getheader("Location")
            if response.status == 429 or response.status >= 500:
                if not attempt and response.status in (502, 503, 504):
                    continue
                raise RoomUnavailable("Zoom 暂时无法响应，请稍后重试，或发「会议号：数字」。有密码请发含密码的完整参会链接。")
            if response.status not in (301, 302, 303, 307, 308) or not location:
                raise ValueError("Zoom 未返回会议号。请改发会议邀请中的完整参会链接，或发「会议号：数字」。")
            return location
        except ssl.SSLError:
            raise ValueError("无法验证 Zoom 安全连接。请改发会议邀请中的完整参会链接。") from None
        except (OSError, HTTPException):
            continue
        finally:
            connection.close()
    raise RoomUnavailable("暂时无法核对 Zoom 个人会议室。请稍后重试，或发「会议号：数字」。有密码请发含密码的完整参会链接。")


def resolve_zoom_invitation(value: str) -> str:
    source = urlsplit(zoom_invitation(value))
    if not PERSONAL_ROOM.fullmatch(source.path):
        return value
    location = _room_location(source)
    # Do not navigate to the destination. Accept only a direct Zoom join URL.
    try:
        target = urlsplit(zoom_url(urljoin(value, location)))
        query = source.query
        for parameter in target.query.split("&"):
            if not parameter or parameter.startswith(("_x_zm_rtaid=", "_x_zm_rhtaid=")):
                continue
            if not EMBEDDED_PASSWORD.fullmatch(parameter) or (query and parameter != query):
                raise ValueError
            query = parameter
        return zoom_url(target._replace(query=query).geturl())
    except ValueError:
        raise ValueError("无法核对个人会议室的参会链接。请改发 Zoom 邀请中的完整链接。") from None


def provider_id(value) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise RecallError("invalid_provider_id") from None


def request_json(host, method, path, body, headers, limit):
    connection = HTTPSConnection(host, timeout=8)
    try:
        connection.request(method, path, None if body is None else encode(body).encode(), headers)
        response = connection.getresponse()
        status = response.status
        if not 200 <= status < 300:
            raise RecallError(f"http_{status}", transient=status in (408, 429) or status >= 500)
        raw = response.read(limit + 1)
        if len(raw) > limit:
            raise RecallError("response_size_limit")
        return json.loads(raw) if raw else None
    except (OSError, HTTPException) as error:
        raise RecallError("transport_error", transient=True) from error
    except (ValueError, RecursionError):
        raise RecallError("invalid_provider_json") from None
    finally:
        connection.close()


class RecallClient:
    def __init__(self, key: str, transport=request_json, *, recording_limit_seconds=None,
                 approval_wait_seconds=HOST_APPROVAL_WAIT_SECONDS):
        if not isinstance(key, str) or not key or any(char.isspace() for char in key):
            raise ValueError("invalid Recall API key")
        if recording_limit_seconds is not None and (
            type(recording_limit_seconds) is not int or recording_limit_seconds < 1
        ):
            raise ValueError("recording limit must be a positive number of seconds")
        if not 1 <= approval_wait_seconds <= MAX_HOST_APPROVAL_WAIT_SECONDS:
            raise ValueError(f"approval wait must be between 1 and {MAX_HOST_APPROVAL_WAIT_SECONDS} seconds")
        self.key = key
        self.transport = transport
        self.recording_limit_seconds = recording_limit_seconds
        self.approval_wait_seconds = approval_wait_seconds

    def _api(self, method, path, data=None):
        return self.transport(HOST, method, "/api/v1/bot/" + path, data, {
            "Authorization": f"Token {self.key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }, 1_000_000)

    def create(self, url, *, join_token_url=None, host_approval=False, shop_agent_recording=False,
               credit_limit_seconds=None, bot_name=None):
        if sum((host_approval, shop_agent_recording, join_token_url is not None)) > 1:
            raise ValueError("only one Zoom recording mode is allowed")
        bounded = host_approval or shop_agent_recording
        recording_config = None if host_approval else self._recording_config()
        if shop_agent_recording:
            del recording_config["start_recording_on"]
        payload = {
            "meeting_url": zoom_url(url),
            "bot_name": bot_name or DEFAULT_BOT_NAME,
            "automatic_leave": {
                "waiting_room_timeout": HOST_APPROVAL_WAITING_ROOM_SECONDS if bounded else 120,
                "in_call_not_recording_timeout": self.approval_wait_seconds if bounded else 120,
                "recording_permission_denied_timeout": self.approval_wait_seconds if bounded else 10,
            },
            "breakout_room": {"mode": "join_main_room"},
            "recording_config": recording_config,
        }
        if self.recording_limit_seconds is not None:
            payload["automatic_leave"]["in_call_recording_timeout"] = self.recording_limit_seconds
        if credit_limit_seconds is not None:
            if type(credit_limit_seconds) is not int or credit_limit_seconds <= 0:
                raise ValueError("invalid team recording limit")
            payload["automatic_leave"]["in_call_recording_timeout"] = min(
                credit_limit_seconds, self.recording_limit_seconds or credit_limit_seconds)
            payload["automatic_leave"]["waiting_room_timeout"] = TEAM_WAIT_SECONDS
            payload["automatic_leave"]["noone_joined_timeout"] = HOST_APPROVAL_WAITING_ROOM_SECONDS
        if join_token_url is not None:
            payload["zoom"] = {"join_token_url": join_token_url}
        result = self._api("POST", "", payload)
        return provider_id(result.get("id") if isinstance(result, dict) else None)

    @staticmethod
    def _recording_config():
        return {
            "start_recording_on": "call_join",
            "retention": {"type": "timed", "hours": 24},
            "video_mixed_mp4": None,
            "participant_events": None,
            "meeting_metadata": None,
            "transcript": {"provider": {
                "recallai_streaming": {"mode": "prioritize_accuracy", "language_code": "auto"}
            }},
        }

    def request_recording_permission(self, bot_id):
        self._api("POST", f"{provider_id(bot_id)}/request_recording_permission/")

    def start_recording(self, bot_id):
        self._api("POST", f"{provider_id(bot_id)}/start_recording/", self._recording_config())

    def check(self):
        # Deliberately match no existing bots when checking authentication.
        result = self._api("GET", f"?metadata__mtgbuddy_probe={token_urlsafe(18)}")
        if not isinstance(result, dict) or result.get("results") != []:
            raise RecallError("unexpected_preflight_response")

    def retrieve(self, bot_id):
        result = self._api("GET", f"{provider_id(bot_id)}/")
        if not isinstance(result, dict) or provider_id(result.get("id")) != bot_id:
            raise RecallError("different_provider_bot")
        return result

    def leave(self, bot_id):
        self._api("POST", f"{provider_id(bot_id)}/leave_call/")

    def transcript(self, link):
        try:
            url = urlsplit(link)
            valid = (
                url.scheme == "https" and url.hostname is not None
                and S3_HOST.fullmatch(url.hostname) and url.port in (443, None)
                and url.username is None and url.password is None and not url.fragment
                and url.path.startswith("/") and url.query
            )
        except (TypeError, ValueError):
            valid = False
        if not valid:
            raise RecallError("invalid_transcript_url")
        return self.transport(url.hostname, "GET", f"{url.path}?{url.query}", None,
                              {"Accept": "application/json"}, 8_000_000)


def end_reason(sub_code):
    return {
        "call_ended_by_host": "host_ended",
        "bot_kicked_from_call": "removed",
        "bot_left_call": "user_left",
        "bot_received_leave_call": "user_left",
        "timeout_exceeded_in_call_recording": "recording_limit_reached",
    }.get(sub_code, "ended_unknown")


def elapsed_seconds(start, end):
    try:
        started = datetime.fromisoformat(start.replace("Z", "+00:00"))
        completed = datetime.fromisoformat(end.replace("Z", "+00:00"))
        return max(0, round((completed - started).total_seconds()))
    except (AttributeError, TypeError, ValueError):
        return None


def bot_seconds(changes):
    if any(change.get("code") == "fatal" for change in changes):
        return 0
    timestamps = {
        change.get("code"): change.get("created_at") or change.get("updated_at")
        for change in changes
    }
    return elapsed_seconds(timestamps.get("joining_call"), timestamps.get("done"))


def recording_seconds(recording):
    return elapsed_seconds(recording.get("started_at"), recording.get("completed_at"))


def transcript_segments(payload):
    """Normalize the provider's word timestamps and discard participant contact fields."""
    if not isinstance(payload, list):
        raise RecallError("invalid_transcript")
    segments = []
    for utterance in payload:
        if not isinstance(utterance, dict):
            raise RecallError("invalid_transcript_utterance")
        participant = utterance.get("participant")
        words = utterance.get("words")
        if not isinstance(participant, dict) or not isinstance(words, list):
            raise RecallError("invalid_transcript_utterance")
        speaker_id = participant.get("id")
        speaker = f"发言人 {speaker_id}" if type(speaker_id) is int else "发言人未知"
        chunk = []
        start = None
        for word in words:
            if not isinstance(word, dict) or not isinstance(word.get("text"), str):
                raise RecallError("invalid_transcript_word")
            word_text = word["text"].strip()
            if not word_text:
                continue
            timestamp = word.get("start_timestamp")
            relative = timestamp.get("relative") if isinstance(timestamp, dict) else None
            if type(relative) not in (int, float) or not math.isfinite(relative) or relative < 0:
                raise RecallError("invalid_transcript_timestamp")
            if chunk and len(" ".join(chunk)) + len(word_text) >= 950:
                segments.append((speaker, start, " ".join(chunk)))
                chunk, start = [], None
            if start is None:
                start = round(relative * 1000)
            chunk.append(word_text)
        if chunk:
            segments.append((speaker, start, " ".join(chunk)))
    if not segments:
        raise RecallError("empty_final_transcript")
    segments.sort(key=lambda item: item[1])
    return [
        {"id": f"T{index:04d}", "speaker": speaker, "start_ms": start, "text": text}
        for index, (speaker, start, text) in enumerate(segments, 1)
    ]
