"""Instant commands: a small English grammar matched before any model call.

    open <app or folder>       -> open "<name>"
    scroll up|down [N]         -> scroll X Y 0 DY   (N notches of 3 lines, default 3)
    next tab | previous tab    -> press control+tab | press control+shift+tab
    zoom in | zoom out         -> press cmd+= | press cmd+-
    press <key chord>          -> press <chord>
    click | double click | right click   -> at the pointer
    type <text>                -> type "<text>"
    again | a little more      -> within 15 s of a scroll: the same scroll
                                  (a little more: half of it)

A match becomes ordinary command lines. The session runs them through the
safety gate and its mode (dry-run, background, drive) exactly like lines a
model wrote. Anything else, including a phrase that only looks like one of
these ("open the settings and turn on dark mode", "type a reply to Anna"),
returns None and goes to the model as before. No model, network or key is
needed for a match.
"""
from __future__ import annotations

import math
import os
import unicodedata
import re
import sys
from dataclasses import dataclass

from .act.keys import parse_combo
from .commands import MAX_TYPE_CHARS, quote

REPEAT_WINDOW_S = 15.0
NOTCH_PX = 120  # one scroll notch: 3 lines of 40 px in screenshot space
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60

_RISKY_OCR = re.compile(
    "删除|移除|清空|清除|卸载|格式化|擦除|抹掉|重置|恢复出厂|销毁|覆盖|注销|"
    "支付|付款|转账|汇款|购买|下单|订阅|发送|提交|发布|授权|同意|允许|批准|关机|重启|"
    "退出|取消|终止|屏蔽"
)
_OCR_ASCII = re.compile(r"[a-zA-Z0-9]+")


def _ocr_initial(syllable: str) -> str:
    match = re.match(r"zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw]", syllable)
    return match[0] if match else ""


def rank_ocr_pinyin(target: str, candidates: list[str]) -> tuple[int, float] | None:
    """Rank distinct screen locations, including duplicates, after a literal miss."""
    from .app_index import _features, _ratio, lazy_pinyin

    # Matching IDs are mandatory but must not inflate the Chinese similarity.
    segments = _OCR_ASCII.findall(target.lower())
    target = "".join(_OCR_ASCII.sub("", target).split())
    if (not lazy_pinyin or not re.fullmatch(r"[\u3400-\u9fff]{2,}", target)
            or _RISKY_OCR.search(target)):
        return None

    def initials(features):
        return tuple(map(_ocr_initial, features.pinyin_syllables))

    query = _features(target)
    onset = initials(query)
    best = second = 0.0
    winner = None
    best_label = ""
    for i, raw in enumerate(candidates):
        if _OCR_ASCII.findall(raw.lower()) != segments:
            continue
        label = "".join(_OCR_ASCII.sub("", raw).split())
        if not re.fullmatch(r"[\u3400-\u9fff]{2,}", label):
            continue
        item = _features(label)
        score = (0.8 * _ratio(query.pinyin_joined, item.pinyin_joined)
                 + 0.2 * _ratio(onset, initials(item)))
        if score > best:
            second, best = best, score
            winner = i
            best_label = label
        else:
            second = max(second, score)
    if winner is None or _RISKY_OCR.search(best_label):
        return None
    short = len(target) == 2
    if short and second >= 0.85:
        return None
    minimum = 0.90 if short else 0.85
    margin = 0.15 if short or second >= 0.85 else 0.08
    if best < minimum or best - second + 1e-12 < margin:
        return None
    return winner, best

# Words that make a phrase a task for the model rather than an instant command.
_TASKY = re.compile(r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]", re.I)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(
    r"^(?:please\s+|hey\s+freefall[,\s]+|freefall[,\s]+|can you\s+|could you\s+|"
    r"(?:你|请|麻烦|能不能|可以|帮我|帮忙|帮|给我|快|立刻|马上|现在|先|直接|把|去)[，,\s]*)+",
    re.I,
)
_CN_MULTI_STEP = re.compile(r"(然后|并且|并|再|接着|搜索|查找|输入|点击|点一下|发给|发送|告诉|看看|里面|里的|里的那个)")
_CN_OPEN = re.compile(r"^(?:打开|启动|开启|运行|切到|切换到|呼出)\s*(.+)$")
_CN_CLICK_TEXT = re.compile(
    r"^(?:(双击|右键|右击)\s*(?:点击|点一下|点开(?!始)|点)?|(?:单击|点击|点一下|点开(?!始)|点|按下|按一下|选择|选一下|选中|进入))\s*(.+)$"
)
_CN_SCROLL = re.compile(r"^(?:向|往)?(上|下)(?:滚|滚动|滑|滑动|翻|翻页)(?:一下|一点|一点点|多一点|很多|(\d{1,2})\s*(?:次|下|格|行))?$")
_CN_WAIT = re.compile(r"^(?:等待|等一下|等|停顿|暂停|隔)\s*(\d+(?:\.\d+)?|[一二两三四五六七八九十])\s*(?:秒钟|秒|s|sec)?$", re.I)
_CN_CHAIN_SEP = re.compile(r"[，,；;]\s*(?:然后|接着|之后|并且|再)?|然后|接着|之后|并且|再")
_ACTION_START = re.compile(
    r"打开|启动|开启|运行|切到|切换|呼出|进入|关闭|关掉|最小化|最大化|指给我看|"
    r"点|单击|双击|右键|右击|选择|选一下|选中|按下|按一下|按键|按(?=[a-zA-Z回空])|"
    r"输入|打字|键入|写一下|等待|停顿|暂停|等(?=一下|\s*[0-9一二两三四五六七八九十])|"
    r"(?:向|往)?[上下](?:滚|滑|翻)|滚到|返回|回到|刷新|后退|前进|放大|缩小|"
    r"复制|粘贴|剪切|撤销|重做|全选|保存|回车|确认|确定|新建标签页|"
    r"(?:open|scroll|press|click|double[ -]?click|right[ -]?click|type|zoom|(?:next|previous) tab)\b",
    re.I,
)
_CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_CN_TYPE = re.compile(r"^(?:输入|打字|键入|帮我写|写一下)\s*[:：]?\s*(.+)$")
_CN_REPEAT = re.compile(r"^(?:再来一次|再滚一次|继续滚|继续|再滑一下|多滚一点|再多一点|再往下一点|再往上一点)$")
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+(a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(double[\s-]?click|right[\s-]?click|click)(?:\s+(?:here|there|it|that))?$", re.I)
_REPEAT = re.compile(
    r"^(?:(again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+more|more)"
    r"|((?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)


class InstantError(ValueError):
    """A matched command that cannot run here; the message is for the user."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | click | blind_click | type | repeat
    text: str = ""  # open: the name; type: the text
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0  # repeat: 1 = again, 0.5 = a little more
    smart_double: bool = False


_WINDOW_ACTIONS = {
    phrase: action
    for action, phrases in {
        "close_window": "关闭窗口 关闭这个窗口 关闭当前窗口 关掉窗口 关掉这个窗口 关掉当前窗口 退出当前窗口",
        "close_tab": "关闭标签页 关掉标签页 关闭这个标签 关闭当前标签 关闭这个标签页 关闭当前标签页 关掉这个网页 关闭网页 关掉网页 关掉这个标签",
        "minimize": "最小化 最小化窗口 缩小窗口 最小化这个窗口 最小化当前窗口",
        "maximize": "最大化 最大化窗口 放大窗口 最大化这个窗口 最大化当前窗口",
    }.items()
    for phrase in phrases.split()
}


_DRIVE_HOMOPHONES: dict[str, str] = {
    "西": "C", "系": "C", "希": "C", "吸": "C", "细": "C",
    "地": "D", "第": "D", "低": "D", "弟": "D", "底": "D", "递": "D", "第一": "D",
    "一": "E", "衣": "E", "医": "E", "意": "E", "易": "E", "亿": "E",
    "爱夫": "F", "艾夫": "F", "艾芙": "F",
    "鸡": "G", "机": "G", "基": "G", "记": "G", "计": "G",
}
_DRIVE_HOMOPHONE_PAT = "|".join(sorted(_DRIVE_HOMOPHONES, key=len, reverse=True))
_DRIVE_LABEL_PREFIX = r"(?:新[家加][卷眷园院远]|本地磁盘|磁盘)"
_DRIVE_RE = re.compile(
    rf"([a-zA-Z])(?:盘|:[/\\]?)"
    rf"|({_DRIVE_HOMOPHONE_PAT})盘"
    rf"|{_DRIVE_LABEL_PREFIX}(?:\(([a-zA-Z]):?\)|([a-zA-Z]):?|({_DRIVE_HOMOPHONE_PAT}))盘?"
)


def extract_drive_letter(target: str) -> str | None:
    value = re.sub(r"\s+", "", unicodedata.normalize("NFKC", target))
    if value == "系统盘":
        value = os.environ.get("SystemDrive") or "C:"
        value = value[0] + "盘"
    m = _DRIVE_RE.fullmatch(value)
    if not m:
        return None
    token = next(filter(None, m.groups()))
    return _DRIVE_HOMOPHONES.get(token, token).upper()


def _clean(text: str) -> str:
    s = text.strip().replace("’", "'")
    s = _POLITE.sub("", s)
    s = re.sub(r"\s+please$", "", s, flags=re.I)
    s = s.rstrip(" .!。！？，,")
    s = re.sub(r"(?:吧|啊|呀|哦|哈|呢)$", "", s)
    s = s.rstrip(" .!。！？，,").strip()
    compact = re.sub(r"[ \t　]+", "", s)
    return compact if compact in _BLIND_CLICKS or compact == "点击" else s


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'“":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "“" and s[-1] == "”":
        return s[1:-1]
    return None


# Bare 点击 waits for a possible target before final dispatch.
_BLIND_CLICKS = {
    "单击": Intent("blind_click"),
    "点一下": Intent("blind_click"),
    "双击": Intent("blind_click", count=2),
    "右键": Intent("blind_click", button="right"),
}


_MISHEARD_CLICKS = frozenset({
    "单机", "单鸡", "单集", "单级", "单季", "双机", "双鸡", "双季", "双极", "双集", "双级",
    "邮件", "又见", "右健", "右建", "有件", "油煎", "右箭", "右肩",
})
_POINTER_ALIASES = {"左键", "点两下", "右击", "点右键"}
_POINTER_WORDS = _BLIND_CLICKS.keys() | _POINTER_ALIASES

_POPUP_COMMANDS = {
    **dict.fromkeys(("点窗外", "点空白", "点边缘", "点击窗外", "点击空白", "点击边缘",
                     "点击任意", "点击任意方向", "随便点"), "popup_edge"),
    **dict.fromkeys(("点叉号", "点关闭图标", "点击叉号", "点击关闭图标", "关弹窗", "关闭弹窗"), "popup_close"),
    **dict.fromkeys(("按返回", "退一下", "安全返回"), "safe_back"),
}
_CLICK_ANYWHERE_RE = re.compile(
    r"^(?:(?:(?:点击|点)(?:一下)?)?(?:任意|空白)(?:界面|屏幕|区域|位置|地方)"
    r"|(?:点击|点)(?:一下)?空白处"
    r"|点一下空白"
    r"|随便点一下"
    r"|点一下屏幕"
    r"|即任意(?:界面|见面|区域|位置)"
    r"|(?:点击|点)(?:一下)?任意见面)$"
)


def is_session_cancel(text: str) -> bool:
    return _clean(text) in {"取消", "算了", "停下", "取消任务", "停止任务", "不用了"}


def is_continuation(text: str) -> bool:
    return _clean(text).startswith(("继续", "接着"))


def explorer_find_label(text: str) -> str:
    """Literal folder requests only. Leave Ctrl+F, UI references and plans alone."""
    match = re.fullmatch(r"找(?:一下)?\s*([\w .-]+)", _clean(text))
    if not match:
        return ""
    label = match[1].strip().removesuffix("文件夹").strip()
    if (not 2 <= len(label) <= MAX_OPEN_CHARS or label in _BARE_FILLER_TARGETS
            or label.startswith(("那个", "这个", "刚才", "上次", "一下", "找", "到"))
            or label.endswith(("按钮", "控件", "选项", "图标", "菜单", "输入框"))
            or _CN_MULTI_STEP.search(label)):
        return ""
    return label


def needs_text_plan(text: str, *, has_active_goal: bool = False) -> bool:
    """Only explicit search / descriptive / referential language preempts a short label."""
    s = _clean(text)
    if is_continuation(s):
        rest = s[2:].lstrip(" ，,")
        return has_active_goal or bool(re.match(r"^(?:搜索|查找|找|寻找|定位|屏幕|滚|滑)", rest) or match(rest))
    if s in {"查找", "搜索框", "页面查找"}:
        return False
    return bool(re.match(
        r"^(?:搜索|搜一下|找|查找|寻找|定位到).+"
        r"|^(?:打开|进入|点开|点击|点)(?:上次|之前|刚才|那个|它)"
        r"|^(?:打开|进入).+(?:搜索|查找).+"
        r"|^(?:上一个目标|刚才那个|还是那个)"
        r"|^(?:请|帮我)?(?:根据|选择合适|看看|帮我看看|看一下|看(?:这个|当前)?(?:屏幕|画面|界面|页面|网页)|哪个|怎么|在哪里|哪里有)"
        r"|^.+(?:在哪儿|在哪里|在哪个位置|在哪里打开)[?？]?$", s))


def reject_pointer_phrase(text: str) -> bool:
    cleaned = _clean(text)
    compact = _COMMAND_SEPARATORS.sub("", cleaned)
    return compact in _MISHEARD_CLICKS or (
        compact in _POINTER_WORDS and cleaned != compact
    )


def defer_preview(text: str) -> bool:
    tail = (split_chinese_chain(text) or [text])[-1]
    word = _clean(tail)
    # A possessive phrase needs its noun. Extend the pause window even when
    # the recognizer produces two or more characters after the verb.
    possessive = re.fullmatch(
        r"(?:打开|启动|开启|运行|进入|切到|切换到|点击|双击|单击|右击|选中|点|找|查找|搜索|关闭).+的",
        _COMMAND_SEPARATORS.sub("", word))
    return (bool(possessive) or _pending_word(tail) or reject_pointer_phrase(tail)
            or word in _POINTER_WORDS
            or word in {"单", "双", "右"} or bool(_CLICK.fullmatch(word)))


_GUIDE_POLITE = re.compile(
    r"^(?:please\s+|hey\s+freefall[,\s]+|freefall[,\s]+|can you\s+|could you\s+|"
    r"(?:你|请|麻烦|能不能|可以|快|立刻|马上|现在|先|直接|去)[，,\s]*)+",
    re.I,
)
_GUIDE_PREFIX_CORE = (
    r"(?:(?:帮我|帮忙|帮)?[指只纸知直志点]给我看(?:一?下|看)?"
    r"|[给帮]我[指只](?:一?下|一指)?"
    r"|[给帮]我看(?:一?下|看)?"
    r"|指一[下指]"
    r"|(?:引导我|带我|教我)(?:双击|右键|右击|点击|点一下|点开|点|打开|看看|看一下|看))"
)
_GUIDE_TARGET = re.compile(rf"^({_GUIDE_PREFIX_CORE})\s*(.*)$")
_GUIDE_PENDING_RE = re.compile(
    rf"^(?:{_GUIDE_PREFIX_CORE}|引导我|带我|教我|(?:帮我|帮忙|帮)?[指只纸知直志点]给我(?:看)?|[给帮]我[指只]|[给帮]我看)"
    r"(?:一下|下|一个|个|这个|那个)?$"
)
_GUIDE_SHORT_TARGET_RE = re.compile(rf"^(?:{_GUIDE_PREFIX_CORE})\s*[\u3400-\u9fff]$")
_GUIDE_NON_TARGET_RE = re.compile(
    r"(?:屏幕|画面|界面|页面|网页|桌面上|现在|上面|下面|这里|哪里|哪儿|"
    r"有什么|是什么|什么|怎么|为什么|多少|报错|错误|日志|代码|内容|情况|状态|怎么样|对不对|行不行|"
    r"总结|分析|描述|解释|翻译|检查|核对|帮我查|查一下|然后|并且|接着|[？?])"
)


def _clean_guide_surface(text: str) -> str:
    """Trim outer courtesy words/particles while preserving 给我/帮我 for guide prefixes."""
    s = text.strip().replace("’", "'")
    s = _GUIDE_POLITE.sub("", s)
    s = re.sub(r"\s+please$", "", s, flags=re.I)
    s = s.rstrip(" .!。！？，,")
    s = re.sub(r"(?:吧|啊|呀|哦|哈|呢)$", "", s)
    return s.rstrip(" .!。！？，,").strip()


def is_short_pending_guide_target(text: str) -> bool:
    """True when a guide prefix is followed by only a single CJK character."""
    if not isinstance(text, str):
        return False
    tail = (split_chinese_chain(text) or [text])[-1]
    return bool(_GUIDE_SHORT_TARGET_RE.fullmatch(_clean_guide_surface(tail)))


def _click_label(label):
    return re.sub(r"(?:按钮|图标|选项|菜单|键|字|一下)$", "", label).strip()


def match(text: str, *, is_final: bool = True,
          last_scroll: tuple[float, int, int] | None = None, now: float | None = None) -> Intent | None:
    """The instant command `text` asks for, or None (send it to the model).

    `last_scroll` is (time, dx, dy) of the last scroll that ran in this
    session; "again" and "a little more" match only within 15 s of it.
    """
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None
    s = _clean(text)
    if not s:
        return None
    if re.fullmatch(r"esc(?:\s*(?:×|x|\*)\s*2|\s*esc)|急停|紧急停止", s, re.I):
        return Intent("stop")
    if re.fullmatch(r"(?:开启|打开|进入|切换到|切到|启用)引导模式", s):
        return Intent("guide_mode", text="on")
    if re.fullmatch(r"(?:关闭|退出|关掉|取消|停止)引导模式|(?:回到|恢复)操控模式", s):
        return Intent("guide_mode", text="off")
    if guide := _GUIDE_TARGET.fullmatch(_clean_guide_surface(text)):
        prefix, raw_label = guide.groups()
        quotes = " 《》「」『』“”\"'"
        label = re.sub(r"^(?:一下|一个|那个|这个|的|\s|[，,：:])+", "", raw_label).strip()
        label = _click_label(label.strip(quotes)).strip(quotes)
        if not label or label in _BARE_FILLER_TARGETS:
            return None
        # Keep full-screen analysis / descriptive questions on the slow/vision path.
        if re.match(r"^(?:(?:帮我|帮忙|帮)?点给我看|[给帮]我看)", prefix) and (
            len(label) > 16 or _GUIDE_NON_TARGET_RE.search(raw_label) or _GUIDE_NON_TARGET_RE.search(label)
        ):
            return None
        return Intent("guide_target", text=label, count=2 if "双击" in prefix else 1,
                      button="right" if ("右键" in prefix or "右击" in prefix) else "left",
                      smart_double="打开" in prefix)
    if s.startswith("进") and (drive := extract_drive_letter(s.removeprefix("进"))):
        return Intent("open_drive", text=drive)
    if s in _WINDOW_ACTIONS:
        return Intent("window_action", text=_WINDOW_ACTIONS[s])
    if _CLICK_ANYWHERE_RE.fullmatch(re.sub(r"\s+", "", s)):
        return Intent("click_anywhere")
    if sys.platform == "win32" and (popup := _POPUP_COMMANDS.get(s)):
        return Intent(popup, keys=("escape",) if popup == "safe_back" else ())
    if s in {"退出", "取消", "返回", "按返回"}:
        return Intent("press", keys=("escape",))
    if reject_pointer_phrase(text):
        return None
    if s == "点击":
        return None
    if sys.platform == "win32" and text.strip(" 。！!?？") == "点一下":
        return Intent("popup_edge") if is_final else None
    if s in _BLIND_CLICKS:
        return _BLIND_CLICKS[s] if is_final else None
    if s in _POINTER_ALIASES and not is_final:
        return None
    if s not in _POINTER_ALIASES and s != "查找" and _pending_word(text):
        return None
    if not is_final and s == "查找":
        return None
    low = s.lower()
    verb, _, rest = s.partition(" ")
    verb = verb.lower()
    rest = rest.strip()

    if verb == "type" and rest:
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            # Unquoted: literal text only when it does not read like a task
            # ("type a reply to Anna" goes to the model; quote it to type it).
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb == "open" and rest:
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s+(app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\s+folder$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1) == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        return Intent("press", keys=("cmd", "=") if m.group(1) == "in" else ("cmd", "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s+(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        keys = parse_combo("+".join(words))
        if keys is None:
            return None
        return Intent("press", keys=tuple(keys))

    m = _CLICK.match(low)
    if m:
        if not is_final or text.strip().lower() != low:
            return None
        word = m.group(1).replace("-", "").replace(" ", "")
        if word == "doubleclick":
            return Intent("click", count=2)
        if word == "rightclick":
            return Intent("click", button="right")
        return Intent("click")

    m = _REPEAT.match(low)
    if m and last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            return Intent("repeat", dx=dx, dy=dy, scale=0.5 if m.group(2) else 1.0)

    # ---- Chinese instant commands (zero-latency local execution on Windows/macOS) ----
    mod = "control" if sys.platform == "win32" else "cmd"
    alt = "option"
    cn_shortcuts: dict[str, tuple[str, ...]] = {
        # 标签页 & 浏览器导航
        "新建标签页": (mod, "t"),
        "新标签页": (mod, "t"),
        "开新标签": (mod, "t"),
        "开一个新标签": (mod, "t"),
        "恢复标签页": (mod, "shift", "t"),
        "撤销关闭标签": (mod, "shift", "t"),
        "下一个标签页": ("control", "tab"),
        "下一个标签": ("control", "tab"),
        "切到下一个标签": ("control", "tab"),
        "切换下一个标签": ("control", "tab"),
        "上一个标签页": ("control", "shift", "tab"),
        "上一个标签": ("control", "shift", "tab"),
        "切到上一个标签": ("control", "shift", "tab"),
        "地址栏": (mod, "l"),
        "聚焦地址栏": (mod, "l"),
        "刷新": ("f5",) if sys.platform == "win32" else ("cmd", "r"),
        "刷新页面": ("f5",) if sys.platform == "win32" else ("cmd", "r"),
        "强制刷新": ("control", "f5") if sys.platform == "win32" else ("cmd", "shift", "r"),
        "后退": (alt, "left") if sys.platform == "win32" else ("cmd", "["),
        "返回上一页": (alt, "left") if sys.platform == "win32" else ("cmd", "["),
        "前进": (alt, "right") if sys.platform == "win32" else ("cmd", "]"),
        "放大": (mod, "="),
        "放大一点": (mod, "="),
        "缩小": (mod, "-"),
        "缩小一点": (mod, "-"),
        "重置缩放": (mod, "0"),
        "恢复默认大小": (mod, "0"),
        # 翻页与顶底
        "下一页": ("pagedown",),
        "翻下一页": ("pagedown",),
        "向下翻页": ("pagedown",),
        "上一页": ("pageup",),
        "翻上一页": ("pageup",),
        "向上翻页": ("pageup",),
        "回到顶部": ("home",),
        "滚到顶部": ("home",),
        "最上面": ("home",),
        "滚到底部": ("end",),
        "到底部": ("end",),
        "最下面": ("end",),
        # 窗口与桌面
        "回到桌面": ("cmd", "d") if sys.platform == "win32" else ("cmd", "f3"),
        "返回桌面": ("cmd", "d") if sys.platform == "win32" else ("cmd", "f3"),
        "显示桌面": ("cmd", "d") if sys.platform == "win32" else ("cmd", "f3"),
        "切换窗口": (alt, "tab") if sys.platform == "win32" else ("cmd", "tab"),
        "切窗口": (alt, "tab") if sys.platform == "win32" else ("cmd", "tab"),
        "切换应用": (alt, "tab") if sys.platform == "win32" else ("cmd", "tab"),
        "任务视图": ("cmd", "tab") if sys.platform == "win32" else ("control", "up"),
        "全屏": ("f11",),
        "退出全屏": ("f11",),
        # 编辑、剪贴板、确认与媒体
        "复制": (mod, "c"),
        "拷贝": (mod, "c"),
        "粘贴": (mod, "v"),
        "剪切": (mod, "x"),
        "撤销": (mod, "z"),
        "撤回": (mod, "z"),
        "重做": (mod, "y") if sys.platform == "win32" else ("cmd", "shift", "z"),
        "全选": (mod, "a"),
        "保存": (mod, "s"),
        "查找": (mod, "f"),
        "页面查找": (mod, "f"),
        "搜索框": (mod, "f"),
        "退格": ("delete",),
        "删一个字": ("delete",),
        "回车": ("return",),
        "确认": ("return",),
        "确定": ("return",),
        "空格": ("space",),
        "暂停": ("space",),
        "播放": ("space",),
        "播放暂停": ("space",),
        "下一项": ("tab",),
        # 方向键（游戏/菜单/PPT）
        "向上": ("up",),
        "往上": ("up",),
        "上方向键": ("up",),
        "向下": ("down",),
        "往下": ("down",),
        "下方向键": ("down",),
        "向左": ("left",),
        "往左": ("left",),
        "左方向键": ("left",),
        "向右": ("right",),
        "往右": ("right",),
        "右方向键": ("right",),
        # 音量
        "静音": ("mute",),
        "取消静音": ("mute",),
        "音量大一点": ("volumeup",),
        "调大音量": ("volumeup",),
        "大声一点": ("volumeup",),
        "声音大一点": ("volumeup",),
        "音量小一点": ("volumedown",),
        "调小音量": ("volumedown",),
        "小声一点": ("volumedown",),
        "声音小一点": ("volumedown",),
    }
    if s in cn_shortcuts:
        return Intent("press", keys=cn_shortcuts[s])
    if s == "左键":
        return Intent("click")
    if s == "点两下":
        return Intent("click", count=2)
    if s in {"右击", "点右键"}:
        return Intent("click", button="right")
    if _CN_REPEAT.match(s) and last_scroll is not None and now is not None:
        t, dx, dy = last_scroll
        if 0 <= now - t <= REPEAT_WINDOW_S and (dx or dy):
            half = "一点" in s
            return Intent("repeat", dx=dx, dy=dy, scale=0.5 if half else 1.0)

    mc = _CN_SCROLL.match(s)
    if mc:
        sign = 1 if mc.group(1) == "下" else -1
        notches = DEFAULT_NOTCHES
        if mc.group(2):
            notches = max(1, min(MAX_NOTCHES, int(mc.group(2))))
        elif "一点" in s:
            notches = 2
        elif "多" in s or "很多" in s:
            notches = 7
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    mw = _CN_WAIT.match(s)
    if mw:
        raw_num = mw.group(1)
        sec = float(_CN_NUM[raw_num]) if raw_num in _CN_NUM else float(raw_num)
        ms = int(max(200, min(60000, round(sec * 1000))))
        return Intent("wait", dx=ms)

    mt = _CN_TYPE.match(s)
    if mt:
        body = (_quoted(mt.group(1)) or mt.group(1)).strip()
        if body and len(body) <= MAX_TYPE_CHARS and "\n" not in body and body.isprintable():
            return Intent("type", text=body)

    mo = _CN_OPEN.match(s)
    if mo and not _CN_MULTI_STEP.search(s):
        name = mo.group(1).strip().strip("《》「」『』\"'")
        name = re.sub(r"^(?:一下|一个|那个|这个)\s*", "", name).strip()
        if drive := extract_drive_letter(name):
            return Intent("open_drive", text=drive)
        name = re.sub(r"(?:软件|应用|程序|游戏|文件夹|窗口|网页|网站)$", "", name).strip()
        if name and len(name) <= MAX_OPEN_CHARS and name not in {"它", "这个", "那个", "新标签页", "标签页"}:
            return Intent("open", text=name)

    mct = _CN_CLICK_TEXT.match(s)
    if mct and mct.group(2) in {"搜索", "搜索框", "搜索结果", "输入", "输入框"}:
        return Intent("click_text", text=mct.group(2), count=2 if s.startswith("双击") else 1,
                      button="right" if s.startswith("右") else "left")
    if mct and not re.search(r"(然后|并且|并|再|接着|搜索|输入|发给|告诉)", s):
        mod_click = mct.group(1) or ""
        label = mct.group(2).strip().strip("《》「」『』\"'")
        label = re.sub(
            r"^(?:一下|一个|那个|这个|右下角|左下角|右上角|左上角|中间|蓝色|黄色|红色|白色|黑色|屏幕上的|画面上的|界面上的|上面的|下面的|的|\s)+",
            "",
            label,
        ).strip()
        if s.startswith("进入") and (drive := extract_drive_letter(label)):
            return Intent("open_drive", text=drive)
        label = _click_label(label)
        if label and 1 <= len(label) <= 20 and label not in {"这里", "那里", "它", "这个", "那个", "一下"}:
            return Intent(
                "click_text",
                text=label,
                button="right" if "右" in mod_click else "left",
                smart_double=s.startswith("进入"),
                count=2 if "双" in mod_click else 1,
            )
    return None


INCOMPLETE_PREFIXES: frozenset[str] = frozenset({
    "指给我看", "指给我看看", "指给我看一下", "只给我看", "只给我看看", "只给我看一下",
    "点给我看", "点给我看看", "点给我看一下", "给我看", "给我看看", "给我看一下",
    "帮我看", "帮我看看", "帮我看一下",
    "给我指", "给我指一下", "帮我指", "帮我指一下", "指一下", "指一指",
    "引导我", "引导我右键", "引导我右击", "引导我点开", "引导我看", "引导我看看", "引导我看一下",
    "带我看", "教我看",
    *(lead + verb for lead in ("引导我", "带我", "教我") for verb in ("点", "点击", "打开", "双击", "点一下")),
    "进入", "退出", "运行", "查找", "关闭", "关掉", "切换", "切换到",
    "切到", "呼出", "键入", "选择", "选中", "选一下", "按下", "单击", "点", "点击", "点一下", "点开", "双击", "右击", "右键", "按一下", "右键点击",
    "右击点击", "双击点击", "右键点", "双击点", "右击点", "打开", "启动", "开启", "输入", "打字", "搜索", "帮我", "请", "然后",
})
_INCOMPLETE_PREFIXES = INCOMPLETE_PREFIXES
_BARE_FILLER_TARGETS = frozenset({"一下", "下", "一个", "个", "这个", "那个"})
_INCOMPLETE_DRIVE_PREFIXES = frozenset({"新加卷", "新家眷", "新家园", "新家院", "新家远", "新加院", "本地磁盘", "磁盘"})
_COMMAND_SEPARATORS = re.compile(r"[\s。！？，,；;：:、.!?\"'《》「」『』()（）\[\]【】]+")


def is_pending_verb_prefix(text: str) -> bool:
    """Check both forms because cleaning can remove a standalone polite prefix."""
    if not isinstance(text, str):
        return False
    parts = split_chinese_chain(text)
    if parts:
        text = parts[-1]
    return _pending_word(text)


def _pending_word(text: str) -> bool:
    from .voice_win import is_stop_voice_command

    cleaned = _clean(text)
    if is_stop_voice_command(text) or cleaned in _BLIND_CLICKS or cleaned in _WINDOW_ACTIONS:
        return False
    compact_raw = _COMMAND_SEPARATORS.sub("", text)
    if not compact_raw:
        return False
    cleaned_compact = _COMMAND_SEPARATORS.sub("", cleaned)
    guide_compact = _COMMAND_SEPARATORS.sub("", _clean_guide_surface(text))
    if guide_compact and _GUIDE_PENDING_RE.fullmatch(guide_compact):
        return True
    if re.fullmatch(r"(?:打开|进入|启动|开启|运行|找(?:一下)?|查找|搜索)(?:[我你他她它]们?|自己)的", cleaned_compact):
        return True
    return any(
        phrase in INCOMPLETE_PREFIXES or any(
            phrase.endswith(filler) and phrase.removesuffix(filler) in INCOMPLETE_PREFIXES
            for filler in _BARE_FILLER_TARGETS
        )
        for phrase in (compact_raw, cleaned_compact, guide_compact)
    )


def is_complete_fast_command(text: str) -> bool:
    """Conservative endpoint gate for speculative recognition."""
    if not isinstance(text, str) or len(text) > MAX_OPEN_CHARS + 32:
        return False
    if _clean(text) in _BLIND_CLICKS:
        return True
    if defer_preview(text) or len(_COMMAND_SEPARATORS.sub("", text)) < 2:
        return False
    intent = match(text, is_final=False)
    if intent is None or intent.kind in {"click", "blind_click"}:
        return False
    if intent.kind in {"guide_target", "click_text", "open", "type"}:
        target = re.sub(r"[\s。！？，,；;：:、.!?]+", "", intent.text)
        return (len(target) >= 2 and target not in INCOMPLETE_PREFIXES
                and target not in _BARE_FILLER_TARGETS and target not in _INCOMPLETE_DRIVE_PREFIXES)
    return intent.kind in {"guide_mode", "stop", "press", "scroll", "wait", "open_drive", "window_action",
                           "popup_edge", "popup_close", "safe_back", "click_anywhere"}


def _scaled(v: int, k: float) -> int:
    """`v` times `k`, at least one 40 px line, same direction."""
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def plan(intent: Intent, width: int, height: int, pointer: tuple[int, int] | None = None) -> list[str]:
    """Command lines for `intent` on a frame of `width` x `height` pixels.

    `pointer` is the user's pointer in that frame's pixels, or None when it
    is unknown or outside the frame. Scrolls land at the pointer when known
    (the pointer then does not jump), else at the frame centre. Pointer clicks need a pointer.
    Blind clicks use the frame centre here and the physical client centre on Windows.
    """
    if width <= 0 or height <= 0:
        raise InstantError("no screen frame yet")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k == "stop":
        return []
    if k == "scroll":
        return [f"scroll {x} {y} {intent.dx} {intent.dy}"]
    if k == "repeat":
        return [f"scroll {x} {y} {_scaled(intent.dx, intent.scale)} {_scaled(intent.dy, intent.scale)}"]
    if k in {"press", "safe_back"}:
        return ["press " + "+".join(intent.keys)]
    if k == "type":
        return ["type " + quote(intent.text)]
    if k == "open":
        return ["open " + quote(intent.text)]
    if k in {"click", "blind_click"}:
        if k == "blind_click":
            x, y = width // 2, height // 2
        elif pointer is None:
            raise InstantError("Point at what to click, then hold the talk keys and say “click”: "
                               "the pointer is not over the screen Freefall sees.")
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    if k == "wait":
        return [f"wait {max(100, intent.dx)}"]
    raise InstantError(f"unknown instant command {k!r}")


_CHAIN_BLOCK_RE = re.compile(r"[？?]|(什么|怎么|为什么|多少|哪里|帮我查|帮我看|搜索|查一下|解释|总结|翻译|写代码|重构|发送给|发给)")


class TooManySteps(InstantError):
    """A recognized local sequence exceeds the Windows command limit."""


def split_local_steps(text: str) -> list[str]:
    """Keep the original prompt intact unless every clause starts with an action."""
    if "\n" in text.strip():
        return [text]
    parts = [part.strip() for part in _CN_CHAIN_SEP.split(text)]
    if len(parts) < 2 or not all(_ACTION_START.match(part) for part in parts):
        return [text]
    if len(parts) > 5:
        raise TooManySteps("invalid_command")
    if _CHAIN_BLOCK_RE.search(text) and not all(match(part) for part in parts):
        return [text]
    return parts


def split_chinese_chain(text: str) -> list[str] | None:
    """Preview and controller callers expect None for non-executable chains."""
    if not isinstance(text, str):
        return None
    try:
        parts = split_local_steps(text)
    except TooManySteps:
        return None
    return parts if len(parts) > 1 else None


def pointer_in_frame(gx: float, gy: float, frame, displays: dict) -> tuple[int, int] | None:
    """Global Quartz point -> pixels of `frame`, or None when outside it.

    A cropped frame (target-app capture) carries `region` [x, y, w, h] in
    global points; a whole-display frame maps through its display's origin
    and size from `session.create`.
    """
    if not (isinstance(gx, (int, float)) and isinstance(gy, (int, float)) and math.isfinite(gx) and math.isfinite(gy)):
        return None
    region = frame.meta.get("region")
    if isinstance(region, list) and len(region) == 4 and all(isinstance(v, (int, float)) for v in region):
        ox, oy, w_pt, h_pt = region
    else:
        d = displays.get(frame.meta.get("display"))
        if not d:
            return None
        try:
            ox, oy = float(d["origin"][0]), float(d["origin"][1])
            w_pt, h_pt = float(d["width_pt"]), float(d["height_pt"])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
    if not (w_pt > 0 and h_pt > 0):
        return None
    lx, ly = gx - ox, gy - oy
    if not (0 <= lx < w_pt and 0 <= ly < h_pt):
        return None
    return int(lx * frame.width / w_pt), int(ly * frame.height / h_pt)
