"""Classify structured findings. Only code chooses delivery and retry policy."""
from dataclasses import dataclass, field

KINDS = ("detail", "uncertain", "incorrect", "conflict", "material_gap")
LABELS = {"owner": "负责人待确认", "due": "时间待确认", "scope": "范围待确认",
          "status": "状态待确认", "content": "待确认"}


@dataclass
class Assessment:
    blocking: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    pending: dict = field(default_factory=dict)
    withheld: set = field(default_factory=set)

    def apply(self, note):
        if self.findings:
            note["review_findings"] = self.findings
        visible = []
        for index, item in enumerate(note["items"], 1):
            if index in self.withheld or 0 in self.withheld:
                continue
            if index in self.pending:
                item = dict(item, pending=sorted(self.pending[index]))
            visible.append(item)
        note["items"] = visible
        if 0 in self.withheld:
            note["title"] = ""


def assess(result, segments, draft, evidence_errors=()):
    assessment = Assessment(blocking=list(evidence_errors))
    sources = {s["id"]: s["text"] for s in segments}
    if not isinstance(result, list) or len(result) > 64:
        result = [None]
    for issue in result:
        if isinstance(issue, str) and issue.strip():
            # Older adapters report unscoped failures.
            assessment.blocking.append(issue)
            continue
        if not _valid(issue, sources, len(draft["items"])):
            assessment.blocking.append("复核结果无法定位，请依据原文重新整理。")
            assessment.withheld.add(0)
            continue
        assessment.findings.append(issue)
        kind, index = issue["kind"], issue["item"]
        if kind == "detail":
            continue
        if kind == "uncertain":
            assessment.pending.setdefault(index, set()).add(issue["field"])
            continue
        assessment.blocking.append(f"第{index}条 " + issue["reason"])
        if kind in ("incorrect", "conflict"):
            assessment.withheld.add(index)
    return assessment


def _valid(issue, sources, size):
    if not isinstance(issue, dict) or set(issue) != {"item", "kind", "field", "reason", "segment_id", "quote"}:
        return False
    if any(not isinstance(issue[k], str) or not issue[k].strip() for k in issue if k != "item"):
        return False
    index = issue["item"]
    return (type(index) is int and 0 <= index <= size and issue["kind"] in KINDS
            and issue["field"] in LABELS and len(issue["reason"]) <= 500
            and issue["quote"] in sources.get(issue["segment_id"], "")
            and (index or issue["kind"] not in ("uncertain", "detail")))
