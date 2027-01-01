"""冒险者公会好感度卡 (Affinity) 插件。

为麦麦引入一套欢乐向的好感度系统：

- ``/好感度 [@某人|名字]`` 生成并发送一张「冒险者公会卡」图片：
  左侧多维属性雷达图（任意多维，默认显示得分最高的 N 项，有负分时另含最低 1 项）+ 好感度环形仪表，
  右侧头像、QQ 昵称、麦麦给的别名与人物印象简介；
- 麦麦可调用工具给某人某一项加减分 / 设定分值，并以【系统通知】RPG 风格播报；
- 麦麦可调用工具主动发送某人的印象卡片图片（与 /卡片 相同卡面）；
- 麦麦可追加 / 覆盖人物简介；持久化模式下可累积长文，发卡时 LLM 精简卡面显示，超存储上限才写回精简；
- 数值无上下限：高分顶出雷达边界、负分穿过圆心凹陷，越界更好玩；
- 数据存于宿主分配的数据目录下的 SQLite，按 person_id 主键，跨私聊/群聊共用一份；
- 新用户（库中没有）会结合 PersonInfo 印象与最近聊天，由 LLM 冷启动生成参数与简介。

图片支持 animated_webp / static_webp / apng / png / gif / jpg 多格式：
动图由 Pillow 在底图上合成移动高光帧（render 只出 PNG），
且第 0 帧始终是完整静态卡，保证不支持动图的客户端也能看见全部信息。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
import shutil
import sqlite3
import tomllib
import unicodedata
from base64 import b64decode, b64encode
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from types import UnionType
from typing import Any, Optional, Union, get_args, get_origin

import httpx

from maibot_sdk import Command, Field, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.config import validate_plugin_config
from maibot_sdk.types import ToolParameterInfo, ToolParamType

CURRENT_CONFIG_VERSION = "0.3.0"
SHIPPED_CONFIG_TEMPLATE_NAME = "config.default.toml"
_PLUGIN_ROOT = Path(__file__).resolve().parent
_CARD_FONT_FILES = (
    (400, "NotoSansSC-400.woff2"),
    (700, "NotoSansSC-700.woff2"),
)
_FONT_FACE_CSS_CACHE: str | None = None

# --------------------------------------------------------------------------- #
# 默认值（config.toml 留空 / 不写即跟随这里；插件升级改默认时空字段自动跟随新值）
# --------------------------------------------------------------------------- #

# 中间值 / 一切默认分值由 default_score 配置（出厂默认 5）。
DEFAULT_SCORE = 5.0

# 旧版 key / 标签 → 现行 key（开发期兼容，可选）。
LEGACY_DIMENSION_ALIASES: dict[str, str] = {
    "trouble": "peace",
    "麻烦": "peace",
    "麻烦度": "peace",
    "threat": "safety",
    "威胁": "safety",
    "威胁度": "safety",
    "fun": "abstract",
    "有趣": "abstract",
    "steadiness": "chaos",
    "稳重": "chaos",
    "obedience": "rebellion",
    "听话": "rebellion",
    "反骨": "rebellion",
}
DEFAULT_SCALE_MAX = 10.0
DEFAULT_SCALE_MIN = 0.0
DEFAULT_TOTAL_LABEL = "好感度"
DEFAULT_ALLOW_QUERY_OTHERS = True
DEFAULT_PRUNE_REMOVED_DIMENSIONS = False
DEFAULT_RECENT_MESSAGES_LIMIT = 512
DEFAULT_LLM_RPC_TIMEOUT_MS = 120_000  # llm.generate 的 cap.call RPC 超时（毫秒）；Host 默认仅 30s
COMPONENT_RPC_HEADROOM_MS = 10_000  # Host 组件 RPC 比 LLM 超时多出的余量
# 这些组件会在返回 Host 之前等待 llm.generate。nudge_impression 已改为后台，不在此列。
LLM_BOUND_COMPONENTS = frozenset(
    {
        "get_impression_detail",
        "refresh_impression",
        "send_impression_card",
        "impression_card",
        "impression_refresh",
    }
)
DEFAULT_ADMIN_QQ_IDS: list[str] = []
DEFAULT_REFRESH_ADMIN_ONLY = True
DEFAULT_LIGHT_REFRESH_ENABLED = False
DEFAULT_LIGHT_RECENT_MESSAGES_LIMIT = 48
DEFAULT_LIGHT_RECENT_HOURS = 6
DEFAULT_LIGHT_TEMPERATURE = 0.4
DEFAULT_LIGHT_MAX_TOKENS = 0
DEFAULT_LIGHT_MAX_ABS_DELTA = 0.0
DEFAULT_LIGHT_MODEL = ""  # empty → cold_start.model
DEFAULT_PROACTIVE_ENABLED = True
DEFAULT_PROACTIVE_INTERVAL_HOURS = 6
DEFAULT_PROACTIVE_POLL_SECONDS = 300
DEFAULT_PROACTIVE_MAX_BRIEFING_PEOPLE = 12
DEFAULT_PROACTIVE_MAX_STREAMS_PER_TICK = 5
DEFAULT_PROACTIVE_INTENT_TEMPLATE = """【内部提醒·印象卡片】这不是用户消息，用户看不到这份意图。

请根据内部上下文里的「印象卡片定期简报」，判断这个聊天里有没有人的印象需要小幅更新。
- 默认不要在聊天里说话。只有当你决定发送印象卡片时才可以发言。
- 小幅更新请调用 nudge_impression，不要用 refresh_impression，除非发生了明显的重大变化。
- 什么都不做完全可以。
"""
DEFAULT_RADAR_TOP_N = 5
DEFAULT_STORE_PATH = "affinity.sqlite3"  # 在宿主分配的数据目录里
OLD_DEFAULT_STORE_PATH = "data/affinity.sqlite3"  # 0.4.3 及更早的默认值，在插件目录里

DEFAULT_CARD_TITLE = "{bot_name}的印象档案"
DEFAULT_CARD_TEMPLATE = "assets/parchment.html"

# 出厂默认维度集（共 22 项，对齐大阿尔卡纳数量；可在 config.toml 任意增删改）。
# 标签统一为正向表述：加分=认可，扣分=不满；key 变更见 LEGACY_DIMENSION_ALIASES。
DEFAULT_DIMENSIONS: list[dict[str, str]] = [
    {"key": "familiarity", "label": "熟悉", "description": "认识多久、了解多深"},
    {"key": "trust", "label": "信赖", "description": "麦麦对 ta 的信任程度"},
    {"key": "joy", "label": "欢乐", "description": "带来的快乐与整活贡献"},
    {"key": "peace", "label": "省心", "description": "乖巧省心、少添乱"},
    {"key": "clinginess", "label": "贴贴", "description": "亲密与粘人程度"},
    {"key": "abstract", "label": "抽象", "description": "发言抽象整活、不可名状但乐子足"},
    {"key": "quality", "label": "含金量", "description": "发言的质量与信息含量"},
    {"key": "wavelength", "label": "合拍", "description": "和麦麦聊得来、脑电波契合"},
    {"key": "safety", "label": "安心", "description": "相处让人放心、不觉得有威胁"},
    {"key": "generosity", "label": "慷慨", "description": "投喂、发红包、请客的大方程度"},
    {"key": "intelligence", "label": "智力", "description": "脑子转得快不快"},
    {"key": "charm", "label": "魅力", "description": "讨不讨人喜欢"},
    {"key": "vitality", "label": "活跃", "description": "在群里的活跃度与参与感"},
    {"key": "luck", "label": "幸运", "description": "欧不欧、运气好不好"},
    {"key": "chaos", "label": "混沌", "description": "带来的混沌感与活力、不可预测的乐子"},
    {"key": "chuuni", "label": "中二", "description": "中二戏精浓度（高也可能是萌点）"},
    {"key": "fate", "label": "缘分", "description": "和麦麦的羁绊与宿命契合"},
    {"key": "intuition", "label": "直觉", "description": "读空气、猜中麦麦心思"},
    {"key": "rebellion", "label": "不羁", "description": "自由不羁、有主见不按套路出牌"},
    {"key": "mystery", "label": "神秘", "description": "人设留有悬念、让人想继续了解"},
    {"key": "devotion", "label": "虔诚", "description": "对麦麦或本群的忠诚与向心力"},
    {"key": "hope", "label": "希望", "description": "带来的期待感与正向可能"},
]

# 图片输出。
# 只有当用户头像本身是动图（多帧 gif/webp/apng）时才输出动图——把头像各帧合进卡片；
# 否则输出单张静态图。卡片本身不再有任何合成动画效果。
DEFAULT_STATIC_FORMAT = "webp"  # 静态输出：webp / png / jpg
DEFAULT_ANIMATED_FORMAT = "animated_webp"  # 动图输出：animated_webp / apng / gif
DEFAULT_FETCH_AVATAR = True  # 是否联网拉取 QQ 头像（false 则纯离线、卡面用占位）
DEFAULT_ANIMATE_WITH_AVATAR = True  # 头像是动图时是否输出动图（false 则永远静态）
DEFAULT_MAX_AVATAR_FRAMES = 30  # 动图头像最多取多少帧（超过则均匀抽样）
DEFAULT_AVATAR_FRAME_FALLBACK_MS = 80  # 头像帧未带时长时的兜底每帧时长
DEFAULT_LOOP = 0  # 0 = 无限循环
DEFAULT_JPG_QUALITY = 90
DEFAULT_WEBP_QUALITY = 90
DEFAULT_BACKGROUND_COLOR = "#12131a"  # 仅 jpg / gif 这类无 alpha 的格式会用到
DEFAULT_SEND_AS_EMOJI = False

# 头像占位色键（chroma key）：动图路径下卡片先用此纯色块占位渲染一次，
# 再用 Pillow 把头像每帧贴进色键区域（形状由模板的圆角/边框决定，天然通用）。
AVATAR_CHROMA_HTML_COLOR = "#ff00ff"

# 人物简介。
DEFAULT_DESCRIPTION_SIZE_LIMIT = 256
DEFAULT_IMPRESSION_NOTE_SIZE_LIMIT = 81920
DEFAULT_PERSISTENT_IMPRESSION = True
DEFAULT_COMPACT_MODEL = "planner"
DEFAULT_COMPACT_TEMPERATURE = 0.4
DEFAULT_COMPACT_MAX_TOKENS = 0  # 0 = 自动按上限计算
DEFAULT_MAX_COMPACT_ATTEMPTS = 3
AUTO_COMPACT_MAX_TOKENS_MULTIPLIER = 8
# 自动估算的上限。32768 个输出 token（含推理）经验上几乎总是够用，80 KB 的笔记约 2.7 万个汉字也装得下；
# 不封顶时那份笔记会算出 327680，超过模型的输出上限，请求可能直接被拒绝。
AUTO_COMPACT_MAX_TOKENS_CEILING = 32768

DEFAULT_COMPACT_PROMPT_TEMPLATE = """你是印象卡片模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

下面这段你对群友「{name}」的印象简介太长了：当前 {used}，必须精简到 {limit_label} 以内。
请你以{nickname}的身份、用你的口吻重写这段简介，保留最核心的人物特征与你的态度，让它更精炼有趣。
只输出精简后的简介正文本身，不要输出任何解释、前言或额外说明。

当前简介：
{description}"""

# 冷启动 / 刷新印象。
DEFAULT_COLD_START_MODEL = "planner"
DEFAULT_COLD_START_TEMPERATURE = 0.3
DEFAULT_COLD_START_MAX_TOKENS = 0

DEFAULT_COLD_START_PROMPT_TEMPLATE = """你是印象卡片模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

你要为群友「{name}」{task_intro}一份「好感度档案」。这是一个欢乐向的设定，请完全以你的视角、按你的喜好与脾气来打分，可以主观、可以毒舌、可以偏心，不必客观中立。

评分维度（每项参考 {scale_min}–{scale_max}，{default_score} 为中间值；分数越高表示你越认可该项；加分=奖励、扣分=不满。各维度均为正向表述，允许极端越界）：
{dimensions_doc}

另外单独给一个「{total_label}」整体评分（同样以 {scale_min}–{scale_max} 为参考，可越界）。它是你对 ta 的整体感受，是一个独立的评分，**不是**上面各维度的总和或平均，请单独判断。

关于这个人你已知的信息：
{person_identities}
- 长期记忆（按 ta 的称呼和账号搜到的结果：每条都提到了这个称呼，但也可能同时在说别人，或者说的是另一个同名的人；只参考确实在说 ta 的内容，不必逐条照搬）：
{memory_block}
- 最近的聊天记录：
  - 在聊天记录中，不同的人正在互动，（{nickname}也是一位参与的用户），请注意辨别不同用户的身份。
{recent_chat}
{refresh_guidance}{existing_block}
简介里没有依据的事不要编：不了解 ta 就直说还不熟（语气可以照样俏皮）。
请只输出一个 JSON 对象（不要输出任何额外文字、解释或代码块标记；简介里要引用时用「」，不用英文双引号），格式如下：
{"total": 数字, "scores": {{scores_keys_doc}}, "description": "用你的口吻写的人物简介，{size_limit}字以内"}"""

DEFAULT_REFRESH_GUIDANCE = """【刷新评估】这是一次全面重算，不是微调旧分。请优先依据「印象记忆」与「最近聊天记录」重新判断你对 ta 的真实感受；下方旧档案仅供参考，各项分数与简介都可以明显上升或下降，不要惯性膨胀，也不要死守先入为主的旧印象。"""

DEFAULT_LIGHT_REFRESH_PROMPT_TEMPLATE = """你是印象卡片模块，是名为「{nickname}」的人工智能生命体的一部分。
{nickname}的人格设定：{personality}
{nickname}的表达风格：{reply_style}

这是一次**小幅微调**，不是全面重算。请根据「最近聊天」对群友「{name}」的已有档案做增量调整。
不要给出全新绝对分数；只输出相对变化。没有变化的维度请省略。可以主观、可以毒舌，但优先小步调整。

评分参考区间 {scale_min}–{scale_max}，中间值 {default_score}；实际可越界。各维度均为正向表述。
「{total_label}」是独立的整体评分，不是各维度之和。
{dimensions_doc}

当前档案（这是基准，请在此上加减）：
{current_scores_block}
当前印象笔记：
{current_note}
{note_policy}
关于这个人：
{person_identities}
最近的聊天记录（当前会话、较短窗口）：
  - 请辨别不同用户；{nickname} 也是参与者。
{recent_chat}

请只输出一个 JSON 对象（不要额外文字或代码块标记；笔记里要引用时用「」，不用英文双引号）：
{"deltas": {"total": 数字, "维度key": 数字}, "description": "可选；省略或空字符串表示保留原笔记。若要改笔记，请在原文基础上微调，不要另起炉灶。{size_limit}字以内"}
deltas 里只放需要改的 key（含 total）。"""

# 从 A_Memorix（经 knowledge.search）拉取长期记忆时的默认上限。
DEFAULT_MEMORY_SEARCH_LIMIT = 50
DEFAULT_MEMORY_MAX_ITEMS = 200
DEFAULT_MEMORY_MAX_CHARS = 16384
# 经 knowledge.search 拉长期记忆。仅用 search/aggregate：hybrid/episode/time 在 A_Memorix
# 并行或部分路径下易报 tuple/SQLite 错，且 impression 场景收益有限。
MEMORY_SEARCH_MODES = ("search", "aggregate")

# 系统通知。
DEFAULT_NOTIFY_ENABLED = True
DEFAULT_NOTIFY_DIMENSIONS: list[str] = ["total"]  # ["*"]/["all"] = 所有；[] = 不播报
NOTIFY_ALL_TOKENS = frozenset({"*", "all", "全部"})
DEFAULT_NOTIFY_TEMPLATE = """━━━━━━━━━━━━━━
　【系统通知】数值变动
　对象：{name}
　{dimension}　{delta}
　缘由：{reason}
━━━━━━━━━━━━━━"""

# 头像拉取是插件唯一的出站网络行为。Host 没有「出站网络」这一 capability 可声明，
# 因此这里用固定常量约束以避免 SSRF：协议 / 主机 / 路径全部硬编码，URL 中唯一被替换的
# {user_id} 必须先通过 _is_qq_user_id()（纯 ASCII 数字）校验，调用方无法注入 scheme/host。
QQ_AVATAR_URL_TEMPLATE = "https://q1.qlogo.cn/g?b=qq&nk={user_id}&s=640"
QQ_COMPATIBLE_PLATFORMS = frozenset({"qq", "qqguild", "napcat"})
AVATAR_TIMEOUT_S = 8.0


def _is_qq_user_id(user_id: str) -> bool:
    """仅接受纯 ASCII 数字 QQ 号。str.isdigit() 会放行上标/全角等 Unicode 数字，
    这里收紧为 ASCII，确保拼进固定头像 URL 时不可能产生意外字符。"""
    return user_id.isascii() and user_id.isdigit()

VALID_STATIC_FORMATS = frozenset({"webp", "static_webp", "png", "jpg", "jpeg"})
VALID_ANIMATED_FORMATS = frozenset({"animated_webp", "apng", "gif"})

# 卡片渲染视口（实际像素会再乘 device_scale_factor）。
CARD_VIEWPORT = {"width": 940, "height": 500}
CARD_DEVICE_SCALE = 2.0
CARD_RADAR_SVG_SIZE = 400


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #
def _text_byte_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _text_used(text: str, limit_unit: str) -> str:
    if limit_unit == "bytes":
        return f"{_text_byte_len(text)} 字节"
    return f"{len(text)} 字符"


def _text_within_limit(text: str, limit: int, limit_unit: str) -> bool:
    if limit_unit == "bytes":
        return _text_byte_len(text) <= limit
    return len(text) <= limit


def _limit_label(limit: int, limit_unit: str) -> str:
    return f"{limit} 字节" if limit_unit == "bytes" else f"{limit} 字符"


def _truncate_text(text: str, limit: int, limit_unit: str) -> str:
    if _text_within_limit(text, limit, limit_unit):
        return text
    if limit_unit == "bytes":
        encoded = text.encode("utf-8")
        if len(encoded) <= limit:
            return text
        trimmed = encoded[: max(0, limit - 3)].decode("utf-8", errors="ignore").rstrip()
        return trimmed + "…"
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _name_key(name: str) -> str:
    """认人时比称呼用的样子：大小写、全角半角、空格和符号的差别都不算。只由符号组成的称呼照原样比。"""
    text = str(name or "").strip()
    plain = "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())
    return plain or text


def _names_equal(a: str, b: str) -> bool:
    """两个称呼指不指人时算同一个。谁都能换名字：差一点就算两个人的话，换个写法就顶掉了别人。"""
    left = _name_key(a)
    return bool(left) and left == _name_key(b)


def _normalize_person_target(raw: str) -> str:
    """清理工具/命令传入的人物指称（@、括号、别名前缀等）。"""
    text = str(raw or "").strip()
    if text.startswith("@"):
        text = text[1:].strip()
    if len(text) >= 2 and text[0] in "「『\"'" and text[-1] in "」』\"'":
        text = text[1:-1].strip()
    for prefix in ("别名:", "别名：", "群名片:", "群名片："):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    return text


def _parse_group_cardname_entries(raw: Any) -> list[tuple[str, str]]:
    """从 PersonInfo.group_cardname 解析 (group_id, group_cardname) 列表。"""
    if raw is None:
        return []
    parsed: Any = raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return [("", raw.strip())]
    entries: list[tuple[str, str]] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, Mapping):
                group_id = str(item.get("group_id") or "").strip()
                name = str(item.get("group_cardname") or "").strip()
            else:
                group_id, name = "", str(item or "").strip()
            if name:
                entries.append((group_id, name))
    elif isinstance(parsed, Mapping):
        group_id = str(parsed.get("group_id") or "").strip()
        name = str(parsed.get("group_cardname") or "").strip()
        if name:
            entries.append((group_id, name))
    elif isinstance(parsed, str) and parsed.strip():
        entries.append(("", parsed.strip()))
    return entries


def _platform_user_id_label(platform: str) -> str:
    key = str(platform or "").strip().lower()
    if key in {"qq", "onebot", "napcat", "lagrange"}:
        return "QQ 号"
    if key == "telegram":
        return "Telegram ID"
    if key == "discord":
        return "Discord ID"
    if platform:
        return f"{platform} 用户 ID"
    return "用户 ID"


def _collect_person_identity_items(ref: PersonRef) -> list[tuple[str, str]]:
    """汇总所有可用于指代该群友的身份信息，供冷启动 / 刷新提示词使用。"""
    items: list[tuple[str, str]] = []
    seen_names: set[str] = set()

    def add_name(label: str, value: str) -> None:
        text = str(value or "").strip()
        if not text:
            return
        key = text.casefold()
        if key in seen_names:
            return
        seen_names.add(key)
        items.append((label, text))

    user_id = str(ref.user_id or "").strip()
    if user_id:
        items.append((_platform_user_id_label(ref.platform), user_id))

    add_name("平台昵称", ref.user_nickname)
    add_name("麦麦起的别名", ref.person_name)
    for group_id, card in ref.group_cardname_entries:
        label = f"群名片（群 {group_id}）" if group_id else "群名片"
        add_name(label, card)
    for name in ref.remembered_names:
        # 旧群名片、更早消息里的昵称不这么说：戴着玩过的名字说成是 ta，别人的记忆就算到 ta 头上了
        if name in ref.fact_names:
            add_name("以前的称呼（长期记忆和旧笔记里，这个名字指的就是 ta；最近聊天里叫这个名字的可能是别人）", name)
    person_id = str(ref.person_id or "").strip()
    if person_id and person_id != user_id:
        items.append(("内部人物 ID", person_id))
    return items


def _format_person_identities(ref: PersonRef) -> str:
    items = _collect_person_identity_items(ref)
    if not items:
        return f"（除称呼「{ref.display_name}」外暂无更多身份信息）"
    lines = [f"以下昵称、号码、群名片等均指同一人「{ref.display_name}」（号码和 ID 只用来认人，不要写进简介）："]
    lines.extend(f"- {label}：{value}" for label, value in items)
    return "\n".join(lines)


def _param(name: str, param_type: ToolParamType, description: str, required: bool = False) -> ToolParameterInfo:
    """构造工具参数定义（ToolParameterInfo 只接受关键字参数）。"""
    return ToolParameterInfo(name=name, param_type=param_type, description=description, required=required)


def _render(template: str, **values: Any) -> str:
    """用简单的 ``{key}`` 占位符替换渲染模板（避免 str.format 因花括号炸裂）。"""
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{" + key + "}", str(value))
    return rendered


def _render_card_text_template(template: str, *, bot_name: str, person_name: str) -> str:
    """渲染卡片标题类模板，支持 ``{bot_name}`` / ``{botname}`` / ``{person_name}``。"""
    return (
        template.replace("{bot_name}", bot_name)
        .replace("{botname}", bot_name)
        .replace("{person_name}", person_name)
    )


def _fmt_num(value: float) -> str:
    """好看地格式化分值：整数不带小数，否则保留一位小数。"""
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:.1f}"


def _fmt_scale_range(scale_min: float, scale_max: float) -> str:
    return f"{_fmt_num(scale_min)}–{_fmt_num(scale_max)}"


def _score_guidance_text(
    *,
    default_score: float = DEFAULT_SCORE,
    scale_min: float = DEFAULT_SCALE_MIN,
    scale_max: float = DEFAULT_SCALE_MAX,
) -> str:
    return (
        f"各维度与好感度本身的默认中间值都是 {_fmt_num(default_score)}；"
        f"虽无硬性上下限，但一般会在 {_fmt_scale_range(scale_min, scale_max)} 之间浮动，"
        f"少数情况可故意越界以达成夸张效果。"
        "所有子项均为「越高越好」的正向表述：加分表示认可，扣分表示不满。"
        "好感度是一个独立的整体评分，并非各维度之和或平均。"
    )


_SCORE_GUIDANCE_FOR_TOOLS = _score_guidance_text()

# 群聊里宿主不告诉工具是谁在说话（user_id 为空），只有私聊能从会话得知对方是谁。
_TARGET_PARAM_DESCRIPTION = "对象：QQ 号(user_id)、昵称、别名或群名片；群聊里必须写明，只有私聊可省略（=对方）"
_CARD_NOT_SENT = "印象卡片没有发出去：宿主没能把它送到聊天里。"
_REFRESHED_BUT = "印象已刷新，但"  # 刷新成了以后发卡没成：分数已经是新的，要说出来


def _not_refreshed_text(name: str) -> str:
    return f"对 {name} 的印象没有刷新：模型没有给出可用的结果，档案没有改动。"


def _fmt_delta(value: float) -> str:
    """带符号格式化增量。"""
    sign = "+" if value >= 0 else ""
    return f"{sign}{_fmt_num(value)}"


def _html_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _parse_color(value: str, default: tuple[int, int, int, int] = (18, 19, 26, 255)) -> tuple[int, int, int, int]:
    """解析 #RGB / #RRGGBB / #RRGGBBAA 颜色，失败返回默认。"""
    raw = str(value or "").strip().lstrip("#")
    try:
        if len(raw) == 3:
            r, g, b = (int(c * 2, 16) for c in raw)
            return r, g, b, 255
        if len(raw) == 6:
            return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16), 255
        if len(raw) == 8:
            return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16), int(raw[6:8], 16)
    except ValueError:
        pass
    return default


def _extract_json_object(text: str) -> Optional[dict[str, Any]]:
    """从可能含多余文字的 LLM 输出中提取第一个 JSON 对象。"""
    if not text:
        return None
    text = text.strip()
    # 去掉 ```json ... ``` 包裹
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        candidate = text[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _finite_number(value: Any) -> Optional[float]:
    """转成有限的数；转不了或是 inf / nan 时返回 None。这两种值写进档案，卡片和提醒就都画不出来了。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _coerce_float(value: Any, default: float) -> float:
    number = _finite_number(value)
    return default if number is None else number


def should_light_nudge_on_card(*, enabled: bool, has_record: bool) -> bool:
    return bool(enabled) and bool(has_record)


def parse_nudge_payload(
    parsed: Optional[Mapping[str, Any]],
    *,
    allowed_keys: frozenset[str],
    max_abs_delta: float,
    labels: Mapping[str, str] = {},
) -> tuple[dict[str, float], Optional[str]]:
    """取出模型给的增量和简介。

    labels 是 {显示名: key}：模型常把「活跃」当成 key 写，或照提示词写成「vitality（活跃）」。本来就是 key 的照 key 认。
    """
    if not isinstance(parsed, Mapping):
        return {}, None
    raw_deltas = parsed.get("deltas")
    forms = {**labels, **{f"{key}（{label}）": key for label, key in labels.items()}}
    deltas: dict[str, float] = {}
    if isinstance(raw_deltas, Mapping):
        for key, value in raw_deltas.items():
            name = str(key).strip()
            if name not in allowed_keys:
                name = forms.get(name, name)
            if name not in allowed_keys:
                continue
            num = _finite_number(value)
            if num is None:
                continue
            if max_abs_delta > 0:
                limit = float(max_abs_delta)
                num = max(-limit, min(limit, num))
            if num == 0:
                continue
            deltas[name] = num
    description_raw = parsed.get("description")
    description: Optional[str]
    if description_raw is None:
        description = None
    else:
        text = str(description_raw).strip()
        description = text or None
    return deltas, description


_RADAR_TOP_N_PATTERN = re.compile(
    r"(?:^|\s)(?:雷达|radar|top_n|雷达数|雷达维度)[:：]\s*(?P<spec>\d+)\s*$",
    re.IGNORECASE,
)


def _parse_radar_top_n_arg(text: str) -> tuple[str, str]:
    """从命令 target 参数里拆出对象指称与雷达 top_n（如「雷达:5」）。"""
    raw = str(text or "").strip()
    if not raw:
        return "", ""
    match = _RADAR_TOP_N_PATTERN.search(raw)
    if not match:
        return raw, ""
    spec = str(match.group("spec") or "").strip()
    clean = (raw[: match.start()] + raw[match.end() :]).strip()
    return clean, spec


# --------------------------------------------------------------------------- #
# SVG 生成（几何在 Python，配色由各 HTML 模板的 CSS 类控制）
# --------------------------------------------------------------------------- #
def select_radar_dimensions(
    scored_pairs: list[tuple[str, float]],
    *,
    top_n: int,
) -> list[tuple[str, float]]:
    """挑选雷达图维度：默认取得分最高的 N 项；若有负分则改为最高 N-1 项 + 最低 1 项。"""
    n = max(1, int(top_n or 1))
    if not scored_pairs:
        return []

    min_entry = min(scored_pairs, key=lambda item: (item[1], item[0]))
    has_negative = min_entry[1] < 0
    high_count = max(0, n - 1) if has_negative else n

    chosen: list[tuple[str, float]] = []
    chosen_labels: set[str] = set()
    min_label = min_entry[0]
    for label, score in sorted(scored_pairs, key=lambda item: item[1], reverse=True):
        if has_negative and label == min_label:
            continue
        if len(chosen) >= high_count:
            break
        chosen.append((label, score))
        chosen_labels.add(label)

    if has_negative and min_label not in chosen_labels:
        chosen.append(min_entry)

    chosen_labels = {label for label, _ in chosen}
    return [(label, score) for label, score in scored_pairs if label in chosen_labels]


def _radar_sector_class(v0: float, v1: float, *, scale_min: float, scale_max: float) -> str:
    """按相邻两维分值决定扇区着色类。"""
    if v0 < scale_min or v1 < scale_min:
        return "radar-sector-neg"
    if v0 > scale_max or v1 > scale_max:
        return "radar-sector-over"
    return "radar-sector-pos"


def build_radar_svg(
    dims: list[tuple[str, float]],
    scale_max: float,
    size: int = 360,
    *,
    scale_min: float = DEFAULT_SCALE_MIN,
) -> str:
    """生成属性雷达图 SVG。

    数值线性映射半径：scale_min 在圆心、scale_max 在外环；低于 scale_min 穿过圆心凹陷，
    超过 scale_max 顶出外环。

    相邻维度围成的扇区分别上色（负值标红、超高标亮、其余为主题色），
    再叠加上层轮廓线与顶点。

    使用的 CSS 类（由模板着色）：grid、axis、radar-sector-pos/neg/over、
    radar-stroke、radar-vertex、axis-label、axis-value。
    """
    n = len(dims)
    span = scale_max - scale_min
    if n == 0 or span <= 0:
        return ""

    # 几何：外环尽量大、viewBox 贴紧标签边界，避免缩放后四周留白。
    outer = size * 0.39
    label_r = outer + size * 0.044
    text_pad = size * 0.05
    top_pad = text_pad + size * 0.022
    half_w = label_r + text_pad
    half_h = label_r + top_pad
    cx = half_w
    cy = half_h
    view_w = 2 * half_w
    view_h = 2 * half_h

    def angle(i: int) -> float:
        return -math.pi / 2.0 + 2.0 * math.pi * i / n

    def point(value: float, i: int) -> tuple[float, float]:
        r = outer * ((value - scale_min) / span)
        a = angle(i)
        return cx + r * math.cos(a), cy + r * math.sin(a)

    parts: list[str] = [
        f'<svg viewBox="0 0 {view_w:.1f} {view_h:.1f}" xmlns="http://www.w3.org/2000/svg" '
        f'overflow="visible" preserveAspectRatio="xMidYMid meet">'
    ]

    # 扇区填色（先于网格绘制，作为底色）
    for i in range(n):
        v0 = dims[i][1]
        v1 = dims[(i + 1) % n][1]
        x0, y0 = point(v0, i)
        x1, y1 = point(v1, (i + 1) % n)
        sector_cls = _radar_sector_class(v0, v1, scale_min=scale_min, scale_max=scale_max)
        parts.append(
            f'<polygon class="{sector_cls}" '
            f'points="{cx:.1f},{cy:.1f} {x0:.1f},{y0:.1f} {x1:.1f},{y1:.1f}" />'
        )

    # 网格环：外环（scale_max）与中间环（量程中点）
    mid_value = scale_min + span / 2.0
    for ring_value in (scale_max, mid_value):
        ring_pts = []
        for i in range(n):
            x, y = point(ring_value, i)
            ring_pts.append(f"{x:.1f},{y:.1f}")
        parts.append(f'<polygon class="grid" points="{" ".join(ring_pts)}" />')

    # 轴线
    for i in range(n):
        x, y = point(scale_max, i)
        parts.append(f'<line class="axis" x1="{cx:.1f}" y1="{cy:.1f}" x2="{x:.1f}" y2="{y:.1f}" />')

    # 数据轮廓（仅描边，不填充）
    data_pts = []
    for i, (_, value) in enumerate(dims):
        x, y = point(value, i)
        data_pts.append(f"{x:.1f},{y:.1f}")
    parts.append(f'<polygon class="radar-stroke" fill="none" points="{" ".join(data_pts)}" />')

    # 顶点
    for i, (_, value) in enumerate(dims):
        x, y = point(value, i)
        parts.append(f'<circle class="radar-vertex" cx="{x:.1f}" cy="{y:.1f}" r="{size*0.012:.1f}" />')

    # 标签与数值
    for i, (label, value) in enumerate(dims):
        a = angle(i)
        lx = cx + label_r * math.cos(a)
        ly = cy + label_r * math.sin(a)
        anchor = "middle"
        if math.cos(a) > 0.25:
            anchor = "start"
        elif math.cos(a) < -0.25:
            anchor = "end"
        dy = 0.0
        if math.sin(a) < -0.4:
            dy = -2.0
        elif math.sin(a) > 0.4:
            dy = size * 0.012
        parts.append(
            f'<text class="axis-label" x="{lx:.1f}" y="{ly + dy:.1f}" '
            f'text-anchor="{anchor}">{_html_escape(label)} '
            f'<tspan class="axis-value">{_html_escape(_fmt_num(value))}</tspan></text>'
        )

    parts.append("</svg>")
    return "".join(parts)


def build_gauge_bar_svg(
    total: float,
    scale_max: float,
    scale_min: float = 0.0,
    width: int = 640,
    height: int = 64,
) -> str:
    """生成好感度横向量表条 SVG（一条，非环形，可双向越界）。

    ``scale_min..scale_max``（默认 0..10）是标准量谱区间；填充与游标不做夹边，
    可越过条带两端甚至溢出视口（``overflow: visible``）。

    使用的 CSS 类：gauge-bar-track、gauge-bar-fill、gauge-bar-neg、gauge-bar-over、
    gauge-bar-knob。
    """
    if scale_max <= scale_min:
        scale_max = scale_min + DEFAULT_SCALE_MAX
    span = scale_max - scale_min

    x_zero = width * 0.08  # 数值 == scale_min
    x_full = width * 0.92  # 数值 == scale_max
    unit = (x_full - x_zero) / span

    bar_h = height * 0.38
    bar_y = height * 0.31
    cy = bar_y + bar_h / 2.0
    r = bar_h / 2.0

    def coord(value: float) -> float:
        return x_zero + (value - scale_min) * unit

    raw_x = coord(total)

    parts: list[str] = [
        f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" '
        f'style="overflow:visible">'
    ]

    # 标准量谱轨道（仅 0..scale_max，无两侧延伸阴影）
    parts.append(
        f'<rect class="gauge-bar-track" x="{x_zero:.1f}" y="{bar_y:.1f}" '
        f'width="{x_full - x_zero:.1f}" height="{bar_h:.1f}" rx="{r:.1f}" />'
    )

    # 填充（可越过轨道端点）
    if total >= scale_min:
        end_x = raw_x
        if end_x > x_zero:
            fill_end = max(end_x, x_zero)
            parts.append(
                f'<rect class="gauge-bar-fill" x="{x_zero:.1f}" y="{bar_y:.1f}" '
                f'width="{fill_end - x_zero:.1f}" height="{bar_h:.1f}" rx="{r:.1f}" />'
            )
        if total > scale_max and end_x > x_full:
            parts.append(
                f'<rect class="gauge-bar-over" x="{x_full:.1f}" y="{bar_y:.1f}" '
                f'width="{end_x - x_full:.1f}" height="{bar_h:.1f}" rx="{r:.1f}" />'
            )
    elif raw_x < x_zero:
        parts.append(
            f'<rect class="gauge-bar-neg" x="{raw_x:.1f}" y="{bar_y:.1f}" '
            f'width="{x_zero - raw_x:.1f}" height="{bar_h:.1f}" rx="{r:.1f}" />'
        )

    # 数值游标（不夹边）
    parts.append(f'<circle class="gauge-bar-knob" cx="{raw_x:.1f}" cy="{cy:.1f}" r="{bar_h*0.62:.1f}" />')

    parts.append("</svg>")
    return "".join(parts)


def _embedded_font_face_css() -> str:
    """从插件内置 woff2 生成 @font-face（data URI），渲染不依赖外网。"""
    global _FONT_FACE_CSS_CACHE
    if _FONT_FACE_CSS_CACHE is not None:
        return _FONT_FACE_CSS_CACHE

    rules: list[str] = []
    font_dir = _PLUGIN_ROOT / "assets" / "fonts"
    for weight, filename in _CARD_FONT_FILES:
        path = font_dir / filename
        if not path.is_file():
            continue
        b64 = b64encode(path.read_bytes()).decode("ascii")
        rules.append(
            "@font-face{"
            "font-family:'Noto Sans SC';"
            f"font-weight:{weight};font-style:normal;font-display:swap;"
            f"src:url(data:font/woff2;base64,{b64}) format('woff2');"
            "}"
        )
    _FONT_FACE_CSS_CACHE = f"<style>{''.join(rules)}</style>" if rules else ""
    return _FONT_FACE_CSS_CACHE


def _wrap_card_html_for_render(fragment: str) -> str:
    """包成完整 HTML 文档并注入内置中文字体（Playwright 渲染用，无需外网）。"""
    return (
        '<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f"{_embedded_font_face_css()}"
        "</head><body>"
        f"{fragment}"
        "</body></html>"
    )


def build_legend_html(dims: list[tuple[str, float]]) -> str:
    """生成雷达图维度图例（类：dim-legend、legend-item、legend-name、legend-val）。"""
    if not dims:
        return ""
    items = []
    for label, value in dims:
        items.append(
            '<div class="legend-item">'
            f'<span class="legend-name">{_html_escape(label)}</span>'
            f'<span class="legend-val">{_html_escape(_fmt_num(value))}</span>'
            "</div>"
        )
    return f'<div class="dim-legend">{"".join(items)}</div>'


# --------------------------------------------------------------------------- #
# 图片处理（render 只出 PNG；动图来源于「头像本身是动图」，否则输出静态单张）
# --------------------------------------------------------------------------- #
def _flatten(img: Any, bg: tuple[int, int, int, int]) -> Any:
    """把 RGBA 图压到不透明背景上，返回 RGB。"""
    from PIL import Image

    background = Image.new("RGBA", img.size, bg[:3] + (255,))
    return Image.alpha_composite(background, img).convert("RGB")


def extract_avatar_frames(
    avatar_bytes: bytes,
    *,
    max_frames: int,
    fallback_duration_ms: int,
) -> tuple[list[Any], list[int], bool]:
    """解析头像，返回 (帧列表 RGBA, 每帧时长 ms, 是否动图)。

    静态头像返回单帧、时长 [0]、is_animated=False；多帧头像超过 max_frames 时均匀抽样。
    解析失败返回 ([], [], False)。
    """
    from PIL import Image

    try:
        img = Image.open(BytesIO(avatar_bytes))
    except Exception:
        return [], [], False

    frame_total = int(getattr(img, "n_frames", 1) or 1)
    animated = bool(getattr(img, "is_animated", False)) and frame_total > 1
    if not animated:
        return [img.convert("RGBA")], [0], False

    all_frames: list[Any] = []
    all_durations: list[int] = []
    for index in range(frame_total):
        try:
            img.seek(index)
        except EOFError:
            break
        all_frames.append(img.convert("RGBA"))
        all_durations.append(int(img.info.get("duration", 0) or fallback_duration_ms))

    if len(all_frames) <= 1:
        return all_frames or [img.convert("RGBA")], [0], False

    if len(all_frames) <= max_frames:
        return all_frames, all_durations, True

    # 帧太多：均匀抽样，并把总时长摊到抽出的帧上
    step = len(all_frames) / max_frames
    picked = [all_frames[int(k * step)] for k in range(max_frames)]
    per = max(20, sum(all_durations) // max_frames)
    return picked, [per] * max_frames, True


def _chroma_mask(base_rgba: Any) -> tuple[Any, Optional[tuple[int, int, int, int]]]:
    """从底图中提取洋红色键区域，返回 (mask L, bbox)。

    mask 值 = 像素的「洋红强度」(min(R,B)-G)，越接近纯洋红越接近 255，
    天然带抗锯齿过渡，贴图时不会有硬边。
    """
    from PIL import ImageChops

    r, g, b, _a = base_rgba.split()
    magenta = ImageChops.subtract(ImageChops.darker(r, b), g)  # clamp 到 [0,255]
    mask = magenta.point(lambda v: 0 if v < 40 else (255 if v > 130 else int((v - 40) * 255 / 90)))
    return mask, mask.getbbox()


def composite_avatar_over_card(base_rgba: Any, avatar_rgba: Any) -> Any:
    """把单帧头像贴进底图的色键洞里（形状由色键区域决定，贴合任意圆角/边框）。"""
    from PIL import Image, ImageOps

    mask, box = _chroma_mask(base_rgba)
    if box is None:
        return base_rgba.copy()
    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    # cover 裁剪到洞的尺寸；先把可能透明的头像压到白底，避免透出洋红
    fitted = ImageOps.fit(avatar_rgba.convert("RGBA"), (w, h), method=Image.LANCZOS)
    fitted = Image.alpha_composite(Image.new("RGBA", (w, h), (255, 255, 255, 255)), fitted)
    layer = Image.new("RGBA", base_rgba.size, (0, 0, 0, 0))
    layer.paste(fitted, (x0, y0))
    return Image.composite(layer, base_rgba, mask)


def _save_static(base_rgba: Any, fmt: str, jpg_quality: int, webp_quality: int, bg: tuple) -> tuple[bytes, str]:
    """保存为静态图，返回 (bytes, mime)。"""
    buf = BytesIO()
    fmt = (fmt or DEFAULT_STATIC_FORMAT).strip().lower()
    if fmt not in VALID_STATIC_FORMATS:
        fmt = DEFAULT_STATIC_FORMAT
    if fmt == "png":
        base_rgba.save(buf, format="PNG")
        return buf.getvalue(), "image/png"
    if fmt in ("jpg", "jpeg"):
        _flatten(base_rgba, bg).save(buf, format="JPEG", quality=max(1, min(100, jpg_quality)), optimize=True)
        return buf.getvalue(), "image/jpeg"
    # webp / static_webp
    base_rgba.save(buf, format="WEBP", quality=max(1, min(100, webp_quality)), method=6)
    return buf.getvalue(), "image/webp"


def encode_static_card(
    png_bytes: bytes,
    *,
    static_format: str,
    jpg_quality: int,
    webp_quality: int,
    background_color: str,
) -> tuple[bytes, str]:
    """渲染好的卡片 PNG → 静态目标格式。"""
    from PIL import Image

    base = Image.open(BytesIO(png_bytes)).convert("RGBA")
    return _save_static(base, static_format, jpg_quality, webp_quality, _parse_color(background_color))


def encode_animated_card(
    base_png_bytes: bytes,
    avatar_frames: list[Any],
    durations: list[int],
    *,
    animated_format: str,
    loop: int,
    webp_quality: int,
    background_color: str,
) -> tuple[bytes, str]:
    """底图（头像位置为色键）+ 头像各帧 → 动图。逐帧把头像帧贴进卡片色键区域。"""
    from PIL import Image

    base = Image.open(BytesIO(base_png_bytes)).convert("RGBA")
    bg = _parse_color(background_color)
    frames = [composite_avatar_over_card(base, frame) for frame in avatar_frames]
    if not frames:
        return _save_static(base, DEFAULT_STATIC_FORMAT, DEFAULT_JPG_QUALITY, webp_quality, bg)
    durs = [max(20, int(d) or 80) for d in (durations or [80] * len(frames))]
    if len(durs) < len(frames):
        durs += [durs[-1]] * (len(frames) - len(durs))

    fmt = (animated_format or DEFAULT_ANIMATED_FORMAT).strip().lower()
    if fmt not in VALID_ANIMATED_FORMATS:
        fmt = DEFAULT_ANIMATED_FORMAT
    buf = BytesIO()

    if fmt == "apng":
        frames[0].save(
            buf, format="PNG", save_all=True, append_images=frames[1:],
            duration=durs, loop=max(0, loop), default_image=False,
        )
        return buf.getvalue(), "image/apng"

    if fmt == "gif":
        gif_frames = [_flatten(f, bg).convert("P", palette=Image.ADAPTIVE) for f in frames]
        gif_frames[0].save(
            buf, format="GIF", save_all=True, append_images=gif_frames[1:],
            duration=durs, loop=max(0, loop), disposal=2, optimize=False,
        )
        return buf.getvalue(), "image/gif"

    # animated_webp（默认）
    frames[0].save(
        buf, format="WEBP", save_all=True, append_images=frames[1:],
        duration=durs, loop=max(0, loop), quality=max(1, min(100, webp_quality)), method=4,
    )
    return buf.getvalue(), "image/webp"


# --------------------------------------------------------------------------- #
# 配置模型
# --------------------------------------------------------------------------- #
class PluginSectionConfig(PluginConfigBase):
    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    enabled: bool = Field(default=True, description="是否启用插件")
    config_version: str = Field(default=CURRENT_CONFIG_VERSION, description="配置版本")


class DimensionConfig(PluginConfigBase):
    """单个好感度子项维度。"""

    key: str = Field(default="", description="维度唯一 key（改 label 不会丢数据，改 key 视为新维度）")
    label: str = Field(default="", description="维度显示名")
    description: str = Field(default="", description="维度含义（仅用于喂给 LLM 打分时参考）")


class GeneralSectionConfig(PluginConfigBase):
    __ui_label__ = "好感度"
    __ui_icon__ = "heart"
    __ui_order__ = 1

    total_label: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_TOTAL_LABEL},
        description="好感度整体评分的显示名。",
    )
    default_score: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_SCORE)},
        description="一切默认值 / 中间值（未生成、未评分、新增维度都用它）。",
    )
    scale_max: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_SCALE_MAX)},
        description="图表显示刻度上限（仅影响显示比例，实际数值无上下限，可越界）。",
    )
    scale_min: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_SCALE_MIN)},
        description="图表显示刻度下限（仅作参考标注）。",
    )
    allow_query_others: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否允许通过 @某人 / 名字 查询他人的卡片（false 则只能查自己）。",
    )
    radar_top_n: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_RADAR_TOP_N)},
        description="雷达图最多显示几项：默认取得分最高的 N 项；若有负分则显示最高 N-1 项与最低 1 项。",
    )
    recent_messages_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_RECENT_MESSAGES_LIMIT)},
        description="冷启动 / 刷新印象时参考的最近聊天条数。",
    )
    llm_rpc_timeout_ms: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LLM_RPC_TIMEOUT_MS)},
        description="本插件所有 llm.generate 调用的 cap.call RPC 超时（毫秒）。冷启动/刷新印象与简介精简共用；留空默认 120000（120 秒）。Host 未指定时默认仅 30 秒。",
    )
    prune_removed_dimensions: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "false"},
        description="从配置删除某维度时，是否同时从数据库清掉该维度的历史分值（默认保留）。",
    )
    store_path: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_STORE_PATH},
        description="SQLite 数据文件路径；相对路径从插件的数据目录 data/plugins/com.0-hz.impression-card/ 算起（跨私聊/群聊共用）。",
    )
    admin_qq_ids: list[str] | None = Field(
        default=None,
        json_schema_extra={"placeholder": "[]"},
        description="管理员 QQ 号列表；配合 refresh_admin_only 限制谁可使用 /刷新印象。",
    )
    refresh_admin_only: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否仅管理员可使用 /刷新印象（默认 true；/卡片 不受限；新用户查卡触发的冷启动也不受限）。",
    )
    dimensions: list[DimensionConfig] | None = Field(
        default=None,
        description="好感度子项维度列表（可任意多项）；留空使用内置默认集。TOML 中仍可用根级 [[dimensions]]。",
    )


class CardSectionConfig(PluginConfigBase):
    __ui_label__ = "卡片外观"
    __ui_icon__ = "id-card"
    __ui_order__ = 2

    card_title: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_CARD_TITLE},
        description="卡片顶部居中标题。支持占位符 {bot_name}、{person_name}（渲染时替换）。",
    )
    card_template: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_CARD_TEMPLATE},
        description="卡片 HTML 模板路径，相对插件目录解析。内置 assets/parchment.html（羊皮纸）、assets/holo.html（全息科技）、assets/cute.html（可爱贴纸）；可指向自己的 html 自定义。",
    )


class ImageSectionConfig(PluginConfigBase):
    __ui_label__ = "图片格式"
    __ui_icon__ = "image"
    __ui_order__ = 3

    static_format: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_STATIC_FORMAT},
        description="静态卡片的输出格式：webp / png / jpg。（头像不是动图时用这个。）",
    )
    animated_format: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_ANIMATED_FORMAT},
        description="动图卡片的输出格式：animated_webp / apng / gif。（仅当头像本身是动图时才出动图。）",
    )
    fetch_avatar: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description=(
            "是否联网拉取 QQ 头像（GET https://q1.qlogo.cn 固定地址，仅凭 QQ 号）。"
            " false 则完全离线、卡面用占位头像，不发起任何出站请求。"
        ),
    )
    animate_with_avatar: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="头像是动图时是否把卡片也做成动图（false 则永远输出静态、只取头像首帧）。",
    )
    max_avatar_frames: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MAX_AVATAR_FRAMES)},
        description="动图头像最多取多少帧（超过则均匀抽样，控制体积与耗时）。",
    )
    avatar_frame_fallback_ms: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_AVATAR_FRAME_FALLBACK_MS)},
        description="头像帧本身未带时长时的兜底每帧时长（毫秒）。",
    )
    loop: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LOOP)},
        description="动图循环次数，0 为无限循环。",
    )
    jpg_quality: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_JPG_QUALITY)},
        description="jpg 输出质量（1-100）。",
    )
    webp_quality: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_WEBP_QUALITY)},
        description="webp 输出质量（1-100）。",
    )
    background_color: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_BACKGROUND_COLOR},
        description="jpg / gif 这类无透明通道格式的填充底色（#RRGGBB）。",
    )
    send_as_emoji: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "false"},
        description="是否走「表情」通道发送（部分适配器表情通道动图更稳）；默认走图片通道。",
    )


class DescriptionSectionConfig(PluginConfigBase):
    __ui_label__ = "人物简介"
    __ui_icon__ = "file-text"
    __ui_order__ = 4

    size_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_DESCRIPTION_SIZE_LIMIT)},
        description="卡面印象笔记字符上限；persistent_impression 开启时超出会在发卡时用 LLM 精简显示（不改库）。",
    )
    impression_note_size_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_IMPRESSION_NOTE_SIZE_LIMIT)},
        description="印象笔记存储字节上限（UTF-8）；persistent_impression 开启时超出后强制 LLM 精简并写回数据库。",
    )
    persistent_impression: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description=(
            "持久化印象笔记：库中可累积长文（受 impression_note_size_limit 约束）；"
            "发卡时若超 size_limit 则 LLM 精简卡面显示而不改库，刷新和微调也只改分数、不换掉它。"
        ),
    )
    compact_model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_COMPACT_MODEL},
        description="精简简介使用的 LLM：Host 任务名（utils/planner/replyer）或 [[models]] 里的具体模型名。",
    )
    compact_temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COMPACT_TEMPERATURE)},
        description="精简简介的采样温度。",
    )
    compact_max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COMPACT_MAX_TOKENS)},
        description="精简简介的最大 token；0 表示自动按上限估算（最多 32768）。",
    )
    max_compact_attempts: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MAX_COMPACT_ATTEMPTS)},
        description="精简仍超限时的最大重试次数。",
    )
    compact_prompt_template: str = Field(
        default="",
        json_schema_extra={"placeholder": DEFAULT_COMPACT_PROMPT_TEMPLATE},
        description="精简简介的提示词模板。占位符：{nickname}{personality}{reply_style}{name}{used}{limit_label}{description}。",
    )


class ColdStartSectionConfig(PluginConfigBase):
    __ui_label__ = "冷启动/刷新"
    __ui_icon__ = "sparkles"
    __ui_order__ = 5

    model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": DEFAULT_COLD_START_MODEL},
        description="冷启动 / 刷新印象使用的 LLM：Host 任务名或 [[models]] 里的具体模型名。",
    )
    temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COLD_START_TEMPERATURE)},
        description="冷启动 / 刷新的采样温度（高一点更有个性）。",
    )
    max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COLD_START_MAX_TOKENS)},
        description="冷启动 / 刷新的最大 token；0 为自动。",
    )
    prompt_template: str = Field(
        default="",
        json_schema_extra={"placeholder": DEFAULT_COLD_START_PROMPT_TEMPLATE},
        description="冷启动 / 刷新提示词模板。占位符：{nickname}{personality}{reply_style}{name}{task_intro}{total_label}{default_score}{scale_min}{scale_max}{dimensions_doc}{scores_keys_doc}{person_identities}{user_nickname}{group_cardname}{memory_points}{memory_block}{recent_chat}{refresh_guidance}{existing_block}{size_limit}。",
    )
    memory_search_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MEMORY_SEARCH_LIMIT)},
        description="每次 knowledge.search 返回条数上限（多种检索模式会多次调用；条目短时可主要调 memory_max_items）。",
    )
    memory_max_items: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MEMORY_MAX_ITEMS)},
        description="写入提示词的长期记忆条目总数上限（合并去重后）。",
    )
    memory_max_chars: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_MEMORY_MAX_CHARS)},
        description="写入提示词的长期记忆总字符上限（极少触顶时可只调 memory_max_items）。",
    )
    refresh_guidance: str = Field(
        default="",
        json_schema_extra={"placeholder": DEFAULT_REFRESH_GUIDANCE},
        description="仅刷新印象时插入的评估指引；留空则用内置默认。",
    )
    refresh_temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_COLD_START_TEMPERATURE)},
        description="仅刷新印象时使用的采样温度；留空则沿用 temperature。",
    )


class NotifySectionConfig(PluginConfigBase):
    __ui_label__ = "系统通知"
    __ui_icon__ = "bell"
    __ui_order__ = 6

    enabled: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="加减分时是否发送【系统通知】消息。",
    )
    notify_dimensions: list[str] | None = Field(
        default=None,
        json_schema_extra={"placeholder": '["total"]'},
        description='播报哪些维度变化：["total"] 只播报好感度；["*"] 播报所有；[] 不播报。维度用 key 或 total。',
    )
    notify_template: str = Field(
        default="",
        json_schema_extra={"placeholder": DEFAULT_NOTIFY_TEMPLATE},
        description="系统通知文案模板。占位符：{name}{dimension}{delta}{reason}{nickname}；可选 {new_value}。",
    )


class LightRefreshSectionConfig(PluginConfigBase):
    __ui_label__ = "查询微调"
    __ui_icon__ = "sparkle"
    __ui_order__ = 7

    enabled: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "false"},
        description="查询 /卡片 时是否先用小上下文 LLM 微调分值与简介。默认关闭（后台由定期提醒更新）；开启则每次查询都会微调。",
    )
    recent_messages_limit: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LIGHT_RECENT_MESSAGES_LIMIT)},
        description="微调时参考的最近聊天条数（当前聊天流）。",
    )
    recent_hours: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LIGHT_RECENT_HOURS)},
        description="微调时只看最近多少小时的聊天。",
    )
    model: str | None = Field(
        default=None,
        json_schema_extra={"placeholder": "planner"},
        description="微调使用的 LLM：Host 任务名或具体模型名；留空则沿用 cold_start.model。",
    )
    temperature: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LIGHT_TEMPERATURE)},
        description="微调采样温度。",
    )
    max_tokens: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LIGHT_MAX_TOKENS)},
        description="微调最大 token；0 为自动。",
    )
    max_abs_delta: float | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_LIGHT_MAX_ABS_DELTA)},
        description="单次每个维度增量绝对值上限；0 表示不限制。",
    )
    prompt_template: str = Field(
        default="",
        json_schema_extra={"placeholder": ""},
        description="微调提示词模板；留空使用内置默认。",
    )


class ProactiveSectionConfig(PluginConfigBase):
    __ui_label__ = "定期提醒"
    __ui_icon__ = "clock"
    __ui_order__ = 8

    enabled: bool | None = Field(
        default=None,
        json_schema_extra={"placeholder": "true"},
        description="是否定期向麦麦规划器提醒检查印象卡片（与查询微调开关独立）。",
    )
    interval_hours: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_PROACTIVE_INTERVAL_HOURS)},
        description="每个聊天流的提醒间隔（小时）。只对间隔内有过消息的聊天触发。",
    )
    poll_seconds: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_PROACTIVE_POLL_SECONDS)},
        description="扫描聊天流的间隔（秒）。",
    )
    max_briefing_people: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_PROACTIVE_MAX_BRIEFING_PEOPLE)},
        description="写入规划器简报的最近发言者人数上限。",
    )
    max_streams_per_tick: int | None = Field(
        default=None,
        json_schema_extra={"placeholder": str(DEFAULT_PROACTIVE_MAX_STREAMS_PER_TICK)},
        description="每次扫描最多唤醒多少个聊天流。",
    )
    intent_template: str = Field(
        default="",
        description="proactive.trigger 的 intent 模板；留空使用内置默认。",
    )
    briefing_template: str = Field(
        default="",
        description="注入规划器上下文的简报模板；留空使用内置默认。",
    )


class AffinityPluginConfig(PluginConfigBase):
    """插件完整配置。"""

    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    general: GeneralSectionConfig = Field(default_factory=GeneralSectionConfig)
    card: CardSectionConfig = Field(default_factory=CardSectionConfig)
    image: ImageSectionConfig = Field(default_factory=ImageSectionConfig)
    description: DescriptionSectionConfig = Field(default_factory=DescriptionSectionConfig)
    cold_start: ColdStartSectionConfig = Field(default_factory=ColdStartSectionConfig)
    notify: NotifySectionConfig = Field(default_factory=NotifySectionConfig)
    light_refresh: LightRefreshSectionConfig = Field(default_factory=LightRefreshSectionConfig)
    proactive: ProactiveSectionConfig = Field(default_factory=ProactiveSectionConfig)


# --------------------------------------------------------------------------- #
# 配置落盘辅助（与塑料内存条一致：空壳恢复 + 去 None 持久化）
# --------------------------------------------------------------------------- #
def _migrate_config_dict(config: Mapping[str, Any]) -> dict[str, Any]:
    """迁移旧配置：根级 ``[[dimensions]]``、``commands_admin_only`` → 新字段。"""
    cfg = dict(config)
    general = cfg.get("general")
    if isinstance(general, dict):
        general = dict(general)
    else:
        general = None

    root_dims = cfg.pop("dimensions", None)
    if root_dims is not None:
        if general is None:
            general = {}
        if general.get("dimensions") is None:
            general["dimensions"] = root_dims

    if general is not None:
        if "refresh_admin_only" not in general and "commands_admin_only" in general:
            general["refresh_admin_only"] = general.pop("commands_admin_only")
        cfg["general"] = general

    return cfg


def _hoist_dimensions_for_toml(config: Mapping[str, Any]) -> dict[str, Any]:
    """写回 TOML 时把 ``general.dimensions`` 提升为根级 ``[[dimensions]]``。"""
    result = dict(config)
    general = result.get("general")
    if not isinstance(general, dict):
        return result
    general = dict(general)
    dims = general.pop("dimensions", None)
    result["general"] = general
    if dims is not None:
        result["dimensions"] = dims
    return result


# --------------------------------------------------------------------------- #
# 生效配置解析（None / 空 = 跟随代码默认）
# --------------------------------------------------------------------------- #
def component_rpc_timeout_ms(llm_rpc_timeout_ms: int) -> int:
    """Host 调用本插件组件时的等待上限：按评分一次、精简一次来算，再加 10 秒。"""
    return 2 * int(llm_rpc_timeout_ms) + COMPONENT_RPC_HEADROOM_MS


def _eint(value: int | None, default: int, *, minimum: int | None = None) -> int:
    if value is None:
        return default
    result = int(value)
    if minimum is not None:
        result = max(minimum, result)
    return result


def _efloat(value: float | None, default: float) -> float:
    return default if value is None else float(value)


def _estr(value: str | None, default: str) -> str:
    if value is None or not str(value).strip():
        return default
    return str(value).strip()


def resolve_llm_route(
    configured: str,
    available_tasks: Sequence[str] | None,
) -> tuple[str | None, str | None]:
    """把配置值拆成 Host 的 ``task_name`` / ``model_name``。

    ``available_tasks`` 来自 ``llm.get_available_models()``（返回的是任务名）。
    命中任务则走 ``task_name``（与任务同名的具体模型也按任务，对齐 Host）；
    否则走 ``model_name`` 直选 ``[[models]]``。列表为空或不可用时按任务名，
    避免 SDK 2.8.1 把 ``utils`` 当成具体模型。
    """
    name = str(configured or "").strip()
    if not name:
        return None, None
    tasks = {str(item).strip() for item in (available_tasks or []) if str(item).strip()}
    if not tasks:
        return name, None
    if name in tasks:
        return name, None
    return None, name


def _ebool(value: bool | None, default: bool) -> bool:
    return default if value is None else bool(value)


def _parse_admin_qq_ids(raw: list[str] | None) -> frozenset[str]:
    if raw is None:
        source = DEFAULT_ADMIN_QQ_IDS
    else:
        source = raw
    result: set[str] = set()
    for item in source:
        qq = str(item).strip()
        if qq and _is_qq_user_id(qq):
            result.add(qq)
    return frozenset(result)


def _etmpl(value: str | None, default: str) -> str:
    if value is None or not str(value).strip():
        return default
    return str(value)


@dataclass(frozen=True)
class Dimension:
    key: str
    label: str
    description: str


def resolve_dimensions(raw: Any) -> list[Dimension]:
    """解析维度列表；空则回退内置默认集。重复 key 取首个。"""
    items: list[Dimension] = []
    seen: set[str] = set()
    source: list[Any] = []
    if isinstance(raw, list) and raw:
        source = raw
    else:
        source = DEFAULT_DIMENSIONS

    for entry in source:
        if isinstance(entry, DimensionConfig):
            key = entry.key.strip()
            label = entry.label.strip()
            desc = entry.description.strip()
        elif isinstance(entry, Mapping):
            key = str(entry.get("key") or "").strip()
            label = str(entry.get("label") or "").strip()
            desc = str(entry.get("description") or "").strip()
        else:
            continue
        if not key or key in seen:
            continue
        seen.add(key)
        items.append(Dimension(key=key, label=label or key, description=desc))

    if not items:
        items = [Dimension(d["key"], d["label"], d.get("description", "")) for d in DEFAULT_DIMENSIONS]
    return items


def _is_runner_generated_bare_config(config_path: Path) -> bool:
    if not config_path.exists():
        return True
    try:
        text = config_path.read_text(encoding="utf-8")
        raw = tomllib.loads(text)
    except (OSError, tomllib.TOMLDecodeError):
        return True
    if any(line.lstrip().startswith("#") for line in text.splitlines()):
        return False
    general = raw.get("general")
    return not isinstance(general, dict) or not general


def _restore_shipped_config_template(plugin_dir: Path) -> bool:
    config_path = plugin_dir / "config.toml"
    template_path = plugin_dir / SHIPPED_CONFIG_TEMPLATE_NAME
    if not template_path.exists() or not _is_runner_generated_bare_config(config_path):
        return False
    shutil.copy2(template_path, config_path)
    return True

def _ensure_shipped_config_present(plugin_dir: Path) -> bool:
    """若缺少运行期 ``config.toml``，从 ``config.default.toml`` 复制一份。

    Host Runner 在 ``on_load`` 之前读取配置；必须在 ``create_plugin`` 阶段
    落盘带注释的模板，否则会先写成无注释的模型默认值。
    """
    config_path = plugin_dir / "config.toml"
    template_path = plugin_dir / SHIPPED_CONFIG_TEMPLATE_NAME
    if config_path.exists() or not template_path.exists():
        return False
    shutil.copy2(template_path, config_path)
    return True

def _load_config_dict_from_disk(plugin_dir: Path) -> dict[str, Any] | None:
    config_path = plugin_dir / "config.toml"
    if not config_path.exists():
        return None
    try:
        loaded = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return loaded if isinstance(loaded, dict) else None



def _annotation_allows_none(annotation: Any) -> bool:
    """判断类型注解是否允许 ``None``（如 ``int | None``）。"""
    origin = get_origin(annotation)
    if origin is Union or origin is UnionType:
        return type(None) in get_args(annotation)
    return annotation is type(None)


def _unwrap_optional_annotation(annotation: Any) -> Any:
    """剥掉 ``X | None``，返回内层类型。"""
    origin = get_origin(annotation)
    if origin is Union or origin is UnionType:
        args = [item for item in get_args(annotation) if item is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _coerce_webui_blank_optionals(data: Any, model: type[Any]) -> Any:
    """WebUI 清空 Optional 字段会提交空字符串；转为 None 以便跟随内置默认。"""
    if not isinstance(data, Mapping):
        return data
    model_fields = getattr(model, "model_fields", None)
    if not isinstance(model_fields, dict):
        return dict(data)
    cleaned = dict(data)
    for name, field_info in model_fields.items():
        if name not in cleaned:
            continue
        value = cleaned[name]
        annotation = field_info.annotation
        inner = _unwrap_optional_annotation(annotation)
        if hasattr(inner, "model_fields") and isinstance(value, Mapping):
            cleaned[name] = _coerce_webui_blank_optionals(value, inner)
            continue
        origin = get_origin(inner)
        if origin is list and isinstance(value, list):
            args = get_args(inner)
            item_type = args[0] if args else None
            if item_type is not None and hasattr(item_type, "model_fields"):
                cleaned[name] = [
                    _coerce_webui_blank_optionals(item, item_type) if isinstance(item, Mapping) else item
                    for item in value
                ]
            continue
        if isinstance(value, str) and not value.strip() and _annotation_allows_none(annotation):
            cleaned[name] = None
    return cleaned


def _strip_none_deep(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, nested in value.items():
            if nested is None:
                continue
            stripped = _strip_none_deep(nested)
            if stripped is None:
                continue
            cleaned[key] = stripped
        return cleaned
    if isinstance(value, list):
        return [_strip_none_deep(item) for item in value if item is not None]
    return value


def _dump_config_for_persist(config: Mapping[str, Any]) -> dict[str, Any]:
    migrated = _migrate_config_dict(config)
    validated = validate_plugin_config(AffinityPluginConfig, migrated)
    dumped = validated.model_dump(mode="python", exclude_none=True)
    return _strip_none_deep(_hoist_dimensions_for_toml(dumped))


# --------------------------------------------------------------------------- #
# 存储层：SQLite（按 person_id 主键，跨聊天流共用）
# --------------------------------------------------------------------------- #
@dataclass
class AffinityRecord:
    person_id: str
    platform: str = ""
    user_id: str = ""
    display_name: str = ""
    total: float = DEFAULT_SCORE
    scores: dict[str, float] = field(default_factory=dict)
    description: str = ""
    updated_at: float = 0.0


@dataclass
class NudgeOutcome:
    record: Optional[AffinityRecord]
    applied: list[tuple[str, float]]
    note_changed: bool
    error: str = ""
    missing: bool = False
    failed: bool = False


class AffinityStore:
    """好感度数据的 SQLite 封装。

    读写都排在同一个线程里，一次一个：两处同时用一个连接，会读成空的或别人的那一行。
    ``lock`` 管的是另一件事：先读再改再写的那一段不能被别的改动插进来，要改的人自己拿。
    ``scores`` 以 JSON 文本存储，按维度 key 取用，天然支持运行时增删改维度而不丢数据。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = asyncio.Lock()
        self._conn: Optional[sqlite3.Connection] = None
        self._thread = ThreadPoolExecutor(max_workers=1, thread_name_prefix="impression-db")

    async def _run(self, func: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.get_running_loop().run_in_executor(self._thread, func, *args)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS affinity (
                    person_id TEXT PRIMARY KEY,
                    platform TEXT DEFAULT '',
                    user_id TEXT DEFAULT '',
                    display_name TEXT DEFAULT '',
                    total REAL DEFAULT 5.0,
                    scores TEXT DEFAULT '{}',
                    description TEXT DEFAULT '',
                    updated_at REAL DEFAULT 0
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proactive_tick (
                    stream_id TEXT PRIMARY KEY,
                    last_fired_at REAL NOT NULL
                )
                """
            )
            self._conn.commit()
        return self._conn

    def close(self) -> None:
        self._thread.shutdown()
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _row_to_record(self, row: tuple) -> AffinityRecord:
        try:
            scores = json.loads(row[5]) if row[5] else {}
        except json.JSONDecodeError:
            scores = {}
        if not isinstance(scores, dict):
            scores = {}
        return AffinityRecord(
            person_id=row[0],
            platform=row[1] or "",
            user_id=row[2] or "",
            display_name=row[3] or "",
            total=_coerce_float(row[4], DEFAULT_SCORE),
            scores={str(k): number for k, v in scores.items() if (number := _finite_number(v)) is not None},
            description=row[6] or "",
            updated_at=float(row[7]) if row[7] is not None else 0.0,
        )

    def _get_sync(self, person_id: str) -> Optional[AffinityRecord]:
        conn = self._connect()
        cur = conn.execute(
            "SELECT person_id, platform, user_id, display_name, total, scores, description, updated_at "
            "FROM affinity WHERE person_id = ?",
            (person_id,),
        )
        row = cur.fetchone()
        return self._row_to_record(row) if row else None

    def _upsert_sync(self, record: AffinityRecord) -> None:
        conn = self._connect()
        conn.execute(
            """
            INSERT INTO affinity (person_id, platform, user_id, display_name, total, scores, description, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(person_id) DO UPDATE SET
                platform=excluded.platform,
                user_id=excluded.user_id,
                display_name=excluded.display_name,
                total=excluded.total,
                scores=excluded.scores,
                description=excluded.description,
                updated_at=excluded.updated_at
            """,
            (
                record.person_id,
                record.platform,
                record.user_id,
                record.display_name,
                record.total,
                json.dumps(record.scores, ensure_ascii=False),
                record.description,
                record.updated_at,
            ),
        )
        conn.commit()

    async def get(self, person_id: str) -> Optional[AffinityRecord]:
        return await self._run(self._get_sync, person_id)

    async def identities(self) -> list[tuple[str, str, str, str]]:
        return await self._run(self._identities_sync)

    def _identities_sync(self) -> list[tuple[str, str, str, str]]:
        """每份档案是谁的：(person_id, platform, user_id, display_name)。"""
        rows = self._connect().execute("SELECT person_id, platform, user_id, display_name FROM affinity").fetchall()
        return [(row[0], row[1] or "", row[2] or "", row[3] or "") for row in rows]

    async def upsert(self, record: AffinityRecord) -> None:
        await self._run(self._upsert_sync, record)

    def _get_proactive_last_fired_sync(self, stream_id: str) -> Optional[float]:
        conn = self._connect()
        cur = conn.execute(
            "SELECT last_fired_at FROM proactive_tick WHERE stream_id = ?",
            (stream_id,),
        )
        row = cur.fetchone()
        return float(row[0]) if row is not None else None

    def _upsert_proactive_last_fired_sync(self, stream_id: str, last_fired_at: float) -> None:
        conn = self._connect()
        conn.execute(
            """
            INSERT INTO proactive_tick (stream_id, last_fired_at)
            VALUES (?, ?)
            ON CONFLICT(stream_id) DO UPDATE SET last_fired_at=excluded.last_fired_at
            """,
            (stream_id, float(last_fired_at)),
        )
        conn.commit()

    async def get_proactive_last_fired(self, stream_id: str) -> Optional[float]:
        return await self._run(self._get_proactive_last_fired_sync, stream_id)

    async def upsert_proactive_last_fired(self, stream_id: str, last_fired_at: float) -> None:
        await self._run(self._upsert_proactive_last_fired_sync, stream_id, last_fired_at)


def _copy_database(source: Path, target: Path) -> None:
    """整份复制一个数据库，连同还在 WAL 或日志里的内容。写完时已经落盘（SQLite 提交时会刷）。"""
    for leftover in (target, Path(f"{target}-journal")):
        leftover.unlink(missing_ok=True)
    with closing(sqlite3.connect(source)) as old, closing(sqlite3.connect(target)) as new:
        # 先拿到读锁：别的程序锁着它时这里等 5 秒就报错，backup 自己会一直等下去
        old.execute("BEGIN")
        old.execute("SELECT count(*) FROM sqlite_master").fetchone()
        old.backup(new)


def _same_database(one: Path, other: Path) -> bool:
    """两个数据库的内容是不是一样。不比文件：复制出来的，文件头里的计数会不同。读不出来的算不一样。"""
    try:
        with closing(sqlite3.connect(one)) as a, closing(sqlite3.connect(other)) as b:
            return list(a.iterdump()) == list(b.iterdump())
    except sqlite3.Error:
        return False


def _sync_folder(folder: Path) -> None:
    """让目录里刚改的名字落盘，断电才不会新旧两头落空。Windows 打不开目录，有的文件系统不支持，那就算了。"""
    with suppress(OSError):
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


# --------------------------------------------------------------------------- #
# 解析后的目标人物
# --------------------------------------------------------------------------- #
@dataclass
class PersonRef:
    person_id: str
    platform: str
    user_id: str
    user_nickname: str = ""
    person_name: str = ""  # 另外给 ta 起的别名；宿主建档时照抄昵称的那个不算
    # 现在的称呼：另起的别名；最近在这个聊天里发过消息的，还有最新一条里的昵称和群名片
    names_now: list[str] = field(default_factory=list)
    # 记着的称呼，可能旧了：宿主人物表里的、档案里存的、更早的消息里的
    remembered_names: list[str] = field(default_factory=list)
    # 麦麦记事用的和档案里存的称呼，没滤掉宿主记作别人的：按名字找人时这些照样算
    fact_names: list[str] = field(default_factory=list)
    individual_id: str = ""  # 宿主里合并过的几个账号共用一个
    registered: bool = False  # 宿主的人物表里有 ta；只打过命令的人没有
    recent: bool = False  # 最近在这个聊天里发过消息
    group_cardname_entries: list[tuple[str, str]] = field(default_factory=list)
    memory_points: list[str] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        names = (self.person_name, self.user_nickname, *self.remembered_names, self.user_id)
        return next(filter(None, names), self.person_id)

    @property
    def group_cardname(self) -> str:
        """全部群名片合并为一行（顿号分隔），供 LLM 提示词等使用。"""
        return "、".join(dict.fromkeys(card for _, card in self.group_cardname_entries))


@dataclass(frozen=True)
class SpeakerStub:
    platform: str
    user_id: str
    nickname: str


@dataclass(frozen=True)
class BriefingPerson:
    display_name: str
    user_id: str
    has_card: bool
    total: Optional[float] = None
    updated_at: Optional[float] = None


def is_proactive_time_due(last_fired_at: Optional[float], now: float, interval_s: float) -> bool:
    if last_fired_at is None:
        return False
    return (now - float(last_fired_at)) >= float(interval_s)


def _unwrap_list_result(value: Any) -> list | None:
    """Host 失败信封是 ``{"success": False, "error": ...}`` 且不抛异常；只有 list 才可用。"""
    return value if isinstance(value, list) else None


def _unwrap_str_result(value: Any) -> str | None:
    """``knowledge.search`` 失败时同样返回信封 dict；只有 str 才是搜到的正文。"""
    return value if isinstance(value, str) else None


def _message_timestamp(msg: Mapping[str, Any]) -> float:
    try:
        return float(msg.get("timestamp") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _message_user(msg: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    """发送者的 (平台, 账号, 昵称, 群名片) 和所在的群号；没有的是空串。"""
    info = msg.get("message_info") if isinstance(msg.get("message_info"), Mapping) else {}
    user = info.get("user_info") if isinstance(info.get("user_info"), Mapping) else {}
    group = info.get("group_info") if isinstance(info.get("group_info"), Mapping) else {}
    platform = str(msg.get("platform") or "").strip()
    user_id = str(user.get("user_id") or msg.get("user_id") or "").strip()
    nickname = str(user.get("user_nickname") or "").strip()
    cardname = str(user.get("user_cardname") or "").strip()
    return platform, user_id, nickname, cardname, str(group.get("group_id") or "").strip()


def _quoted_or_mentioned(data: Mapping[str, Any], prefix: str) -> tuple[str, str]:
    """引用段、@ 段里指的人：(账号, 宿主写进正文的名字)。没给账号时两个都是空串。"""
    user_id = str(data.get(f"{prefix}_id") or "")
    name = data.get(f"{prefix}_cardname") or data.get(f"{prefix}_nickname") or user_id
    return (user_id, str(name)) if user_id else ("", "")


def extract_speakers_newest_first(
    messages: Sequence[Any],
    *,
    bot_user_id: str,
    max_people: int,
) -> list[SpeakerStub]:
    rows: list[tuple[float, SpeakerStub]] = []
    bot = str(bot_user_id or "").strip()
    for item in messages:
        # 通知不算发言：有的适配器给通知填缓存着、再不更新的旧昵称
        if not isinstance(item, Mapping) or item.get("is_notify"):
            continue
        platform, user_id, nickname, cardname, _ = _message_user(item)
        if not user_id or user_id == bot:
            continue
        name = nickname or cardname or user_id
        rows.append((_message_timestamp(item), SpeakerStub(platform=platform, user_id=user_id, nickname=name)))
    rows.sort(key=lambda r: r[0], reverse=True)
    seen: set[tuple[str, str]] = set()
    out: list[SpeakerStub] = []
    for _, speaker in rows:
        key = (speaker.platform, speaker.user_id)
        if key in seen:
            continue
        seen.add(key)
        out.append(speaker)
        if len(out) >= max(1, int(max_people)):
            break
    return out


def format_proactive_briefing(people: Sequence[BriefingPerson], *, total_label: str) -> str:
    lines = [
        "【印象卡片 · 定期提醒 · 内部简报】",
        "以下最近发言者仅供你判断要不要微调印象；不要对用户朗读这份名单。",
        "调用工具时 target 请传括号里的账号：名字可能重名。",
        "",
    ]
    if not people:
        lines.append("（最近窗口内没有可列出的发言者）")
        return "\n".join(lines)
    for person in people:
        label = f"{person.display_name}（{person.user_id}）"
        if person.has_card:
            total = _fmt_num(person.total) if person.total is not None else "—"
            when = ""
            if person.updated_at:
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(person.updated_at))
                when = f"，上次更新 {when}"
            lines.append(f"- {label}：{total_label} {total}{when}")
        else:
            lines.append(f"- {label}：尚无档案")
    return "\n".join(lines)


def _coalesce_text(primary: str, kwargs: dict[str, Any], *aliases: str) -> str:
    """取正文：优先用显式参数；为空时回退到 kwargs 里常见的同义键。

    麦麦常凭工具名臆测参数名（如对简介工具传 impression/description 而非 content），
    这里做输入归一化，让这类调用也能正确写入。注意：这不是兜底——若各处都为空，
    返回空串交由调用方显式报错，绝不静默覆盖 / 清空简介。
    """
    if str(primary or "").strip():
        return str(primary)
    for alias in aliases:
        value = kwargs.get(alias, "")
        if str(value or "").strip():
            return str(value)
    return str(primary or "")


def _resolve_stream_id(kwargs: dict[str, Any]) -> str:
    """解析当前聊天流 ID。

    Host 在调用工具 / 命令时会把 ``stream_id`` / ``chat_id`` 作为顶层参数传入；
    兜底再看 message 字典的 ``session_id``。
    """
    for key in ("stream_id", "session_id", "chat_id"):
        value = kwargs.get(key)
        if value:
            return str(value).strip()
    msg = kwargs.get("message")
    if isinstance(msg, Mapping):
        sid = msg.get("session_id") or msg.get("stream_id")
        if sid:
            return str(sid).strip()
    return ""


def _caller_identity(kwargs: dict[str, Any]) -> tuple[str, str, str]:
    """解析触发者身份，返回 (platform, user_id, group_id)。

    Host 的工具 / 命令执行器会把 ``platform`` / ``user_id`` / ``group_id`` 作为
    顶层参数传入；工具在私聊里拿到的 ``user_id`` 是对方，在群聊里是空的。
    兜底再从 message 字典的 ``message_info`` 取。
    """
    platform = str(kwargs.get("platform") or "").strip()
    user_id = str(kwargs.get("user_id") or "").strip()
    group_id = str(kwargs.get("group_id") or "").strip()

    if not (platform and user_id and group_id):
        msg = kwargs.get("message")
        if isinstance(msg, Mapping):
            platform = platform or str(msg.get("platform") or "").strip()
            info = msg.get("message_info")
            if isinstance(info, Mapping):
                uinfo = info.get("user_info")
                if isinstance(uinfo, Mapping):
                    user_id = user_id or str(uinfo.get("user_id") or "").strip()
                ginfo = info.get("group_info")
                if isinstance(ginfo, Mapping):
                    group_id = group_id or str(ginfo.get("group_id") or "").strip()
    if not platform:
        platform = "qq"
    return platform, user_id, group_id


def _extract_target_user_id(kwargs: dict[str, Any]) -> str:
    """从消息里解析 @ 的他人。

    命令消息字典的 ``raw_message`` 是组件列表：文字段为 ``{"type": "text", "data": "..."}``，
    ``at`` 段为 ``{"type": "at", "data": {"target_user_id": ...}}``。
    文字之前对机器人自己（``account_id``）的 @ 不算：那是在叫它，例如「@麦麦 /卡片」；
    「/卡片 @麦麦」查的才是它。

    引用回复不看：适配器把引用段放在最前，宿主照顺序把「[回复了X的消息: …]」拼在正文开头，
    引用着发的命令匹配不上，到不了插件。
    """
    msg = kwargs.get("message")
    if not isinstance(msg, Mapping):
        return ""
    segments = msg.get("raw_message")
    if not isinstance(segments, list):
        return ""
    bot_uid = str(msg.get("account_id") or "").strip()
    seen_text = False
    for seg in segments:
        if not isinstance(seg, Mapping):
            continue
        seg_type = str(seg.get("type") or "").lower()
        data = seg.get("data")
        if seg_type == "text":
            seen_text = seen_text or bool(str(data or "").strip())
        elif seg_type == "at" and isinstance(data, Mapping):
            uid = str(data.get("target_user_id") or data.get("qq") or data.get("user_id") or "").strip()
            if uid and (uid != bot_uid or seen_text):
                return uid
    return ""


# --------------------------------------------------------------------------- #
# 插件主体
# --------------------------------------------------------------------------- #
class AffinityPlugin(MaiBotPlugin):
    config_model = AffinityPluginConfig

    def __init__(self) -> None:
        super().__init__()
        self._plugin_dir = Path(__file__).resolve().parent
        self._store: Optional[AffinityStore] = None
        self._pending: set[asyncio.Task] = set()
        self._poll_task: Optional[asyncio.Task] = None
        self._poll_stop: Optional[asyncio.Event] = None
        self._gen_locks: dict[str, asyncio.Lock] = {}
        self._nudge_inflight: set[str] = set()
        # 配置派生缓存
        self._dimensions: list[Dimension] = resolve_dimensions(None)
        self._total_label = DEFAULT_TOTAL_LABEL
        self._default_score = DEFAULT_SCORE
        self._scale_max = DEFAULT_SCALE_MAX
        self._scale_min = DEFAULT_SCALE_MIN
        self._allow_query_others = DEFAULT_ALLOW_QUERY_OTHERS
        self._radar_top_n = DEFAULT_RADAR_TOP_N
        self._recent_messages_limit = DEFAULT_RECENT_MESSAGES_LIMIT
        self._llm_rpc_timeout_ms = DEFAULT_LLM_RPC_TIMEOUT_MS
        self._prune_removed = DEFAULT_PRUNE_REMOVED_DIMENSIONS
        self._store_path = OLD_DEFAULT_STORE_PATH
        self._admin_qq_ids = frozenset()
        self._refresh_admin_only = DEFAULT_REFRESH_ADMIN_ONLY
        self._light_refresh_enabled = DEFAULT_LIGHT_REFRESH_ENABLED
        self._light_recent_messages_limit = DEFAULT_LIGHT_RECENT_MESSAGES_LIMIT
        self._light_recent_hours = DEFAULT_LIGHT_RECENT_HOURS
        self._light_max_abs_delta = DEFAULT_LIGHT_MAX_ABS_DELTA
        self._proactive_enabled = DEFAULT_PROACTIVE_ENABLED
        self._proactive_interval_hours = DEFAULT_PROACTIVE_INTERVAL_HOURS
        self._proactive_poll_seconds = DEFAULT_PROACTIVE_POLL_SECONDS
        self._proactive_max_briefing_people = DEFAULT_PROACTIVE_MAX_BRIEFING_PEOPLE
        self._proactive_max_streams_per_tick = DEFAULT_PROACTIVE_MAX_STREAMS_PER_TICK

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #
    async def on_load(self) -> None:
        if _restore_shipped_config_template(self._plugin_dir):
            restored = _load_config_dict_from_disk(self._plugin_dir)
            if restored is not None:
                self.set_plugin_config(restored)
        self._refresh_config()
        self._store = self._open_store()
        self._restart_proactive_loop()
        self.ctx.logger.info(
            "印象卡片插件已加载：维度=%s，数据=%s",
            "、".join(d.label for d in self._dimensions),
            self._store.path,
        )

    async def on_unload(self) -> None:
        self._stop_proactive_loop()
        for task in list(self._pending):
            task.cancel()
        self._pending.clear()
        if self._store is not None:
            self._store.close()
        self.ctx.logger.info("印象卡片插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        del config_data
        if scope != "self":
            return
        self._refresh_config()
        if self._store is None or self._store.path not in self._store_places():
            if self._store is not None:
                self._store.close()
            self._store = self._open_store()
        self._restart_proactive_loop()
        self.ctx.logger.info("印象卡片插件配置已更新: version=%s", version)

    def _restart_proactive_loop(self) -> None:
        self._stop_proactive_loop()
        if not self.config.plugin.enabled or not self._proactive_enabled:
            return
        self._poll_stop = asyncio.Event()
        self._poll_task = asyncio.create_task(self._proactive_loop())

    def _stop_proactive_loop(self) -> None:
        if self._poll_stop is not None:
            self._poll_stop.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def _proactive_loop(self) -> None:
        assert self._poll_stop is not None
        while not self._poll_stop.is_set():
            try:
                await self._proactive_poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ctx.logger.error("印象卡片定期提醒扫描异常: %s", exc, exc_info=True)
            interval = max(30, self._proactive_poll_seconds)
            try:
                await asyncio.wait_for(self._poll_stop.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                continue

    async def _proactive_poll_once(self) -> None:
        if not self._proactive_enabled or self._store is None:
            return
        try:
            raw_streams = await self.ctx.chat.get_all_streams(platform="all_platforms")
        except Exception as exc:
            self.ctx.logger.error("印象卡片定期提醒获取聊天流失败: %s", exc, exc_info=True)
            return
        streams = _unwrap_list_result(raw_streams)
        if streams is None:
            self.ctx.logger.error("印象卡片定期提醒获取聊天流失败: 返回非列表 %s", raw_streams)
            return
        now = time.time()
        interval_s = self._proactive_interval_hours * 3600
        fired = 0
        for item in streams:
            if not isinstance(item, Mapping):
                continue
            stream_id = str(item.get("stream_id") or item.get("session_id") or "").strip()
            if not stream_id:
                continue
            last = await self._store.get_proactive_last_fired(stream_id)
            if last is None:
                await self._store.upsert_proactive_last_fired(stream_id, now)
                continue
            if not is_proactive_time_due(last, now, interval_s):
                continue
            try:
                count = await self.ctx.message.count_new(stream_id, str(now - interval_s))
            except Exception:
                continue
            if isinstance(count, Mapping):
                count = count.get("count", 0)
            try:
                if int(count) < 1:
                    continue
            except (TypeError, ValueError):
                continue
            bot_user_id = str(item.get("account_id") or "").strip()
            await self._fire_proactive_stream(
                stream_id,
                now,
                interval_s,
                bot_user_id=bot_user_id,
            )
            fired += 1
            if fired >= self._proactive_max_streams_per_tick:
                break

    async def _fire_proactive_stream(
        self,
        stream_id: str,
        now: float,
        interval_s: float,
        *,
        bot_user_id: str = "",
    ) -> None:
        if self._store is None:
            return
        try:
            try:
                raw_messages = await self.ctx.message.get_by_time_in_chat(
                    stream_id, str(now - interval_s), str(now)
                )
            except Exception as exc:
                self.ctx.logger.debug(
                    "印象卡片定期提醒按时间取消息失败，改用最近消息 stream=%s: %s",
                    stream_id,
                    exc,
                )
                raw_messages = None
            messages = _unwrap_list_result(raw_messages)
            if messages is None:
                if raw_messages is not None:
                    self.ctx.logger.debug(
                        "印象卡片定期提醒按时间取消息返回非列表，改用最近消息 stream=%s: %s",
                        stream_id,
                        raw_messages,
                    )
                raw_messages = await self.ctx.message.get_recent(
                    stream_id, limit=max(20, self._proactive_max_briefing_people * 3)
                )
                messages = _unwrap_list_result(raw_messages)
                if messages is None:
                    self.ctx.logger.error(
                        "印象卡片定期提醒最近消息返回非列表，跳过构建 stream=%s: %s",
                        stream_id,
                        raw_messages,
                    )
                    return
            bot_uid = str(bot_user_id or "").strip()
            if not bot_uid:
                bot_uid = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
            speakers = extract_speakers_newest_first(
                messages,
                bot_user_id=bot_uid,
                max_people=self._proactive_max_briefing_people,
            )
            if not bot_uid:
                bot_nick = str(await self.ctx.config.get("bot.nickname", "") or "").strip()
                if bot_nick:
                    speakers = [s for s in speakers if s.nickname.strip() != bot_nick]
            people: list[BriefingPerson] = []
            for speaker in speakers:
                person_id = ""
                try:
                    raw_id = await self.ctx.person.get_id(speaker.platform or "qq", speaker.user_id)
                    if isinstance(raw_id, Mapping):
                        raw_id = raw_id.get("person_id")
                    person_id = str(raw_id or "").strip()
                except Exception as exc:
                    self.ctx.logger.debug(
                        "印象卡片定期提醒解析人物失败 user=%s: %s", speaker.user_id, exc
                    )
                record = await self._store.get(person_id) if person_id else None
                if record:
                    people.append(
                        BriefingPerson(
                            display_name=speaker.nickname,  # 卡片上存的名字可能是改名前的，现在是别人的
                            user_id=speaker.user_id,
                            has_card=True,
                            total=record.total,
                            updated_at=record.updated_at,
                        )
                    )
                else:
                    people.append(
                        BriefingPerson(display_name=speaker.nickname, user_id=speaker.user_id, has_card=False)
                    )
            body = format_proactive_briefing(people, total_label=self._total_label)
            briefing_template = _etmpl(self.config.proactive.briefing_template, "")
            if briefing_template:
                body = _render(briefing_template, briefing=body, count=len(people))
            await self.ctx.maisaka.context.append(
                stream_id=stream_id,
                segments=[{"type": "text", "content": body}],
                visible_text="印象卡片定期提醒",
                source_kind="plugin:com.0-hz.impression-card",
            )
            intent = _etmpl(self.config.proactive.intent_template, DEFAULT_PROACTIVE_INTENT_TEMPLATE)
            await self.ctx.maisaka.proactive.trigger(
                stream_id=stream_id,
                intent=intent,
                reason="impression_card_periodic",
                metadata={"plugin": "impression-card"},
            )
        except Exception as exc:
            self.ctx.logger.error(
                "印象卡片定期提醒处理聊天流失败 stream=%s: %s", stream_id, exc, exc_info=True
            )
        finally:
            try:
                await self._store.upsert_proactive_last_fired(stream_id, now)
            except Exception as exc:
                self.ctx.logger.error(
                    "印象卡片定期提醒写入触发时间失败 stream=%s: %s", stream_id, exc, exc_info=True
                )

    def get_components(self) -> list[dict[str, Any]]:
        """收集组件声明，并把「可调维度清单」动态注入打分工具。

        ``@Tool`` 装饰器在导入期就把描述与参数定下来了，看不到运行期由
        config 解析出的维度集；而组件注册（本方法）发生在 on_load 之前、
        但插件配置已在注册前注入。因此这里先按当前配置刷新派生维度，再把
        当前可调维度清单写进 adjust_score / set_score 的描述与 dimension
        参数枚举，让规划器（planner）知道除 total 外还能调整哪些子项维度。
        同时给会阻塞等 LLM 的组件写上 ``llm_rpc_timeout_ms * 2 + 10s`` 的 Host 调用上限。
        """
        if self._plugin_config_instance is not None:
            self._refresh_config()
        components = super().get_components()
        self._inject_dimension_catalog(components)
        self._inject_llm_component_timeout(components)
        return components

    def _dimension_catalog_text(self) -> str:
        """构造给规划器看的「可调维度」清单：total 与各子项 key（label）。"""
        parts = [f"total（{self._total_label}）"]
        parts.extend(f"{d.key}（{d.label}）" for d in self._dimensions)
        return "、".join(parts)

    def _dimension_enum_values(self) -> list[str]:
        """dimension 参数的合法取值：total 与各维度 key。"""
        return ["total", *(d.key for d in self._dimensions)]

    def _inject_dimension_catalog(self, components: list[dict[str, Any]]) -> None:
        """把当前可调维度清单写进打分工具的描述与 dimension 参数枚举。"""
        catalog = self._dimension_catalog_text()
        enum_values = self._dimension_enum_values()
        # 规划器实际读取的是 description（detailed_description 已被 Host 弃用），
        # 同时 dimension 参数的 enum 会进入发给 LLM 的工具 schema，双重约束。
        note = f" 【可调维度】dimension 取以下之一（传 key，省略=total）：{catalog}。"
        for component in components:
            if component.get("name") not in ("adjust_score", "set_score"):
                continue
            metadata = component.get("metadata")
            if not isinstance(metadata, dict):
                continue
            description = str(metadata.get("description", "") or "")
            metadata["description"] = f"{description}{note}".strip()
            metadata["brief_description"] = metadata["description"]
            for parameter in metadata.get("parameters", []):
                if not isinstance(parameter, dict) or parameter.get("name") != "dimension":
                    continue
                parameter["enum_values"] = list(enum_values)
                param_desc = str(parameter.get("description", "") or "")
                parameter["description"] = f"{param_desc}；可选：{catalog}"

    def _inject_llm_component_timeout(self, components: list[dict[str, Any]]) -> None:
        """让会阻塞等 LLM 的工具和命令避开 Host 默认的 60 秒 invoke 上限。

        上限在组件注册时写入。之后若只热更新 ``llm_rpc_timeout_ms``，Host 仍用
        注册时的值，需要重载插件才会跟着变。
        """
        timeout_ms = component_rpc_timeout_ms(self._llm_rpc_timeout_ms)
        for component in components:
            if component.get("name") not in LLM_BOUND_COMPONENTS:
                continue
            metadata = component.get("metadata")
            if isinstance(metadata, dict):
                metadata["timeout_ms"] = timeout_ms

    def normalize_plugin_config(self, config_data: Mapping[str, Any] | None) -> tuple[dict[str, Any], bool]:
        raw = dict(config_data or {})
        sanitized = _coerce_webui_blank_optionals(raw, AffinityPluginConfig)
        migrated = _migrate_config_dict(sanitized)
        internal, changed = super(AffinityPlugin, self).normalize_plugin_config(migrated)
        persistable = _dump_config_for_persist(internal)
        return persistable, changed or migrated != raw or persistable != internal

    # ------------------------------------------------------------------ #
    # 配置解析
    # ------------------------------------------------------------------ #
    def _refresh_config(self) -> None:
        cfg = self.config
        g = cfg.general
        self._dimensions = resolve_dimensions(g.dimensions)
        self._total_label = _estr(g.total_label, DEFAULT_TOTAL_LABEL)
        self._default_score = _efloat(g.default_score, DEFAULT_SCORE)
        self._scale_max = _efloat(g.scale_max, DEFAULT_SCALE_MAX)
        self._scale_min = _efloat(g.scale_min, DEFAULT_SCALE_MIN)
        self._allow_query_others = _ebool(g.allow_query_others, DEFAULT_ALLOW_QUERY_OTHERS)
        self._radar_top_n = _eint(g.radar_top_n, DEFAULT_RADAR_TOP_N, minimum=1)
        self._recent_messages_limit = _eint(g.recent_messages_limit, DEFAULT_RECENT_MESSAGES_LIMIT, minimum=0)
        self._llm_rpc_timeout_ms = _eint(g.llm_rpc_timeout_ms, DEFAULT_LLM_RPC_TIMEOUT_MS, minimum=1)
        self._prune_removed = _ebool(g.prune_removed_dimensions, DEFAULT_PRUNE_REMOVED_DIMENSIONS)
        self._store_path = _estr(g.store_path, OLD_DEFAULT_STORE_PATH)  # 没填和填着旧默认值是一回事
        self._admin_qq_ids = _parse_admin_qq_ids(g.admin_qq_ids)
        self._refresh_admin_only = _ebool(g.refresh_admin_only, DEFAULT_REFRESH_ADMIN_ONLY)
        lr = cfg.light_refresh
        self._light_refresh_enabled = _ebool(lr.enabled, DEFAULT_LIGHT_REFRESH_ENABLED)
        self._light_recent_messages_limit = _eint(
            lr.recent_messages_limit, DEFAULT_LIGHT_RECENT_MESSAGES_LIMIT, minimum=0
        )
        self._light_recent_hours = _eint(lr.recent_hours, DEFAULT_LIGHT_RECENT_HOURS, minimum=1)
        self._light_max_abs_delta = _efloat(lr.max_abs_delta, DEFAULT_LIGHT_MAX_ABS_DELTA)
        pr = cfg.proactive
        self._proactive_enabled = _ebool(pr.enabled, DEFAULT_PROACTIVE_ENABLED)
        self._proactive_interval_hours = _eint(
            pr.interval_hours, DEFAULT_PROACTIVE_INTERVAL_HOURS, minimum=1
        )
        self._proactive_poll_seconds = _eint(
            pr.poll_seconds, DEFAULT_PROACTIVE_POLL_SECONDS, minimum=30
        )
        self._proactive_max_briefing_people = _eint(
            pr.max_briefing_people, DEFAULT_PROACTIVE_MAX_BRIEFING_PEOPLE, minimum=1
        )
        self._proactive_max_streams_per_tick = _eint(
            pr.max_streams_per_tick, DEFAULT_PROACTIVE_MAX_STREAMS_PER_TICK, minimum=1
        )

    def _is_admin(self, platform: str, user_id: str) -> bool:
        if not self._admin_qq_ids:
            return False
        if platform.strip().lower() not in QQ_COMPATIBLE_PLATFORMS:
            return False
        uid = str(user_id or "").strip()
        return bool(uid) and _is_qq_user_id(uid) and uid in self._admin_qq_ids

    def _refresh_permission_error(self, kwargs: dict[str, Any]) -> str:
        if not self._refresh_admin_only:
            return ""
        platform, user_id, _ = _caller_identity(kwargs)
        if self._is_admin(platform, user_id):
            return ""
        if not self._admin_qq_ids:
            return "刷新印象已限制为仅管理员可用，但尚未配置 admin_qq_ids。"
        return "只有管理员可以使用 /刷新印象 哦。"

    def _store_places(self) -> tuple[Path, Path]:
        """卡片数据库该在哪里，0.4.3 及更早又把它放在哪里。填绝对路径的，两处是同一处（绝对路径接在哪里都是它自己）。"""
        setting = Path(self._store_path).expanduser()
        old = self._plugin_dir / setting
        if setting in (Path(DEFAULT_STORE_PATH), Path(OLD_DEFAULT_STORE_PATH)):
            setting = Path(DEFAULT_STORE_PATH)
            if not old.exists():  # 升级时顺手把新默认值填进了配置的，卡片还在旧默认的地方
                old = self._plugin_dir / OLD_DEFAULT_STORE_PATH
        return (Path(self.ctx.paths.data_dir) / setting).resolve(), old

    def _open_store(self) -> AffinityStore:
        """打开卡片数据库；还在插件目录里的先搬走，那个目录在更新或卸载插件时会被整个删掉。"""
        path, old = self._store_places()
        if old.exists():
            path = self._move_store(old, path)
        for folder in old.parents:  # 搬空了的目录不留下；里面还有东西的，rmdir 不会动它
            if self._plugin_dir not in folder.resolve().parents:  # 用 .. 指到插件目录外面的不碰
                break
            with suppress(OSError):
                folder.rmdir()
        return AffinityStore(path)

    def _move_store(self, old: Path, path: Path) -> Path:
        """把卡片数据库从 old 搬到 path，返回接着该用哪一个。中途断了，下次加载时从头再来。"""
        if path.exists():
            if old.samefile(path):  # 填的是绝对路径，或者两个目录是链接、挂载在一起的：没有第二份，不能删
                return path
            if not _same_database(old, path):
                self.ctx.logger.warning(
                    "有两份印象卡片数据库，内容不同（或有一份读不出来）：用的是 %s，旧的 %s 没有动。"
                    "不要了就删掉它；要用它，就停下 MaiBot，把前一份另存起来，再拿它盖掉前一份",
                    path, old,
                )
                return path
        else:
            temp = path.with_name(f"{path.name}.tmp")
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                _copy_database(old, temp)
                os.replace(temp, path)
            except (OSError, sqlite3.Error) as exc:
                self.ctx.logger.warning(
                    "印象卡片数据库没能搬到 %s，先接着用 %s，下次加载时再试: %s", path, old, exc
                )
                return old
            self.ctx.logger.info("已把印象卡片数据库从 %s 搬到 %s", old, path)
        try:
            _sync_folder(path.parent)
            old.unlink()  # 旁边的 -journal、-wal 在读完关闭时 SQLite 已经收走
        except OSError as exc:
            self.ctx.logger.warning("印象卡片数据库已在 %s，旧的 %s 没能删掉，可以手动删: %s", path, old, exc)
        return path

    def _resolve_under_plugin(self, raw: str, default: str) -> Path:
        candidate = Path(raw or default).expanduser()
        if candidate.is_absolute():
            return candidate.resolve()
        return (self._plugin_dir / candidate).resolve()

    # ------------------------------------------------------------------ #
    # 人物解析
    # ------------------------------------------------------------------ #
    async def _person_from_user(self, platform: str, user_id: str, stream_id: str = "") -> Optional[PersonRef]:
        platform = (platform or "qq").strip()
        user_id = str(user_id or "").strip()
        if not user_id:
            return None
        person_id = await self.ctx.person.get_id(platform, user_id)
        if not person_id:
            return None
        people = await self._known_people(await self._people_here(stream_id))
        return people.get(person_id) or PersonRef(
            person_id=person_id, platform=platform, user_id=user_id, individual_id=person_id
        )

    async def _people_here(self, stream_id: str) -> Optional[dict[tuple[str, str], list[tuple[str, str, str]]]]:
        """最近在这个聊天里发过消息的人：{(平台, 账号): ta 用过的 (昵称, 群名片, 群号)，最新的在前}。读不到时返回 None。

        宿主人物表里的昵称停在第一次见到 ta 的时候，取消了的群名片也还留着；消息里带的才是发送者当时的。
        不算数的：机器人自己的消息（宿主填的是配置里的名字）；通知（有的适配器填缓存着的旧昵称）；
        跟账号一样的昵称（适配器拿不到昵称时拿账号顶替）。
        """
        if not stream_id:
            return {}
        try:
            # 只取最新的 512 条：宿主按条数给麦麦看的上下文最多 300 条（max_context_size），麦麦看得到的人都在里面。
            # 不限时间：消息再旧，也不会比人物表里第一次见到的昵称更旧。
            raw: Any = await self.ctx.message.get_by_time_in_chat(
                stream_id, "0", str(time.time()), limit=DEFAULT_RECENT_MESSAGES_LIMIT, filter_mai=True
            )
        except Exception as exc:
            raw = exc
        messages = _unwrap_list_result(raw)
        if messages is None:
            self.ctx.logger.warning("读不到最近的消息，不知道大家现在的称呼 stream=%s: %s", stream_id, raw)
            return None
        here: dict[tuple[str, str], list[tuple[str, str, str]]] = {}
        for msg in reversed(messages):  # 宿主按从旧到新给
            platform, user_id, nickname, cardname, group_id = _message_user(msg)
            if nickname and nickname != user_id and not msg.get("is_notify"):
                used = here.setdefault((platform, user_id), [])
                if (nickname, cardname, group_id) not in used:
                    used.append((nickname, cardname, group_id))
        return here

    async def _known_people(
        self, here: Optional[Mapping[tuple[str, str], list[tuple[str, str, str]]]] = None, group_id: str = ""
    ) -> dict[str, PersonRef]:
        """可能被提到的所有人，按 person_id 一人一条：宿主人物表里的、只有档案的，加上最近在这里发过消息的。

        here 是 _people_here 给的：只有这些人知道现在叫什么，其余的人只有记着的称呼。给了 group_id 时，别的群里的名片不算称呼。
        不设条数上限：漏掉一个人，就会把重名当成唯一。读不到人物表时报错，不当作「没有这个人」。
        """
        assert self._store is not None
        rows = await self._read_table("PersonInfo")
        # PersonInfo 的 person_name 停在建档时，现在的别名在 Individual；1.4.0 及以前没有这张表，person_name 就是现在的
        individuals = await self._read_table("Individual") if any(row.get("individual_id") for row in rows) else []
        aliases = {row["individual_id"]: str(row.get("display_name") or "").strip() for row in individuals}
        # 宿主建档时拿昵称当别名：别名等于 ta 某个账号第一次的昵称，就不是谁另外起的。合并过的几个账号共用一个别名
        copied = {
            (str(row.get("individual_id") or row["person_id"]), str(row.get("user_nickname") or "").strip())
            for row in rows
        }
        people: dict[str, PersonRef] = {}
        keepers: dict[str, set[str]] = {}  # 宿主记着的称呼（现在的别名、第一次的昵称、群名片）是谁的
        for row in rows:
            person_id = str(row["person_id"])
            individual_id = str(row.get("individual_id") or person_id)
            registered_name = str(row.get("person_name") or "").strip()
            nickname = str(row.get("user_nickname") or "").strip()
            alias = aliases.get(row.get("individual_id")) or registered_name
            cards = _parse_group_cardname_entries(row.get("group_cardname"))
            names = [alias, nickname, *(card for group, card in cards if not (group_id and group and group != group_id))]
            for name in names:
                keepers.setdefault(name.casefold(), set()).add(individual_id)
            people[person_id] = PersonRef(
                person_id=person_id,
                platform=str(row.get("platform") or "qq"),
                user_id=str(row.get("user_id") or ""),
                user_nickname=nickname,
                person_name="" if (individual_id, alias) in copied else alias,
                remembered_names=[*names, registered_name],
                fact_names=[alias, nickname, registered_name],
                individual_id=individual_id,
                registered=True,
                group_cardname_entries=cards,
            )
        for person_id, platform, user_id, stored_name in await self._store.identities():
            ref = people.setdefault(
                person_id, PersonRef(person_id=person_id, platform=platform, user_id=user_id, individual_id=person_id)
            )
            ref.remembered_names.append(stored_name.strip())
            ref.fact_names.append(stored_name.strip())
        for ref in people.values():
            # 只有建档时的别名或档案里存的名字这样说、宿主却记着是别人的，记忆和提示词不认给 ta：写在这个名字下的记忆是那个人的
            ref.remembered_names = [
                name
                for name in ref.remembered_names
                if name and ref.individual_id in keepers.get(name.casefold(), {ref.individual_id})
            ]
            ref.names_now = [ref.person_name] if ref.person_name else []

        accounts = {(ref.platform, ref.user_id): ref for ref in people.values()}
        for (platform, user_id), used in (here or {}).items():
            ref = accounts.get((platform, user_id))
            if ref is None:  # 只打过命令的人，宿主不登记
                person_id = await self.ctx.person.get_id(platform, user_id)
                ref = people.setdefault(
                    person_id, PersonRef(person_id=person_id, platform=platform, user_id=user_id, individual_id=person_id)
                )
            ref.recent = True
            ref.user_nickname, card, group = used[0]
            ref.names_now += filter(None, (ref.user_nickname, card))
            # 上面滤掉了的不从更早的消息里再加回来：提示词会把它说成长期记忆里的 ta
            ref.remembered_names += [
                name for older in used[1:] for name in older[:2] if name and name not in ref.fact_names
            ]
            # 最新一条没带群名片，就是现在没有：取消了名片，宿主不会记下来
            others = [entry for entry in ref.group_cardname_entries if entry[0] != group]
            ref.group_cardname_entries = [(group, card), *others] if card else others
        return people

    async def _read_table(self, model_name: str, **options: Any) -> list[Mapping[str, Any]]:
        rows = _unwrap_list_result(await self.ctx.db.get(model_name=model_name, **options))
        if rows is None:
            raise RuntimeError(f"读取宿主的 {model_name} 表失败")
        return [row for row in rows if isinstance(row, Mapping)]

    async def _load_memory_for_generation(self, ref: PersonRef) -> None:
        """冷启动 / 刷新前加载长期记忆（含 knowledge.search）；仅发卡不调用。"""
        db_raw: Any = None
        info = await self.ctx.db.get(
            model_name="PersonInfo",
            filters={"person_id": ref.person_id},
            single_result=True,
        )
        if isinstance(info, Mapping):
            db_raw = info.get("memory_points")
        ref.memory_points = await self._load_memory_points(ref, db_raw)

    async def _load_memory_points(self, ref: PersonRef, db_raw: Any) -> list[str]:
        """从 PersonInfo 与 A_Memorix（经 knowledge.search）加载长期记忆，供冷启动 / 刷新 LLM 提示词使用。"""
        cold = self.config.cold_start
        max_items = _eint(cold.memory_max_items, DEFAULT_MEMORY_MAX_ITEMS, minimum=1)
        legacy_points = _parse_memory_points(db_raw)
        if not legacy_points:
            try:
                value = await self.ctx.person.get_value(ref.person_id, "memory_points")
                if not isinstance(value, dict):
                    legacy_points = _parse_memory_points(value)
            except Exception as exc:
                self.ctx.logger.debug("person.get_value(memory_points) 失败 person_id=%s: %s", ref.person_id, exc)
        memorix_points = await self._memory_points_from_memorix_search(ref)
        points = _merge_memory_points(legacy_points, memorix_points, max_items=max_items)
        if not points:
            self.ctx.logger.info(
                "未加载到印象记忆 person_id=%s display_name=%s（已尝试 PersonInfo、person.get_value、knowledge.search）",
                ref.person_id,
                ref.display_name,
            )
        elif memorix_points:
            self.ctx.logger.debug(
                "已加载长期记忆 person_id=%s legacy=%d memorix=%d merged=%d",
                ref.person_id,
                len(legacy_points),
                len(memorix_points),
                len(points),
            )
        return points

    async def _fetch_knowledge_memory(
        self, person_id: str, query: str, mode: str, limit: int
    ) -> list[str]:
        kwargs: dict[str, Any] = {
            "query": query,
            "person_id": person_id,
            "limit": limit,
            "mode": mode,
            "respect_filter": False,
        }
        try:
            content = _unwrap_str_result(await self.ctx.call_capability("knowledge.search", **kwargs))
        except Exception as exc:
            self.ctx.logger.debug(
                "knowledge.search 失败 person_id=%s query=%s mode=%s: %s",
                person_id,
                query,
                mode,
                exc,
            )
            return []
        return _memory_points_from_knowledge_content(content)

    async def _memory_points_from_memorix_search(self, ref: PersonRef) -> list[str]:
        """按 ta 的称呼和账号检索长期记忆（knowledge.search，底层 A_Memorix），只留点名说到 ta 的。

        宿主返回的只有正文，不写是谁的；1.4 的宿主在没有一条属于 ta 时，还会把所有人的都给出来。
        称呼取人物表的和卡片上存的名字，不看现在的昵称：麦麦记事一直用它留着的别名，昵称换了也不变。
        串行调用 search/aggregate，避免 A_Memorix 在并行 + episode/hybrid 路径下刷 SQLite 报错。
        """
        cold = self.config.cold_start
        per_limit = _eint(cold.memory_search_limit, DEFAULT_MEMORY_SEARCH_LIMIT, minimum=1)
        max_items = _eint(cold.memory_max_items, DEFAULT_MEMORY_MAX_ITEMS, minimum=1)
        people = await self._known_people()
        known = people.get(ref.person_id)  # 只打过命令、还没有卡片的人不在里面：麦麦没给 ta 记过事，只按账号找
        names = _identifying_names([*(known.remembered_names if known else []), ref.user_id])
        other_names = [
            name
            for other in people.values()
            if other.individual_id != ref.individual_id
            for name in other.remembered_names
        ]
        merged: list[str] = []
        for query in names:
            for mode in MEMORY_SEARCH_MODES:
                lines = await self._fetch_knowledge_memory(ref.person_id, query, mode, per_limit)
                named = _lines_naming_person(lines, names, other_names)
                merged = _merge_memory_points(merged, named, max_items=max_items)
                if len(merged) >= max_items:
                    return merged
        return merged

    async def _resolve_target(self, target: str, kwargs: dict[str, Any]) -> tuple[Optional[PersonRef], str]:
        """把工具/命令里的 target 解析成 PersonRef。

        target 可为：空（私聊的对方）、账号、昵称 / 别名 / 群名片，或 person_id。
        """
        platform, caller_uid, group_id = _caller_identity(kwargs)
        stream_id = _resolve_stream_id(kwargs)
        target = str(target or "").strip()

        if not target:
            if not caller_uid:
                return None, "没有指定对象。群聊里必须在 target 写明是谁（QQ 号、昵称、别名或群名片）。"
            ref = await self._person_from_user(platform, caller_uid, stream_id)
            return (ref, "") if ref else (None, "找不到对方的人物信息。")

        return await self._person_from_text(platform, target, group_id=group_id, stream_id=stream_id)

    async def _person_from_text(
        self, platform: str, text: str, *, group_id: str = "", stream_id: str = ""
    ) -> tuple[Optional[PersonRef], str]:
        """文字指称的人，返回 (人物, 错误说明)。对得上不止一个人时谁也不选，否则分数和笔记会记到另一个人头上。

        依次是：有人用着的账号；现在的称呼；没有人现在叫这个名字，才看记着的称呼和只有档案的人的账号。
        昵称可以是「2333」；随手打的数字不能建出一个没有人的档案。
        """
        name = _normalize_person_target(text)
        here = await self._people_here(stream_id)
        people = await self._known_people(here, group_id)
        account = people.get(await self.ctx.person.get_id(platform, name)) if name else None
        if account is not None and (account.registered or account.recent):
            return account, ""
        if here is None:
            return None, (
                f"读不到最近的消息，分不清现在谁叫「{name}」，什么都没有做。"
                "请改用对方的账号（QQ 号）；用命令时也可以 @ 对方。"
            )

        def called(names_of: Callable[[PersonRef], list[str]]) -> list[PersonRef]:
            return [ref for ref in people.values() if any(_names_equal(name, own) for own in names_of(ref))]

        remembered = called(lambda ref: [*ref.remembered_names, *ref.fact_names, ref.user_id, ref.person_id])
        matches = called(lambda ref: ref.names_now) or remembered
        ask = "请先在聊天里问清楚说的是谁，不要换别的名字再试；知道 ta 的 QQ 号就用 QQ 号；用命令时也可以 @ 对方。"
        # 谁都能换上别人的名字，所以只找到一个人时，还要看最近没在这里发言的人里有没有还叫它的
        silent = len(matches) == 1 and await self._was_last_called(
            name,
            stream_id,
            suspects={ref.user_id for ref in remembered},
            known={ref.user_id for ref in people.values() if ref.recent or ref.individual_id == matches[0].individual_id},
        )
        if silent is None:
            return None, f"读不到以前的消息，不知道还有没有别人叫「{name}」，什么都没有做。{ask}"
        if len(matches) > 1 or silent:
            return None, f"叫「{name}」的人不止一个，分不清是哪一位，什么都没有做。{ask}"
        if matches:
            return matches[0], ""
        return None, f"找不到名为「{name}」的人物。"

    async def _was_last_called(
        self, name: str, stream_id: str, *, suspects: set[str], known: set[str]
    ) -> Optional[bool]:
        """有没有人在这个聊天里的最后一条消息带着这个名字，不管多早。读不到时返回 None：宁可多问一句，也不猜。

        看的是 suspects 里的账号，加上最早在这里叫这个名字的人；known 里的已经知道现在叫什么，不看，机器人自己也不看。
        最早的那位只能按一字不差的写法查（宿主的表只能照原样比，逐条翻太贵）；别的写法靠 suspects。
        """
        bot = str(await self.ctx.config.get("bot.qq_account", "") or "").strip()
        chat = {"session_id": stream_id, "is_notify": False}

        async def one(order_by: str, **filters: str) -> list[Mapping[str, Any]]:
            return await self._read_table("Messages", filters={**chat, **filters}, order_by=order_by, limit=1)

        try:
            first = [*await one("id", user_nickname=name), *await one("id", user_cardname=name)]
            silent = (suspects | {row["user_id"] for row in first}) - known - {bot}
            last = [row for user_id in silent for row in await one("-id", user_id=user_id)]
            seen_as = ("user_id", "user_nickname", "user_cardname")  # 账号也算：「10009」可能说的就是 ta
            return any(_names_equal(name, row[column]) for row in last for column in seen_as)
        except Exception as exc:
            self.ctx.logger.warning("读不到以前的消息，不知道还有没有人叫「%s」 stream=%s: %s", name, stream_id, exc)
            return None

    # ------------------------------------------------------------------ #
    # 数据存取
    # ------------------------------------------------------------------ #
    def _get_score(self, record: AffinityRecord, key: str) -> float:
        return record.scores.get(key, self._default_score)

    async def _load_or_create(self, ref: PersonRef, stream_id: str) -> AffinityRecord:
        """读取记录；不存在则冷启动生成并落库。模型没回答时给一份没存的默认档案，下次再问。"""
        assert self._store is not None
        record = await self._store.get(ref.person_id)
        if record is not None:
            return record
        # 同一个人并发触发时只生成一次
        lock = self._gen_locks.setdefault(ref.person_id, asyncio.Lock())
        async with lock:
            record = await self._store.get(ref.person_id)
            if record is not None:
                return record
            record = await self._regenerate_record(ref, stream_id, existing=None)
            # 想的时候工具可能已建了档，那就用那份
            return record or await self._store.get(ref.person_id) or self._new_record(ref)

    # ------------------------------------------------------------------ #
    # 工具：加 / 减分
    # ------------------------------------------------------------------ #
    @Tool(
        "adjust_score",
        description=(
            "给某个人的好感度或某个子项维度加分 / 减分（delta 可为负）。"
            "这是一个欢乐向的设定，可凭你的主观态度调整。"
            "target 传对方的 QQ 号（user_id）或名字；群聊里必须写明，只有私聊可以不传（=对方）。"
            "dimension 传 'total'（好感度整体评分，独立于各维度）或某个维度 key；不传默认 total。"
            f"{_SCORE_GUIDANCE_FOR_TOOLS} "
            "调整后会按配置以【系统通知】播报，并返回该项的新数值。"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
            _param("dimension", ToolParamType.STRING, "'total' 或维度 key；省略=total", False),
            _param("delta", ToolParamType.FLOAT, "增量，可正可负", True),
            _param("reason", ToolParamType.STRING, "变动缘由（会出现在系统通知里）", False),
        ],
    )
    async def adjust_score(
        self,
        delta: float,
        target: str = "",
        dimension: str = "total",
        reason: str = "",
        **kwargs: Any,
    ) -> dict[str, str]:
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        dim_key, dim_label, dim_error = self._resolve_dimension(dimension)
        if dim_error:
            return {"content": dim_error}
        delta_value = _finite_number(delta)
        if delta_value is None:
            return {"content": "delta 必须是一个有限的数字，分数没有改动。"}

        new_value = await self._apply_delta(ref, dim_key, delta_value)
        await self._maybe_notify(ref, dim_key, dim_label, delta_value, new_value, reason, kwargs)
        return {
            "content": (
                f"已给 {ref.display_name} 的「{dim_label}」{_fmt_delta(delta_value)}，"
                f"当前 {_fmt_num(new_value)}。"
            )
        }

    @Tool(
        "set_score",
        description=(
            "直接把某个人的好感度或某个子项维度设定为指定数值（用于重置 / 校准）。"
            f"target、dimension 规则同 adjust_score。{_SCORE_GUIDANCE_FOR_TOOLS}"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
            _param("dimension", ToolParamType.STRING, "'total' 或维度 key；省略=total", False),
            _param("value", ToolParamType.FLOAT, "要设定的数值", True),
            _param("reason", ToolParamType.STRING, "变动缘由（会出现在系统通知里）", False),
        ],
    )
    async def set_score(
        self,
        value: float,
        target: str = "",
        dimension: str = "total",
        reason: str = "",
        **kwargs: Any,
    ) -> dict[str, str]:
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        dim_key, dim_label, dim_error = self._resolve_dimension(dimension)
        if dim_error:
            return {"content": dim_error}
        new_value = _finite_number(value)
        if new_value is None:
            return {"content": "value 必须是一个有限的数字，分数没有改动。"}

        old_value, applied = await self._set_value(ref, dim_key, new_value)
        delta = applied - old_value
        await self._maybe_notify(ref, dim_key, dim_label, delta, applied, reason, kwargs)
        return {"content": f"已把 {ref.display_name} 的「{dim_label}」设定为 {_fmt_num(applied)}。"}

    def _resolve_dimension(self, dimension: str) -> tuple[str, str, Optional[str]]:
        """把传入的 dimension 解析成 (key, label, error)。"""
        raw = str(dimension or "total").strip()
        lowered = raw.lower()
        if lowered in ("total", "好感度", "") or raw == self._total_label:
            return "total", self._total_label, None
        canonical = LEGACY_DIMENSION_ALIASES.get(raw) or LEGACY_DIMENSION_ALIASES.get(lowered)
        if canonical:
            raw = canonical
            lowered = canonical.lower()
        for dim in self._dimensions:
            if raw == dim.key or lowered == dim.key.lower() or raw == dim.label:
                return dim.key, dim.label, None
        valid = "、".join(["total"] + [f"{d.key}({d.label})" for d in self._dimensions])
        return "", "", f'未知维度「{dimension}」。可用：{valid}。'

    async def _apply_delta(self, ref: PersonRef, dim_key: str, delta: float) -> float:
        assert self._store is not None
        async with self._store.lock:
            record = await self._store.get(ref.person_id) or self._new_record(ref)
            self._sync_identity(record, ref)
            if dim_key == "total":
                record.total += delta
                new_value = record.total
            else:
                current = record.scores.get(dim_key, self._default_score)
                new_value = current + delta
                record.scores[dim_key] = new_value
            record.updated_at = _now()
            await self._store.upsert(record)
        return new_value

    async def _set_value(self, ref: PersonRef, dim_key: str, value: float) -> tuple[float, float]:
        assert self._store is not None
        async with self._store.lock:
            record = await self._store.get(ref.person_id) or self._new_record(ref)
            self._sync_identity(record, ref)
            if dim_key == "total":
                old = record.total
                record.total = value
            else:
                old = record.scores.get(dim_key, self._default_score)
                record.scores[dim_key] = value
            record.updated_at = _now()
            await self._store.upsert(record)
        return old, value

    def _new_record(self, ref: PersonRef) -> AffinityRecord:
        return AffinityRecord(
            person_id=ref.person_id,
            platform=ref.platform,
            user_id=ref.user_id,
            display_name=ref.display_name,
            total=self._default_score,
            scores={},
            description="",
            updated_at=_now(),
        )

    def _sync_identity(self, record: AffinityRecord, ref: PersonRef) -> None:
        record.platform = ref.platform or record.platform
        record.user_id = ref.user_id or record.user_id
        record.display_name = ref.display_name or record.display_name

    async def _maybe_notify(
        self,
        ref: PersonRef,
        dim_key: str,
        dim_label: str,
        delta: float,
        new_value: float,
        reason: str,
        kwargs: dict[str, Any],
    ) -> None:
        notify = self.config.notify
        if not _ebool(notify.enabled, DEFAULT_NOTIFY_ENABLED):
            return
        notify_dims = notify.notify_dimensions
        notify_list = DEFAULT_NOTIFY_DIMENSIONS if notify_dims is None else list(notify_dims)
        if not notify_list:
            return
        if not any(t.strip().lower() in NOTIFY_ALL_TOKENS for t in notify_list):
            if dim_key not in notify_list:
                return
        stream_id = _resolve_stream_id(kwargs)
        if not stream_id:
            return
        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        template = _etmpl(notify.notify_template, DEFAULT_NOTIFY_TEMPLATE)
        text = _render(
            template,
            name=ref.display_name,
            dimension=dim_label,
            delta=_fmt_delta(delta),
            new_value=_fmt_num(new_value),
            reason=reason.strip() or "（未说明）",
            nickname=nickname,
        )
        await self.ctx.send.text(text, stream_id)

    # ------------------------------------------------------------------ #
    # 工具：简介
    # ------------------------------------------------------------------ #
    @Tool(
        "append_impression",
        description=(
            "给某个人的人物印象简介追加一段文字（会出现在 ta 的好感度卡右侧）。"
            "target 规则同 adjust_score。"
            "persistent_impression 开启时可累积长文；仅超出存储字节上限时才会写回精简。"
        ),
        parameters=[
            _param("content", ToolParamType.STRING, "要追加的简介文字", True),
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
        ],
    )
    async def append_impression(self, content: str, target: str = "", **kwargs: Any) -> dict[str, str]:
        content = _coalesce_text(content, kwargs, "impression", "description", "text", "note", "body")
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        return await self._write_description(ref, content, mode="append")

    @Tool(
        "rewrite_impression",
        description=(
            "用新内容【完全覆盖】某个人的人物印象简介。target 规则同 adjust_score。"
            "persistent_impression 开启时超出存储字节上限会在后台写回精简；"
            "关闭时超出 size_limit 会在后台写回精简。"
        ),
        parameters=[
            _param("content", ToolParamType.STRING, "新的完整简介", True),
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
        ],
    )
    async def rewrite_impression(self, content: str, target: str = "", **kwargs: Any) -> dict[str, str]:
        content = _coalesce_text(content, kwargs, "impression", "description", "text", "note", "body")
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        return await self._write_description(ref, content, mode="rewrite")

    async def _write_description(self, ref: PersonRef, content: str, *, mode: str) -> dict[str, str]:
        if not str(content or "").strip():
            action = "追加到" if mode == "append" else "覆盖"
            return {"content": f"简介内容为空，未{action} {ref.display_name} 的人物印象（原内容已保留）。请把简介文字放进 content 参数后重试。"}
        assert self._store is not None
        desc_cfg = self.config.description
        size_limit = _eint(desc_cfg.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)
        note_limit = _eint(desc_cfg.impression_note_size_limit, DEFAULT_IMPRESSION_NOTE_SIZE_LIMIT, minimum=1)
        persistent = _ebool(desc_cfg.persistent_impression, DEFAULT_PERSISTENT_IMPRESSION)
        async with self._store.lock:
            record = await self._store.get(ref.person_id) or self._new_record(ref)
            self._sync_identity(record, ref)
            if mode == "append":
                base = record.description.rstrip()
                record.description = (base + ("\n" if base else "") + content.strip()).strip()
            else:
                record.description = content.strip()
            record.updated_at = _now()
            used_chars = len(record.description)
            used_bytes = _text_byte_len(record.description)
            await self._store.upsert(record)
        self._maybe_schedule_storage_compact(ref.person_id, ref.display_name, record.description)
        action = "已追加到" if mode == "append" else "已覆盖"
        if persistent:
            msg = (
                f"{action} {ref.display_name} 的简介，当前 {used_chars} 字符（{used_bytes} 字节）。"
                f" 卡面显示上限 {size_limit} 字符，存储上限 {note_limit} 字节。"
            )
            if used_bytes > note_limit:
                msg += " 已超过存储上限，后台自动精简中。"
        else:
            msg = f"{action} {ref.display_name} 的简介，当前 {used_chars} 字符（上限 {size_limit}）。"
            if used_chars > size_limit:
                msg += " 已超限，后台自动精简中。"
        return {"content": msg}

    def _maybe_schedule_storage_compact(self, person_id: str, name: str, text: str) -> None:
        desc_cfg = self.config.description
        persistent = _ebool(desc_cfg.persistent_impression, DEFAULT_PERSISTENT_IMPRESSION)
        size_limit = _eint(desc_cfg.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)
        note_limit = _eint(desc_cfg.impression_note_size_limit, DEFAULT_IMPRESSION_NOTE_SIZE_LIMIT, minimum=1)
        if persistent:
            if _text_byte_len(text) > note_limit:
                self._schedule(self._safe_compact_description(person_id, name, note_limit, "bytes"))
        elif len(text) > size_limit:
            self._schedule(self._safe_compact_description(person_id, name, size_limit, "chars"))

    async def _llm_generate(
        self,
        prompt: str,
        configured: str,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """按配置调用 Host LLM：任务名走 ``task_name``，否则 ``model_name``。"""
        available: list[str] | None
        try:
            raw = await self.ctx.llm.get_available_models()
            available = list(raw) if raw else []
        except Exception as exc:
            self.ctx.logger.warning("获取 Host 模型任务列表失败，按任务名调用: %s", exc)
            available = None
        task_name, model_name = resolve_llm_route(configured, available)
        kwargs: dict[str, Any] = {
            "prompt": prompt,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout_ms": self._llm_rpc_timeout_ms,
        }
        if task_name:
            kwargs["task_name"] = task_name
        if model_name:
            kwargs["model_name"] = model_name
        return await self.ctx.llm.generate(**kwargs)

    async def _safe_compact_description(self, person_id: str, name: str, limit: int, limit_unit: str) -> None:
        try:
            await self._compact_description(person_id, name, limit, limit_unit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning("简介精简失败 person_id=%s: %s", person_id, exc, exc_info=True)

    async def _compact_description_text(self, name: str, text: str, limit: int, limit_unit: str) -> str:
        """让模型把简介缩到上限以内，返回它给出的最短一版；没能缩短就原样返回，要不要截断由调用方定。"""
        desc_cfg = self.config.description
        task_name = _estr(desc_cfg.compact_model, DEFAULT_COMPACT_MODEL)
        temperature = _efloat(desc_cfg.compact_temperature, DEFAULT_COMPACT_TEMPERATURE)
        max_tokens = _eint(desc_cfg.compact_max_tokens, DEFAULT_COMPACT_MAX_TOKENS, minimum=0)
        if max_tokens <= 0:
            basis = limit if limit_unit == "chars" else max(limit // 2, 256)
            max_tokens = min(basis * AUTO_COMPACT_MAX_TOKENS_MULTIPLIER, AUTO_COMPACT_MAX_TOKENS_CEILING)
        attempts = _eint(desc_cfg.max_compact_attempts, DEFAULT_MAX_COMPACT_ATTEMPTS, minimum=1)
        template = _etmpl(desc_cfg.compact_prompt_template, DEFAULT_COMPACT_PROMPT_TEMPLATE)

        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        personality = await self.ctx.config.get("personality.personality", "") or ""
        reply_style = await self.ctx.config.get("personality.reply_style", "") or ""

        current = text
        best = current
        label = _limit_label(limit, limit_unit)
        for attempt in range(1, attempts + 1):
            prompt = _render(
                template,
                nickname=nickname,
                personality=personality,
                reply_style=reply_style,
                name=name,
                used=_text_used(current, limit_unit),
                limit_label=label,
                description=current,
            )
            result = await self._llm_generate(
                prompt,
                task_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            if not result.get("success"):
                self.ctx.logger.warning("简介精简第 %d 次 LLM 调用失败: %s", attempt, result.get("error"))
                break
            new_desc = (result.get("response") or "").strip()
            if not new_desc:
                break
            if _text_byte_len(new_desc) < _text_byte_len(best):
                best = new_desc
            current = new_desc
            if _text_within_limit(new_desc, limit, limit_unit):
                return new_desc
        return best

    async def _compact_description(self, person_id: str, name: str, limit: int, limit_unit: str) -> None:
        """把超限的笔记精简后写回。

        模型调用不占锁。期间笔记又被改过，就放弃这一版：那次改动自己会再触发精简。
        模型没能压到上限以内（调用失败，或只短了一点）时也不动原文：硬截断丢掉的正是最新写下的内容。
        """
        assert self._store is not None
        record = await self._store.get(person_id)
        if record is None or _text_within_limit(record.description, limit, limit_unit):
            return
        note = record.description
        compacted = await self._compact_description_text(name, note, limit, limit_unit)
        if not _text_within_limit(compacted, limit, limit_unit):
            return
        async with self._store.lock:
            record = await self._store.get(person_id)
            if record is None or record.description != note:
                return
            record.description = compacted
            record.updated_at = _now()
            await self._store.upsert(record)

    async def _description_for_card(self, ref: PersonRef, record: AffinityRecord) -> str:
        text = record.description.strip()
        if not text:
            return "（这个人还很神秘，暂无印象。）"
        return await self._fit_card(ref.display_name, text)

    async def _fit_card(self, name: str, text: str) -> str:
        """把一段简介压到卡面上限以内：先让模型精简，压不到就截断。"""
        size_limit = _eint(self.config.description.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)
        if len(text) <= size_limit:
            return text
        try:
            text = await self._compact_description_text(name, text, size_limit, "chars")
        except Exception as exc:
            self.ctx.logger.warning("卡面简介精简失败: %s", exc)
        return _truncate_text(text, size_limit, "chars")

    # ------------------------------------------------------------------ #
    # 工具：详情 / 刷新
    # ------------------------------------------------------------------ #
    @Tool(
        "get_impression_detail",
        description=(
            "以 Markdown 形式获取某个人的好感度详细信息（好感度整体评分、各维度分值、简介）。"
            f"target 规则同 adjust_score。{_SCORE_GUIDANCE_FOR_TOOLS} "
            "库中没有该人时会先冷启动生成。"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
        ],
    )
    async def get_impression_detail(self, target: str = "", **kwargs: Any) -> dict[str, str]:
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        stream_id = _resolve_stream_id(kwargs)
        record = await self._load_or_create(ref, stream_id)
        return {"content": self._render_detail_markdown(ref, record, scale_note=True)}

    @Tool(
        "refresh_impression",
        description=(
            "小幅更新请优先用 nudge_impression；本工具是结合长期记忆的全面重算。"
            "结合 PersonInfo 印象记忆、最近聊天与既有数据，用你的口吻重新评估某个人的"
            f"好感度各项分值与简介（既有数据会作为参考一并更新）。印象笔记长于卡面上限时保留原文、只重算分值；"
            f"要记下某件事，请用 append_impression。target 规则同 adjust_score。"
            f"{_SCORE_GUIDANCE_FOR_TOOLS}"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
        ],
    )
    async def refresh_impression(self, target: str = "", **kwargs: Any) -> dict[str, str]:
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        stream_id = _resolve_stream_id(kwargs)
        record = await self._refresh_record(ref, stream_id)
        if record is None:
            return {"content": _not_refreshed_text(ref.display_name)}
        return {
            "content": f"已刷新对 {ref.display_name} 的印象。\n\n"
            + self._render_detail_markdown(ref, record, scale_note=True)
        }

    @Tool(
        "nudge_impression",
        description=(
            "用较小的近期聊天上下文，对某人已有印象档案做增量微调（deltas，可选微调简介）。"
            "适合「最近有点变化、但不必全面重算」的场合。没有档案时不要调用（请让用户先 /卡片，或改用 refresh_impression 做冷启动）。"
            "对方最近没在当前聊天里说过话时，不会有任何变化。"
            "调用后立即返回，LLM 在后台完成；不要等待结果，也不要向用户复述本次微调。"
            "target 规则同 adjust_score。"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
        ],
    )
    async def nudge_impression(self, target: str = "", **kwargs: Any) -> dict[str, str]:
        """立即返回。LLM 微调放到后台，避免挡住 Host 的 plugin.invoke_tool（默认 60s）。"""
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        if self._store is None:
            return {"content": "印象档案还没准备好。"}
        existing = await self._store.get(ref.person_id)
        if existing is None:
            return {"content": "还没有这个人的印象档案。"}
        if ref.person_id in self._nudge_inflight:
            return {
                "content": (
                    f"对 {ref.display_name} 的印象微调已在后台进行。"
                    "不必再次调用，也不必向用户说明。"
                )
            }
        self._nudge_inflight.add(ref.person_id)
        stream_id = _resolve_stream_id(kwargs)
        try:
            self._schedule(self._nudge_record_in_background(ref, stream_id))
        except Exception:
            self._nudge_inflight.discard(ref.person_id)
            raise
        return {
            "content": (
                f"已开始在后台微调对 {ref.display_name} 的印象。"
                "ta 最近没在本聊天里说过话的话什么都不会改；要记下某件事，请用 append_impression 或 adjust_score。"
                "本轮回复不必等待，也不必向用户说明这次微调。"
            )
        }

    @Tool(
        "send_impression_card",
        description=(
            "向当前聊天流发送某人的印象卡片图片（与 /卡片 命令相同的卡面）。"
            "适合在对话中你想主动展示、介绍或总结某人对你的印象档案时使用，"
            "例如对方询问印象、聊到好感相关话题、或你想用卡片回应互动。"
            "target 传 QQ 号、平台昵称、你给的别名（person_name）、群名片或 person_id；"
            "群聊里必须写明，只有私聊可以省略（=对方）。"
            "若库中尚无该人档案会先冷启动生成；可选 refresh_first 在发送前先刷新一次（同 refresh_impression）。"
            "可选 radar_top_n 覆盖雷达图显示的维度数量（留空或 0 则用配置 radar_top_n）。"
        ),
        parameters=[
            _param("target", ToolParamType.STRING, _TARGET_PARAM_DESCRIPTION, False),
            _param(
                "refresh_first",
                ToolParamType.BOOLEAN,
                "发送前是否先刷新评估（同 refresh_impression）",
                False,
            ),
            _param(
                "radar_top_n",
                ToolParamType.INTEGER,
                "雷达图显示几个得分最高的维度（0=用配置 radar_top_n）",
                False,
            ),
        ],
    )
    async def send_impression_card(
        self,
        target: str = "",
        refresh_first: bool = False,
        radar_top_n: int = 0,
        **kwargs: Any,
    ) -> dict[str, str]:
        ref, error = await self._resolve_target(target, kwargs)
        if error or ref is None:
            return {"content": error or "解析对象失败。"}
        stream_id = _resolve_stream_id(kwargs)
        if not stream_id:
            return {"content": "缺少 stream_id，无法在当前聊天发送卡片。"}
        refreshed = ""
        try:
            if refresh_first:
                if await self._refresh_record(ref, stream_id) is None:
                    return {"content": _not_refreshed_text(ref.display_name) + "卡片也没有发；要发原来的卡片，别带 refresh_first。"}
                refreshed = _REFRESHED_BUT
            card_error = await self._generate_and_send_card(
                ref, stream_id, radar_top_n=radar_top_n or None
            )
            if card_error:
                return {"content": refreshed + card_error}
        except Exception as exc:
            self.ctx.logger.error("send_impression_card 失败: %s", exc, exc_info=True)
            return {"content": refreshed + "发送印象卡片时出错了……"}
        action = "已刷新并发送" if refresh_first else "已发送"
        return {"content": f"{action} {ref.display_name} 的印象卡片。"}

    def _scale_context_line(self) -> str:
        """供 LLM 参考的评分尺度说明：默认中间值与常见区间。"""
        return (
            f"评分尺度：默认中间值 {_fmt_num(self._default_score)}，"
            f"常见区间 {_fmt_scale_range(self._scale_min, self._scale_max)}"
            "（无硬性上下限，可越界）；每项都是越高越正向。"
        )

    def _render_detail_markdown(
        self,
        ref: PersonRef,
        record: AffinityRecord,
        *,
        dims: Optional[list[tuple[str, float]]] = None,
        scale_note: bool = False,
        note: Optional[str] = None,
    ) -> str:
        """渲染好感度档案 Markdown。

        dims 为 None 时列出全部维度；传入 (label, value) 列表则只列出这些维度
        （用于让文字与卡片雷达图展示的维度保持一致）。
        scale_note=True 时附上评分尺度说明，给 LLM 提供量纲上下文。
        note 为 None 时写出库里的整本笔记；随卡片发出去的文字要传卡面上的那段。
        """
        lines = [f"## {ref.display_name} 的{self._total_label}档案"]
        if ref.user_nickname and ref.user_nickname != ref.display_name:
            lines.append(f"- QQ 昵称：{ref.user_nickname}")
        if ref.person_name:
            lines.append(f"- 别名：{ref.person_name}")
        if ref.group_cardname:
            lines.append(f"- 群名片：{ref.group_cardname}")
        lines.append(
            f"- **{self._total_label}：{_fmt_num(record.total)}**"
            f"（{self._total_label}是独立的整体评分，并非下列维度之和或平均）"
        )
        if scale_note:
            lines.append(f"- {self._scale_context_line()}")
        lines.append("")
        if dims is None:
            rows = [(d.label, self._get_score(record, d.key)) for d in self._dimensions]
            header = "| 维度 | 数值 |"
        else:
            rows = dims
            header = "| 维度（雷达图所示） | 数值 |"
        lines.append(header)
        lines.append("| --- | --- |")
        for label, value in rows:
            lines.append(f"| {label} | {_fmt_num(value)} |")
        lines.append("")
        lines.append("**印象简介：**")
        lines.append(note or record.description.strip() or "（暂无）")
        return "\n".join(lines)

    async def _inject_impression_context(
        self,
        stream_id: str,
        ref: PersonRef,
        record: AffinityRecord,
        radar_dims: list[tuple[str, float]],
        note: str,
        *,
        sent: bool,
    ) -> None:
        """向麦麦的 Maisaka 上下文注入刚发送的印象卡片 Markdown 摘要；没发出去就照实说。

        只列出卡片雷达图实际展示的维度，与图保持一致；并附评分尺度说明。
        这只是背景信息，不需要刻意提起。
        """
        if sent:
            markdown = self._render_detail_markdown(ref, record, dims=radar_dims, scale_note=True, note=note)
            body = (
                f"[系统·印象卡片] 你刚刚向用户发送了关于「{ref.display_name}」的印象卡片，"
                "以下为卡片中的分值与简介，仅作背景信息留存、无需特意提起，对方主动问及时再参考：\n\n"
                f"{markdown}"
            )
            visible_text = f"已发送 {ref.display_name} 的印象卡片"
        else:
            body = f"[系统·印象卡片] 关于「{ref.display_name}」的印象卡片没有发出去，对方没有看到。"
            visible_text = f"{ref.display_name} 的印象卡片没有发出去"
        try:
            await self.ctx.maisaka.context.append(
                stream_id=stream_id,
                segments=[{"type": "text", "content": body}],
                visible_text=visible_text,
                source_kind="plugin:com.0-hz.impression-card",
            )
        except Exception as exc:
            self.ctx.logger.debug("注入印象卡片上下文失败: %s", exc)

    # ------------------------------------------------------------------ #
    # 命令：查询卡片 / 刷新
    # ------------------------------------------------------------------ #
    @Command(
        "impression_card",
        pattern=r"^/(?:卡片|card|印象卡片(?!帮助)|impression_card(?!_))(?:\s+(?P<target>.+))?$",
        description="查询印象卡片。/卡片 查自己，/卡片 @某人 或 /卡片 名字 查他人；可加 雷达:N 指定雷达显示维度数。",
    )
    async def cmd_card(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = _resolve_stream_id(kwargs)
        query_kwargs, radar_top_n_spec = self._card_kwargs_with_radar_top_n(kwargs)
        try:
            ref, error = await self._resolve_query_target(query_kwargs)
            if error or ref is None:
                if stream_id:
                    await self.ctx.send.text(error or "找不到这个人。", stream_id)
                return False, error or "解析对象失败", 2
            if self._store is not None:
                existing = await self._store.get(ref.person_id)
                if should_light_nudge_on_card(
                    enabled=self._light_refresh_enabled,
                    has_record=existing is not None,
                ):
                    await self._nudge_record(ref, stream_id)
            card_error = await self._generate_and_send_card(
                ref, stream_id, radar_top_n_spec=radar_top_n_spec
            )
            if card_error:
                if stream_id:
                    await self.ctx.send.text(card_error, stream_id)
                return False, card_error, 2
        except Exception as exc:
            self.ctx.logger.error("生成印象卡片失败: %s", exc, exc_info=True)
            if stream_id:
                await self.ctx.send.text("生成好感度卡时出错了……", stream_id)
            return False, "生成失败", 2
        return True, "已发送好感度卡", 2

    @Command(
        "impression_card_help",
        pattern=r"^/(?:印象卡片帮助|impression_card_help)(?:\s*)$",
        aliases=["/卡片帮助", "/card_help"],
        description="显示印象卡片插件的命令、工具与雷达维度用法帮助。",
    )
    async def cmd_help(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = _resolve_stream_id(kwargs)
        text = self._impression_help_text()
        if stream_id:
            await self.ctx.send.text(text, stream_id)
        return True, "已发送帮助", 1

    @Command(
        "impression_refresh",
        pattern=r"^/(?:刷新印象|refresh_impression)(?:\s+(?P<target>.+))?$",
        description="刷新对某人的印象（重算各项分值与简介；长笔记保留原文）。/刷新印象 或 /刷新印象 @某人；可加 雷达:N 指定雷达显示维度数。",
    )
    async def cmd_refresh(self, **kwargs: Any) -> tuple[bool, str, int]:
        stream_id = _resolve_stream_id(kwargs)
        perm_error = self._refresh_permission_error(kwargs)
        if perm_error:
            if stream_id:
                await self.ctx.send.text(perm_error, stream_id)
            return False, perm_error, 2
        query_kwargs, radar_top_n_spec = self._card_kwargs_with_radar_top_n(kwargs)
        failure = "刷新印象时出错了……"
        try:
            ref, error = await self._resolve_query_target(query_kwargs)
            if error or ref is None:
                if stream_id:
                    await self.ctx.send.text(error or "找不到这个人。", stream_id)
                return False, error or "解析对象失败", 2
            if await self._refresh_record(ref, stream_id) is None:
                text = _not_refreshed_text(ref.display_name)
                if stream_id:
                    await self.ctx.send.text(text, stream_id)
                return False, text, 2
            failure = _REFRESHED_BUT + "发送印象卡片时出错了……"
            card_error = await self._generate_and_send_card(
                ref, stream_id, radar_top_n_spec=radar_top_n_spec
            )
            if card_error:
                text = _REFRESHED_BUT + card_error
                if stream_id:
                    await self.ctx.send.text(text, stream_id)
                return False, text, 2
        except Exception as exc:
            self.ctx.logger.error("刷新印象卡片失败: %s", exc, exc_info=True)
            if stream_id:
                await self.ctx.send.text(failure, stream_id)
            return False, failure, 2
        return True, "已刷新并发送", 2

    async def _resolve_query_target(self, kwargs: dict[str, Any]) -> tuple[Optional[PersonRef], str]:
        """命令查询的对象解析：自己 / @他人 / 名字（受 allow_query_others 约束）。"""
        platform, caller_uid, group_id = _caller_identity(kwargs)
        stream_id = _resolve_stream_id(kwargs)
        matched = kwargs.get("matched_groups") or {}
        target_text = _normalize_person_target(str(matched.get("target") or ""))
        at_uid = _extract_target_user_id(kwargs)

        wants_other = bool(at_uid or target_text)
        if wants_other and not self._allow_query_others:
            return None, "当前只允许查询自己的卡片哦。"

        if at_uid:
            ref = await self._person_from_user(platform, at_uid, stream_id)
            return (ref, "") if ref else (None, "找不到 @ 的那个人。")
        if target_text:
            return await self._person_from_text(platform, target_text, group_id=group_id, stream_id=stream_id)

        if not caller_uid:
            return None, "拿不到你的身份信息。"
        ref = await self._person_from_user(platform, caller_uid, stream_id)
        return (ref, "") if ref else (None, "找不到你的人物信息。")

    # ------------------------------------------------------------------ #
    # 冷启动 / 刷新：调 LLM 生成参数与简介
    # ------------------------------------------------------------------ #
    async def _refresh_record(self, ref: PersonRef, stream_id: str) -> Optional[AffinityRecord]:
        """重评已有档案（没有就建档）。返回 None：模型没给出可用的结果，档案没有改动。"""
        assert self._store is not None
        existing = await self._store.get(ref.person_id)
        return await self._regenerate_record(ref, stream_id, existing=existing)

    async def _regenerate_record(
        self, ref: PersonRef, stream_id: str, *, existing: Optional[AffinityRecord]
    ) -> Optional[AffinityRecord]:
        """让模型评分并写回档案。

        模型要想几十秒，这期间工具可能已经改过这份档案，所以写之前在锁里重读：
        期间改过的分数和笔记保留，其余以这次评估为准；它没给出的不动。
        模型没回答时什么都不写，返回 None。
        """
        assert self._store is not None
        profile = await self._ask_for_profile(ref, stream_id, existing=existing)
        if profile is None:
            return None
        # 模型自己写过了卡面上限的，先压到上限以内再写：不然会当成积累下来的长笔记，以后刷新再也不重写
        description = await self._fit_card(ref.display_name, str(profile.get("description") or "").strip())
        before = existing or self._new_record(ref)
        async with self._store.lock:
            record = await self._store.get(ref.person_id)
            if record is None:  # 还没有，或者期间被删掉了：整份用这次的评估
                record = before = self._new_record(ref)
            self._sync_identity(record, ref)
            if record.total == before.total:
                record.total = _coerce_float(profile.get("total"), record.total)
            scores = profile.get("scores")
            if not isinstance(scores, Mapping):
                scores = {}
            for dim in self._dimensions:
                score = self._get_score(record, dim.key)
                if score == self._get_score(before, dim.key):
                    score = _coerce_float(scores.get(dim.key), score)
                record.scores[dim.key] = score
            if description and record.description == before.description:
                record.description = description
            record.updated_at = _now()
            await self._store.upsert(record)
        self._maybe_schedule_storage_compact(ref.person_id, ref.display_name, record.description)
        return record

    async def _nudge_record_in_background(self, ref: PersonRef, stream_id: str) -> None:
        """在工具返回之后跑 LLM 微调。失败只记日志，调用方已经离开。"""
        try:
            outcome = await self._nudge_record(ref, stream_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.ctx.logger.warning(
                "后台微调印象失败 person_id=%s: %s", ref.person_id, exc, exc_info=True
            )
            return
        finally:
            self._nudge_inflight.discard(ref.person_id)
        if outcome.missing:
            self.ctx.logger.info("后台微调跳过：尚无档案 person_id=%s", ref.person_id)
            return
        if outcome.failed:
            self.ctx.logger.warning(
                "后台微调印象未写入 person_id=%s: %s", ref.person_id, outcome.error
            )
            return
        self.ctx.logger.info(
            "后台微调印象完成 person_id=%s deltas=%s note_changed=%s",
            ref.person_id,
            outcome.applied,
            outcome.note_changed,
        )

    async def _nudge_record(self, ref: PersonRef, stream_id: str) -> NudgeOutcome:
        assert self._store is not None
        lock = self._gen_locks.setdefault(ref.person_id, asyncio.Lock())
        async with lock:
            existing = await self._store.get(ref.person_id)
            if existing is None:
                return NudgeOutcome(
                    record=None,
                    applied=[],
                    note_changed=False,
                    missing=True,
                    error="还没有这个人的印象档案。",
                )
            score_lines = [f"total（{self._total_label}）: {_fmt_num(existing.total)}"]
            for dim in self._dimensions:
                score_lines.append(
                    f"{dim.key}（{dim.label}）: {_fmt_num(existing.scores.get(dim.key, self._default_score))}"
                )
            current_scores_block = "\n".join(score_lines)

            size_limit = _eint(self.config.description.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)
            ignore = self._keeps_note(existing)
            if ignore:
                note_policy = (
                    "【笔记策略】当前笔记长于卡面上限，这是持久印象期刊。"
                    "禁止返回 description（或返回也会被忽略）。只调整 deltas。"
                )
                current_note = existing.description[:size_limit] + "…"
            else:
                note_policy = "【笔记策略】可以返回微调后的完整笔记，或省略以保留。"
                current_note = existing.description or "（无）"

            nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
            personality = await self.ctx.config.get("personality.personality", "") or ""
            reply_style = await self.ctx.config.get("personality.reply_style", "") or ""

            task_name = _estr(self.config.light_refresh.model, "") or _estr(
                self.config.cold_start.model, DEFAULT_COLD_START_MODEL
            )
            temperature = _efloat(self.config.light_refresh.temperature, DEFAULT_LIGHT_TEMPERATURE)
            max_tokens = _eint(self.config.light_refresh.max_tokens, DEFAULT_LIGHT_MAX_TOKENS, minimum=0) or None
            template = _etmpl(self.config.light_refresh.prompt_template, DEFAULT_LIGHT_REFRESH_PROMPT_TEMPLATE)
            allowed = frozenset({"total", *(d.key for d in self._dimensions)})
            dimensions_doc = "\n".join(
                f"- {d.key}（{d.label}）：{d.description or d.label}" for d in self._dimensions
            )
            recent_chat = await self._recent_chat_text(
                ref, stream_id, hours=self._light_recent_hours, limit=self._light_recent_messages_limit
            )
            if not recent_chat:
                # 微调只有最近聊天这一个依据；ta 没说话就没有可调的。
                return NudgeOutcome(record=existing, applied=[], note_changed=False)
            prompt = _render(
                template,
                nickname=nickname,
                personality=personality,
                reply_style=reply_style,
                name=ref.display_name,
                total_label=self._total_label,
                scale_min=_fmt_num(self._scale_min),
                scale_max=_fmt_num(self._scale_max),
                default_score=_fmt_num(self._default_score),
                dimensions_doc=dimensions_doc,
                current_scores_block=current_scores_block,
                current_note=current_note,
                note_policy=note_policy,
                person_identities=_format_person_identities(ref),
                recent_chat=recent_chat,
                size_limit=size_limit,
            )

            failed = NudgeOutcome(
                record=existing,
                applied=[],
                note_changed=False,
                failed=True,
                error="微调印象失败，已保留原档案。",
            )
            try:
                result = await self._llm_generate(
                    prompt,
                    task_name,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
            except Exception as exc:
                self.ctx.logger.warning("微调印象 LLM 调用异常: %s", exc, exc_info=True)
                return failed

            parsed = _extract_json_object(result.get("response", "")) if result.get("success") else None
            if parsed is None:
                self.ctx.logger.info(
                    "微调印象未拿到有效 JSON，已保留原档案 person_id=%s", ref.person_id
                )
                return failed

            deltas, desc = parse_nudge_payload(
                parsed,
                allowed_keys=allowed,
                max_abs_delta=self._light_max_abs_delta,
                labels={self._total_label: "total", **{dim.label: dim.key for dim in self._dimensions}},
            )
            async with self._store.lock:
                # 增量加在现在的分数上；模型想的时候笔记若被改过，就不用它按旧笔记改写的那份。
                record = await self._store.get(ref.person_id)
                if record is None:  # 期间被删掉了：不拿旧的写回去
                    return NudgeOutcome(record=None, applied=[], note_changed=False, missing=True)
                self._sync_identity(record, ref)
                record, applied, note_changed = apply_nudge_to_record(
                    record,
                    deltas,
                    desc,
                    ignore_description=ignore or record.description != existing.description,
                    default_score=self._default_score,
                )
                if applied or note_changed:
                    await self._store.upsert(record)
            if note_changed:
                self._maybe_schedule_storage_compact(ref.person_id, ref.display_name, record.description)
            return NudgeOutcome(record=record, applied=applied, note_changed=note_changed, error="")

    def _keeps_note(self, record: AffinityRecord) -> bool:
        """笔记长于卡面上限：那是一点点积累下来的，刷新和微调只改分数，不换掉它。"""
        cfg = self.config.description
        persistent = _ebool(cfg.persistent_impression, DEFAULT_PERSISTENT_IMPRESSION)
        return persistent and len(record.description) > _eint(cfg.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)

    async def _ask_for_profile(
        self, ref: PersonRef, stream_id: str, *, existing: Optional[AffinityRecord]
    ) -> Optional[dict[str, Any]]:
        """让模型给出 ``total`` / ``scores`` / ``description``；一样都没拿到时返回 None。

        要保留的长笔记不收新简介，只给了简介也就等于什么都没给。
        """
        await self._load_memory_for_generation(ref)
        cold = self.config.cold_start
        task_name = _estr(cold.model, DEFAULT_COLD_START_MODEL)
        is_refresh = existing is not None
        if is_refresh and cold.refresh_temperature is not None:
            temperature = _efloat(cold.refresh_temperature, DEFAULT_COLD_START_TEMPERATURE)
        else:
            temperature = _efloat(cold.temperature, DEFAULT_COLD_START_TEMPERATURE)
        max_tokens = _eint(cold.max_tokens, DEFAULT_COLD_START_MAX_TOKENS, minimum=0) or None
        template = _etmpl(cold.prompt_template, DEFAULT_COLD_START_PROMPT_TEMPLATE)
        size_limit = _eint(self.config.description.size_limit, DEFAULT_DESCRIPTION_SIZE_LIMIT, minimum=1)

        nickname = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        personality = await self.ctx.config.get("personality.personality", "") or ""
        reply_style = await self.ctx.config.get("personality.reply_style", "") or ""

        recent_chat = await self._recent_chat_text(ref, stream_id, hours=24, limit=self._recent_messages_limit)
        dimensions_doc = "\n".join(
            f"- {d.key}（{d.label}）：{d.description or d.label}" for d in self._dimensions
        )
        scores_keys_doc = ", ".join(f'"{d.key}": 数字' for d in self._dimensions)
        existing_block = self._existing_block(existing)
        refresh_guidance = self._refresh_guidance_block(is_refresh)
        task_intro = "重新评估并更新" if is_refresh else "建立"
        memory_max_chars = _eint(
            self.config.cold_start.memory_max_chars, DEFAULT_MEMORY_MAX_CHARS, minimum=256
        )
        memory_block = _format_memory_block(ref.memory_points, max_chars=memory_max_chars)
        memory_points = memory_block if ref.memory_points else "（无）"

        prompt = _render(
            template,
            nickname=nickname,
            personality=personality,
            reply_style=reply_style,
            name=ref.display_name,
            task_intro=task_intro,
            total_label=self._total_label,
            default_score=_fmt_num(self._default_score),
            scale_min=_fmt_num(self._scale_min),
            scale_max=_fmt_num(self._scale_max),
            dimensions_doc=dimensions_doc,
            scores_keys_doc=scores_keys_doc,
            person_identities=_format_person_identities(ref),
            user_nickname=ref.user_nickname or "（未知）",
            group_cardname=ref.group_cardname or "（无）",
            memory_points=memory_points,
            memory_block=memory_block,
            recent_chat=recent_chat or "（无）",
            refresh_guidance=refresh_guidance,
            existing_block=existing_block,
            size_limit=size_limit,
        )
        keeps_note = existing is not None and self._keeps_note(existing)
        if keeps_note:
            prompt += (
                "\n\n这次只重新打分：既有简介会原样保留，里面可能混有别人的事，打分时只参考确实在说 ta 的内容；"
                "description 填空字符串，不要写简介。"
            )

        try:
            result = await self._llm_generate(
                prompt,
                task_name,
                temperature=temperature,
                max_tokens=max_tokens,
            )
        except Exception as exc:
            self.ctx.logger.warning("%s LLM 调用异常: %s", "刷新印象" if is_refresh else "冷启动", exc, exc_info=True)
            result = {"success": False}

        parsed = _extract_json_object(result.get("response", "")) if result.get("success") else None
        if parsed is not None and keeps_note:
            parsed.pop("description", None)
        if parsed is None or not self._answers_anything(parsed):
            self.ctx.logger.info(
                "%s未拿到可用的结果，%s person_id=%s",
                "刷新印象" if is_refresh else "冷启动",
                "档案不改动" if is_refresh else "使用默认中间值",
                ref.person_id,
            )
            return None
        return parsed

    def _answers_anything(self, profile: Mapping[str, Any]) -> bool:
        """总分、某个维度分、简介三样里至少给了一样。"""
        scores = profile.get("scores")
        scores = scores if isinstance(scores, Mapping) else {}
        numbers = (profile.get("total"), *(scores.get(dim.key) for dim in self._dimensions))
        return bool(str(profile.get("description") or "").strip()) or any(
            _finite_number(number) is not None for number in numbers
        )

    def _refresh_guidance_block(self, is_refresh: bool) -> str:
        if not is_refresh:
            return ""
        text = _etmpl(self.config.cold_start.refresh_guidance, DEFAULT_REFRESH_GUIDANCE).strip()
        if not text:
            return ""
        return text + "\n"

    def _existing_block(self, existing: Optional[AffinityRecord]) -> str:
        if existing is None:
            return ""
        lines = [
            "你之前对 ta 的档案（仅供参考，不必在旧分附近微调，允许大幅改动）：",
            f"- {self._total_label}：{_fmt_num(existing.total)}",
        ]
        for dim in self._dimensions:
            lines.append(f"- {dim.label}：{_fmt_num(existing.scores.get(dim.key, self._default_score))}")
        if existing.description:
            lines.append(f"- 既有简介：{existing.description}")
            lines.append("（既有简介里可能混有别人的事，只保留确实在说 ta 的内容。）")
        return "\n".join(lines) + "\n"

    async def _recent_chat_text(self, ref: PersonRef, stream_id: str, *, hours: int, limit: int) -> str:
        """当前聊天的最近记录。ta 在这段时间里没说过话就返回空串：那是别人的对话，不能算到 ta 头上。

        谁说的按账号认：谁都能换上 ta 的名字，所以同名的别人写成「另一个小明」；ta 中途换过名字的，都写最新的那个。
        引用和 @ 里指到的人照样写。
        """
        if not stream_id or limit <= 0:
            return ""
        now = time.time()
        try:
            raw: Any = await self.ctx.message.get_by_time_in_chat(
                stream_id, str(now - hours * 3600), str(now), limit=limit
            )
        except Exception as exc:
            raw = exc
        messages = _unwrap_list_result(raw)
        if messages is None:
            self.ctx.logger.debug("获取最近聊天失败: %s", raw)
            return ""
        said: list[tuple[str, str, str, Mapping[str, Any]]] = []  # (账号, 名字, 时间, 消息)
        own_names: list[str] = []  # ta 用过的名字，命令带的也算：改名后可能只打过命令
        senders: dict[str, tuple[str, str, str]] = {}  # 消息号 -> (账号, 名字, 正文)，旧版宿主的引用段只有消息号
        for msg in messages:
            # 通知（戳一戳、入群、撤回）宿主也存成 ta 的消息：不算说过话，带的名字还可能是旧的
            if not isinstance(msg, Mapping) or msg.get("is_notify"):
                continue
            _, user_id, nickname, cardname, _ = _message_user(msg)
            name = cardname or nickname or user_id
            if message_id := str(msg.get("message_id") or ""):
                senders[message_id] = (user_id, name, str(msg.get("processed_plain_text") or ""))
            if user_id == ref.user_id:
                own_names.append(name)
            if msg.get("is_command"):  # 命令（如 /卡片）不算说过话
                continue
            # 写过了多久，不写几点：宿主的时区不一定是群友那里的，模型却会写进简介（「凌晨还在聊天」）
            ago = int(now - _message_timestamp(msg)) // 60
            when = "刚刚" if ago < 1 else f"{ago}分钟前" if ago < 60 else f"{ago // 60}小时前"
            said.append((user_id, name, when, msg))
        if not any(user_id == ref.user_id for user_id, *_ in said):
            self.ctx.logger.debug("最近聊天里没有 user_id=%s 的发言，不作参考", ref.user_id)
            return ""
        names = [*own_names, *(value for _, value in _collect_person_identity_items(ref))]
        namesakes: dict[str, None] = {}

        def shown(user_id: str, name: str) -> str:
            """一个人在这些行里怎么写：ta 自己写最新的名字，同名的别人写「另一个小明」，其余照原名。"""
            if user_id == ref.user_id:
                return own_names[-1]
            if any(_names_equal(name, own) for own in names):
                name = f"另一个{name}"
                namesakes[name] = None
            return name

        lines: list[str] = []
        for user_id, name, when, msg in said:
            text = str(msg.get("processed_plain_text") or "")
            unmarked = "[回复了" not in text and "[回复消息]" not in text  # 后一个是麦麦引了找不到的消息时写的
            quoted: Optional[tuple[str, str]] = None  # 这条引用的是谁；不知道是谁时是两个空串
            done = 0  # 各段按先后写进正文，从上一段之后找
            for part in msg.get("raw_message") or ():
                data = part.get("data") if isinstance(part, Mapping) else None
                if isinstance(data, str) and (at := text.find(data, done)) >= 0:
                    done = at + len(data)  # 手打的、图片说明里的「@小明」是普通的字
                if not isinstance(data, Mapping):
                    continue
                content = ""
                if part.get("type") == "at":
                    person, written = _quoted_or_mentioned(data, "target_user"), "@{}"
                elif part.get("type") == "reply":
                    person = _quoted_or_mentioned(data, "target_message_sender")
                    sender_id, sender_name, content = senders.get(str(data.get("target_message_id") or ""), ("", "", ""))
                    person = person if person[0] else (sender_id, sender_name)
                    content = str(data.get("target_message_content") or content)
                    quoted, written = person, "[回复了{}的消息"
                    if person[0] and content and text.startswith(content):
                        # 引用的原话直接接在正文开头（旧版宿主；麦麦自己发的引用回复，各版本都是）：补成宿主平常的写法
                        text = f"{written.format(person[1])}: {content}]{text[len(content) :]}"
                        unmarked = False
                else:
                    continue
                before = written.format(person[1])
                if person[0] and (at := text.find(before, done)) >= 0:
                    after = written.format(shown(*person))
                    text = text[:at] + after + text[at + len(before) :]
                    done = at + len(after)
                # 引用的原话里的 @ 是原话，不是这条消息的
                if content and (at := text.find(content, done)) >= 0:
                    done = at + len(content)
            if quoted is not None and unmarked and quoted[0] != user_id:
                # 旧版宿主没有标记的引用，原话又找不到：只能说开头可能是
                whose = f"了{shown(*quoted)}的消息" if quoted[0] else ""
                text = f"（引用回复{whose}，开头可能是被引用的原话，不是这个人说的）{text}"
            # 换行并成空格，一条消息只占一行。同一行里仍能写得像别人说的话，这里挡不住
            lines.append(" ".join(f"[{when}] {shown(user_id, name)}说：{text}".split()))
        if namesakes:
            who = "、".join(f"「{name}」" for name in namesakes)
            lines.insert(
                0,
                f"（{who}是和 ta 同名的别人：那个人说的话、做的事都不算 ta 的，简介里也不要提。"
                "有人夸或骂这个名字时，先看清说的是哪一位。）",
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    # 卡片生成与发送
    # ------------------------------------------------------------------ #
    async def _generate_and_send_card(
        self,
        ref: PersonRef,
        stream_id: str,
        *,
        radar_top_n: Optional[int] = None,
        radar_top_n_spec: str = "",
    ) -> Optional[str]:
        """生成并发送印象卡片。发出去了返回 None，否则返回用户可见的说明。"""
        if not stream_id:
            return _CARD_NOT_SENT
        record = await self._load_or_create(ref, stream_id)
        top_n, radar_error = self._resolve_radar_top_n(radar_top_n_spec, override=radar_top_n)
        if radar_error:
            return radar_error
        radar_dims = self._top_dimensions(record, top_n=top_n)
        note = await self._description_for_card(ref, record)
        img_cfg = self.config.image

        # 头像决定是否出动图：头像本身是动图（且开启）→ 卡片做成动图；否则静态单张。
        avatar_bytes = await self._fetch_avatar_bytes(ref)
        avatar_frames: list[Any] = []
        durations: list[int] = []
        animated = False
        if avatar_bytes:
            try:
                avatar_frames, durations, animated = await asyncio.to_thread(
                    extract_avatar_frames,
                    avatar_bytes,
                    max_frames=_eint(img_cfg.max_avatar_frames, DEFAULT_MAX_AVATAR_FRAMES, minimum=1),
                    fallback_duration_ms=_eint(
                        img_cfg.avatar_frame_fallback_ms, DEFAULT_AVATAR_FRAME_FALLBACK_MS, minimum=10
                    ),
                )
            except Exception as exc:
                self.ctx.logger.debug("解析头像帧失败: %s", exc)
        if animated and not _ebool(img_cfg.animate_with_avatar, DEFAULT_ANIMATE_WITH_AVATAR):
            animated = False  # 用户关闭了动图：仍按静态处理（只用首帧）

        # 渲染依赖 Host 的 render.html2png（Playwright 浏览器）。环境不可用时退化为文字版档案。
        base_png: Optional[bytes] = None
        try:
            if animated:
                # 动图：头像位置先用色键占位渲染一次，随后逐帧贴回
                avatar_html = f'<div class="avatar" style="background-color:{AVATAR_CHROMA_HTML_COLOR};"></div>'
            else:
                avatar_html = self._static_avatar_html(ref, avatar_bytes, avatar_frames)
            html = _wrap_card_html_for_render(
                await self._build_card_html(ref, record, avatar_html, note, radar_dims=radar_dims)
            )
            render_result = await self.ctx.render.html2png(
                html,
                selector="#card",
                viewport=CARD_VIEWPORT,
                device_scale_factor=CARD_DEVICE_SCALE,
                omit_background=True,
            )
            if isinstance(render_result, Mapping) and render_result.get("image_base64"):
                base_png = b64decode(render_result["image_base64"])
        except Exception as exc:
            self.ctx.logger.warning("卡片渲染失败，回退文字版: %s", exc)

        if not base_png:
            sent = await self.ctx.send.text(
                "（图片渲染暂不可用，先用文字版档案。Host 浏览器环境就绪后即可出图。）\n\n"
                + self._render_detail_markdown(ref, record, dims=radar_dims, scale_note=True, note=note),
                stream_id,
            )
            await self._inject_impression_context(stream_id, ref, record, radar_dims, note, sent=bool(sent))
            return None if sent else _CARD_NOT_SENT

        bg = _estr(img_cfg.background_color, DEFAULT_BACKGROUND_COLOR)
        webp_q = _eint(img_cfg.webp_quality, DEFAULT_WEBP_QUALITY, minimum=1)
        if animated:
            encoded, _mime = await asyncio.to_thread(
                encode_animated_card,
                base_png,
                avatar_frames,
                durations,
                animated_format=_estr(img_cfg.animated_format, DEFAULT_ANIMATED_FORMAT),
                loop=_eint(img_cfg.loop, DEFAULT_LOOP, minimum=0),
                webp_quality=webp_q,
                background_color=bg,
            )
        else:
            encoded, _mime = await asyncio.to_thread(
                encode_static_card,
                base_png,
                static_format=_estr(img_cfg.static_format, DEFAULT_STATIC_FORMAT),
                jpg_quality=_eint(img_cfg.jpg_quality, DEFAULT_JPG_QUALITY, minimum=1),
                webp_quality=webp_q,
                background_color=bg,
            )

        out_b64 = b64encode(encoded).decode("ascii")
        if _ebool(img_cfg.send_as_emoji, DEFAULT_SEND_AS_EMOJI):
            sent = await self.ctx.send.emoji(out_b64, stream_id)
        else:
            sent = await self.ctx.send.image(out_b64, stream_id)
        await self._inject_impression_context(stream_id, ref, record, radar_dims, note, sent=bool(sent))
        return None if sent else _CARD_NOT_SENT

    def _card_kwargs_with_radar_top_n(self, kwargs: dict[str, Any]) -> tuple[dict[str, Any], str]:
        patched = dict(kwargs)
        matched = dict(kwargs.get("matched_groups") or {})
        target_text, radar_top_n_spec = _parse_radar_top_n_arg(str(matched.get("target") or ""))
        matched["target"] = target_text
        patched["matched_groups"] = matched
        return patched, radar_top_n_spec

    def _resolve_radar_top_n(
        self, spec: str, *, override: Optional[int] = None
    ) -> tuple[int, str]:
        """解析雷达 top_n：工具 override 优先，其次命令里的 雷达:N，否则用配置。"""
        if override is not None and int(override) >= 1:
            return int(override), ""
        raw = str(spec or "").strip()
        if not raw:
            return self._radar_top_n, ""
        if not re.fullmatch(r"\d+", raw):
            return self._radar_top_n, "雷达参数请填数字 N（显示得分最高的 N 个维度），例如 雷达:5。"
        n = int(raw)
        if n < 1:
            return self._radar_top_n, "雷达维度数量至少为 1。"
        return n, ""

    def _impression_help_text(self) -> str:
        return "\n".join(
            [
                "【印象卡片 · 帮助】",
                "",
                "命令：",
                "· /卡片 /印象卡片 /impression_card — 发送印象卡片（省略对象=自己；默认可直接渲染，可在配置开启查询时微调）",
                "· /刷新印象 /refresh_impression — 重算分数和简介后再发卡（长笔记保留原文）",
                "· /印象卡片帮助 /impression_card_help — 显示本帮助",
                "",
                "雷达图维度数（可选）：",
                f"· 默认显示 radar_top_n 项（当前 {self._radar_top_n}）",
                "· 取得分最高的 N 项；若有负分则显示最高 N−1 项 + 最低 1 项",
                "· 命令末尾加 雷达:N / radar:N / top_n:N",
                "  例：/卡片 @某人 雷达:8",
                "  例：/impression_card 雷达:3",
                "",
                "麦麦工具：",
                "· nudge_impression — 用较小近期聊天对已有档案做增量微调（立即返回，LLM 在后台；无档案时不要调用）",
                "· send_impression_card：",
                "· target — 对象（群聊里必填，私聊可省略）",
                "· refresh_first — 发送前是否刷新",
                "· radar_top_n — 雷达显示维度数（0=用配置）",
            ]
        )

    def _static_avatar_html(self, ref: PersonRef, avatar_bytes: Optional[bytes], frames: list[Any]) -> str:
        """静态路径的头像 HTML：动图头像（被关停动图）取首帧；普通静态头像内嵌原图；都没有则首字占位。"""
        if len(frames) > 1:
            # 原头像是动图但未输出动图：固定取首帧，避免浏览器截到不确定的一帧
            buf = BytesIO()
            frames[0].save(buf, format="PNG")
            uri = f"data:image/png;base64,{b64encode(buf.getvalue()).decode('ascii')}"
            return f'<img class="avatar" src="{uri}" alt="avatar" />'
        if avatar_bytes:
            mime = _sniff_image_mime(avatar_bytes)
            uri = f"data:{mime};base64,{b64encode(avatar_bytes).decode('ascii')}"
            return f'<img class="avatar" src="{uri}" alt="avatar" />'
        initial = (ref.display_name or "?")[:1]
        return f'<div class="avatar avatar-placeholder">{_html_escape(initial)}</div>'

    def _top_dimensions(self, record: AffinityRecord, *, top_n: Optional[int] = None) -> list[tuple[str, float]]:
        """挑出用于雷达图展示的若干维度（最高 N 项，或有负分时最高 N-1 + 最低 1）。"""
        n = self._radar_top_n if top_n is None else max(1, int(top_n))
        scored = [(d.label, self._get_score(record, d.key)) for d in self._dimensions]
        return select_radar_dimensions(scored, top_n=n)

    async def _build_card_html(
        self,
        ref: PersonRef,
        record: AffinityRecord,
        avatar_html: str,
        note: str,
        *,
        radar_dims: Optional[list[tuple[str, float]]] = None,
    ) -> str:
        template = self._load_card_template()
        bot_name = await self.ctx.config.get("bot.nickname", "麦麦") or "麦麦"
        top_dims = radar_dims if radar_dims is not None else self._top_dimensions(record)
        radar_svg = build_radar_svg(
            top_dims, self._scale_max, size=CARD_RADAR_SVG_SIZE, scale_min=self._scale_min
        )
        gauge_bar = build_gauge_bar_svg(record.total, self._scale_max, self._scale_min)
        legend_html = build_legend_html(top_dims)

        alias = ref.person_name or ""
        cardname_text = ref.group_cardname
        person_label = ref.person_name or ref.user_nickname or ref.display_name
        card_title_raw = _estr(self.config.card.card_title, DEFAULT_CARD_TITLE)
        card_title = _render_card_text_template(
            card_title_raw, bot_name=bot_name, person_name=person_label
        )
        impression_title = _render_card_text_template(
            "{bot_name}对{person_name}的印象", bot_name=bot_name, person_name=person_label
        )

        return _render(
            template,
            card_title=_html_escape(card_title),
            avatar_html=avatar_html,
            nickname=_html_escape(ref.user_nickname or ref.display_name),
            alias=_html_escape(alias),
            alias_block=f'<div class="alias">「{_html_escape(alias)}」</div>' if alias else "",
            cardname=_html_escape(cardname_text),
            cardname_block=(
                f'<div class="cardname">别名：{_html_escape(cardname_text)}</div>' if cardname_text else ""
            ),
            bot_name=_html_escape(bot_name),
            impression_title=_html_escape(impression_title),
            total_label=_html_escape(self._total_label),
            total_value=_fmt_num(record.total),
            gauge_bar=gauge_bar,
            radar_svg=radar_svg,
            legend_html=legend_html,
            description=_html_escape(note),
        )

    def _load_card_template(self) -> str:
        path = self._resolve_under_plugin(
            _estr(self.config.card.card_template, DEFAULT_CARD_TEMPLATE), DEFAULT_CARD_TEMPLATE
        )
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            self.ctx.logger.warning("卡片模板读取失败，回退内置默认: %s", path)
            fallback = self._plugin_dir / DEFAULT_CARD_TEMPLATE
            return fallback.read_text(encoding="utf-8")

    async def _fetch_avatar_bytes(self, ref: PersonRef) -> Optional[bytes]:
        """拉取头像原始字节（保留动图）；关闭联网 / 非 QQ 系平台 / 非数字 user_id / 失败时返回 None。"""
        if not _ebool(self.config.image.fetch_avatar, DEFAULT_FETCH_AVATAR):
            return None
        if ref.platform.strip().lower() not in QQ_COMPATIBLE_PLATFORMS or not _is_qq_user_id(ref.user_id):
            return None
        url = QQ_AVATAR_URL_TEMPLATE.format(user_id=ref.user_id)
        try:
            async with httpx.AsyncClient(timeout=AVATAR_TIMEOUT_S, follow_redirects=True) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                data = resp.content
        except Exception as exc:
            self.ctx.logger.debug("拉取头像失败 user_id=%s: %s", ref.user_id, exc)
            return None
        return data or None

    # ------------------------------------------------------------------ #
    # 后台任务管理
    # ------------------------------------------------------------------ #
    def _schedule(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)


# --------------------------------------------------------------------------- #
# 模块级小工具（依赖外部对象，放在类外便于测试）
# --------------------------------------------------------------------------- #
def _now() -> float:
    import time

    return time.time()


def apply_nudge_to_record(
    record: AffinityRecord,
    deltas: Mapping[str, float],
    new_description: Optional[str],
    *,
    ignore_description: bool,
    default_score: float,
) -> tuple[AffinityRecord, list[tuple[str, float]], bool]:
    applied: list[tuple[str, float]] = []
    for key, delta in deltas.items():
        if key == "total":
            record.total = float(record.total) + float(delta)
        else:
            old = float(record.scores.get(key, default_score))
            record.scores[key] = old + float(delta)
        applied.append((key, float(delta)))
    note_changed = False
    if new_description and not ignore_description:
        record.description = new_description
        note_changed = True
    if applied or note_changed:
        record.updated_at = _now()
    return record, applied, note_changed


def _sniff_image_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _parse_memory_point_item(item: Any) -> str:
    text = str(item or "").strip()
    if not text:
        return ""
    parts = text.split(":")
    if len(parts) >= 3:
        content = ":".join(parts[1:-1]).strip()
        return content or text
    return text


def _parse_memory_points(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [point for point in (_parse_memory_point_item(item) for item in raw) if point]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return [_parse_memory_point_item(raw)]
        if isinstance(parsed, list):
            return [point for point in (_parse_memory_point_item(item) for item in parsed) if point]
        return [_parse_memory_point_item(parsed)]
    return []


def _identifying_names(values: Sequence[str]) -> list[str]:
    """能在一句话里认出这个人的称呼和账号；既用来检索长期记忆，也用来挑出说到 ta 的条目。

    字母、数字或汉字不足两个的称呼不算：「安」会命中「晚安」「安静」，「。。」会命中任何带省略的话，
    看不出是不是在说 ta。
    """
    names: list[str] = []
    seen: set[str] = set()
    for value in values:
        name = value.strip()
        if sum(ch.isalnum() for ch in name) < 2 or name.casefold() in seen:
            continue
        seen.add(name.casefold())
        names.append(name)
    return names


def _name_pattern(name: str) -> str:
    """在正文里找一个称呼。西文和数字要整词才算（Al 不是 Also，10001 不是 9100017）；
    中文没有词界，只能按字找。"""
    word = "[0-9A-Za-z_]"
    head = f"(?<!{word})" if re.match(word, name[0]) else ""
    tail = f"(?!{word})" if re.match(word, name[-1]) else ""
    return head + re.escape(name) + tail


def _lines_naming_person(lines: list[str], names: list[str], other_names: list[str]) -> list[str]:
    """只留下点到 ta 的条目。

    别人的称呼里若含着 ta 的（「张小明」之于「小明」），那一处算点到别人：长的称呼先匹配。
    """
    own = {name.casefold() for name in names}
    longer = {other.casefold() for other in other_names if any(name in other.casefold() for name in own)}
    pattern = re.compile("|".join(map(_name_pattern, sorted(own | longer, key=len, reverse=True))))
    return [line for line in lines if any(hit.group() in own for hit in pattern.finditer(line.casefold()))]


def _memory_dedupe_key(text: str) -> str:
    normalized = str(text or "").strip().casefold()
    if len(normalized) > 120:
        normalized = normalized[:120]
    return normalized


def _merge_memory_points(*groups: list[str], max_items: int) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            key = _memory_dedupe_key(item)
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(item)
            if len(merged) >= max_items:
                return merged
    return merged


def _format_memory_block(items: list[str], *, max_chars: int, indent: str = "  ") -> str:
    """格式化长期记忆块；子条目相对「长期记忆」标题缩进一级。"""
    if not items:
        return f"{indent}（无）"
    lines: list[str] = []
    used = 0
    truncate_line = f"{indent}- …（后续记忆已截断）"
    for item in items:
        line = f"{indent}- {item}"
        extra = len(line) + (1 if lines else 0)
        if used + extra > max_chars:
            if used + len(truncate_line) + (1 if lines else 0) <= max_chars:
                lines.append(truncate_line)
            break
        lines.append(line)
        used += extra
    return "\n".join(lines)


def _memory_points_from_knowledge_content(content: Any) -> list[str]:
    """从 knowledge.search 返回的文本中解析记忆条目。"""
    text = str(content or "").strip()
    if not text or "你不太了解" in text:
        return []
    for prefix in ("你知道这些知识:", "你知道这些知识："):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    points: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line[0].isdigit():
            dot = line.find(".")
            if 0 <= dot <= 3:
                line = line[dot + 1 :].strip()
        if line.endswith("..."):
            line = line[:-3].rstrip()
        if line:
            points.append(line)
    return points


def _memory_points_from_profile(profile: Mapping[str, Any]) -> list[str]:
    if profile.get("success") is False:
        return []
    points: list[str] = []
    seen: set[str] = set()
    for trait in profile.get("traits") or []:
        text = str(trait or "").strip().lstrip("- ").strip()
        if text and text not in seen:
            seen.add(text)
            points.append(text)
    summary = str(profile.get("summary") or "").strip()
    if not points and summary:
        for line in summary.splitlines():
            text = line.strip().lstrip("- ").strip()
            if text and text not in seen:
                seen.add(text)
                points.append(text)
    for item in profile.get("evidence") or []:
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("content") or "").strip()
        if text and text not in seen:
            seen.add(text)
            points.append(text)
        if len(points) >= 12:
            break
    return points


def create_plugin() -> AffinityPlugin:
    _ensure_shipped_config_present(Path(__file__).resolve().parent)
    return AffinityPlugin()
