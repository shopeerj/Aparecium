"""Atlas fixture responses and a signed replay of Workspace import."""
import json
from urllib.parse import urlsplit

from .dry_run import ZOOM_URL, chat_event, check, submit, workflow_for
from .project_replay import FixtureProjectModel, _close_meeting
from .skills.project_progress.materials import MaterialError, WorkspaceReader
from .storage import encode
from .webhooks import running_server


DOC = "https://docs.google.com/document/d/AtlasFixtureDoc/edit"
SHEET = "https://docs.google.com/spreadsheets/d/AtlasFixtureSheet/edit#gid=4"
PDF = "https://drive.google.com/file/d/AtlasFixturePdf/view"
LINKS = {"doc": DOC, "sheet": SHEET, "pdf": PDF}
_IDS = {"AtlasFixtureDoc": "doc", "AtlasFixtureSheet": "sheet", "AtlasFixturePdf": "pdf"}
_TITLES = {"doc": "Atlas 灰度发布决定", "sheet": "Atlas 行动跟踪", "pdf": "Atlas Release Checklist.pdf"}
_MIME = {"doc": "application/vnd.google-apps.document", "sheet": "application/vnd.google-apps.spreadsheet",
         "pdf": "application/pdf"}
RELEASE = {1: "12 月 15 日（周二）10:00", 2: "12 月 16 日（周三）14:00"}
DUE = {1: "12 月 16 日 18:00", 2: "12 月 17 日 19:00"}
PDF_DUE = {1: "2026-12-18 15:00", 2: "2026-12-18 16:00"}


def release_text(version):
    return f"正式确认：首批灰度改为 {RELEASE[version]}，灰度比例 10%，前提是支付验收通过。"


def pdf_text(version):
    return f"Action: Casey to file the reconciliation report by {PDF_DUE[version]}."


def select_version(path, version):
    manifest = path / "atlas-workspace-version.json"
    temporary = manifest.with_suffix(".tmp")
    temporary.write_text(encode({"version": version}), encoding="utf-8")
    temporary.replace(manifest)


def _fixture_pdf(lines):
    """Emit the smallest normal text PDF needed to exercise pypdf page extraction."""
    font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Kids [4 0 R 6 0 R] /Count 2 >>", font]
    for page, line in enumerate(lines):
        stream = f"BT /F1 11 Tf 72 720 Td ({line}) Tj ET".encode("ascii")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {5 + 2 * page} 0 R >>".encode(),
        )
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    body = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, data in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{index} 0 obj\n".encode() + data + b"\nendobj\n"
    xref = len(body)
    body += f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode()
    body += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets[1:])
    body += f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(body)


class AtlasWorkspace:
    def __init__(self, path):
        self.manifest = path / "atlas-workspace-version.json"
        self.reader = WorkspaceReader("atlas-fixture", self.fetch, versioned=True)

    def fetch(self, host, path, token):
        url = urlsplit(path)
        parts = url.path.split("/")
        identifier_at = 4 if host == "www.googleapis.com" else 3
        source = _IDS.get(parts[identifier_at])
        if not source or token != "atlas-fixture":
            raise MaterialError("样例模式只读取 Atlas 的三个样例链接。")
        version = json.loads(self.manifest.read_text())["version"] if self.manifest.is_file() else 1
        if host == "www.googleapis.com":
            if "alt=media" in url.query and source == "pdf":
                return _fixture_pdf(["Atlas release checklist. Scope is the first rollout.", pdf_text(version)])
            return encode({"name": _TITLES[source], "mimeType": _MIME[source], "version": str(version),
                           "modifiedTime": f"2026-12-{10 + version}T10:00:00+08:00"}).encode()
        if host == "docs.googleapis.com" and source == "doc":
            check("PREVIEW_WITHOUT_SUGGESTIONS" in url.query, "Docs request included unresolved suggestions")
            paragraphs = [{"paragraph": {"elements": [{"textRun": {"content": text + "\n"}}]}} for text in (
                "适用范围：Atlas 支付灰度首批上线。", release_text(version),
            )]
            response = {"title": _TITLES[source], "tabs": [
                {"tabProperties": {"title": "发布口径", "tabId": "t.atlas"},
                 "documentTab": {"body": {"content": paragraphs}}},
            ]}
        elif host == "sheets.googleapis.com" and source == "sheet":
            if "/values/" in path:
                check(url.path.endswith("/%27%E9%AA%8C%E6%94%B6%27"), "Sheets accessed a different tab")
                response = {"values": [["行动项", "负责人", "截止时间", "状态"],
                                       ["退款用例复核", "小林", DUE[version], "进行中"]]}
            else:
                response = {"properties": {"title": _TITLES[source]}, "sheets": [
                    {"properties": {"sheetId": 4, "title": "验收", "gridProperties": {"rowCount": 10}}},
                    {"properties": {"sheetId": 7, "title": "其他项目", "gridProperties": {"rowCount": 10}}},
                ]}
        else:
            raise AssertionError("unexpected fixture provider or path")
        return encode(response).encode()


class AtlasWorkspaceModel(FixtureProjectModel):
    def interpret_project(self, evidence, topics, *, attempt=None):
        result = super().interpret_project(evidence, topics)
        for ref, entry in evidence.items():
            text = entry["text"]
            for version in (1, 2):
                if text == release_text(version):
                    result.append({"kind": "decision", "topic": "首批灰度时间", "text": text, "source": ref,
                                   "quote": text, "value": RELEASE[version]})
                elif DUE[version] in text:
                    result.append({"kind": "task", "topic": "退款用例复核", "text": "复核退款用例",
                                   "source": ref, "quote": text, "owner": "小林", "due": DUE[version], "status": "进行中"})
                elif text == pdf_text(version):
                    result.append({"kind": "task", "topic": "提交对账报告", "text": "提交对账报告",
                                   "source": ref, "quote": text, "owner": "Casey", "due": PDF_DUE[version]})
        return result


def replay_workspace(path):
    fixture = AtlasWorkspace(path)
    select_version(path, 1)
    workflow = workflow_for(path, projects=True, automatic_notes=True, tracking_model=AtlasWorkspaceModel(),
                            workspace_reader=fixture.reader)
    lines = ["# Atlas 支付灰度｜B 第二批本机材料回放"]

    def chat(port, tag, content):
        count = len(workflow.services.receipts("send"))
        submit(port, "seatalk", chat_event(tag, content))
        workflow.drain()
        replies = [item["text"] for item in workflow.services.receipts("send")[count:]]
        lines.extend([f"### 你\n\n{content}", *(f"### Aparecium\n\n{text}" for text in replies)])
        return "\n\n".join(replies)

    with running_server(workflow, background=False) as port:
        chat(port, "project", "新建项目 Atlas 支付灰度")
        chat(port, "meeting", f"Atlas：{ZOOM_URL}")
        _close_meeting(port, workflow, "样例会议一")
        for kind, link in LINKS.items():
            content = chat(port, f"import-{kind}", f"Atlas：{link}")
            check(f"已导入「{_TITLES[kind]}」" in content, f"{kind} did not import")
        before = chat(port, "progress-v1", "Atlas 最新进展，还有哪些待办？")
        check(all(value in before for value in (RELEASE[1], DUE[1], PDF_DUE[1], "段落 2", "第 2 行",
                                                 "第 2 页", "录制 14:00")), "current view lost first versions or meeting evidence")
        check("内容未变" in chat(port, "repeat-doc", f"Atlas：{DOC}?usp=sharing"), "same document was indexed twice")
        select_version(path, 2)
        for kind, link in LINKS.items():
            content = chat(port, f"refresh-{kind}", f"Atlas：刷新材料 {link}")
            check(f"已更新「{_TITLES[kind]}」" in content, f"{kind} did not refresh")
        after = chat(port, "progress-v2", "Atlas 最新进展，还有哪些待办？")
        check(all(value in after for value in (RELEASE[2], DUE[2], PDF_DUE[2], "range=A2:D2", "#page=2", "?tab=t.atlas")),
              "new versions or permalinks missing")
        check(not any(value in after for value in (RELEASE[1], DUE[1], PDF_DUE[1])), "stale versions entered current view")
        old = chat(port, "doc-history", "Atlas 查看历史原文 首批灰度改为")
        check(RELEASE[1] in old and RELEASE[2] not in old and "当前文件" in old, "document history is not isolated")
        old = chat(port, "sheet-history", "Atlas 查看历史原文 退款用例复核")
        check(DUE[1] in old and DUE[2] not in old, "spreadsheet history is not isolated")
        old = chat(port, "pdf-history", "Atlas 查看历史原文 reconciliation report")
        check(PDF_DUE[1] in old and PDF_DUE[2] not in old, "PDF history is not isolated")
        exact = chat(port, "full-paragraph", "Atlas 查看原文 适用范围")
        check("段落 1" in exact and "首批上线" in exact, "an unclassified paragraph was not retrievable")
        chat(port, "other", "新建项目 Orion 结算优化")
        check("没有可核对" in chat(port, "empty", "Orion 最新进展？"), "different project used Atlas evidence")
    with workflow.store.connect() as db:
        check(db.execute("SELECT COUNT(*) FROM project_sources WHERE fingerprint IS NOT NULL").fetchone()[0] == 6,
              "expected two versions for each material")
        check(db.execute("SELECT COUNT(*) FROM project_sources WHERE state='failed'").fetchone()[0] == 0,
              "a source version was not indexed")
    return "\n\n".join(lines) + "\n"
