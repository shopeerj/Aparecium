import http.client
import json
from pathlib import Path

from .meeting import Binding, MeetingWorkflow
from .simulated import SimulatedServices
from .skills.project_progress.research import ProjectResearch
from .skills.project_progress.tracker import ProjectTracker
from .skills.project_progress.workspace import WorkspaceImport
from .storage import Store, encode
from .webhooks import running_server, signature


ZOOM_URL = "https://zoom.us/j/10000000000"
BINDING = Binding("rj-fixture", "rj-private-fixture", frozenset({ZOOM_URL}))


def workflow_for(path: Path, *, lost_receipts=(), automatic_notes=False, projects=False,
                 material_reader=None, project_model=None, tracking_model=None, workspace_reader=None, intent_model=None):
    path.mkdir(parents=True, exist_ok=True)
    store = Store(path / "workflow.sqlite3", automatic_notes=automatic_notes)
    research = ProjectResearch(store, material_reader, project_model) if material_reader and project_model else None
    tracker = ProjectTracker(store, tracking_model) if tracking_model is not None else None
    workspace = WorkspaceImport(workspace_reader, tracker) if workspace_reader else None
    return MeetingWorkflow(
        store,
        SimulatedServices(path / "provider.sqlite3", lose_receipt_for=lost_receipts),
        BINDING, projects=projects, project_research=research, project_tracker=tracker, workspace_import=workspace,
        intent_model=intent_model,
    )


def chat_event(event_id, text, **overrides):
    return {
        "id": event_id, "sender": BINDING.sender, "chat": BINDING.chat, "chat_type": "private",
        "text": text, **overrides,
    }


def recall_event(event_id, bot_id, kind, **extra):
    return {"id": event_id, "bot_id": bot_id, "type": kind, **extra}


def transcript_event(bot_id, recording, *, unclear=False, topic="Atlas 流量方案复盘"):
    texts = [
        f"背景：{topic}",
        "决定：[修订样例]本周保留现有流量配置",
        "备选：下周评估 A 方案",
        "备选：保留 B 方案兜底",
        "待确认：增长组和数据组需统一统计窗口｜相关方=增长组和数据组",
        "行动：复核流量对照表｜负责人=小林｜截止=周四｜依赖=数据组更新口径｜状态=已认领",
        "记录：样例联系地址 fixture@example.invalid",
    ]
    if unclear:
        texts.append("记录：关键数字 [听不清]")
    return recall_event(
        f"{bot_id}-{recording}-transcript", bot_id, "transcript_ready", recording_id=recording,
        transcript_id=f"transcript-{recording}",
        segments=[
            {"id": f"S{index}", "speaker": "试点参会人", "text": text, "start_ms": index * 1000}
            for index, text in enumerate(texts, 1)
        ],
    )


def post(port, source, event, *, signed=True):
    body = encode(event).encode()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("POST", f"/webhooks/{source}", body, {
            "Content-Type": "application/json",
            "X-Mtgbuddy-Signature": signature(source, body) if signed else "invalid",
        })
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def submit(port, source, event, *, expected="accepted"):
    result = post(port, source, event)
    if result != (202, {"status": expected}):
        raise RuntimeError(f"unexpected mock webhook receipt: {result}")


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def replay(path: Path):
    workflow = workflow_for(path, lost_receipts=("dispatch:1",))
    request = chat_event("dispatch-first", ZOOM_URL)
    with running_server(workflow, background=False) as port:
        submit(port, "seatalk", request)
        submit(port, "seatalk", request, expected="duplicate")
        workflow.drain()
        dispatches = workflow.services.receipts("dispatch")
        check(len(dispatches) == 1, "expected a single dispatch after retry")
        bot = dispatches[0]["bot_id"]
        transcript = transcript_event(bot, "recording-1")
        # Deliver the final transcript before the admission and end events.
        submit(port, "recall", transcript)
        submit(port, "recall", recall_event(
            "record-permission", bot, "recording_allowed", recording_id="recording-1",
        ))
        submit(port, "recall", recall_event("admission", bot, "admitted"))
        workflow.drain()
        check(len(workflow.services.receipts("send")) == 1, "notes sent before the meeting ended")
        submit(port, "recall", recall_event("host-end", bot, "call_ended", reason="host_ended",
                                            ended_at="2026-12-09T09:34:55Z"))
        submit(port, "seatalk", chat_event("status-before-grant", "会议状态"))
        workflow.drain()
        check(
            "等待授权" in workflow.services.receipts("send")[-1]["text"],
            "expected the per-meeting authorization gate",
        )
        submit(port, "seatalk", chat_event("allow-first", "授权纪要"))
        while True:
            with workflow.store.connect() as db:
                saved = db.execute("SELECT notes FROM meetings WHERE id=1").fetchone()[0]
            if saved:
                break
            check(workflow.step(), "expected saved notes and pending delivery")

    # Reopen persisted state before delivery and reconcile a simulated lost delivery receipt.
    workflow = workflow_for(path, lost_receipts=("notes:1:1",))
    with running_server(workflow, background=False) as port:
        submit(port, "recall", transcript, expected="duplicate")
        workflow.drain()
        submit(port, "seatalk", chat_event("read-first", "查看纪要"))
        workflow.drain()
        submit(port, "seatalk", chat_event("dispatch-second", ZOOM_URL))
        workflow.drain()
        bot = workflow.services.receipts("dispatch")[-1]["bot_id"]
        for event in (
            recall_event("admission-second", bot, "admitted"),
            recall_event("record-second", bot, "recording_allowed", recording_id="recording-2"),
            recall_event("host-end-second", bot, "call_ended", reason="host_ended"),
            transcript_event(bot, "recording-2", unclear=True, topic="Atlas 第二轮实会复盘"),
        ):
            submit(port, "recall", event)
        submit(port, "seatalk", chat_event("allow-second", "授权纪要"))
        workflow.drain()

    sent = workflow.services.receipts("send")
    note_messages = [message for message in sent if message.get("note_page")]
    check([message["operation"] for message in note_messages] == ["notes:1:1", "notes:2:1"],
          "expected one delivery per meeting")
    check(all(message["chat"] == BINDING.chat for message in sent), "incorrect delivery chat")
    check("Atlas 第二轮实会复盘" in note_messages[1]["text"], "second meeting evidence did not appear")
    with workflow.store.connect() as db:
        rows = db.execute("SELECT id, quality, closed FROM meetings ORDER BY id").fetchall()
        check([tuple(row) for row in rows] == [(1, "reviewed", 1), (2, "needs_review", 1)],
              "unexpected meeting outcomes")
        calls, total = db.execute("SELECT COUNT(model), SUM(cost) FROM trace").fetchone()
    return sent, calls, total
