"""List team skills or exercise a private query on synthetic evidence only."""
import argparse
import tempfile
from pathlib import Path

from .dry_run import ZOOM_URL, chat_event
from .project_replay import _RISK, _workflow, sample_events
from .team_skills import load_views


def sample_project(root):
    workflow = _workflow(root)

    def send(key, text, **extra):
        workflow.store.accept("seatalk", chat_event(key, text, **extra))
        workflow.drain()

    send("create", "新建项目 Atlas")
    for number, sample in enumerate(("样例会议一", "样例会议二")):
        send(f"invitation-{number}", f"Atlas：{ZOOM_URL}")
        bot = workflow.services.receipts("dispatch")[-1]["bot_id"]
        for event in sample_events(bot, sample):
            workflow.store.accept("recall", event)
        workflow.drain()
    send("risk", "Atlas：" + _RISK, occurred_at="2026-12-10T08:00:00+08:00")
    return workflow


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", metavar="命令名", help="在模拟 Atlas 项目里预览，可省略 /")
    args = parser.parse_args()
    try:
        views = load_views()
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if not args.demo:
        for view in views.values():
            print(f"{view.slug}  {view.command} Atlas  {view.description}")
        print(f"已校验 {len(views)} 个团队 Skill")
        return
    name = "/" + args.demo.removeprefix("/")
    if name not in views:
        parser.error("找不到此命令，请先查看清单")
    with tempfile.TemporaryDirectory() as root:
        workflow = sample_project(Path(root))
        count = len(workflow.services.receipts("send"))
        workflow.store.accept("seatalk", chat_event("demo", name + " Atlas"))
        workflow.drain()
        result, = workflow.services.receipts("send")[count:]
        print(result["text"])


if __name__ == "__main__":
    main()
