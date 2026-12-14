"""Data-only private project views. All behaviour and data access stay in trusted code."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from .skills.meeting_notes import detail_text
from .skills.project_progress import _name, _project
from .skills.project_progress.tracker import SECTION_TITLES
from .storage import trace

ROOT = Path(__file__).resolve().parents[1] / "team-skills"
SLUG = r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*"
MAX_BYTES = 2048
MAX_SKILLS = 12


@dataclass(frozen=True)
class ProjectView:
    slug: str
    command: str
    sections: tuple[str, ...]

    @property
    def description(self):
        return "、".join(SECTION_TITLES[name] for name in self.sections)


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("清单字段不能重复")
    return result


def parse_view(slug, raw):
    if not re.fullmatch(SLUG, slug) or len(slug) > 40 or len(raw) > MAX_BYTES:
        raise ValueError("请检查目录名和文件大小")
    try:
        spec = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{slug} 的清单需要使用有效的 UTF-8 JSON，字段不能重复") from exc
    if (not isinstance(spec, dict) or set(spec) != {"version", "command", "sections"}
            or type(spec["version"]) is not int or spec["version"] != 1):
        raise ValueError(f"{slug} 仅支持 version 1、command 和 sections")
    name, sections = spec["command"], spec["sections"]
    if (not isinstance(name, str) or not re.fullmatch(r"[\u4e00-\u9fff]{2,10}", name)
            or name in {"会议", "技能"}):
        raise ValueError(f"{slug} 的命令应为 2 至 10 个汉字，会议和技能为保留词")
    if (not isinstance(sections, list) or not sections
            or any(not isinstance(key, str) or key not in SECTION_TITLES for key in sections)
            or len(sections) != len(set(sections))):
        raise ValueError(f"{slug} 应至少选择一个栏目，且不能重复。可选 {', '.join(SECTION_TITLES)}")
    return ProjectView(slug, "/" + name, tuple(sections))


def catalog(files):
    views = {}
    for slug, raw in files:
        view = parse_view(slug, raw)
        if view.command in views or len(views) >= MAX_SKILLS:
            raise ValueError(f"{slug} 命令重名或超过 {MAX_SKILLS} 个 Skill")
        views[view.command] = view
    return views


def _manifests(root):
    if root.is_symlink():
        raise ValueError("禁止使用目录链接")
    if not root.exists():
        return
    for folder in sorted(root.iterdir()):
        if folder.name == ".DS_Store" and not folder.is_symlink() and folder.is_file():
            continue
        path = folder / "skill.json"
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError("团队目录只允许独立的 Skill 文件夹")
        entries = [p for p in folder.iterdir() if p.name != ".DS_Store" or p.is_symlink() or not p.is_file()]
        if not entries:  # Git omits empty directories after deletion.
            continue
        if entries != [path] or path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o111:
            raise ValueError("每个 Skill 只能包含一个不可执行的普通文件 skill.json")
        with path.open("rb") as handle:
            yield folder.name, handle.read(MAX_BYTES + 1)


def load_views():
    return catalog(_manifests(ROOT))


def guide(views):
    examples = [f"- 「{v.command} 项目名」　{v.description}" for v in views.values()]
    return "项目快捷查询", "\n".join(examples)


def answer(db, tracker, owner, view, argument):
    # Never pass user-controlled arguments back to the general command dispatcher.
    if not argument:
        return f"请在「{view.command}」后加空格和完整项目名，例如「{view.command} Atlas」。"
    project = _project(db, owner, _name(argument))
    if not project:
        trace(db, None, "team_skill", "warn", view.slug + ":no_project", cost=0)
        return "未找到这个项目。发送「我的项目」查看名称，再用完整项目名查询。"
    body = tracker.project_view(db, project["id"], owner, view.sections)
    trace(db, None, "team_skill", "pass", view.slug, cost=0)
    return f"**{detail_text(project['name'])}｜{view.command[1:]}**\n\n{body}"
