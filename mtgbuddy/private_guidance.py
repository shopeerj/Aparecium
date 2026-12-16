"""Local, read-only guidance for private questions. No model or business operations."""
import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Advice:
    intent: str
    title: str
    body: str

    @property
    def text(self):
        return f"**{self.title}**\n\n{self.body}\n\n发送 /help 查看完整指南。"


_ABOUT = re.compile(
    r"(?:(?:你好|嗨|hi|hello)[, ]*)?(?:aparecium[, ]*)?(?:(?:请问|请教一下|我想了解一下|我想了解|我想知道)[, ]*)?"
    r"(?:你好|您好|嗨|在吗|哈喽|hi|hello|hey|help|帮助|使用指南|功能介绍|使用说明|介绍一下(?:你自己)?|"
    r"(?:你|你们|这个(?:机器人|助手)|bot)?(?:是谁|是干什么的|是做什么的|怎么用|有什么用|"
    r"(?:都|目前|现在)?(?:可以|能|能够|支持|会)(?:帮我|帮助我|为我)?(?:做点|做|干|提供|支持|处理|回答)?"
    r"(?:什么|啥|哪些|嘛)(?:事|事情|问题|功能|服务|能力)?|(?:都|目前|现在)?有(?:哪些|什么|啥)(?:功能|能力|用处))|"
    r"(?:怎么|如何)使用(?:你|这个助手|aparecium)?|what can (?:u|you) (?:do(?: for me)?|help me with)|"
    r"what are your (?:capabilities|features)|who are you|how (?:do i|to) use (?:you|this))"
    r"(?:呢|啊|呀|吗)?"
)
_MEETING = re.compile(
    r"(?:请|麻烦)?(?:你|帮我|帮忙|替我|我想|我要|我需要|可以|能不能|能|怎么|如何|发起|开始)*"
    r"(?:代听|旁听|代参会|参加|记录会议|加入)(?:一下|一场|这个|这场|个|下)?(?:zoom)?(?:会议|会)?(?:吗|呢)?"
)
_ZOOM_HELP = re.compile(r"how (?:do i get (?:you|u) to|can (?:you|u)) join (?:a |my )?zoom(?: meeting)?")
_QUESTION = re.compile(
    r"^(?:请问|请帮|能不能|能否|能帮|可以帮|帮我|麻烦你|你(?:能|可以|会|支持|知道|觉得|好)|怎么|如何|"
    r"为什么|什么|谁是|在哪|有没有|我想问|我想让你|帮忙|what|who|why|how|where|when|can you|could you|please)"
    r"|(?:吗|呢|么|怎么样|好不好|是什么|几点了|多少钱|多少|是啥|什么)$"
)
_PROJECT = re.compile(r"进展|进度|待办|原文|原话|负责人|谁负责|谁来跟进|何时上线|什么时候上线|上线时间|项目材料|历史安排|线程纪要")
_OUTSIDE = re.compile(
    r"(?:天气|气温|下雨|股票|股价|汇率|讲个笑话|写(?:一首)?诗|订机票|订酒店|订餐|设(?:个|置)?闹钟|"
    r"生成.{0,12}(?:图|海报)|画一|画个|写代码|(?:发|写|发送|撰写)(?:一封|个|一份)?(?:邮件|消息|报告)|订票|weather|tell me a joke)"
)


def _help_topic(clean, compact):
    if _ABOUT.fullmatch(clean) or _ABOUT.fullmatch(compact):
        return "capabilities"
    if (_MEETING.fullmatch(compact) or _ZOOM_HELP.fullmatch(clean)
            or re.fullmatch(r"(?:怎么|如何)?(?:发起)?(?:zoom)?会议代听", compact)):
        return "meeting"
    return None


def quick_help(text):
    """Only whole, standalone help requests can skip private model classification."""
    if len(text) > 120 or "\n" in text or "\r" in text:
        return None
    clean = " ".join(unicodedata.normalize("NFKC", text).casefold().split()).strip(" !?.~。")
    topic = _help_topic(clean, clean.replace(" ", ""))
    if topic:
        return topic, "en" if clean.isascii() else "zh"
    return None


class PrivateGuidance:
    def __init__(self, *, meeting, projects, queries, pdf, workspace, thread, group, views):
        self.tips = {}
        if meeting:
            self.tips["meeting"] = ("代听会议", meeting)
        if projects:
            self.tips["project"] = ("记录材料", "发「项目名：备注内容」，或直接发材料再选项目。")
        if pdf:
            self.tips["pdf"] = ("上传 PDF", "用私聊的文件按钮发送 PDF，再选项目。")
        if workspace:
            self.tips["workspace"] = ("导入文档", "发「项目名：文档链接」导入已获准的材料。")
        if queries:
            self.tips["query"] = ("查项目", "发「项目名：最新进展和待办？」或「项目名：查看原文 关键词」。")
        if thread:
            tip = ("私聊发「项目名：绑定 根消息链接」，在线程发「@Aparecium 绑定」。已提及可发「线程状态」继续确认。"
                   if thread == "multi" else "发「项目名：绑定 线程分享链接」，再用「项目名：线程纪要」查看讨论。")
            self.tips["thread"] = ("同步线程", tip)
        if group:
            self.tips["group"] = ("同步群聊", "发「项目名：绑定群聊」关联获准读取的群。")
        if views:
            self.tips["views"] = ("快捷查询", "试试「" + next(iter(views)) + " 项目名」。")

    def _summary(self, intent, title):
        items = [f"- **{label}**　{tip}" for label, tip in self.tips.values()]
        intro = "我正在不断升级中。目前可以帮你做这些事。\n\n" if intent == "outside" and items else ""
        return Advice(intent, title, intro + ("\n".join(items) or "这段私聊暂未启用业务功能。"))

    def _hint(self, key):
        if key not in self.tips:
            return self._summary("unavailable", "当前私聊尚未启用这项功能")
        label, tip = self.tips[key]
        return Advice("how_to", label, tip)

    def reply(self, text, *, scoped=False):
        if re.search(r"https?://", text, re.I) and re.search(r"(?:不用|不要|请勿|别|不需要|取消|暂不|先不).{0,12}(?:代听|入会|参会|加入)", text):
            return Advice("no_dispatch", "未发起新的代听", "这条消息没有触发入会。若要结束正在进行的代听，请发「停止代听」。")
        if re.search(r"https?://", text, re.I) or "\n" in text.strip():
            return None  # Keep materials and invitations on their existing paths.
        raw = unicodedata.normalize("NFKC", text).strip().casefold()
        clean = raw.strip(" !?.~。「」")
        compact = re.sub(r"\s+", "", clean)
        topic = _help_topic(clean, compact)
        if topic == "capabilities":
            return self._summary("capabilities", "你好，我是 Aparecium")
        if clean.startswith("/"):
            return self._summary("unknown_command", "暂时没有这个命令，你可以这样用")
        if compact.startswith(("备注", "帮我记录", "帮我记下", "帮我记一下", "记录一下", "记一下", "补充", "待确认", "决定", "行动项")):
            return None
        asking = bool("?" in raw or _QUESTION.search(clean))
        if topic == "meeting":
            return self._hint("meeting")
        if re.fullmatch(r"(?:怎么|如何)(?:新建|创建)(?:一个)?项目", compact) and "project" in self.tips:
            return Advice("how_to", "新建项目", "发「新建项目 项目名」，例如「新建项目 Atlas」。")
        if asking and re.search(r"(?:怎么|如何|支持|可以|能否|能不能|能帮|能上传|会不会)", compact):
            for pattern, key in (("代听|代参会|参会|(?:支持|生成|做|整理|写)(?:一份)?会议纪要", "meeting"), ("pdf", "pdf"), ("线程|thread", "thread"),
                                 ("群聊", "group"), ("导入文档", "workspace"), ("新建项目|添加材料|记录备注", "project")):
                if re.search(pattern, compact):
                    return self._hint(key)
        if re.fullmatch(r"(?:请|麻烦)?(?:帮我|给我|我要|我想)?(?:生成|整理|总结|写|做)(?:一份|一下)?(?:会议)?纪要", compact):
            return self._hint("meeting")
        if compact in ("怎么查看纪要", "怎么查纪要", "如何查看纪要", "怎么查看会议纪要"):
            if "meeting" in self.tips:
                return Advice("how_to", "查看会议纪要", "发「查看纪要」看最近一场，发「会议状态」查代听进度。")
            return self._hint("meeting")
        if re.fullmatch(r"(?:怎么|如何)(?:查|查询|查看|看)(?:项目)?(?:进展|进度|待办|原话|原文)", compact):
            return self._hint("query")
        if re.fullmatch(r"(?:你)?(?:能|可以|支持|能不能)(?:帮我)?(?:查|查询|查看|看)(?:项目)?(?:进展|进度|待办|原话|原文)吗?", compact):
            return self._hint("query")
        if _OUTSIDE.search(clean) and (asking or re.match(r"^(?:(?:今天|明天)(?:天气|气温)$|查询|查一下|讲|写|订|生成|画|tell )", clean)):
            return self._summary("outside", "这项需求暂时不支持")
        if _PROJECT.search(clean):
            return None
        if scoped:
            return None
        if clean in ("谢谢", "谢谢你", "谢谢啦", "thanks", "thank you"):
            return Advice("thanks", "不客气", "需要整理会议或项目材料时，随时发给我。")
        if asking and re.match(r"^(?:请帮|帮我|麻烦你|你能不能|你能帮|能帮|可以帮|能否帮|can you |please )", clean):
            return self._summary("outside", "这项需求暂时不支持")
        if asking or clean in ("test", "测试", "?", ""):
            return self._summary("unclear", "我还没理解你的需求，可以试试这些用法")
        return None
