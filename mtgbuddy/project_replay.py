"""Replay RJ's agreed B pilot conversation with synthetic transcripts and a mock model."""
from .dry_run import BINDING, ZOOM_URL, chat_event, check, recall_event, submit, workflow_for
from .webhooks import running_server


_TOPIC = "首批灰度时间"
_TASK = "提交支付验收结果"
_STAFFING = "补齐发布值班安排"
_FIRST = "12 月 11 日（周五）10:00"
_SECOND = "12 月 15 日（周二）10:00"
_PLAN = f"首批灰度定在 {_FIRST}，开放 10% 流量，前提是支付验收通过。"
_ASSIGN = "小林负责在 12 月 10 日 18:00 前提交支付验收结果。"
_PRODUCT = f"产品侧仍按 {_FIRST} 准备。"
_RELEASE = f"周五窗口没保留，发布侧排在 {_SECOND}，还没和产品确认。"
_ROSTER = "这次发布的值班名单我来补。"
_RISK = "我担心周五晚的值班覆盖不够，发布组有人建议改到下周二。"
_REFUND = "小林说第一轮已跑完，退款用例还没验。"
_CONFIRM = f"我刚和陈晨、周宁确认，首批灰度改为 {_SECOND}。比例仍是 10%，仍须支付验收通过。小林的验收截止时间照旧。"

SAMPLE_MEETINGS = {
    "样例会议一": ("2026-12-07T10:00:00+08:00", "2026-12-07T10:16:00+08:00", [
        ("陈晨 · 产品负责人", "背景：灰度方案会", 0),
        ("陈晨 · 产品负责人", "决定：" + _PLAN, 720_000),
        ("陈晨 · 产品负责人",
         "行动：" + _ASSIGN + "｜负责人=小林｜截止=12 月 10 日 18:00｜状态=待执行", 840_000),
    ]),
    "样例会议二": ("2026-12-09T14:00:00+08:00", "2026-12-09T14:20:00+08:00", [
        ("陈晨 · 产品负责人", "背景：发布准备会", 0),
        ("陈晨 · 产品负责人", "待确认：" + _PRODUCT, 480_000),
        ("周宁 · 发布负责人", "待确认：" + _RELEASE, 960_000),
        ("周宁 · 发布负责人", "行动：" + _ROSTER + "｜负责人=周宁｜状态=待执行", 1_080_000),
    ]),
}


class FixtureProjectModel:
    """Substitute for Codex interpretation. Production rules consume these same fields."""

    model = "fixture-project-statements"
    cost = 0

    def interpret_project(self, evidence, topics, *, attempt=None):
        items = []
        for ref, origin in evidence.items():
            for quote, kind, topic, text, value, owner, due, status in (
                (_PLAN, "decision", _TOPIC, _PLAN, _FIRST, None, None, None),
                (_ASSIGN, "task", _TASK, _TASK, None, "小林", "12 月 10 日 18:00", "待执行"),
                (_PRODUCT, "position", _TOPIC, _PRODUCT, _FIRST, None, None, None),
                (_RELEASE, "position", _TOPIC, _RELEASE, _SECOND, None, None, None),
                (_ROSTER, "task", _STAFFING, _STAFFING, None, "周宁", None, "待执行"),
                ("我担心周五晚的值班覆盖不够", "risk", "周五值班覆盖", "RJ 担心周五晚值班覆盖不足。", None, None, None, None),
                ("发布组有人建议改到下周二", "proposal", _TOPIC, "有建议改到下周二，尚未确认。", None, None, None, None),
                (_REFUND, "task_update", _TASK, "第一轮已完成，退款用例待验证。", None, None, None, "进行中"),
                (_CONFIRM, "confirmation", _TOPIC,
                 f"首批灰度改为 {_SECOND}，开放 10% 流量，须先通过支付验收。", _SECOND, None, None, None),
            ):
                if quote in origin["text"]:
                    items.append({"kind": kind, "topic": topic, "text": text, "source": ref, "quote": quote,
                                  "value": value, "owner": owner, "due": due, "status": status})
        return items


def _workflow(path):
    return workflow_for(path, projects=True, automatic_notes=True, tracking_model=FixtureProjectModel())


def sample_events(bot, sample):
    started_at, ended_at, utterances = SAMPLE_MEETINGS[sample]
    recording = f"{bot}-recording"
    return (
        recall_event(f"{bot}-admitted", bot, "admitted"),
        recall_event(recording, bot, "recording_allowed", recording_id=recording),
        recall_event(f"{bot}-ended", bot, "call_ended", reason="host_ended", ended_at=ended_at),
        recall_event(
            f"{bot}-transcript", bot, "transcript_ready", recording_id=recording,
            transcript_id=f"{bot}-transcript", recording_started_at=started_at,
            segments=[{"id": f"S{i + 1}", "speaker": speaker, "text": text, "start_ms": offset}
                      for i, (speaker, text, offset) in enumerate(utterances)],
        ),
    )


def _close_meeting(port, workflow, sample):
    bot = workflow.services.receipts("dispatch")[-1]["bot_id"]
    for event in sample_events(bot, sample):
        submit(port, "recall", event)
    workflow.drain()


def replay_project(path):
    workflow = _workflow(path)
    script = []

    def replies(sent_before, user_text=None):
        if user_text:
            script.append({"speaker": "你", "text": user_text})
        messages = workflow.services.receipts("send")[sent_before:]
        check(all(message["chat"] == BINDING.chat for message in messages), "reply left the bound simulated private chat")
        script.extend({"speaker": "Aparecium", "text": m["text"]} for m in messages)
        return "\n\n".join(m["text"] for m in messages)

    def chat(port, event_id, text, at=None):
        sent_before = len(workflow.services.receipts("send"))
        extra = {"occurred_at": at} if at else {}
        submit(port, "seatalk", chat_event(event_id, text, **extra))
        workflow.drain()
        return replies(sent_before, text)

    def close(port, sample):
        sent_before = len(workflow.services.receipts("send"))
        _close_meeting(port, workflow, sample)
        return replies(sent_before)

    with running_server(workflow, background=False) as port:
        chat(port, "existing-project", "新建项目 Orion 结算优化")
        prompt = chat(port, "first-invite", ZOOM_URL)
        check("1. Orion 结算优化" in prompt and "接下来发的都归" in prompt, "missing numbered project chooser or intake hint")
        check(not workflow.services.receipts("dispatch"), "an unscoped invitation dispatched early")
        chat(port, "first-project", "新建「Atlas 支付灰度」，这场归它。")
        check(len(workflow.services.receipts("dispatch")) == 1, "the original first invitation did not dispatch")
        close(port, "样例会议一")
        chat(port, "begin-intake", "接下来发的都归 Atlas")
        chat(port, "rj-risk", _RISK, "2026-12-08T10:02:00+08:00")
        chat(port, "rj-refund", _REFUND, "2026-12-08T10:08:00+08:00")
        submit(port, "seatalk", chat_event("rj-refund", _REFUND, occurred_at="2026-12-08T10:08:00+08:00"),
               expected="duplicate")
        proposal = chat(port, "before-conflict", "Atlas 最新进展？")
        check("已确认" in proposal and _FIRST in proposal and "备选建议" in proposal, "a proposal displaced the current plan")
        chat(port, "second-invite", f"帮我代听这场发布准备会，会后放进 Atlas。 {ZOOM_URL}")
        check(len(workflow.services.receipts("dispatch")) == 2, "the explicitly scoped second invitation did not dispatch")
        notice = close(port, "样例会议二")
        check("出现不同口径" in notice and "项目归档" not in notice,
              "the single meeting result should include a conflict alert without an archive digest")
        chat(port, "stop-intake", "结束录入")
        prompt = chat(port, "unscoped-question", "到底什么时候上线？")
        check("1. Atlas 支付灰度" in prompt and "2. Orion 结算优化" in prompt, "wrong project options")

    # Reopen the database while the user's displayed list awaits a response.
    workflow = _workflow(path)
    with running_server(workflow, background=False) as port:
        conflict = chat(port, "pick-project-number", "1")
        required = ("待确认", "12 月 9 日 14:08", "12 月 9 日 14:16", "陈晨", "周宁", _PRODUCT, _RELEASE,
                    "此前确认的安排", "前提是支付验收通过")
        check(all(value in conflict for value in required), "incomplete conflict provenance")
        check("已确认" not in conflict, "conflicting timeline reported as confirmed")
        chat(port, "rj-confirm", "记到 Atlas。" + _CONFIRM, "2026-12-09T16:40:00+08:00")
        final = chat(port, "progress-and-tasks", "Atlas 最新进展，还有哪些待办？")
        required = ("已确认", _SECOND, "开放 10%", "通过支付验收", "12 月 9 日 16:40", _CONFIRM,
                    _TASK, "小林", "12 月 10 日 18:00", _ASSIGN, _REFUND, _STAFFING, "周宁", "截止时间待确认", _ROSTER)
        check(all(value in final for value in required), "missing confirmed decision, action or literal evidence")
        check(_FIRST not in final and "2 场会议、3 条私聊备注" in final, "history mixed into current decision or duplicated")
        original = chat(port, "read-source", "Atlas 查看原文 退款用例")
        check("｜原文" in original and _REFUND in original and "12 月 8 日 10:08" in original,
              "task quote could not be retrieved")
        history = chat(port, "read-history", "Atlas 查看原文 周五")
        check(_PLAN in history and _RELEASE in history, "superseded evidence did not remain retrievable")
        previous = chat(port, "ask-previous-plan", "Atlas 之前的安排是什么")
        check("｜历史安排" in previous and _PLAN in previous and _SECOND not in previous,
              "a natural-language question about the previous plan did not return the historical decision")
        empty = chat(port, "check-other-project", "Orion 最新进展？")
        check("没有可核对的项目进展" in empty and "支付验收" not in empty, "other project saw Atlas evidence")

    with workflow.store.connect() as db:
        count, distinct = db.execute("SELECT COUNT(*), COUNT(DISTINCT bot_id) FROM meetings").fetchone()
        check((count, distinct) == (2, 2), "two meeting instances were not persisted")
        check(db.execute("SELECT COUNT(*) FROM project_sources WHERE state='indexed'").fetchone()[0] == 5,
              "expected two archived meetings and three notes")
    return script
