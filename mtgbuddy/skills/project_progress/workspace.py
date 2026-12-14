"""Read and publish versioned Workspace evidence for one confirmed project."""
import hashlib
import json

from ...storage import encode, enqueue, trace
from ...seatalk import SeaTalkError
from ..meeting_notes import detail_text
from .materials import PDF_LIMIT, MaterialError, uploaded_pdf
from .tracker import _text


class WorkspaceImport:
    def __init__(self, reader, tracker, *, download_pdf=None):
        self.reader = reader
        self.tracker = tracker
        self.download_pdf = download_pdf

    @staticmethod
    def _request(db, event, owner):
        row = db.execute(
            """SELECT m.*, p.name FROM project_materials AS m JOIN projects AS p ON p.id=m.project_id
               WHERE m.event_id=? AND m.kind='link' AND p.owner=?""", (event, owner),
        ).fetchone()
        if not row:
            raise PermissionError("material is outside the project owner scope")
        return row

    def read(self, db, event, owner, chat):
        request = self._request(db, event, owner)
        url = request["content"]
        try:
            if url.startswith("seatalk-pdf:"):
                document = self._read_upload(db, event, request)
            elif self.reader:
                document = self.reader.read(url)
            else:
                raise PermissionError("source no longer enabled for this run")
        except MaterialError as error:
            db.execute("INSERT INTO project_material_reads VALUES (?, 'failed', NULL, ?)", (event, str(error)))
            if error.reason == "inaccessible":
                db.execute("INSERT OR IGNORE INTO project_unavailable_files VALUES (?, ?)",
                           (request["project_id"], url))
                trace(db, None, "project_material_access", "warn", "cached_citations_suspended")
            trace(db, None, "project_material_read", "warn", error.reason)
            return f"**{detail_text(request['name'])}｜材料未读到**\n\n{error}"
        if document["url"] != url:
            raise PermissionError("reader returned a different source")
        db.execute("INSERT INTO project_material_reads VALUES (?, 'read', ?, NULL)", (event, encode(document)))
        enqueue(db, f"project-file-index:{event}", "project_file_index", payload={"event_id": event, "chat": chat})
        trace(db, None, "project_material_read", "pass", f"{document['kind']}_content_saved")

    def _read_upload(self, db, event, request):
        upload = db.execute("SELECT filename,download_path FROM project_uploads WHERE event_id=?", (event,)).fetchone()
        if not self.download_pdf or not upload:
            raise PermissionError("PDF source is outside the enabled upload scope")
        try:
            body = self.download_pdf(upload["download_path"], PDF_LIMIT)
        except SeaTalkError as error:
            if str(error) == "file_too_large":
                raise MaterialError("PDF 超出当前单次读取范围。") from None
            raise MaterialError("暂时无法下载这份 PDF，请在私聊重新上传。", reason=str(error)) from None
        return uploaded_pdf(body, upload["filename"], request["content"], request["received_at"])

    def index(self, db, event, owner):
        request = self._request(db, event, owner)
        project, url = request["project_id"], request["content"]
        row = db.execute("SELECT source FROM project_material_reads WHERE event_id=? AND state='read'", (event,)).fetchone()
        if not row:
            return None
        document = json.loads(row["source"])
        evidence = {
            str(index): {
                "title": _text(document["title"]), "kind": document["kind"], "speaker": _text(entry["author"] or ""),
                "anchor": _text(entry["anchor"]), "at": entry["source_at"], "offset": index,
                "text": _text(entry["text"]), "url": entry["url"],
            }
            for index, entry in enumerate(document["entries"], 1)
        }
        if document.get("time_label"):
            for item in evidence.values():
                item["time_label"] = document["time_label"]
        # Ignore metadata-only changes so a re-share of identical content costs no model call.
        compared = [{key: value for key, value in item.items() if key != "at"} for item in evidence.values()]
        fingerprint = hashlib.sha256(encode(compared).encode()).hexdigest()
        previous = db.execute(
            """SELECT fingerprint, version FROM project_sources WHERE project_id=? AND source_key=? AND state='indexed'
               ORDER BY version DESC LIMIT 1""", (project, url),
        ).fetchone()
        title = detail_text(_text(document["title"]))
        heading = f"**{detail_text(request['name'])}｜材料归档**"
        if previous and previous["fingerprint"] == fingerprint:
            db.execute("DELETE FROM project_unavailable_files WHERE project_id=? AND source_key=?", (project, url))
            self._save_result(db, event, url, previous["version"], "read")
            trace(db, None, "project_material_version", "pass", "identical_content_reused")
            return f"{heading}\n\n「{title}」内容未变，已保留当前版本。"

        version = db.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM project_sources WHERE project_id=? AND source_key=?",
                             (project, url)).fetchone()[0]
        action = "已更新" if previous else "已导入"
        reply = self.tracker._index(db, project, request["name"], url, version, evidence, "reviewed",
                                    accepted=f"{action}「{title}」。", fingerprint=fingerprint)
        state = db.execute(
            "SELECT state FROM project_sources WHERE project_id=? AND source_key=? AND version=?", (project, url, version),
        ).fetchone()["state"]
        if state == "indexed":
            self._save_result(db, event, url, version, "read")
            trace(db, None, "project_material_version", "pass", "version_published")
            return reply

        self._save_result(db, event, url, version, "failed", "interpretation_failed")
        trace(db, None, "project_material_version", "warn", "version_not_published")
        retry = "可在私聊重新上传 PDF 重试。" if url.startswith("seatalk-pdf:") else "可重发同一链接重试。"
        return f"{heading}\n\n「{title}」原文已保存，暂时无法纳入项目进展。{retry}"

    @staticmethod
    def _save_result(db, event, url, version, state, reason=None):
        db.execute("UPDATE project_material_reads SET state=?, source=?, detail=? WHERE event_id=?",
                   (state, encode({"source_key": url, "version": version}), reason, event))
