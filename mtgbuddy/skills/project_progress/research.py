"""Read a project material and answer questions with verifiable citations."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from ...storage import encode, trace
from ..meeting_notes import detail_text, redact
from .materials import MaterialError


_SECTIONS = ("进展", "待办", "分歧", "细节")
_EVIDENCE_LIMIT = 36


def _clean(text):
    return redact([{"text": text, "speaker": ""}])[0]["text"]


class ProjectResearch:
    def __init__(self, store, reader, model):
        self.store = store
        self.reader = reader
        self.model = model

    def read(self, db, event_id, owner):
        row = db.execute(
            """SELECT m.content, p.name FROM project_materials AS m JOIN projects AS p ON p.id=m.project_id
               WHERE m.event_id=? AND m.kind='link' AND p.owner=?""", (event_id, owner),
        ).fetchone()
        if not row:
            raise PermissionError("material is outside the project owner scope")
        name = detail_text(row["name"])
        try:
            doc = self.reader.read(row["content"])
        except MaterialError as error:
            db.execute("INSERT INTO project_material_reads VALUES (?, 'failed', NULL, ?)", (event_id, str(error)))
            trace(db, None, "project_material_read", "warn", "source_not_read")
            return f"**{name}｜材料未读到**\n\n{error}"
        db.execute("INSERT INTO project_material_reads VALUES (?, 'read', ?, NULL)", (event_id, encode(doc)))
        trace(db, None, "project_material_read", "pass", f"{doc['kind']}_content_saved")
        return f"**{name}｜材料已读取**\n\n{detail_text(doc['title'])}"

    def _evidence(self, db, project_id):
        records = []
        source_rows = db.execute(
            """SELECT m.content, m.kind, m.received_at, r.source FROM project_materials AS m
               LEFT JOIN project_material_reads AS r ON r.event_id=m.event_id
               WHERE m.project_id=? ORDER BY m.received_at DESC, m.event_id""", (project_id,),
        )
        for row in source_rows:
            if row["kind"] == "note":
                records.append({"title": "私聊备注", "anchor": "备注原文", "author": "项目维护者",
                                "source_at": row["received_at"], "text": row["content"], "url": None})
            elif row["source"]:
                doc = json.loads(row["source"])
                records.extend({**entry, "title": doc["title"], "url": doc["url"]} for entry in doc["entries"])
        for row in db.execute(
            """SELECT notes, ended_at FROM meetings WHERE project_id=? AND notes IS NOT NULL
               ORDER BY ended_at DESC, id DESC""", (project_id,),
        ):
            notes = self.store.load(row["notes"])
            segments = {s["id"]: s for s in self.store.load(notes["transcript"])["segments"]}
            for item in notes["items"]:
                segment = segments[item["segment_id"]]
                second = segment["start_ms"] // 1000
                stamp = f"{second // 60:02}:{second % 60:02}"
                if item.get("pending"):
                    stamp += " · 待确认"
                if notes["quality"] == "needs_review":
                    stamp += " · 待复核纪要"
                if notes.get("limited_recording"):
                    stamp += " · 片段纪要"
                records.append({"title": notes["title"] or "Zoom 会议纪要", "anchor": stamp,
                                "author": segment["speaker"], "source_at": row["ended_at"],
                                "text": item["quote"], "url": None})
        unique = {encode(record): record for record in records}
        ordered = sorted(unique.values(), key=lambda e: e["source_at"] or "", reverse=True)
        evidence = {}
        for index, record in enumerate(ordered[:_EVIDENCE_LIMIT], 1):
            evidence[str(index)] = {**record, "text": _clean(record["text"])[:1800],
                                    "author": _clean(record["author"]) if record["author"] else None}
        return evidence, len(ordered)

    def answer(self, db, project_id, question, owner):
        project = db.execute("SELECT name FROM projects WHERE id=? AND owner=?", (project_id, owner)).fetchone()
        if not project:
            raise PermissionError("query is outside the project owner scope")
        title = f"**{detail_text(project['name'])}｜项目查询**"
        evidence, total = self._evidence(db, project_id)
        pending, failures = db.execute(
            """SELECT COUNT(*) - COUNT(r.state), COUNT(CASE WHEN r.state='failed' THEN 1 END)
               FROM project_materials AS m LEFT JOIN project_material_reads AS r ON r.event_id=m.event_id
               WHERE m.project_id=? AND m.kind='link'""", (project_id,),
        ).fetchone()
        scope = f"本次核对 {len(evidence)} 条证据，{pending} 份材料待读取，{failures} 份读取失败。"
        if latest := next((row["source_at"] for row in evidence.values() if row["source_at"]), None):
            scope += f"可核实时间最晚至 {_local_date(latest)}。"
        if total > len(evidence):
            scope += f"已归档 {total} 条证据，本次使用最近的一部分。"
        if not evidence:
            return f"{title}\n\n没有可核对的项目材料。\n\n{scope}"
        try:
            prompt_evidence = {key: {k: value for k, value in row.items() if k != "url"}
                               for key, row in evidence.items()}
            claims = self.model.summarize_project(_clean(question), prompt_evidence)
            answer = _render(claims, evidence)
        except (KeyError, TypeError, ValueError, TimeoutError):
            trace(db, None, "project_answer", "warn", "answer_or_citations_unavailable", model=self.model.model)
            return f"{title}\n\n暂时无法生成可核对的答复。可稍后重发问题。\n\n{scope}"
        trace(db, None, "project_answer", "pass", "cited_answer_checked", model=self.model.model)
        return f"{title}\n\n{answer}\n\n{scope}"


def _render(claims, evidence):
    if not isinstance(claims, list) or len(claims) > 6:
        raise ValueError("invalid claims")
    sections = {}
    for claim in claims:
        section, text, citations = claim["section"], claim["text"], claim["citations"]
        if section not in _SECTIONS or not isinstance(text, str) or not text.strip() or len(text) > 260:
            raise ValueError("invalid claim")
        if not isinstance(citations, list) or not 1 <= len(citations) <= 3:
            raise ValueError("claim needs a citation")
        if section == "分歧" and len({(cite["source"], cite["quote"]) for cite in citations}) < 2:
            raise ValueError("conflict needs evidence for both positions")
        lines = [f"- {detail_text(text)}"]
        for cite in citations:
            record = evidence[cite["source"]]
            quote = cite["quote"]
            if not isinstance(quote, str) or not quote.strip() or quote not in record["text"]:
                raise ValueError("quote not present at cited location")
            location = f"{detail_text(record['title'])} · {detail_text(record['anchor'])}"
            at = _local_date(record["source_at"]) if record["source_at"] else "时间待核对"
            author = detail_text(record["author"]) if record["author"] else "作者待核对"
            link = f" · [打开原文]({record['url']})" if record["url"] else ""
            snippet = quote if len(quote) <= 180 else quote[:177] + "…"
            lines.append(f"  - {location} · {at} · {author}{link}\n    「{detail_text(snippet)}」")
        sections.setdefault(section, []).append("\n".join(lines))
    return "\n\n".join(f"**{section}**\n" + "\n".join(sections[section])
                       for section in _SECTIONS if section in sections) or "当前材料里没有可核实的答案。"


def _local_date(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
