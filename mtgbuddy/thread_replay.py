"""Replay signed SeaTalk callbacks against the real pilot with offline transports."""
from http.client import HTTPConnection
from urllib.parse import parse_qs, urlsplit

from .project_pilot import ProjectPilot
from .seatalk import CALLBACK_PATH, THREAD_PATH, SeaTalkClient, SeaTalkConfig, SeaTalkHandler, SeaTalkSmoke
from .skills.project_progress.threads import MENTION, REMOVED, REPLY
from .storage import encode
from .webhooks import running_server


OWNER = "fixture-rj"
ROOT = "atlas-thread"
GROUP = "fixture-project-group"
ROOT_LINK = "https://link.seatalk.io/message/open?message_id=" + ROOT
START = 1_797_031_200


def message(mid, body, sent, *, thread=ROOT, employee=OWNER, edited=0):
    return {
        "message_id": mid, "thread_id": thread, "quoted_message_id": "",
        "sender": {"employee_code": employee, "seatalk_id": employee, "sender_type": 1},
        "message_sent_time": sent, "tag": "text", "text": {"plain_text": body, "last_edited_time": edited},
    }


class ThreadReplay:
    def __init__(self, root, *, thread_read=True):
        self.root = root
        self.config = SeaTalkConfig("fixture-app", "", "fixture-secret", "fixture-signature")
        self.transcript = []
        self.outgoing = []
        self.pages = {}
        self.reads = []
        self.now = START
        self.count = 0
        self.thread_read = thread_read
        self.client = SeaTalkClient(self.config, self.post, file_transport=self.get)
        self.inbox = root / "intake" / "workflow.sqlite3"
        self.pilot = self.restart(bind_owner=True)

    def restart(self, *, bind_owner=False):
        if bind_owner:
            smoke = SeaTalkSmoke(self.inbox, self.config, client=self.client)
            with smoke.store.connect(write=True) as db:
                db.execute("INSERT INTO seatalk_owner(app_id,employee_code) VALUES (?, ?)", (self.config.app_id, OWNER))
        self.pilot = ProjectPilot(self.inbox, self.root / "project", self.config, "not-a-real-codex",
                                  client=self.client, thread_link=ROOT_LINK, thread_read=self.thread_read)
        self.pilot.thread_sync.clock = lambda: self.now
        return self.pilot

    def post(self, path, payload, token=""):
        if path == "/auth/app_access_token" and payload["app_id"] == self.config.app_id:
            return 200, {"code": 0, "app_access_token": "fixture-token", "expire": 3600}
        if path != "/messaging/v2/single_chat" or payload["employee_code"] != OWNER or token != "fixture-token":
            raise AssertionError("unexpected SeaTalk request")
        msg = payload["message"]
        if msg["tag"] == "interactive_message":
            text = "\n\n".join(
                element[element["element_type"]]["text"] for element in msg["interactive_message"]["elements"]
            )
        else:
            text = msg["text"]["content"]
        self.outgoing.append(text)
        self.transcript.append(("Aparecium", text))
        return 200, {"code": 0}

    def get(self, path, token, limit):
        url = urlsplit(path)
        params = parse_qs(url.query)
        cursor = params.pop("cursor", [None])[0]
        if (url.path, params, token) != (
            THREAD_PATH, {"group_id": [GROUP], "thread_id": [ROOT], "page_size": ["50"]}, "fixture-token",
        ):
            raise AssertionError("read outside the bound thread")
        self.reads.append(cursor)
        status, body = self.pages[cursor]
        return status, encode(body).encode()

    def submit(self, port, kind, payload, *, signature=None, event_id=None, expected=200):
        self.count += 1
        raw = encode({
            "event_id": event_id or f"fixture-event-{self.count}", "app_id": self.config.app_id,
            "timestamp": self.now, "event_type": kind, "event": payload,
        }).encode()
        connection = HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            connection.request("POST", CALLBACK_PATH, raw, {
                "Signature": self.config.callback_signature(raw) if signature is None else signature,
            })
            response = connection.getresponse()
            response.read()
            assert response.status == expected, response.status
        finally:
            connection.close()
        while self.pilot.step():
            pass

    def chat(self, port, content, *, employee=OWNER):
        self.transcript.append(("RJ · 私聊", content))
        self.submit(port, "message_from_bot_subscriber", {
            "employee_code": employee, "message": {"tag": "text", "text": {"content": content}},
        })
        return self.outgoing[-1]

    def event(self, port, msg, *, kind=REPLY, group=GROUP, **kwargs):
        self.submit(port, kind, {"group_id": group, "message": msg}, **kwargs)

    def count_sources(self):
        with self.pilot.workflow_store.connect() as db:
            return db.execute("SELECT COUNT(*) FROM project_sources").fetchone()[0]


def replay_threads(root):
    run = ThreadReplay(root)
    with running_server(run.pilot, background=False, handler=SeaTalkHandler) as port:
        assert "同步指定 SeaTalk 线程" in run.chat(port, "/help")
        run.chat(port, "新建项目 Atlas")
        run.chat(port, "新建项目 Orion")
        assert "与本次获准同步的线程不同" in run.chat(port, "绑定 " + ROOT_LINK.replace(ROOT, "orion-thread"))
        assert "1. Atlas" in run.chat(port, "绑定+" + ROOT_LINK)
        assert "已登记 SeaTalk 线程" in run.chat(port, "1")
        handshake = "@ Aparecium  绑定"
        run.event(port, message("outside-proof", handshake, START, thread="orion-thread"), kind=MENTION)
        run.event(port, message("other-proof", handshake, START, employee="fixture-other"), kind=MENTION)
        run.event(port, message("unsigned-proof", handshake, START), kind=MENTION, signature="", expected=401)
        assert "已登记 SeaTalk 线程" in run.chat(port, "线程状态")
        run.now += 30
        first = message("atlas-first", "灰度验收已覆盖退款路径，回滚演练待完成。", START + 10)
        second = message("atlas-second", "灰度发布时间等发布负责人确认。", START + 20)
        run.event(port, message("restricted-a", "异线程样例正文。", START + 11, thread="orion-thread"))
        run.event(port, second)
        assert "已绑定「Atlas」" in run.outgoing[-1]
        assert "当前线程已归入「Atlas」" in run.chat(port, "Orion：绑定线程")
        run.event(port, message("restricted-b", "异群样例正文。", START + 12), group="other-group")
        proof = message("binding-reply", handshake, START + 20)
        run.event(port, proof, kind=MENTION)
        run.event(port, proof)
        run.event(port, first, event_id="duplicate-event")
        run.event(port, first, event_id="duplicate-event")
        run.event(port, first)
        run.event(port, message("stale-reply", "更早的正文。", START - 1))
        assert run.count_sources() == 2
    with running_server(run.restart(), background=False, handler=SeaTalkHandler) as port:
        answer = run.chat(port, "Atlas：查看原文 灰度")
        assert "北京时间" in answer and " · RJ · SeaTalk 线程" in answer and "原消息" in answer
        assert answer.index("灰度发布时间") < answer.index("灰度验收")
        assert "message%5Fid=atlas-first" in answer and "message%5Fid=atlas-second" in answer
        assert "未找到" in run.chat(port, "Orion：查看原文 灰度")
        assert "未找到" in run.chat(port, "Atlas：查看原文 异线程样例")
        run.pages = {
            None: (200, {"code": 0, "next_cursor": "next+page", "thread_messages": [
                message("atlas-first", "灰度验收已覆盖退款路径，回滚演练已完成。", START + 10, edited=START + 30),
                message("read-other", "测试越界内容", START + 25, thread="orion-thread"),
            ]}),
            "next+page": (200, {"code": 0, "next_cursor": "", "thread_messages": [
                message("missed", "灰度新增监控指标已经登记。", START + 25, employee="fixture-colleague"),
                message("before", "绑定前的内容。", START - 1), proof,
            ]}),
        }
        assert "归档 2 条" in run.chat(port, "补同步线程")
        assert run.reads == [None, "next+page"]
        run.event(port, first)
        assert run.count_sources() == 4
        answer = run.chat(port, "Atlas：查看原文 回滚演练")
        assert "回滚演练已完成" in answer and "待完成" not in answer
        assert "回滚演练待完成" in run.chat(port, "Atlas：查看历史原文 回滚演练")
        assert "未找到" in run.chat(port, "Atlas：查看原文 测试越界内容")
        assert "已暂停" in run.chat(port, "暂停线程同步")
        run.now += 20
        run.event(port, message("paused", "暂停期间的消息。", run.now))
        assert run.count_sources() == 4
        assert "仍可查询" in run.chat(port, "线程状态")
        assert "已继续" in run.chat(port, "继续线程同步")
        run.event(port, message("paused", "暂停期间的消息。", run.now))
        run.now += 2
        run.event(port, message("resumed", "值班联系人已登记。", run.now))
        assert "值班联系人已登记" in run.chat(port, "Atlas：查看原文 值班")
        run.submit(port, REMOVED, {"group_id": "other-group"})
        assert "正在同步" in run.chat(port, "线程状态")
        run.submit(port, REMOVED, {"group_id": GROUP})
        assert "已停止同步" in run.outgoing[-1]
        assert "未找到" in run.chat(port, "Atlas：查看原文 灰度")
        assert run.count_sources() == 5
        with run.pilot.workflow_store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM project_unavailable_files").fetchone()[0] == 4
            stored = " ".join(row["evidence"] for row in db.execute("SELECT evidence FROM project_sources"))
            assert not any(item in stored for item in (handshake, "越界", "暂停期间", "异群", "异线程", "绑定前"))
        run.now += 5
        first_mention = message("group-first", handshake, run.now)
        run.transcript.append(("RJ · 指定线程", handshake))
        run.event(port, first_mention, kind=MENTION)
        assert "请为这个 SeaTalk 线程选择归属项目" in run.outgoing[-1]
        run.event(port, message("before-pick", "项目选择前的回复。", run.now))
        assert run.count_sources() == 5
        assert "已绑定「Orion」" in run.chat(port, "Orion")
        run.now += 5
        run.event(port, message("orion-after", "二期验收材料已收到。", run.now))
        assert "二期验收材料已收到" in run.chat(port, "Orion：查看原文 二期")
        assert "未找到" in run.chat(port, "Atlas：查看原文 二期")
    return run.transcript
