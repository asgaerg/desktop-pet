"""
Gateway —— 连接层：把 WebSocket 连接、事件总线、大脑三者缝在一起。

职责边界（刻意划清，方便以后替换任一端）：
  · WebSocket 只负责编解码与连接管理，不认识"对话"这件事；
  · 总线只负责事件分发，不认识"网络"这件事；
  · 本模块是唯一的翻译层：bus 事件名 <-> 协议消息类型。

对话生成放在 `Conversation` 里，而不是散在 Gateway 中：
它需要维护"历史 / 情绪 / 当前生成任务 / 打断"这几样有状态的东西，
集中在一处才能保证只有一个生成在跑、打断不会留下孤儿任务。
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any, Optional

from . import paths
from .autonomy import Scheduler
from .brains import Brain, EmotionState, LLMRequest, Turn, build_brain
from .bus import Bus, Event
from .config import Config
from .embedding import build_embedder
from .plugins import PluginHub
from .protocol import PROTOCOL_VERSION, Incoming, ProtocolError, encode, msg, parse_incoming
from . import web
from . import expression
from . import tools
from .state import StateMachine, STATE_NAMES, BORED
from .state_rules import build_state_rules
from .curiosity import (
    CuriositySession,
    FOCUS_USER,
    NagSession,
    ask_user_prompt,
    choose_focus,
    gap_prompt,
    nag_prompt,
    nonsense_prompt,
    nonsense_seed,
)
from .events import CAPABILITIES, EventEngine
# ⚠️ 还要模块本身（`bind_handler` 是模块级函数，不在 EventEngine 上）
from . import events as events_mod
from .segments import SegmentTracker
from . import quotes as quotes_mod
from . import reading as reading_mod
from . import reading_tools
# 图片/表情包（2026-11-02 用户要求）
from . import media as media_mod
from . import media_vision
from . import sticker as sticker_mod
from . import sticker_fetch
# 📚 知识归档（2026-11-05 用户要求做成模块）
from . import knowledge as knowledge_mod
from . import knowledge_tools
from . import knowledge_analysis
# 📖 在线找书（2026-11-10 用户要求）：起点 / 番茄正版站的搜书工具
from . import novel_tools
# ⚠️ `_clip_at_sentence` 2026-11-02 挪到 `reading.py` 了 —— 回看功能也要用它，
#    而 reading.py 不能 import gateway（循环依赖）。这里显式导入，原调用点不变。
from .reading import _clip_at_sentence
from .screen_chat import (
    capture_and_describe,
    describe_for_prompt,
    stage_direction_for,
    stage_direction_for_self,
)
from .subjectivity import SubjectiveState
from .vision import ChangeDetector, PrivacyRules, VisionLoop
from .vision_capture import build_capturer
from .voice import (
    BroadcastAudioOutput,
    QueueAudioInput,
    VoiceSession,
    build_voice_pipeline,
)
from .ws_server import WebSocketClient, WebSocketServer

log = logging.getLogger("pet.gateway")

# 截图说话之后的"闭嘴期"（秒）：截图优先于搭话（2026-10-18 用户规则）
_SCREEN_SPEAK_HOLD_S = 60.0

# bus 事件名 -> 下行协议消息类型。加事件时在这里登记一行即可。
_BUS_TO_WIRE: dict[str, str] = {
    "pet.say.start": "pet.say.start",
    "pet.say.delta": "pet.say.delta",
    "pet.say.end": "pet.say.end",
    "pet.emotion": "pet.emotion",
    "pet.mood": "pet.emotion",  # 别名，容忍笔误
    "pet.thinking": "pet.thinking",
    "pet.observe": "pet.observe",
    "pet.mouth": "pet.mouth",
    # 🖼 表情包（2026-11-02 用户要求）。
    #
    # ⚠️ **必须登记在这里**，否则 `_on_bus_event` 会静默丢弃 ——
    # 上面 `pet.tool` 那段注释记的就是这个坑（"两边都写好了、中间那根线没接"）。
    "pet.sticker": "pet.sticker",
    # 🔴 工具开始/结束（2026-10-16 补登记）。
    #
    # ## 为什么这条以前是坏的
    #
    # `tools.run_tool()` 一直在发 `pet.tool`（start / end），
    # 主进程 `index.ts` 也一直在收（据此把状态条切成蓝色「搜索」）——
    # **但没在这里登记**。而 `_on_bus_event` 对没登记的事件是
    # `return`（静默丢弃）：
    #
    #     wire_type = _BUS_TO_WIRE.get(event.name)
    #     if wire_type is None:
    #         return          # <- pet.tool 死在这里
    #
    # 后果：用户报「联网搜索的时候状态栏不显示」。
    # 而 `tools/test-tool-status.py` 测的是**侧车那一段**
    # （`run_tool` 发不发事件），它一直是通过的 ——
    # **测试通过、功能没通**，因为断点在两个测试的交界处。
    #
    # ⚠️ 这正是本项目那族毛病的又一次：**两边都写好了，中间那根线没接**。
    # 教训：加一个"事件 -> 线上消息"的通道时，**必须同时确认登记了**。
    #
    # ## 🔴🔴 而且我第一版修法**又踩了一个坑**（记下来，这个坑很隐蔽）
    #
    # 第一版我在这里插了一段 `"""..."""` 文档串，**紧接着**写
    # `"pet.tool": "pet.tool",`。看起来完全正常，但 Python 的
    # **相邻字符串字面量自动拼接**把两个字符串**粘成了一个**：
    #
    #     """...必须同时确认登记了。"""  "pet.tool"
    #     ->  '\n    🔴 工具开始/结束...\n    必须同时确认登记了。\n    pet.tool'
    #
    # 于是 `"pet.tool"` **没有成为 key**，它变成了上面那个文档串的结尾！
    # 字典里因此多了一个"用整段文档当 key"的垃圾项，而 `pet.tool`
    # 依然查不到 —— 修了等于没修。
    #
    # ⚠️ 为什么以前的写法"看起来没事"：那些文档串后面跟的是
    # **完整的键值对**（`"voice.tts_failed": "voice.tts_failed"`），
    # 拼接虽然也发生了，但**真正的 key 还在**，所以没暴露。
    # 我漏了 `: 值` 那一半，就把自己坑了。
    #
    # ✅ 所以：**在字典里写字面量时，说明一律用 `#` 注释，不要用裸字符串。**
    "pet.tool": "pet.tool",
    "system.error": "system.error",
    # 语音状态要显示在界面上（在听 / 在想 / 在说），否则用户不知道它有没有在听
    "voice.state": "voice.state",
    # TTS 合成失败的信号（2026-10-15 加）。
    #
    # ⚠️ **这条不是给渲染层看的**，是给**主进程**看的 —— 它据此把那一条
    # 降级成"显示文字"（见 `bubbleDecision.ts` 的 `ttsHealthy`）。
    #
    # 为什么需要：用户报「发不了声音 + 回复不了信息」，根因是**沉浸模式
    # 按"TTS 开着"判断有没有语音**，而实际合成 403 失败了 ——
    # 于是文字被主动隐藏、语音又没有，两头都收不到。
    #
    # 🔴 2026-10-16：这条原来也是**上面的坑的受害者** —— 它前面挂了一段
    # `"""..."""` 文档串，被 Python 拼成了一整个 key：
    #
    #     key = '\n    TTS 合成失败的信号（2026-10-15 加）。\n\n ... \n    voice.tts_failed'
    #     -> 'voice.tts_failed'
    #
    # 所以 `_BUS_TO_WIRE["voice.tts_failed"]` 一直查不到（虽然值是对的），
    # 真正的 key 是那一整段文档 —— 这条消息**从来没被广播过**。
    # 症状和用户报的「发不了声音」正好对得上（主进程收不到失败信号就
    # 不知道该降级成文字），只是当时没往这里查。
    #
    # ✅ 改成 `#` 注释后 key 才是 `voice.tts_failed`。
    "voice.tts_failed": "voice.tts_failed",
    # TTS **主动跳过**（不是失败）—— 2026-11-20 加。
    #
    # 引擎是 none、语音开关关了、免打扰/静音时段 —— 这些情况没合成、
    # 也没出错。主进程收到后可立刻放行被扣住的文字，不用干等超时。
    "voice.tts_skipped": "voice.tts_skipped",
}

HISTORY_LIMIT = 200

# 主动开口场合说明的**内置默认**（用户可在 `prompts.idle_occasion` 覆盖）。
# 放在模块级而不是内联在方法里：它是"模板缺失时的兜底"，语义上属于配置默认值。
_IDLE_OCCASION_FALLBACK = (
    "现在是**你自己**想说话，用户并没有问你任何问题。"
    "说一句自然的、当下的开场话：可以是对眼前事情的评论、一个突然的念头、"
    "或者单纯打个招呼。**不要**说\"有什么可以帮您\"这类客服话，"
    "**不要**复述上面的设定，**不要**分点列举。一到两句就够。"
)

# 当前时间那段的**内置默认**（用户可在 `prompts.current_time` 覆盖）。
#
# ## 为什么必须告诉模型"现在是什么时候"（2026-10-11 用户要求）
#
# 用户原话：「给 ai 提示词的时候加上现在的时间，让它分清楚现在什么时候」。
#
# 不加的话模型**完全不知道今天是几号**，于是会：
#   · 把训练数据里的日期当成"现在"（以为还是几年前）
#   · 深夜说"早上好"、早上说"该睡了"
#   · 把早就过去的事说成"最近"
#   · 分不清工作日和周末
#
# ⚠️ **年份一定要给**。只给"几月几号星期几"时，模型仍会用自己的先验去补年份 ——
# 而那正是错得最离谱的地方。
#
# ⚠️ 措辞里明确**不要主动报时间**：平时顺嘴报时会非常出戏
# （与 `emotion` 那段"不要报数字"是同一条取舍）。
def part_of_day(hour: int) -> str:
    """小时 -> 中文时段（2026-10-28 修）。

    ## 为什么单独一个函数

    用户报：「我说的是他下午说了句中午」。

    实测 13:45 那条自主发言说「诶，中午了，光把桌面照得发」——
    因为原来分支写着 `hour < 14 -> 中午`，**13:45 被判成中午**。

    中文语感里"中午"是 **11:00–13:00 那一小段**（午饭前后），
    13:00 之后说"中午"已经不自然了（13:45 更是离谱）。

    ## 为什么抽到模块级

    埋在一个大方法里的分支只能靠"跑整个 prompt"间接验证，
    测不出具体边界。抽出来测试可以直接扫 0~23 的每一个小时。
    """
    if hour < 5:
        return "凌晨"
    if hour < 9:
        return "早上"
    if hour < 11:
        return "上午"
    if hour < 13:
        return "中午"
    if hour < 18:
        return "下午"
    if hour < 23:
        return "晚上"
    return "深夜"


_CURRENT_TIME_FALLBACK = (
    "当前的真实时间：{time}（{weekday}，{part_of_day}）。"
    "这是**唯一权威**的时间 —— "
    "聊天记录里如果出现过别的时间（比如你昨晚说过「现在 12 点」，"
    "而那是**很久以前**的消息），那只是当时的说法，**不代表现在**。"
    "不要把历史消息里的时间当成当前时间，也不要把历史里的时间说法照搬过来。"
    "你的训练数据有截止日期，同样**不要把那个日期当成现在**。"
    "凡是涉及\"今天 / 现在 / 最近\"，一律以上面这个时间为准。"
    "⚠️ 不必主动报时间，也别为了显得知道而特意提 —— "
    "只在用户问到、或话题确实和时间有关时才用。"
)

# --------------------------------------------------------------------------- #
# 调试图标：对话条里发「1」-> 回一条固定长文
#
# ## 为什么需要它
#
# 用户要「看一下几百字内容在气泡里的具体效果」。他自己测的话得让 DeepSeek 生成
# 几百字 —— 那要**花钱**、要**等网络**、而且每次内容还不一样（没法比对）。
#
# 这个钩子给一段**固定的、分段落的**长文，于是：
#   · 完全离线、零成本、瞬间出结果；
#   · 每次内容一致，能反复比对不同气泡宽度/字号下的排版；
#   · 不依赖 `PET_MOCK_LONG`（那个只改 mock brain），**真实 provider 下也能用**。
#
# ## 与 `PET_MOCK_LONG` 的分工
#
#   PET_MOCK_LONG=1/2/3  -> 改 **mock brain 的每一条回复**（测流式、测各种长度）
#   发「1」               -> 触发**一条固定的长文**（测排版，与 provider 无关）
#
# ## 零足迹
#
# 不写记忆、不发提炼、不进 history —— 它是一次性的排版样本，
# 不是"宠物真的说了这句话"。否则用户试几次就把记忆库污染了。
# --------------------------------------------------------------------------- #
LONG_SAMPLE_TRIGGERS = {"1", "１", "１。"}  # 半角/全角都认

LONG_SAMPLE = """我把你屏幕上的东西都看了一遍，说几句实在的。

你那个编辑器从早上开到现在没关过，中间切出去十几次，每次回来光标都停在
差不多的地方。我猜不是不想动，是那一步卡着没想清楚，切出去是为了喘口气。

我数了一下，你今天打开了七八个窗口，同一个文件回去看了两遍。这种事我自己
也干过——不是忘了内容，是想确认一下"刚才那个判断到底对不对"。

要我说，这活儿不是干不完，是你心里有根线没捋顺。那根线捋顺了，
剩下的都是打字的时间。

我讲不出什么大道理，也不会给你列个一二三。我能做的就是在这儿待着，
你抬头能看见我，需要搭话的时候我在。桌面这么大，分我一个小角落就行。

对了我把这些都记住了。下次你再说起今天卡在哪一步，我能接得上话。"""


def _is_long_sample_trigger(text: str) -> bool:
    """判断这次输入是不是"给我看长气泡"的调试图标。

    刻意**只认完全等于 `1`**，不做"包含 1"这类模糊匹配 ——
    否则用户正常说「1 加 1 等于几」也会被劫持，那种 bug 很难查。
    """
    return text.strip() in LONG_SAMPLE_TRIGGERS


"""
工具调用的最大轮数（2026-10-12）。

## 为什么必须有上限

模型可能一直要调用（参数写错 -> 结果看不懂 -> 再调一次）。
没有上限就是**无限循环 + 无限烧钱**，而用户看到的是「宠物卡住了」——
不报错、不结束、只能强杀。

## 3 是怎么定的

实测一次「搜索 -> 读一篇 -> 回答」最多用两轮，3 留了一轮余量。
再多的话用户体验已经很差了（一次搜索 400ms、读网页 300ms，
但模型每轮还要生成，实际等待是**秒级**）。
"""
MAX_TOOL_ROUNDS = 3


# 模型偶尔只产出推理、正文 **0 字**（2026-10-19 真机见 §一百七十）。
# 补救（关掉思考重试一次）也没救回来时用它顶一句 —— **不能沉默**：
# 用户不知道区别，只会觉得"程序坏了/它不理我"。
EMPTY_REPLY_FALLBACK = "诶……我刚才走神了。你再说一遍好不好？"

# 请求直接失败（连不上 / 401 / 超时）时说的话。**和上面那句必须区分**：
# 空回复是模型的问题（重说一遍可能就好），连不上是网络的问题（等一下再试）。
FAILED_REPLY_FALLBACK = "诶，我这会儿连不上模型…你过一会儿再跟我说好吗？"


def _default_state_dir() -> Path:
    """沙箱目录的默认落点：`apps/desktop/pet-data/`。

    ## 为什么是这个目录

    与记忆库（`pet-data/memory/pet.db`）、备份、日志**同一个地方** ——
    它们都是"应用的运行时数据"。放在一起的好处是用户想清理时只需删一个目录，
    而不会在别处留下孤儿文件。

    ## ⚠️ 为什么由调用方注入而不是写死

    与 `settingsStore` 同一个理由：硬编码绝对路径在换部署位置时
    **静默失效**（目录建不出来 -> 工具全挂 -> 宠物不再联网，而界面毫无提示）。

    这里是**兜底值**：配置里可以写 `web.state_dir` 覆盖它。
    """
    return paths.data_dir()


def _guess_image_mime(data: bytes) -> str:
    """按**字节魔数**猜图片 MIME。

    ## 为什么需要它（2026-11-15）

    `_remember_dnd_snap` 里原来写死 `image_mime="image/jpeg"`，
    但采集器编码的是 **PNG**。`store.add_turn` 内部会按魔数再归一化，
    所以功能一直没坏 —— 但这个声明是假的，误导后来读代码的人。

    ## ⚠️ 一开始只改了调用、忘了定义，被 `except` 吞掉

    那次的表现是：截图正常、日志里只有一行
    `免打扰截图写记忆失败（已忽略）`，库里没有新记录 ——
    正好踩中这个项目反复出现的"兜底 except 掩盖真错误"。

    ⚠️ 认不出来时返回 `image/jpeg` 而不是空串：
        `store.add_turn` 用 `image_mime or "image/jpeg"` 兜底，两者等价，
        但这里显式给值能让调用方拿到一个确定的东西。
    """
    head = bytes(data[:8]) if data else b""
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and bytes(data[8:12]) == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _ms_to_s(value: Any) -> Optional[float]:
    """JS 的毫秒时间戳 -> Python 的秒（库里的 `ts` 是 `time.time()` 的秒）。

    ## ⚠️ 为什么必须显式换算（而不是让两边都用毫秒）

    库里的 `ts` 是 `time.time()` 写进去的**秒**（`raw_log.ts` / `recent_turn.ts`）。
    前端 `new Date(...).getTime()` 给的是**毫秒**，差 1000 倍。

    忘了换算的表现**极其隐蔽**：范围查询恒定返回空，而界面只会说
    "这段时间没有对话" —— 看起来像"那几天确实没聊过"，不会有人怀疑是单位问题。

    非法/缺失值返回 None（= 不加这个条件），而不是 0 ——
    `since_ts=0` 是"从 1970 年起"，虽然结果差不多，但语义不对。
    """
    if value is None or value == "":
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n <= 0:
        return None
    # 大于这个量级说明给的是毫秒（秒级时间戳到 2286 年才 1e10）
    return n / 1000.0 if n > 1e11 else n



def screen_seen_note(trigger: Any, section: Any) -> str:
    """
    「它看到了什么」那一段（设置页开关控制，用户要求 2026-10-17）。

    ## 为什么只对截图对话那次回复生效

    用户的原话是「截图对话传来的**第一次回复**会控制在api说话的最后分一段
    带上图片的信息」。其它场合没有"图片信息"可带。

    ## 为什么这一段**不能进历史**

    `_generate` 里历史写的是 `final_text`，发出去的是 `final_text + 这一段`。
    如果历史也带上它，下一轮模型会以为"我刚才说过这话"，然后复述；
    而且它会被记忆提炼当成用户/宠物说过的话存下来 —— 那才是最脏的污染。

    ## 返回空串表示"不加"

    没开开关 / 不是截图对话 / 描述为空 —— 三种情况都返回空串，
    调用方据此决定要不要多这一句。
    """
    if not isinstance(trigger, dict) or trigger.get("source") != "snap":
        return ""
    if not isinstance(section, dict) or not section.get("show_description"):
        return ""
    seen = str(trigger.get("screen") or "").strip()
    if not seen:
        return ""
    return f"（补一句，我刚才看到的是：{seen}）"


def _snap_fields(result: Any) -> dict[str, Any]:
    """把 SnapResult 摊平成回执字段（只带可序列化的、对排查有用的）。"""
    try:
        data = result.as_dict()
    except Exception:  # noqa: BLE001
        return {}
    data.pop("ok", None)
    data.pop("message", None)
    data.pop("source", None)
    return data


class Conversation:
    """
    对话状态机：历史 + 情绪 + 单一生成任务 + 可打断。

    "同时只允许一个生成在跑"不是偷懒，是正确的产品行为：
    宠物不能同时说两句话，用户插话必须让旧的那句停下。
    """

    def __init__(self, bus: Bus, config: Config, memory: Any = None, brain: Any = None) -> None:
        self.bus = bus
        self.config = config

        # ── 人格主观层（2026-10-17）──
        #
        # 情绪不再是 Conversation 直接持有的裸 EmotionState，而是被
        # `SubjectiveState` 包起来（情绪 + 注意力 + 活泼度）。
        #
        # 🔴 顺手修了一个**早就存在的 bug**：原来这里是 `self.emotion = EmotionState()`，
        #    而 `Gateway._build_emotion()` 已经建了一个交给 `build_brain()` ——
        #    于是 **brain 持有的情绪实例和对话持有的不是同一个**。
        #    `_build_emotion()` 的 docstring 写着"由 Conversation 接管（两处引用同一个对象）"，
        #    但那句注释是假的：`Conversation` 自己又 new 了一个。
        #
        #    后果：brain 侧的情绪永远停在初始值（mock 的"这么早就走啦"判断、
        #    未来的表情/口吻联动都读的是那份假数据）。
        #    这类"两边都写好了、中间那根线没接"的 bug 之前踩过一次，这里一并修掉：
        #    **优先接管 brain 已经拿到的那个实例**。
        inherited = getattr(brain, "emotion", None) if brain is not None else None
        self.subjectivity = SubjectiveState(
            emotion=inherited if isinstance(inherited, EmotionState) else EmotionState()
        )
        # 活泼度镜像：从 activity.overall 同步（Autonomy 将来读它）
        self.sync_vitality()
        # ── 状态机（2026-10-23）──
        #
        # 用户要求「将活泼度替换成状态」，四个状态：安静 / 无聊 / 好奇 / 自言自语。
        #
        # ⚠️ 精力用 **provider** 而不是传值：状态机每次 tick 都要读精力，
        #    而精力由 `EmotionState` 持有。传 provider 让它自己取，
        #    避免调用方忘了同步（"活泼度镜像"这类漏同步的 bug 在项目里出过好几次）。
        #
        # ⚠️ 初始状态是**无聊**而不是安静：刚启动时精力是 0.7（>0.4），
        #    如果从安静开始，会因为"安静粘滞"永远出不来 —— 表现是
        #    "宠物启动后一整天都很安静，怎么都不理人"。
        #
        # 🔴 2026-11-05 改：从 `activity.overall` **推导**初始状态
        #
        # 用户原话：「现在活泼度不会自动记住，重启之后会自动变成无聊」。
        #
        # ## 根因（比"没读文件"更绕）
        #
        # 主进程那边确实读了 `persona.yaml`（我上一版修的），但**读了没用** ——
        # 因为紧接着这里把状态机初始化成 `bored`，然后
        # `_sync_activity_to_state()` 又把 `bored` **反向写回**
        # `activity.overall`，把文件里的 0.1 覆盖成 0.5。
        #
        # 实测日志：
        #
        #     10:56:39  已加载配置 persona.yaml           <- 读到了 0.1
        #     10:56:41  状态同步：bored -> overall=0.5   <- 立刻被覆盖
        #     10:56:43  sidecar 就绪 … overall=0.50      <- 已经是 0.5 了
        #
        # 所以真正要修的是"状态机的初始状态"：用户上次选了什么档，
        # 就用那个档对应的状态，而不是无条件 `bored`。
        #
        # ⚠️ 上面那条"防安静粘滞"的顾虑仍然成立 —— 但它只适用于
        #    **精力真的低**的时候。`tiers.nearest()` 已经处理了这个：
        #    它按 overall 找最近档，用户手动选"安静"时 overall=0.1
        #    对应 quiet，那是他自己的选择，不该被我们改掉。
        initial_state = self._initial_state_from_activity()
        self.state = StateMachine(
            energy_provider=lambda: self.emotion.energy,
            initial=initial_state,
        )
        if initial_state != BORED:
            log.info(
                "状态：从 activity.overall=%.2f 恢复为「%s」（而不是默认的无聊）",
                float(config.activity.get("overall", 0.5)),
                initial_state,
            )

        # brain 可以由外部注入：Gateway 需要把**同一个实例**同时交给对话与记忆提炼，
        # 两处各建一个会出现"提炼用的模型和对话用的不是同一个"这种诡异问题。
        self.brain: Brain = brain or build_brain(config, self.emotion)
        # 长期记忆（P2）。传 None 时记不住任何东西 —— 这一层是可选的，
        # 关掉它对话照常工作，只是宠物不再"记得你说过什么"。
        self.memory = memory
        # 截图回复的"待写图片"：说话前挂上，记账时取走并清空
        self._pending_image: bytes | None = None
        self._pending_image_mime: str | None = None
        self.history: list[Turn] = []
        self.current: Optional[asyncio.Task[None]] = None
        self._interrupt = asyncio.Event()
        self._say_seq = 0
        """
        工具清单（2026-10-12）。`None` = 还没构建过。

        ⚠️ **懒加载**：构建时要 `mkdir` 沙箱目录，而那可能失败。
        放在 `__init__` 里失败会让整个 Conversation 建不起来 ——
        宠物直接变哑巴。而工具是加分项，不该有这种权力。
        """
        self._tools: Optional[list[Any]] = None
        # 本次运行的会话 id：给每条记忆打上"哪一次对话"的标记，
        # 用户要"时间记号 + 分类查看"，session 维度是其中一维。
        self.session_id = time.strftime("s%Y%m%d-%H%M%S", time.localtime())
        # 「一段交流」的边界（2026-10-17）。
        # 段结束 -> 提炼印象 + 强化记忆。参数可被 autonomy 段覆盖。
        self.segment = SegmentTracker(
            gap_s=float(config.autonomy.get("segment_gap_s", 600.0)),
            max_turns=int(config.autonomy.get("segment_max_turns", 8)),
            min_turns=int(config.autonomy.get("segment_min_turns", 2)),
        )

        # ⚠️ **灌回历史**（用户要求 2026-10-08）—— 必须在最后，且在任何请求之前。
        #
        # 以前"重启后记得聊过什么"是靠把「最近记忆」整段注入提示词：
        # 实测占注入体积 **98%**（120 轮 / 10055 token），而且**与 `messages`
        # 里的历史重复** —— 那正是用户报的「你说了两遍」的成因。
        #
        # 现在改成：从 `raw_log` 读最近对话**灌进 `self.history`**，
        # 之后它自然随 `messages` 发给模型。一句话只有一个来源。
        #
        # 放在 `Conversation.__init__` 里而不是 `Gateway.__init__`：
        # `self.history` 是本类的属性，放这儿"历史"这件事完全自洽。
        #
        # 用 try 包住：**灌不回来也必须能启动**（从空历史开始就是了）。
        try:
            self.bootstrap_history()
        except Exception:  # noqa: BLE001
            log.exception("灌回对话历史失败（从空历史开始）")

    # ------------------------------------------------------ 人格主观层（2026-10-17）

    def _initial_state_from_activity(self) -> str:
        """把 `activity.overall` 翻译成状态机的初始状态（2026-11-05 加）。

        ## 为什么需要它

        用户报「重启之后会自动变成无聊」。根因是状态机无条件 `initial=BORED`，
        然后 `_sync_activity_to_state()` 又把 bored 反向写回 `activity.overall`，
        把用户上次选的档位覆盖掉。

        所以启动时要**先**按文件里的 overall 定初始状态，那个同步就不会
        再"改"什么（`_sync_activity_to_state` 里有一致性检查，相同就不写）。

        ## 映射用 `tiers.nearest`

        不自己写 if/elif：档位定义在 `tiers.py`（四档的阈值、间隔、文案都在那），
        这里再写一份必然漂移 —— 这个项目已经为此栽过好几次。

        ⚠️ 拿不到 overall 时退回 `BORED`（保持原行为，不要因为缺配置就变安静）。

        ⚠️ 这里**刻意不引用** `Gateway._STATE_ACTIVITY` —— 那是 `Gateway` 的
           类属性，而本方法在 `Conversation` 里（两个不同的类），访问不到。
           第一版就是这么写错的：
           `AttributeError: 'Conversation' object has no attribute '_STATE_ACTIVITY'`。
           `tiers.nearest()` 返回的 key 本来就只可能是那四个状态名之一，
           所以直接返回就行。
        """
        try:
            overall = float(self.config.activity.get("overall", 0.5))
        except (TypeError, ValueError):
            return BORED
        try:
            from . import tiers

            tier = tiers.nearest(overall)
        except Exception:  # noqa: BLE001 —— 档位解析失败就退回原行为
            log.debug("初始状态：档位解析失败，退回无聊", exc_info=True)
            return BORED
        # `tiers` 的 key 就是状态机的合法状态名（quiet/bored/curious/monologue）
        return str(getattr(tier, "key", "") or "") or BORED

    @property
    def emotion(self) -> EmotionState:
        """
        情绪实例。**保留这个名字是为了不破坏现有调用点**（约 15 处）。

        现在真正的持有者是 `self.subjectivity.emotion` —— 情绪被并进主观层，
        但外部（brain 工厂、`pet.emotion` 事件、设置页）仍然按原来的方式读它。
        """
        return self.subjectivity.emotion

    def sync_vitality(self) -> None:
        """
        把 `activity.overall` 同步进主观层。

        ⚠️ 要在**配置热更新时也调一次** —— 否则用户拖完活泼度滑杆，
        主观层还拿着旧值，注意力倾向就不同步（表现是"调了没反应"）。
        """
        try:
            self.subjectivity.set_vitality(float(self.config.activity.get("overall", 0.6)))
        except (TypeError, ValueError):
            self.subjectivity.set_vitality(0.6)

    def attention_payload(self) -> dict[str, Any]:
        """给前端 / 日志的注意力快照（数值放这儿，提示词里不放）。"""
        return self.subjectivity.as_dict()

    def _expression_with_warmth(self) -> dict[str, Any]:
        """语言层配置 + **亲近度对温度的偏移**（2026-10-23）。

        ## 用户要求

        > 「亲近度越高，语言的温度越高、越亲近用户」

        ## 为什么不能直接改 `expression.warmth`

        那是**用户设定值**（`persona.yaml` 里存的）。运行时改它会导致：

          · 用户会看到自己设的 0.5 莫名变成 0.8，还找不回来；
          · 热更新会把它当"用户改了"写回文件，越跑越偏。

        所以偏移**只在生成提示词时合成**，`config.expression` 本身一个字不动。

        ## 偏移量怎么算

        ```
        有效温度 = 用户设定 + (亲近度 - 0.5) × 0.4
        ```

        · 亲近度 0.5（中性）-> 不加不减
        · 亲近度 1.0（很亲）-> +0.2（0.5 变 0.7，明显更暖）
        · 亲近度 0.0（疏远）-> -0.2（0.5 变 0.3，客气疏离）

        为什么系数是 0.4 而不是 1.0：亲近度从 0 到 1 是很大的跨度，
        直接全额加到温度上会让"最亲近"和"最疏远"差出整整一个档位，
        用户设定值几乎被淹掉。0.4 让它"明显但没盖过用户"。
        """
        base = dict(self.config.expression)
        try:
            warmth = float(base.get("warmth", 0.5))
        except (TypeError, ValueError):
            warmth = 0.5
        try:
            intimacy = float(self.emotion.intimacy)
        except (TypeError, ValueError):
            intimacy = 0.2
        if intimacy != intimacy:  # NaN
            intimacy = 0.2
        intimacy = max(0.0, min(1.0, intimacy))
        base["warmth"] = round(max(0.0, min(1.0, warmth + (intimacy - 0.5) * 0.4)), 3)
        return base

    # ------------------------------------------------------------------ 订阅

    def attach(self) -> None:
        self.bus.subscribe("user.text", self._on_user_text)
        self.bus.subscribe("user.voice", self._on_user_voice)
        self.bus.subscribe("user.interrupt", self._on_interrupt)
        """
        ⚠️ **这条必须挂在这里（`Conversation`），不能挂在 `Gateway` 上**
        （2026-10-12 踩过，`tools/test-web-toggle.py` 抓到的）。

        缓存是 `self._tools`（**本类**属性）。挂到 Gateway 上的话，
        清的是 Gateway 自己那个**从来没被读过**的字段，而本类这个纹丝不动 ——
        于是「菜单里打开联网」变成**假开关**：勾打上了，模型却看不到 `web_search`。

        表现特别隐蔽：`apply_patch` 成功、`_web_enabled()` 返回 True、
        两个类的方法名一模一样，**只有工具清单里没有那个工具**。

        教训：**订阅要挂在"拥有那份状态"的类上**。`self.bus.subscribe(...)`
        写在哪个类里看起来都一样，但 `self` 不一样。
        """
        self.bus.subscribe("config.updated", self._on_config_tools)

    async def _on_config_tools(self, event: Event) -> None:
        """工具开关变了就重建工具清单（2026-10-12）。

        ## 🔴 为什么必须监听（否则是假开关）

        `self._tools` 是**懒加载缓存**（见 `_tool_list`）。用户在菜单里打开
        「联网搜索」之后，如果不清缓存：

          · 界面上那个勾已经打上了
          · 但模型**依然看不到 `web_search` 工具**
          · 于是用户说「帮我查一下」，宠物只能凭训练数据瞎答

        —— 这正是这个项目里反复出现的「假开关」：**界面说了，实际没生效**。

        ## ⚠️ 这个方法必须挂在**拥有那份缓存**的类上

        第一版我把它加到了 `Gateway` 上（`self.bus.subscribe('config.updated', …)`
        写在哪个类里看起来都一样，但 `self` 不一样）。
        而缓存是 **`Conversation._tools`** —— 于是 Gateway 清的是它自己那个
        从来没被读过的字段，真正要清的那个纹丝不动。

        表现特别隐蔽：`apply_patch` 成功、`_web_enabled()` 返回 True、
        两个类的方法名一模一样，**只有工具清单里没有那个工具**。

        `tools/test-web-toggle.py` 抓到了这个 —— 它断言的是
        **「打开之后工具清单里有没有」**，而不是「配置改了没有」。
        **断言要打在最终效果上。**

        ## ⚠️ 为什么每次 config.updated 都清，而不是比对

        `config.update` 在改**任何**设置时都会发（活泼度、免打扰、思考模式…），
        每次清缓存意味着下次生成时会重建一次工具清单 —— 而重建只是
        `mkdir` + 建四个数据类对象，**微秒级**，不值得为它做指纹比对。

        （对比：语音引擎重建要 4 秒，所以那边**必须**比对指纹。
        这里的取舍完全相反，因为代价差了六个数量级。）
        """
        # 模块配置可能变了（主进程写盘后会推 config.update）：
        # 重读注册表，让"关掉"从这一秒开始生效。**只重读，不主动副作用** ——
        # 副作用由 modules.set 的 _apply_module_change 负责，避免重复起任务。
        try:
            from .modules import ModuleRegistry

            self.modules = ModuleRegistry(self.config)
        except Exception:  # noqa: BLE001
            log.warning("重读模块配置失败（沿用旧值）", exc_info=True)
        self._tools = None
        # 🔴 顺手把 MCP 搜索开关同步给 tools 模块（2026-10-15）。
        # ⚠️ 和上面清缓存是**两件事**：清缓存决定"下次要不要重建工具清单"，
        #    而这个决定"重建时/调用时用哪个搜索后端"。
        #    漏掉它的症状是"菜单里关了 MCP 搜索，实际还在走 MCP"——又一个假开关。
        self._sync_mcp_search_flag()
        log.info(
            "工具清单已失效（配置更新）—— 下次生成时重建。当前：联网=%s 工具总开关=%s MCP搜索=%s",
            "开" if self._web_enabled() else "关",
            "开" if self._tools_enabled() else "关",
            "开" if self._mcp_search_enabled() else "关",
        )

    async def _on_user_text(self, event: Event) -> None:
        text = str((event.payload or {}).get("text") or "").strip()
        if not text:
            return
        await self.ask(text)

    async def _on_user_voice(self, event: Event) -> None:
        """
        语音识别结果走**与打字完全相同**的路径。

        这是刻意的：对话逻辑不该关心输入是键盘还是麦克风。语音只多带一个
        "来源"标记，用于前端区分显示（并让用户知道刚才被听成了什么）。
        """
        payload = event.payload or {}
        text = str(payload.get("text") or "").strip()
        if not text:
            return
        log.info("以语音输入发起对话：%s", text)
        await self.ask(text)

    async def _on_interrupt(self, event: Event) -> None:
        await self.interrupt()

    # ------------------------------------------------------------------ 自主发言

    def _remember_assistant(self, text: str) -> None:
        """记 assistant 这一句；如果挂了"待写图片"，一起写进原文记忆（BLOB）。

        ## 为什么需要这层间接

        截图回复实际可能走两条路（`speak_autonomously` 或底层 `ask`），
        两条路各自记 assistant 回合。图片用"挂一次、取走就清"的方式，
        不管走哪条路都能落进原文记忆，也不会串到下一条普通回复上。
        """
        if self.memory is None:
            return
        # 🔴 2026-11-21：剥离正文里混进的 [表情包：...]（2026-11-21 修）
        #
        # ## 为什么会混进来（诊断日志抓到的实锤）
        #
        # 模型在回复正文里**自己写出了** [表情包：stickers/tired/...webp]。
        # 提示词里没有这条指令 —— 它是从**历史记忆**学的：
        # 原文记忆里自己的回复全带这个前缀（旧协议残留），
        # 模型照着历史模仿，写出来又被记进历史 —— 恶性循环。
        #
        # ## 修法
        #
        # ① 写记忆前把整行剥掉（用户要求「不要显示路径」——
        #    图本体已在 BLOB 里，路径没有任何展示价值）
        # ② BLOB 那条（_maybe_send_sticker 写的）**不再带路径前缀**，
        #    只留一句「（发了张表情包）」
        cleaned_lines = [
            ln for ln in (text or "").splitlines()
            if not ln.strip().startswith("[表情包：")
        ]
        stripped = "\n".join(cleaned_lines).strip()
        if stripped != (text or "").strip():
            log.info("已从回复正文剥离表情包前缀（模型模仿历史写出的）")
        text = stripped
        image = self._pending_image
        mime = self._pending_image_mime
        self._pending_image = None
        self._pending_image_mime = None
        if image:
            self.memory.remember_turn(
                self.session_id, "assistant", text, image=image, image_mime=mime
            )
        else:
            self.memory.remember_turn(self.session_id, "assistant", text)

    async def speak_autonomously(
        self,
        trigger: dict[str, Any] | None = None,
        *,
        image: bytes | None = None,
        image_mime: str | None = None,
    ) -> None:
        """
        无用户输入时的主动发言（P5 调度器与手动"戳一下"都走这里）。

        与正常回复的区别只有三点，全部与"像不像主动开口"有关：
          · 不写入用户消息（确实没有用户消息），历史里只多一条 assistant；
          · system prompt 换成"主动搭话"的引导，而不是"回答用户"；
          · 更短、温度略高（短句更需要一点变化）。
        """
        if self.current is not None and not self.current.done():
            # 正在说话时不要叠加自主发言：那会变成自己跟自己抢话
            log.debug("正在生成中，跳过本次自主发言")
            return
        # ⚠️ 图必须**在这里就挂上**，不能等生成完再挂。
        #
        # 实测踩坑（2026-10-18）：assistant 那句是在生成流程内部就记进原文记忆的，
        # 等 `_generate` 返回再设 `_pending_image` 已经晚了一步 —— 库里 has_image 全是 0。
        if image:
            self._pending_image = bytes(image)
            self._pending_image_mime = image_mime or "image/jpeg"
        self.current = asyncio.get_running_loop().create_task(
            self._generate(user_text=None, trigger=trigger)
        )

    async def speak_verbatim(self, text: str, reason: str = "verbatim") -> None:
        """
        **不过模型**，原样把这段话说出去（2026-10-18，照抄句子用）。

        为什么要单独一条路：用户明确说「直接按原本照抄输出，其他什么也不加」。
        走 `_generate` 的话，模型一定会加上语气词、联想、感叹 —— 那就不是照抄了。
        这里只做和 `_generate` 收尾时同样的几件事（少一件都会静默失效）：

            · `pet.say.start` / `pet.say.delta` / `pet.say.end`（前端靠 end 收尾）
            · 写进 history（下一轮它得记得自己念过什么）
            · `conversation.finished`（调度器据此重置冷却）
        """
        text = text.strip()
        if not text:
            return
        say_id = self.new_say_id()
        await self.bus.publish(
            "pet.say.start",
            msg("pet.say.start", id=say_id, emotion=self.emotion.dominant, priority="normal"),
        )
        await self.bus.publish("pet.say.delta", msg("pet.say.delta", id=say_id, text=text))
        self.history.append(Turn(role="assistant", text=text))
        self._trim_history()
        self._trim_history_by_budget()
        await self.bus.publish("pet.say.end", msg("pet.say.end", id=say_id, text=text, reason=reason))
        # 截图回复的那句，原图一起进原文记忆（用户 2026-10-18：
        # 「这样就知道截图回复的是什么图片了」）。
        # 图先挂到会话上，由 `_remember_assistant` 取走 —— 这样无论最终是
        # 这条路径还是底层 ask 记的账，图都不会丢。
        # 图已在开头挂上（见 speak_autonomously），这里直接记账
        self._remember_assistant(text)
        await self.bus.publish(
            "conversation.finished",
            {"idle": True, "reason": reason, "length": len(text)},
        )

    # ------------------------------------------------------------------ 主流程

    def new_say_id(self) -> str:
        self._say_seq += 1
        return f"say{self._say_seq}-{int(time.time() * 1000):x}"

    async def ask(self, user_text: str) -> None:
        if not user_text.strip():
            return
        # 调试钩子：对话条里发「1」-> 回一条**固定的几百字长文**（见 `LONG_SAMPLE`）。
        # 刻意放在最前面：它不该触发大脑、也不该被"上一轮还没说完"打断。
        if _is_long_sample_trigger(user_text):
            await self._emit_long_sample()
            return
        # 新输入到来：先掐掉上一句未说完的话（等同于用户插话）
        if self.current is not None and not self.current.done():
            self._interrupt.set()
            try:
                await asyncio.wait_for(asyncio.shield(self.current), timeout=1.5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                log.debug("上一轮生成未在 1.5s 内收尾，继续处理新输入")
            except Exception:  # noqa: BLE001
                log.exception("等待上一轮生成结束时异常")
        self.current = asyncio.get_running_loop().create_task(self._generate(user_text))

    def history_token_budget(self) -> int:
        """
        发给模型的历史预算（**按 token 算**，中文 1 字 ≈ 1 token）。

        用户要求（2026-10-08）：把「最近记忆 · 时间窗口 N 天」换成
        **「上下文记忆 · token 预算」** —— 理由是好懂：

          · "30 天"与"模型能看多少"没有直接关系（30 天内可能只有 2 轮，
            也可能有 3000 轮）
          · token 预算**直接对应模型的上下文窗口**（DeepSeek 是 128K），
            用户能自己判断"我给它的够不够"

        `0` 或负数表示**不限**（会把 `HISTORY_LIMIT` 当唯一约束）。
        """
        brain = self.config.providers.get("brain", {}) or {}
        raw = brain.get("history_token_budget")
        if raw is None:
            # 没配就按旧的 `history_turns` 折算，保持行为连续
            turns = int(brain.get("history_turns") or 12)
            return turns * 300  # 一轮约为 user+assistant，中文各约 150 字
        try:
            return int(raw)
        except (TypeError, ValueError):
            log.warning("history_token_budget 不是数字：%r，按不限处理", raw)
            return 0

    def _trim_history_by_budget(self) -> int:
        """
        按 token 预算裁掉**最旧**的轮次，返回丢掉几条。

        ⚠️ 为什么不用 `history_turns` 那种"轮数"限制：一轮可能是
        "嗯"（1 字）也可能是 2000 字的屏幕分析。按轮数裁，短对话浪费预算、
        长对话直接爆窗口。按字数裁才和模型窗口对得上。
        """
        budget = self.history_token_budget()
        if budget <= 0 or not self.history:
            return 0
        total = sum(len(t.text) for t in self.history)
        if total <= budget:
            return 0
        dropped = 0
        while self.history and total > budget:
            total -= len(self.history[0].text)
            self.history.pop(0)
            dropped += 1
        if dropped:
            log.debug(
                "按 token 预算裁剪历史：丢掉最旧 %d 条（预算 %d，剩余约 %d 字）",
                dropped,
                budget,
                total,
            )
        return dropped

    def _trim_history(self) -> None:
        """
        按**轮数**上限裁剪内存历史（粗筛，防止无限增长）。

        ## ⚠️ 真正决定"发给模型多少"的是 token 预算，不是这个

        见 `_trim_history_by_budget()`。`HISTORY_LIMIT` 只是个兜底 ——
        比如某次对话特别长而预算又配得很大时，别让内存无限涨。
        """
        if len(self.history) > HISTORY_LIMIT:
            del self.history[: len(self.history) - HISTORY_LIMIT]

    def _history_snapshot(self) -> list[Turn]:
        """
        取要发给模型的对话历史。复制一份，避免生成期间历史被改动。

        ## ⚠️ 这里**不再按轮数截断**（2026-10-08 改）

        原来这里是 `self.history[-history_turns:]`（默认只发最近 12 轮）——
        那是"轮数"限制，和模型的窗口没有对应关系：一轮可能是"嗯"（1 字），
        也可能是 2000 字的屏幕分析。

        现在裁剪统一在 `_trim_history_by_budget()` 里**按 token 预算**做，
        而且是在**追加时**做（历史本身就被裁短了），所以这里直接全发。
        """
        return list(self.history)

    def bootstrap_history(self) -> int:
        """
        启动时从 `raw_log` 灌回最近的对话历史 —— **重启后"接着上次说"**。

        ## 🔴 为什么需要它（用户 2026-10-08 的决定）

        用户问：「多次重启宠物，它算一次上下文衔接吗」。查证后的事实是：

          · `self.history` 在 `__init__` 里是**空列表**，没有任何从数据库
            恢复的代码 -> **重启后逐字对话历史全丢**
          · 之前的衔接靠 `inject_hint()` 把「最近记忆」**整段注入提示词**
            —— 而那占了注入体积的 **98%**（实测 120 轮 / 10055 token），
            并且**与 messages 里的历史重复**，正是「你说了两遍」的成因

        用户的要求：

        > 「如果能不靠本地的最近记忆来让重启的 api 得到之前的上下文，
        >   那也不必保留最近记忆了」

        **能做到**，所以现在：删掉提示词注入，改成**灌进 `messages`**。
        一句话只有一个来源，重复问题从根上消失。

        ## ⚠️ 时区/顺序

        `recent_dialogue()` 已保证时间正序、且丢掉开头孤立的 assistant
        （否则模型会看到"助手凭空开口"）。
        """
        if not self.memory:
            return 0
        brain = self.config.providers.get("brain", {}) or {}
        turns = int(brain.get("history_turns") or 12)
        budget = self.history_token_budget()
        # 取多少：按预算折算（中文 1 字 ≈ 1 token，一轮约 2 条消息），
        # 至少覆盖 `history_turns`，最多不超过 2000 条（免得多读无用数据）
        limit = max(turns * 2, min(2000, budget * 2 if budget > 0 else turns * 2))
        # ⚠️ 按**天数窗口**取（用户 2026-10-08 定稿：「设置多少天的记忆内容，
        # 重启宠物时灌注最近的设置记忆内容即可」）。
        #
        # 天数决定**取多少**，预算决定**最多发多少**（安全上限）——
        # 用户已确认这个分工：「天数为主，预算当安全上限」。
        # 天数取的量超预算时，`max_total_chars=budget` 会让 `recent_dialogue`
        # 只保留最新的那部分（它从最新往回攒）。
        days = int((self.config.memory or {}).get("history_days") or 0)
        try:
            rows = self.memory.recent_dialogue(
                limit=limit,
                max_age_s=(days * 86400) if days > 0 else None,
                max_total_chars=budget if budget > 0 else 0,
                exclude_texts=self._bootstrap_skip_texts(),
            )
        except Exception:  # noqa: BLE001 —— 灌不回来也要能启动
            log.exception("灌回历史失败（从空历史开始）")
            return 0
        if not rows:
            return 0
        # 与已有历史合并（正常情况下启动时是空的）
        self.history = [Turn(role=r["role"], text=r["text"]) for r in rows] + self.history
        self._trim_history()
        self._trim_history_by_budget()
        log.info(
            "已从记忆库灌回 %d 条对话历史（约 %d 字）—— 重启后接着上次说",
            len(self.history),
            sum(len(t.text) for t in self.history),
        )
        return len(self.history)

    def _bootstrap_skip_texts(self) -> list[str]:
        """
        灌回历史时要**跳过**的文本。

        ## ⚠️ 为什么需要它（2026-10-08）

        排查「文本发了两次」那个 bug 的那段时间，宠物每轮都在回
        「你又说两遍啦」—— 那 40 多条**污染对话已经写进 `raw_log`** 了。

        而 `raw_log` 的约定是**永不删除**（用户明确要求"逐字原文永久保留"），
        所以不能删它们。但把它们当正常历史灌回去的话，模型会**继续**
        这个话题 —— 用户会发现宠物莫名其妙还在说"你又说两遍"。

        所以这里按**本机配置**给出要跳过的文本（默认空，见 persona.yaml 的
        `memory.bootstrap_skip`）。这是"不删数据、但不让它污染当下"的折中。
        """
        section = self.config.memory or {}
        raw = section.get("bootstrap_skip")
        if isinstance(raw, str):
            return [raw]
        if isinstance(raw, (list, tuple)):
            return [str(x) for x in raw]
        return []


    async def interrupt(self) -> None:
        if self.current is not None and not self.current.done():
            self._interrupt.set()
            log.info("用户打断当前生成")

    async def _emit_long_sample(self) -> None:
        """把 `LONG_SAMPLE` 当作一次普通发言流式发出去（调试图标用）。

        走的还是 `pet.say.*` 那条管线 —— 前端不需要为它写任何特殊逻辑，
        气泡看到的与真实回复**完全一样**（这也是为什么这个调试图标能真实反映排版）。
        """

        say_id = self.new_say_id()
        await self.bus.publish("pet.thinking", msg("pet.thinking", id=say_id))
        await self.bus.publish(
            "pet.say.start",
            msg("pet.say.start", id=say_id, emotion=self.emotion.dominant, priority="normal"),
        )
        # 分片发，模拟流式（也让前端的增量追加路径一并被测到）
        chunk = 12
        for i in range(0, len(LONG_SAMPLE), chunk):
            await self.bus.publish(
                "pet.say.delta", msg("pet.say.delta", id=say_id, text=LONG_SAMPLE[i : i + chunk])
            )
            await asyncio.sleep(0)
        await self.bus.publish(
            "pet.say.end",
            msg("pet.say.end", id=say_id, text=LONG_SAMPLE, reason="done"),
        )
        log.info("调试：已发送长文样本（%d 字）", len(LONG_SAMPLE))

    async def _generate(
        self, user_text: Optional[str], trigger: Optional[dict[str, Any]] = None
    ) -> None:
        """
        一轮生成。`user_text` 为 None 表示自主发言（没有用户消息）。

        自主发言与回复共用同一条流式管线 —— 前端不需要为"主动说话"写第二套
        渲染逻辑，这也是当初把"说话"抽成 pet.say.* 事件的价值。
        """
        idle = user_text is None
        self._interrupt.clear()
        # 「截图对话」的结构性证据：提示词到底有没有进到 **user 那一轮**。
        # 只记长度不记内容 —— 画面描述本身已经由 screen_chat 记过了。
        _stage = str((trigger or {}).get("stage_direction") or "")
        if _stage:
            log.info("截图对话：user 轮舞台提示 %d 字", len(_stage))

        if idle:
            # 自主发言不消耗"被打招呼"的精力，但同样计入亲近度。
            # 走主观层：它会顺便推进注意力漂移（每 3 分钟一次）。
            self.subjectivity.tick()
        else:
            assert user_text is not None
            # 用户说话 -> 主观层把注意力拉向用户，并顺手更新情绪。
            #
            # ⚠️ 传入 `attention`：注意力在宠物自己那边时，用户说话会让心情**下降**
            #    （「被打扰」机制，2026-10-23）。降幅 = attention × 0.2。
            #    必须传**改动前**的注意力 —— `on_user_message` 内部会先把它拉向用户，
            #    拉完再读就永远接近 0，惩罚永远不生效（这个顺序很容易写反）。
            self.subjectivity.on_user_message(user_text, attention=self.subjectivity.attention)
            # 用户真的聊天了 -> 重置「30 分钟没聊天进无聊」的计时。
            # ⚠️ 只在这里调：点它、拖它**不算聊天**（用户第七轮明确）。
            self.state.mark_chat()

            """
            ## 🔴 历史快照必须在 append **之前**取（2026-10-08 修，真 bug）

            原来快照是在 `append` **之后**取的，而请求长这样：

                messages = [system] + history + [user_text]

            于是本轮这句**同时在两个地方**：

                req.history = [..., Turn("user", "我最喜欢吃番茄炒蛋")]   <- append 进去的
                req.user_text = "我最喜欢吃番茄炒蛋"                      <- 单独字段

            合起来就是**紧挨着的两条一模一样**：

                [1] user  我最喜欢吃番茄炒蛋
                [2] user  我最喜欢吃番茄炒蛋

            模型看到两遍，于是**每一轮**都回「你说了两遍 / 又是两遍」——
            用户以为是网络重复发送（「好像是文本发了两次」），其实是**提示词里重复**。

            ## ⚠️ 这个 bug 为什么这么难找

            代码里**注释是对的**：

                # 历史快照必须在本轮用户消息**之前**取：user_text 是单独字段，
                # 若把刚追加的这条也算进 history，同一句话会在请求里出现两次。

            但**代码在 append 之后**。注释精确描述了正确做法，代码没照做 ——
            读代码时一眼扫过去会以为它是对的（我就是这么被骗过两轮的）。

            而且它**不报错、不崩**，只是让模型以为用户在复读。

            ## 怎么最终定位的

            靠**逐层把真实数据打出来**（临时诊断日志），而不是读代码：

                self.history=1 条 [('user', '身份测试句QQQ')]
                req.history =1 条 [('user', '身份测试句QQQ')] | user_text='身份测试句QQQ'
                messages 共 3 条：
                  [0] system
                  [1] user 身份测试句QQQ
                  [2] user 身份测试句QQQ      <- 1 + 1 = 2 条 user，一模一样

            再离线单元测试 `_body` 确认它是**忠实**的（1 条历史 + 1 个 user_text
            = 2 条 user 消息，符合设计），于是问题必然在**传进去的 history 里**。

            ⚠️ 顺便：`context_hint` 那套 id 排除（`exclude_ids`）解决的是
            **system 记忆段**里的重复，和这里是**两处不同的重复**，都要修。
            修完 system 记忆段仍会有这一句（那是"最近记忆"的设计），
            但 `messages` 里不再有紧挨着的两条 —— 后者才是模型说"两遍"的原因。
            """
            history = self._history_snapshot()

            self.history.append(Turn(role="user", text=user_text))
            self._trim_history()
            # ⚠️ token 预算也在这里裁：**追加时**就裁，历史本身保持短，
            # 而不是等到发送时才截（那样每轮都要重算一遍）
            self._trim_history_by_budget()
            # 先把这一句写进记忆库（**最近记忆 + 原文记忆两处**）：
            # 这样本轮检索能把刚说的话算进去，而且原文在任何情况下都不丢。
            # 提炼事实是另一件事，走异步、不阻塞回复。
            #
            # ⚠️ **记下返回的 id**：拼提示词时要把它从**记忆段**里排掉
            # （记忆段整段注入 `recent_turn`，不排的话它也会带上这一句）。
            current_turn_id = 0
            if self.memory is not None:
                current_turn_id = self.memory.remember_turn(self.session_id, "user", user_text)

        # ⚠️ `current_turn_id` 必须在 `if idle:` **外面**有个兜底值（2026-10-09 修，真 bug）。
        #
        # 它的赋值只在上面 `if idle:` 分支里（那条路要把用户这句写进记忆库并拿回 id），
        # 而它在**下面无条件被用**（`_compose_context_hint(..., current_turn_id)`）。
        # 于是**回复用户**这条路 100% 抛：
        #
        #     UnboundLocalError: cannot access local variable 'current_turn_id'
        #                         where it is not associated with a value
        #
        # 被 `asyncio` 吞成 "Task exception was never retrieved" ——
        # 前端只看到"三个点"然后什么都没有，**连 TTS 都不会被触发**
        # （没有 `pet.say.end`）。自主发言（`if idle:`）反而正常，所以很难注意到。
        #
        # `history` 有同样的来源，但它在下面 `if idle:` 那条路径上补过一次；
        # `current_turn_id` 当时漏了。教训：**在分支里定义、在分支外用**的变量，
        # 一定要在分支外给兜底值，否则只有一条路径能跑。
        current_turn_id = 0
        say_id = self.new_say_id()
        await self.bus.publish("pet.thinking", msg("pet.thinking", id=say_id))
        # `userInitiated` = 这一句是不是用户主动要的。
        #
        # 前端用它破"全屏（紧凑）态不弹气泡"那条规则：那时候用户一般不在看桌面，
        # 所以自主开口只出声；但用户自己按了「截图对话」、或打字/说话之后的回复，
        # 必须给字 —— 否则表现就是"按了截图对话，只有声音没有字"（2026-10-19 反馈）。
        #
        # `idle=False` 本来就是"用户说的"（打字 / 语音）；
        # 截图对话虽然 idle=True，但它的 trigger 带着 user_initiated=True。
        user_initiated = (not idle) or bool((trigger or {}).get("user_initiated"))
        await self.bus.publish(
            "pet.say.start",
            msg(
                "pet.say.start",
                id=say_id,
                emotion=self.emotion.dominant,
                priority="low" if idle else "normal",
                userInitiated=user_initiated,
            ),
        )

        # ⚠️ `idle`（自主发言）那条路径没有走到上面的快照 —— 在那里补一次。
        # 为什么现在才补：用户消息那条路径**必须**在 append 之前取（见上面的长说明），
        # 而自主发言不 append 用户消息，取在哪儿都一样。
        if idle:
            history = self._history_snapshot()

        brain_cfg = self.config.providers.get("brain", {})
        base_temp = float(brain_cfg.get("temperature") or 0.85)
        req = LLMRequest(
            system=self.build_system_prompt(idle=idle),
            history=history,
            user_text=user_text,
            # 自主发言更短、温度略高：短句要一点变化，长回复才需要稳
            temperature=min(1.2, base_temp + 0.1) if idle else base_temp,
            max_tokens=(
                int(self.config.autonomy.get("max_idle_tokens", 220))
                if idle
                else int(brain_cfg.get("max_tokens") or 400)
            ),
            timeout_s=float(brain_cfg.get("timeout_s") or 30.0),
            context_hint=self._compose_context_hint(user_text, trigger, current_turn_id),
            # 「截图对话」把画面描述放在**用户那一轮**（system 里那段会被记忆压过去，
            # 见 LLMRequest.stage_direction 的说明）。其它场合为空 -> provider 用内置提示。
            stage_direction=str((trigger or {}).get("stage_direction") or ""),
            thinking=self._thinking_flag(brain_cfg),
            tools=self._tool_schemas(),
        )

        collected: list[str] = []
        reason = "done"
        error_text: Optional[str] = None

        """
        ## 🔁 agent loop（2026-10-12）

        模型可以**要求调用工具**，我们执行完把结果回填，再让它生成一次。
        」就这么简单 —— 但有几个必须钉住的点：

        ### ⚠️ 为什么必须有轮数上限

        模型可能一直要调用（参数写错 -> 结果看不懂 -> 再调一次）。
        没有上限就是**无限循环 + 无限烧钱**，而用户看到的是"宠物卡住了"。
        3 轮够了：实测一次搜索 + 一次读取就能回答绝大多数问题。

        ### ⚠️ 打断要**立刻**生效

        每一轮开始前检查 `self._interrupt`。用户在它查资料时按了 Esc，
        不该还要等它把剩下两轮跑完 —— 那是"打断了但没完全打断"。

        ### ⚠️ 已经说出口的话**不能撤回**

        `collected` 跨轮累积。第一轮它可能已经说了"我查一下"（那句话已经
        流到前端、可能已经进了 TTS），第二轮的结果接在后面。
        把 `collected` 清空重来会让用户看到"话说到一半突然重说"。
        """
        """
        `truncated_retried` 保证**每轮最多重试一次** —— 否则模型一直想到截断
        就会一直重试，等于把"无限循环"从工具调用搬到了重试上。
        """
        truncated_retried = False
        empty_retried = False
        # 这一轮（整次 _generate）有没有真的调用过 read_book ——
        # 用来抓"说了要去读却没调"的假动作（见下面的自纠逻辑）
        self._turn_read_tool_used = False
        for round_index in range(MAX_TOOL_ROUNDS + 1):
            if self._interrupt.is_set():
                reason = "interrupted"
                break
            tool_calls, reasoning, error_text, reason = await self._run_tool_round(
                req, say_id, collected
            )

            """
            ## 🔴 被 max_tokens 截断到空 -> 加大预算重试一次（2026-10-12）

            用户报「我说了话，但是它没有回答」。实测的原始数据：

                finish_reason='length'
                completion_tokens=400
                completion_tokens_details={'reasoning_tokens': 400}   <- 全花在推理上
                正文 delta 共 0 字

            **思考模式下推理和正文共享 `max_tokens` 预算。** 带上搜索结果后
            模型想得更多，400 个 token 全被推理吃掉，正文一个不剩 ——
            而流是正常结束的（`[DONE]` 照来），所以**不报错、只是没回答**。

            ## 为什么是"重试"而不是"一开始就把预算调大"

            用户给宠物设的 `max_tokens=400` 是**给正文**的意图（回答要短，
            口语化）。但 API 把 reasoning 也算进同一个预算，于是配置的语义
            与它的实际作用对不上。

            直接把预算乘 3 会**改变所有回复的长度**（用户要的是短回复）；
            而"只在真的被截断到空时才加大"既修了 bug，又不动正常路径的行为。
            代价是被截断时多花一次调用（约 ¥0.003）。
            """
            if reason == "truncated" and not truncated_retried:
                truncated_retried = True
                bumped = max(int(req.max_tokens) * 4, 1600)
                log.info(
                    "思考模式吃光了预算（%d），本轮正文为空 —— 用 %d 重试一次",
                    req.max_tokens,
                    bumped,
                )
                req.max_tokens = bumped
                tool_calls, reasoning, error_text, reason = await self._run_tool_round(
                    req, say_id, collected
                )
                if reason == "done":
                    log.info("加大预算后拿到正文")
                    # 这一轮救回来了 —— 下一个工具轮如果又被截断，还该再救一次
                    truncated_retried = False
                else:
                    # ⚠️ 只有**重试也没救回来**才升级成 WARNING。
                    #    原来 `_run_tool_round` 里那条 WARNING 在正常路径上也会打，
                    #    于是"修好了"和"没修好"在日志里长得一样 ——
                    #    排查时会以为问题还在。
                    log.warning(
                        "加大预算到 %d 之后**仍然是空回复**（reason=%s）—— 用户会看到没回答",
                        bumped,
                        reason,
                    )

            """
            ## 🔴 只出了推理、正文 0 字 -> 关掉思考重试一次（2026-10-19）

            和上面那条**不是**一回事：这里 `finish_reason` 不是 `length`，
            流是正常结束的，只是模型把 token 全花在推理上、正文一个字没给。
            真机原始数据（阿拾，22:49:33）：

                prompt_tokens=12997  completion_tokens=76
                completion_tokens_details={'reasoning_tokens': 76}   <- 全是推理
                正文 delta 共 0 字
                （然后 `_remember_assistant` 和 `say.delta` 全都没触发：
                  用户在气泡里什么也没看到，历史里也没这一轮）

            上面那条救不了它 —— 预算够、`finish_reason` 也不是 `length`。
            唯一可靠的解法是**关掉思考再问一次**：DeepSeek 关掉思考后
            `reasoning_tokens` 恒为 0，正文一定会出来（实测 1.3 秒）。
            代价是一次多余调用（约 ¥0.003），远低于"没回复"的体验损失。
            """
            if reason == "empty" and not empty_retried:
                empty_retried = True
                bumped = max(int(req.max_tokens) * 3, 1200)
                log.info(
                    "本轮只出了推理、正文 0 字 —— 关掉思考 + 预算 %s->%d 重试一次",
                    req.max_tokens,
                    bumped,
                )
                req.thinking = False
                req.max_tokens = bumped
                continue

            if reason != "done" or not tool_calls:
                break
            if round_index >= MAX_TOOL_ROUNDS:
                """
                ## 🔴 轮数用尽 -> **拿掉工具，逼它回答**（2026-10-12）

                原来这里只是 `break` + 一条 WARNING，结果是**用户什么都没看到**：

                    19:40:26  WARNING 工具调用达到上限 3 轮，放弃继续
                    （然后就没有了）

                实测的失败模式是：模型**陷在"搜索模式"里出不来** ——
                用户问的是一个它不确定的东西（「新出的银松镇你知道吗」），
                于是它一轮又一轮地换词搜，宁可继续搜也不肯用已有的东西回答。

                而且**加大预算也救不了**：实测某一轮 `completion_tokens=1333`
                （预算 1600 绰绰有余），它依然选择"再搜一次"。
                所以这不是预算问题，是**决策问题**。

                ## 怎么逼

                两件事一起做（缺一不可）：

                  ① `req.tools = None` —— **它无从再搜**。
                     工具清单不在请求里，服务商就不会返回 `tool_calls`。
                     （只在提示词里写"别再搜了"是不够的 —— 那只是建议。）
                  ② 把已查到的资料**用 system 消息**再喂一次，并说明"已经查完了"。
                     `_body` 那边会因为 `tools` 为空而自动改用这种写法。

                代价是可能多花一次调用；收益是**用户一定拿得到回答**，
                哪怕回答是「我查了半天没找到这个游戏，是不是名字记错了？」
                —— 那句话本身也是有用的回答，比沉默好得多。
                """
                log.warning("工具调用达到上限 %d 轮，改为强制回答", MAX_TOOL_ROUNDS)
                await self._force_answer(req, say_id, collected)
                break

            # 执行（并发 —— 模型常常一次发两个搜索，串行会让等待翻倍）
            await self._execute_tool_calls(tool_calls, req, reasoning)
            log.info("工具轮 %d 完成，继续生成", round_index + 1)

        """
        ⚠️ 收尾逻辑**无条件执行**（原来这里是一圈 `try/finally`，
        重构后循环里的每一轮都自带异常处理，所以外面不需要再包一层）。

        但下面这几件事**必须做，一件都不能少** —— 它们原来就在 `finally` 里，
        少任何一件的表现都是"宠物说完话之后某个功能静默失效"：

          · 把回复写进 history（否则它下一轮不记得自己说过什么）
          · `pet.say.end`（前端靠它收尾；少了气泡会一直转圈）
          · `pet.emotion`（表情不走）
          · 记忆写入 + 后台提炼（少了就"聊过就忘"）
          · `conversation.finished`（少了调度器的冷却不重置，它会立刻再说一句）
        """
        # ---------------------------------------------------------- 阅读自纠
        #
        # 🔴 2026-11-28（用户要求「让宠物真正开始用信息存储归档」）
        #
        # ## 抓的什么
        #
        # 模型常常**嘴上说去读、实际不调 read_book**：
        #
        #   实测 13:01  「诶，这就去…诶，读好了，七十六到八十五」（编的）
        #   实测 13:05  「诶，好，真调 read_book，读两章。去了。」（没调）
        #
        # 后果不只是"没归档"——它会接着编具体情节（"二十六章写小笼包"），
        # 用户以为它真看过了。这比直接说"读不到"更糟。
        #
        # ## 为什么会这样
        #
        # 历史里堆着一堆它自己的"我这就去读"，模型在**模仿自己**：
        # 每一句空话都成了下一次空话的依据（负反馈循环）。
        # 单纯改提示词压不住（实测加了工具纪律后仍然偶发）。
        #
        # ## 修法：一轮纠正
        #
        # 检测「用户让读 + 模型说要读 + 但没真调」-> 补一轮：
        # 明确告诉它"你刚才只是说了，没有调"，让它立刻调用。
        # 只补一次，避免无限循环；而且这轮的文本**不追加到回复**里
        # （用户已经看过前面那句了，补一句"好的我这就调"很怪）。
        if (
            not idle
            and not getattr(self, "_turn_read_tool_used", False)
            and self._looks_like_read_request(user_text)
            and self._looks_like_read_promise("".join(collected))
        ):
            log.warning(
                "阅读自纠：模型说要去读但没调 read_book，补一轮（回复=%r）",
                "".join(collected)[:60],
            )
            await self._self_correct_reading(req, say_id)

        final_text = "".join(collected)
        if not final_text and not idle and reason != "interrupted":
            """
            🔴 最后一层兜底（2026-10-19）：**绝不让用户面对空白**。

            上面两条补救（加大预算 / 关掉思考）都可能失败 —— 也可能走的是
            "工具轮用尽 -> 强制回答"那条路，那里本来就不回传 reason。
            用户分不清"模型没说话"和"程序坏了"，所以这里必须给一句人话。
            日志留 WARNING：兜底句不该是常态，出现就说明模型那边有问题。

            ## 连不上模型的那些也要说话（10-18 的真机数据）

            10-18 20:10「我挺喜欢曲娘的」那一轮，日志里是两次

                LLM 流式请求失败：<urlopen error [WinError 10061] 目标计算机积极拒绝>

            （V2Ray 没开、系统代理却还指着 10809 —— 见 §一百六十九）。
            当时用户看到的是**气泡空着**，只有聊天窗里一句 toaster 报错。
            所以这里按"是空还是错"给不同的句子：错的要让用户知道该等一下，
            而不是以为自己在跟空气说话。
            """
            if error_text:
                final_text = FAILED_REPLY_FALLBACK
                log.warning(
                    "这一轮生成失败且没有正文 —— 用「连不上」的兜底句顶住（%s）",
                    error_text[:80],
                )
            else:
                final_text = EMPTY_REPLY_FALLBACK
                log.warning(
                    "这一轮没拿到任何正文 —— 用兜底句顶住（reason=%s）", reason
                )
        # 只给**发出去的文本**加这一段，历史仍然记 `final_text`（见函数说明）。
        note = screen_seen_note(trigger, self.config.screenshot)
        say_text = f"{final_text}\n\n{note}" if (final_text and note) else final_text
        if final_text:
            self.history.append(Turn(role="assistant", text=final_text))
            self._trim_history()
            # 按 token 预算裁掉最旧的（见 `_trim_history_by_budget`）
            self._trim_history_by_budget()
            self.subjectivity.on_reply_done(len(final_text))
        await self.bus.publish(
            "pet.say.end",
            msg("pet.say.end", id=say_id, text=say_text, reason=reason),
        )
        # 🖼 说完之后可能补一张表情包（2026-11-02 用户要求）
        #
        # 用户原话：「可以用图片和用户聊天，比如表情包，代替一些开心、
        # 悲伤、无语、不理你这种简单和常见的状态表情。」
        #
        # ⚠️ 放在 `say.end` **之后**：表情包是补充，不是正文。
        #    先让文字落地（前端开始渲染气泡、TTS 开始念），再附图，
        #    顺序反了会出现"图先弹出来、字还没到"。
        #
        # ⚠️ 只在**回复用户**时发，自主发言不发 ——
        #    用户不理它的时候塞一张图过去很像刷屏。
        sticker_hook = getattr(self, "_sticker_sender", None)
        if sticker_hook is not None and not idle and final_text:
            try:
                await sticker_hook(final_text)
            except Exception:  # noqa: BLE001 —— 发表情包失败绝不能影响说话
                log.debug("发表情包失败（已忽略）", exc_info=True)
        if error_text:
            await self.bus.publish(
                "system.error",
                msg("system.error", level="error", message=error_text, where="brain"),
            )
        await self.bus.publish(
            "pet.emotion",
            msg(
                "pet.emotion",
                state=self.emotion.as_dict(),
                attention=self.attention_payload(),
                # 状态快照（2026-10-23）：桌面端菜单要显示"当前是什么状态"。
                # ⚠️ 状态会自己变（精力低 / 30 分钟没聊天 / 随机事件），
                #    所以必须随事件下发，不能靠前端拿 activity 数值去猜。
                pet_state=self.state.as_dict(),
            ),
        )
        # 一轮结束后异步提炼长期事实。刻意放在事件之后、且不 await：
        # 用户不该为"宠物记笔记"多等一秒，提炼失败也不影响这一轮对话。
        if self.memory is not None:
            # 助手回复也要进"最近记忆 + 原文记忆"——否则重启后只记得用户说过什么，
            # 不记得自己回过什么，对话会显得断裂。
            if final_text:
                self._remember_assistant(final_text)
            if not idle and user_text:
                asyncio.get_running_loop().create_task(
                    self._extract_in_background(user_text, final_text)
                )
        # 通知外部"这一轮结束了"：调度器据此重置冷却（说完话要歇一会儿），
        # 也方便将来统计发言频率。这里发事件而不是直接调调度器，是为了
        # 保持 Conversation 不认识 Autonomy 这个模块。
        await self.bus.publish(
            "conversation.finished",
            {"idle": idle, "reason": reason, "length": len(final_text)},
        )
        # ── 「一段交流」的节拍（2026-10-17）──
        #
        # 用户要求「一大段关联的交流结束后 AI 可自发提炼和强化」。
        # 这里只做**记账**，真正的收尾放到后台任务里（不 await）：
        # 提炼印象要调模型，用户不该为它多等。
        if not idle:
            self._note_segment_turn(user_text or "", final_text or "")

    # ------------------------------------------------------------------ 工具

    def _note_segment_turn(self, user_text: str, reply_text: str) -> None:
        """
        记一轮进"当前这一段"，并在段结束时安排收尾（2026-10-17）。

        ## 为什么"段结束"的判定放在这里

        每轮结束都会经过这里，而"距上次互动多久"和"段内几轮"这两个量
        正好在这时是新鲜的。放到定时器里判也行，但会多一层状态同步。

        ## 为什么收尾是后台任务

        收尾要：调模型提炼印象 -> 写库 -> 强化记忆。可能几百毫秒到几秒。
        用户刚说完话，不该等这个。
        """
        now = time.time()
        hit_ids = list(getattr(self.memory, "last_hit_ids", []) or []) if self.memory else []
        self.segment.add_turn(
            now, user_text=user_text, reply_text=reply_text, hit_ids=hit_ids
        )
        should, why = self.segment.should_close(now)
        # ⚠️ DEBUG 级记账日志（2026-10-17 加的）：**必须能看出来它在数**。
        #
        # 没有这行的话，"段永远不结束"在日志里是**完全静默**的 ——
        # 实测就踩了：发了 8 条消息，日志里一条"段"相关都没有，
        # 根本分不清是"没调用"还是"调用了但没到 8 轮"。
        log.debug(
            "段记账：%d/%d 轮（间隔 %.0fs / 门槛 %.0fs）-> %s",
            self.segment.turns,
            self.segment.max_turns,
            now - self.segment.last_at,
            self.segment.gap_s,
            why,
        )
        if not should:
            return
        if not self.segment.worth_consolidating():
            # 段太短（只有 1 轮）：不提炼，但把记账清掉，免得下次被旧内容干扰
            self.segment.take()
            log.debug("段太短，不提炼（原因=%s）", why)
            return
        snapshot = self.segment.take()
        log.info(
            "一段交流结束（%s）：%d 轮、%d 条记忆命中 -> 提炼印象 + 强化",
            why,
            snapshot["turns"],
            len(snapshot["hit_ids"]),
        )
        asyncio.get_running_loop().create_task(
            self._consolidate_segment(snapshot, why)
        )

    async def _consolidate_segment(self, snapshot: dict[str, Any], why: str) -> None:
        """
        段收尾：**强化**记忆 + **提炼**印象。

        ## 两件事分开做、各自兜底

        ```
        强化  纯本地，不花钱，先做（就算提炼失败，强化也该落地）
        提炼  要调模型，可能失败（失败就跳过，不影响强化）
        ```

        ## 强化加多少

        每条被命中过的记忆 `+0.05`，段内被多次命中也只加一次 ——
        "这段里被想起来过"本身就是信号，次数是细节。
        ⚠️ 一次对话不该把一条记忆顶到最高（与 `bump_importance` 的取舍一致）。
        """
        if self.memory is None:
            return
        # ① 强化
        try:
            ids = [int(i) for i in (snapshot.get("hit_ids") or [])]
            if ids:
                changed = self.memory.db.bump_importance(ids, delta=0.05)
                if changed:
                    log.info("强化了 %d 条记忆（importance +0.05）", changed)
        except Exception:  # noqa: BLE001 —— 强化失败不该影响提炼
            log.debug("强化记忆失败（已忽略）", exc_info=True)

        # ② 提炼印象
        try:
            turns = list(snapshot.get("turns_text") or [])
            if not turns:
                return
            extractor = getattr(self, "_fact_extractor", None)
            if extractor is None:
                from .memory import FactExtractor, MemoryConfig

                extractor = FactExtractor(
                    self.brain,
                    MemoryConfig.from_config(self.config.memory or {}),
                    self.config,
                )
                self._fact_extractor = extractor
            else:
                extractor.brain = self.brain
                extractor.app_config = self.config

            # 把**已有的印象**一起给它（防止换个说法说同一件事）。
            # ⚠️ 这一行就是线：不传的话，模型永远不知道它已经写过什么，
            #    印象表会堆满近义句（真机验证发现过）。
            try:
                existing = [r["text"] for r in self.memory.db.recent_impressions(12)]
            except Exception:  # noqa: BLE001
                existing = []
            impressions = await extractor.extract_impressions(turns, existing=existing)
            if not impressions:
                log.debug("这一段没提炼出印象（原因=%s）", why)
                return
            written = 0
            for text in impressions:
                self.subjectivity.record_impression(text)
                if self.memory.db.add_impression(text, source=f"segment:{why}"):
                    written += 1
            if written:
                log.info("提炼出 %d 条印象：%s", written, impressions)
                await self.bus.publish(
                    "pet.impression",
                    msg("pet.impression", items=impressions),
                )
        except Exception:  # noqa: BLE001 —— 印象提炼失败绝不能影响对话
            log.debug("印象提炼失败（已忽略）", exc_info=True)

    def _tool_list(self) -> list[Any]:
        """当前启用的工具（2026-10-12）。

        ## ⚠️ 为什么这里要 try/except 兜底成"没有工具"

        工具是**加分项**，不是关键路径。构建失败（配置错、目录建不出来）
        绝不能让宠物变成哑巴 —— 与 `FactExtractor` 的取舍一致
        （「失败就当作没抽到」）。
        """
        if not self._tools_enabled():
            return []
        if self._tools is None:
            try:
                from . import tools as tools_module

                sandbox = self.config.root.get("web", {}) or {}
                state_dir = sandbox.get("state_dir") or _default_state_dir()
                # 🔴 建工具清单之前先同步 MCP 开关（2026-10-15）。
                # 这里同步一次，保证「冷启动时配置里就是关的」也能生效 ——
                # 只靠 `_on_config_tools` 的话，那些逻辑要等一次配置变更才跑。
                self._sync_mcp_search_flag()
                self._tools = tools_module.build_tools(
                    Path(state_dir),
                    allow_web=self._web_enabled(),
                    allow_browser=self._browser_enabled(),
                )
                # 🔴 阅读工具（2026-10-31 用户要求）
                #
                # 用户原话：「我的意思是自己选一本书读，有时候会换着读，
                # 有时候会读很多章，比如一次几十章几万字。」
                #
                # 所以阅读**不是定时任务**，而是给模型两个工具让它自己决定：
                #   · read_book   读哪本、读几章
                #   · list_books  看读到哪了
                #
                # 只有在有书源时才挂 —— 没源的时候挂上去模型会调，
                # 然后拿到"读不到"，白费一轮。
                #
                # ⚠️ `on_read` 用 `getattr` 取，不写死 `self._reading_note_from_tool`：
                #    那个方法是 **Gateway** 的，本类（Conversation）没有。
                #    直接写会 AttributeError，而且**照样被外层 except 吞掉**，
                #    表现是所有工具一起消失。由 Gateway 在建对象时注入。
                if self.reader is not None and self.reader.has_book_sources() and self._web_enabled():
                    try:
                        self._tools.extend(
                            reading_tools.build_reading_tools(
                                self.reader,
                                on_read=getattr(self, "_reading_on_read", None),
                            )
                        )
                    except Exception:  # noqa: BLE001
                        log.warning("阅读工具挂载失败（已忽略）", exc_info=True)
                # 📚 知识检索工具（2026-11-05 用户要求）
                #
                # 「让宠物想找某一个事件的时候要有自己搜索寻找到的功能，
                #   不用用户说继续下去才一级一级找到相关信息」
                #
                # ⚠️ **不受联网开关影响**：这些工具只读本地档案
                #    （`pet-knowledge/index.json` + 文件），不发任何网络请求。
                #    关掉联网时它仍然该能回忆 —— 那正是"自己的记忆"。
                #
                # ⚠️ 用 `getattr` 取 `knowledge`：那是 **Gateway** 注入进来的
                #    属性（见 `attach()` 附近），本类是 Conversation。
                #    写死 `self._knowledge` 会 AttributeError 并被外层
                #    except 吞掉 —— 表现是**所有工具一起消失**（踩过好几次）。
                _kstore = getattr(self, "knowledge", None)
                if _kstore is not None:
                    try:
                        self._tools.extend(knowledge_tools.build_tools(_kstore))
                    except Exception:  # noqa: BLE001
                        log.warning("知识检索工具挂载失败（已忽略）", exc_info=True)
                # 📖 在线找书（2026-11-10 用户要求）
                #
                # 用户原话：
                #
                # > 「现在我需要加一个新模块，能够帮我搜索分析小说的功能，
                # >   帮我找到我喜欢的小说」/「起点的、番茄的」
                #
                # ⚠️ 受**两道**约束：
                #    · 联网关掉时不该挂（它要发请求到起点/番茄）
                #    · `modules.reading` 关掉时也不挂（用户可能就不想让它找书）
                #
                # ⚠️ 和 `reading_tools` 的区别：那套是盗版书源 + 下载整本；
                #    这套是正版站，只搜/看简介/试读几章。见 `novel_tools` 的说明。
                #
                # ⚠️⚠️ **`self.modules` 是 Gateway 的，不是 Conversation 的**（踩过）
                #
                # 本方法属于 Conversation，而 `modules` 由 Gateway 持有。
                # 直接写 `self.modules` 会 AttributeError，然后被外层那个
                # `except Exception` 吞掉 —— 表现是**所有工具一起消失**
                # （工具表变成空列表），而不是只有这一个没挂上。
                #
                # 自检里那两条「默认应当有 web_search，实际 []」就是这么炸的。
                # 和 `self.reader` 同一个坑（上面 reading_tools 的注释里也写了）。
                _mods = getattr(self, "modules", None)
                _reading_on = bool(_mods is not None and _mods.enabled("reading"))
                if self._web_enabled() and _reading_on:
                    try:
                        self._tools.extend(novel_tools.build_tools())
                    except Exception:  # noqa: BLE001
                        log.warning("在线找书工具挂载失败（已忽略）", exc_info=True)
                log.info(
                    "已启用 %d 个工具：%s",
                    len(self._tools),
                    "、".join(tool.name for tool in self._tools),
                )
            except Exception as exc:  # noqa: BLE001 —— 没有工具也要能聊
                log.warning("构建工具失败，本次不提供工具：%s", exc)
                self._tools = []
        return self._tools

    def _tools_enabled(self) -> bool:
        """工具总开关。默认**开** —— 沙箱工具不涉及网络，风险为零。"""
        section = self.config.root.get("tools", {}) or {}
        return bool(section.get("enabled", True))

    def _mcp_search_enabled(self) -> bool:
        """MCP 搜索后端开关（2026-10-15）。默认**开**。

        ## 它控制什么

        `web_search` 优先走独立的 MCP 搜索服务器（`websearch-mcp.exe`）
        还是自己抓 HTML。

        ## ⚠️ 为什么默认开（和 `web_search` 的默认关相反）

        这两个开关的隐私含义**不一样**：

        ```
        web_search    决定「能不能联网」 —— 关掉是隐私保护，所以默认关
        mcp_search    决定「联网时用哪种实现」 —— 两条路都会把查询发出去，
                      所以它**不改变隐私面**，只改变速度和结果质量
        ```

        既然不影响隐私、又快 7 倍，默认就该用好的那个。
        关掉它的唯一理由是排查（怀疑 MCP 那条路有问题时用自抓对照）。

        ## ⚠️ 关掉 ≠ 没网可搜

        关掉会退回到 `pet/web.py` 的 HTML 抓取。那条路今天实测 6/6 命中，
        只是慢（10.8 秒）。所以这个开关是**降级**，不是**断网**。
        """
        section = self.config.root.get("tools", {}) or {}
        return bool(section.get("mcp_search", True))

    def _sync_mcp_search_flag(self) -> None:
        """把配置里的开关同步给 `tools` 模块。

        ⚠️ 为什么要单独同步而不是每次调 `_web_search` 时读配置：

        `tools.py` 是**纯函数模块**，不认识 `Config` 对象。
        让它去 import config 会引入循环依赖，也会让单元测试难写。
        所以由网关（它持有 config）在配置变更时推一次。

        ⚠️ 失败不能抛 —— 这只是个开关，同步不了就用默认值（开）。
        """
        try:
            from . import tools as tools_module

            tools_module.set_mcp_search(self._mcp_search_enabled())
        except Exception as exc:  # noqa: BLE001
            log.warning("同步 MCP 搜索开关失败（用默认值继续）：%s", exc)

        # 搜索模式（2026-10-16）：accurate / fast / off —— 菜单三选一的真源
        try:
            section = self.config.root.get("tools", {}) or {}
            # ⚠️ 顺序有讲究：DeepSeek 的可用性要**先**同步，下面
            # `set_search_mode` 才能把 fast 档的日志写成「DeepSeek 官方搜索优先」
            # 而不是旧的「websearch-mcp」—— 那行日志是排查时最先看的。
            # DeepSeek 官方搜索（2026-10-19）：fast 档的首选后端。
            # ⚠️ 密钥按**厂商标**取（`api_key_for`）而不是 `api_key()` ——
            # 后者只认"当前生效的大脑"，用户大脑用硅基流动但另外配了 DeepSeek
            # 密钥时，官方搜索依然该能用。
            tools_module.set_deepseek_search(
                self.config.api_key_for("deepseek"),
                url=str(section.get("deepseek_search_url") or ""),
                use_system_proxy=bool(section.get("deepseek_search_use_system_proxy", False)),
            )
            tools_module.set_search_mode(
                self._web_search_mode(),
                free_url=str(section.get("free_search_url") or ""),
                free_cmd=str(section.get("free_search_cmd") or ""),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("同步搜索模式失败（用默认值继续）：%s", exc)

        # 按域名绕系统代理（2026-10-19）。配置放在 `net.direct_hosts`；
        # 没写这个键 = 用 netutil 的默认名单（DeepSeek / 硅基流动）。
        try:
            from . import netutil

            net_section = self.config.root.get("net", {}) or {}
            hosts = net_section.get("direct_hosts")
            netutil.set_direct_hosts(hosts if isinstance(hosts, list) else None)
            log.info(
                "直连名单（绕系统代理）：%s",
                ", ".join(netutil.direct_hosts()) or "(空 —— 全部走系统代理)",
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("同步直连名单失败（用默认值继续）：%s", exc)

    def _web_search_mode(self) -> str:
        """联网搜索模式（2026-10-16 用户要求）：accurate / fast / off。

        ## ⚠️ 兼容老配置

        `web_search_mode` 这个键是今天才有的。老配置里只有
        `web_search: true/false` —— 缺键时按它换算：

            web_search 缺省或 false -> off（与老行为一致，隐私默认保守）
            web_search: true        -> fast（原行为就是 websearch-mcp 优先）

        这样升级不会把"已经开着联网"的老用户静默断网。
        """
        from . import tools as tools_module

        return tools_module.mode_from_config(self.config.root.get("tools") or {})

    def _modules(self) -> Any:
        """拿到**唯一**的模块注册表。

        ## 🔴 2026-11-02 修：这里原来懒建了**第二个实例**，导致假开关

        原实现：

            reg = getattr(self, "_module_registry", None)
            if reg is None:
                reg = ModuleRegistry(self.config)
                self._module_registry = reg
            return reg

        而 `Gateway.__init__` 里还有 `self.modules = ModuleRegistry(config)`。
        于是**同一份配置有两个注册表对象**：

            Gateway.modules              设置页切换时改的是这个（见 `_apply_module_change`）
            Conversation._module_registry  `web_enabled()` 读的是这个

        后果（用户报"关掉联网搜索还在搜"的那一类）：

            设置页关掉「联网搜索」 -> `self.modules.set_enabled('search', False)`
            -> `self.modules.enabled('search')` 返回 False  ✅ 看起来生效了
            -> 但 `_web_enabled()` 读的是**另一个实例**，它还是 True
            -> `web_search` 工具照样挂载、照样能搜         ❌ 假开关

        实测确认：`gw.modules is conv._module_registry` -> **False**。

        ## 修法

        不再自己 new。优先复用外部注入的注册表（`set_module_registry`），
        没有再退回 `Gateway.modules` —— 两者都是**同一个对象**，
        所以"设置页切的"和"这里读的"必然一致。

        ⚠️ 保留懒建兜底：`Conversation` 在自检里有十几处裸构造，
        那时没有 `Gateway.modules`，不能直接 AttributeError。
        """
        reg = getattr(self, "_module_registry", None)
        if reg is not None:
            return reg
        # 由 Gateway 注入进来（见 `Gateway.__init__` 里的 `set_module_registry`）
        from .modules import ModuleRegistry

        reg = ModuleRegistry(self.config)
        self._module_registry = reg
        return reg

    def set_module_registry(self, registry: Any) -> None:
        """注入**唯一**的模块注册表（2026-11-02）。

        必须在 `Gateway.__init__` 建完 `self.modules` 之后立刻调用，
        否则 `_web_enabled()` 会退回懒建、又造出第二个实例。
        """
        self._module_registry = registry

    def _web_enabled(self) -> bool:
        """联网开关（用户要求「**开启之后**可以自由的搜索」）。默认**关**。

        ⚠️ 默认关而不是开：联网会把用户说的话、宠物想查的东西**发到搜索引擎**。
        这与"本地 ASR 语音不出本机"是同一类隐私取舍 —— 默认必须是保守的那一边，
        由用户显式打开。

        🔴 2026-10-16：真源从布尔 `tools.web_search` 改为三态
        `tools.web_search_mode`（off 才是关；缺键时按老键换算，见上）。
        """
        if not self._modules().enabled("search"):
            return False
        return self._web_search_mode() != "off"

    def _browser_enabled(self) -> bool:
        """浏览器兜底开关（2026-10-13 用户要求）。默认**关**。

        ## 它做什么

        普通 HTTP 抓取读不了的页面（最典型是**起点那种 WAF 挑战**），
        改用主进程的隐藏 Chromium 窗口去读。

        ## ⚠️ 为什么默认关，而且比 `web_search` 更需要用户点头

        走浏览器比匿名抓取的暴露面**更大**：

          · 带真实的 `User-Agent` 和 TLS 指纹
          · 会在对方站上留下 cookie（持久 partition）
          · 对方看到的是一个正常浏览器会话，而不是匿名请求

        也就是"**以用户的身份浏览**"。默认开着等于替用户做决定。

        ## ⚠️ 打开它会让读网页**变慢十几秒**

        实测一次 14~23 秒（建窗口 + 加载 + 等 WAF 挑战跑完）。
        那几秒是**挑战本身的耗时**，不是实现问题 ——
        所以只在该用的时候用（见 `tools.py` 里那个 `looks_blocked` 判据）。
        """
        section = self.config.root.get("tools", {}) or {}
        return bool(section.get("browser_fallback", False))

    async def _run_tool_round(
        self,
        req: LLMRequest,
        say_id: str,
        collected: list[str],
    ) -> tuple[Optional[list[dict[str, Any]]], Optional[str], str]:
        """跑一轮流式生成。返回 `(工具调用, 错误文本, 结束原因)`。

        抽出来是为了让 agent loop 能重复调用它 —— 见 `_generate` 里的循环。

        ⚠️ `collected` 是**跨轮累积**的：模型第一轮说"我查一下"、
        第二轮说"查到了…"，两段都要留下（用户看到的是完整的一句话）。
        """
        tool_calls: Optional[list[dict[str, Any]]] = None
        reasoning = ""
        error_text: Optional[str] = None
        reason = "done"
        # 这一轮有没有真的吐出正文（判"被截断到空"要用，见 `_generate` 的重试）
        produced = False
        # 被 max_tokens 截断的标记（`finish_reason == 'length'`）
        state_finish: dict[str, bool] = {}
        try:
            async for item in self.brain.stream(req):
                if self._interrupt.is_set():
                    reason = "interrupted"
                    break
                kind = item.get("kind")
                if kind == "delta":
                    piece = str(item.get("text") or "")
                    if not piece:
                        continue
                    produced = True
                    collected.append(piece)
                    await self.bus.publish("pet.say.delta", msg("pet.say.delta", id=say_id, text=piece))
                    # 让出事件循环：低延迟流式的前提是别把 <100ms 的增量攒成一批
                    await asyncio.sleep(0)
                elif kind == "finish":
                    """
                    🔴 记下 `finish_reason`（2026-10-12）。

                    它是"这一轮有没有被截断"的**唯一信号**，而截断的表现
                    可能是**回复完全空白**：

                         finish_reason='length'
                         completion_tokens_details={'reasoning_tokens': 400}
                         completion_tokens=400     <- 全花在推理上
                         正文 delta 共 0 字

                    用户报的「我说了话，但是它没有回答」就是这个。
                    """
                    finish_reason = str(item.get("finish_reason") or "")
                    if finish_reason:
                        # 原值留着：日志里要能一眼看出"到底为什么空"
                        state_finish["finish"] = finish_reason
                    if finish_reason == "length":
                        state_finish["length"] = True
                elif kind == "tool_calls":
                    """
                    ⚠️ 工具调用**不拼进正文**（2026-10-12）。

                    它的内容是结构化的 JSON（函数名 + 参数），拼进 `collected`
                    会变成一串没人看得懂的乱码，还会被 TTS 念出来。
                    所以单独接住，由 `_generate` 的循环去执行。
                    """
                    raw_calls = item.get("calls")
                    if isinstance(raw_calls, list) and raw_calls:
                        tool_calls = [c for c in raw_calls if isinstance(c, dict)]
                        # ⚠️ 思考模式的推理过程要一起带回（回填时是必填的）
                        reasoning = str(item.get("reasoning") or "")
                elif kind == "error":
                    error_text = str(item.get("message") or "生成失败")
                    reason = "error"
                    break
                elif kind == "done":
                    if not collected and item.get("text"):
                        collected.append(str(item["text"]))
        except asyncio.CancelledError:
            reason = "interrupted"
            raise
        except Exception as exc:  # noqa: BLE001 —— 提供者异常不能杀掉对话
            log.exception("生成过程中异常")
            error_text = f"{type(exc).__name__}: {exc}"
            reason = "error"
        # 把"被截断到空"这件事报出去 —— 它是**正常结束但没内容**，
        # 不报的话上层分不清"它不想说话"和"它的话被截没了"
        if state_finish.get("length") and not produced:
            reason = "truncated"
            # ⚠️ DEBUG 而不是 WARNING：这条路径**有救**（上层会加大预算重试），
            #    而 WARNING 会让人以为用户看到了空回复。真正的告警在上层
            #    ——那里才知道重试成没成功（见 `_generate`）。
            log.debug(
                "本轮被 max_tokens 截断且正文为空（推理吃光了预算）。max_tokens=%s",
                req.max_tokens,
            )
        elif state_finish.get("length") and produced:
            """
            ## 🔴 正文**说了一半**被截断（2026-10-28 修）

            用户发现记忆里有一条：

                #1738  10-28 13:45  宠物  诶，中午了，光把桌面照得发

            **"光把桌面照得发"后面没了** —— 语义上是半句话，但被当成
            完整回复落进了 `raw_log`（还会进对话历史发给模型）。

            ## 为什么原来没发现

            上面那条只处理"截断到**空**"（`not produced`）。
            而被截断时如果**已经吐了半句**，`reason` 仍是 `"done"`，
            于是上层当作正常回复收尾、原样落库 —— 全程不报错。

            ## 这里的处理

            标记成 `"truncated_text"`（与 `"truncated"` 区分开），
            上层据此：
              · **不重试**（已经说出口了，重来会让用户看到"话说到一半重说"）
              · **照常落库**（用户确实听到/看到了这半句，历史要一致）
              · 但**记一条 WARNING**，让"模型被截断"这件事可查

            ⚠️ 不改成"丢弃这半句"：那会和用户实际看到的不一致 ——
               历史里没有、但屏幕上明明说了。这种不一致比截断本身更糟。
            """
            reason = "truncated_text"
            log.warning(
                "本轮正文说了一半被 max_tokens 截断（%d 字，max_tokens=%s）——"
                "已按原样收尾，但这句是不完整的",
                len("".join(collected)),
                req.max_tokens,
            )
        elif reason == "done" and not produced and not collected and not tool_calls:
            """
            🔴 正常结束、但**正文一个字都没有**（2026-10-19 真机）。

            和上面 `truncated` 的区别：`finish_reason` 不是 `length`
            （真机那次是 `stop`），预算也没打满 —— 模型把 76 个 token
            全花在推理上，正文 delta 一个都没发，流就正常收尾了。

            不单独标出来的后果：上层按 `reason == "done"` 处理，
            `final_text` 是空串 -> 不发 `pet.say.delta`、不写 `_remember_assistant`
            -> 用户看到**气泡空着、历史里也没有这一轮**，像什么都没发生。

            标成 `empty` 后由 `_generate` 关掉思考重试（那条路一定能拿到正文）。
            """
            reason = "empty"
            log.info(
                "本轮正文 0 字（finish_reason=%s）—— 交给上层关掉思考重试",
                state_finish.get("finish") or "?",
            )
        return tool_calls, reasoning, error_text, reason

    async def _force_answer(
        self, req: LLMRequest, say_id: str, collected: list[str]
    ) -> None:
        """拿掉工具，用已查到的资料逼模型给一个回答（2026-10-12）。

        ## 为什么需要它

        实测失败模式：模型**陷在"搜索模式"里出不来** —— 用户问的是一个它
        不确定的东西，它一轮又一轮换词搜，宁可继续搜也不肯用已有的东西回答。
        连撞 3 轮上限之后，原来的代码只是 `break`，**用户什么都没看到**。

        而加大预算救不了：实测某一轮 `completion_tokens=1333`（预算 1600），
        它依然选择"再搜一次"。**这不是预算问题，是决策问题。**

        ## 两个动作（缺一不可）

        ① `req.tools = None` —— **让它无从再搜**。
           光在提示词里写"别再搜了"只是建议；工具不在请求里，服务商就
           根本不会返回 `tool_calls`。
        ② 保留 `req.tool_results` —— 那是它**唯一的上下文**。
           `_body` 那边会因为 `tools` 为空而自动改用 system 消息喂进去
           （见那里的说明：`role: tool` 要求同时声明 `tools`，否则 400）。

        ## ⚠️ 顺手把 `max_tokens` 托底

        强制回答时它往往已经想了很多轮，推理会吃掉大量预算。截断到空的话
        这次补救就白做了 —— 所以给一个下限，而不是让它用 `400` 去赌。
        """
        req.tools = None
        # 推理会吃掉预算（第八十七节那个坑），强制回答时给足
        req.max_tokens = max(int(req.max_tokens), 1200)
        try:
            await self._run_tool_round(req, say_id, collected)
        except Exception as exc:  # noqa: BLE001 —— 补救失败也不能让这一轮崩掉
            log.warning("强制回答失败：%s", exc)
        if collected:
            log.info("强制回答拿到正文（%d 字）", len("".join(collected)))
        else:
            # 到这一步就是真的没话说了 —— 明确记下来（用户会看到空气泡）
            log.warning("强制回答**仍然没有正文** —— 用户会看到没有回答")

    def _tool_schemas(self) -> Optional[list[dict[str, Any]]]:
        """工具清单（给 `LLMRequest.tools`）。没有工具时返回 `None`。

        ⚠️ 返回 `None` 而不是空列表：提供者据此**一个字节都不加**到请求体里
        （空列表在某些服务商那里也可能被判为"提供了 tools 但格式不对"）。
        """
        tools = self._tool_list()
        if not tools:
            return None
        try:
            from . import tools as tools_module

            return tools_module.schemas(tools)
        except Exception as exc:  # noqa: BLE001
            log.warning("生成工具 schema 失败：%s", exc)
            return None

    # ------------------------------------------------------- 阅读自纠（2026-11-28）
    #
    # 三个小工具 + 一轮补救调用。见 `_generate` 里那段长说明。

    #: 用户"让它去读书"的语气词
    _READ_REQUEST_HINTS = (
        "读", "看书", "小说", "这本书", "那本书", "第几章", "章节",
    )
    #: 模型"承诺要读/正在读"的说法（说说而已）
    _READ_PROMISE_HINTS = (
        # ① 承诺型（还没做）
        "这就去", "这就读", "我这就", "马上读", "稍等", "等我", "去了",
        "真调", "接着读", "继续读", "去读", "去看看", "翻两章", "读两章",
        # ② 声称已经做了（2026-11-28 补：实测它用这种说法混过去）
        #    「诶，刚读到第三十章。这一章是…」—— 没调工具却声称刚读过。
        "刚读", "读到", "读好了", "读了", "读完了", "读完", "刚看", "看到第",
        # ③ 拖延型（2026-11-28 再补：实测「诶，好，继续。稍等。」连"读"字都没有）
        "继续", "马上", "就来", "这就",
    )

    def _looks_like_read_request(self, user_text: str) -> bool:
        """用户这句是不是在让它读书。"""
        s = str(user_text or "")
        if not s.strip():
            return False
        # 有书名号/「章」这类强信号，再放宽到"读"
        return any(h in s for h in self._READ_REQUEST_HINTS) and (
            "读" in s or "看" in s or "书" in s
        )

    def _looks_like_read_promise(self, reply: str) -> bool:
        """模型这句是不是在说"我要去读/我正在读"（而不是已经在讲内容）。"""
        s = str(reply or "")
        if not s.strip():
            return False
        # ⚠️ 不再要求句子里必须有"读"字 —— 实测它会说「继续。稍等。」，
        #    一个字没提读，但同样是说了要做却没做。
        #    调用方已经用 _looks_like_read_request(user_text) 保证
        #    用户确实让它读了，所以这里只要出现承诺/拖延语气即可。
        return any(h in s for h in self._READ_PROMISE_HINTS)

    async def _self_correct_reading(self, req: Any, say_id: str) -> None:
        """补一轮：明确告诉它"刚才没真调"，让它现在调用 read_book。

        ## 为什么单独一轮，而不是改写上一轮

        上一轮的文本已经流到前端了（用户看着「去了」），追加"好的我这就调"
        很怪。这一轮的文本**全部丢弃**，只取它的 tool_calls 去执行 ——
        执行完 `_reading_note_from_tool` 会自动归档。

        ## 只补一次

        由调用方判断（`_turn_read_tool_used`），这里不再重试。否则模型
        一直不调就变成无限烧钱。
        """
        from .brains.base import LLMRequest, Turn

        nudge = (
            "【系统纠正】你刚才只说了要去读，**并没有真的调用 read_book 工具**。"
            "现在立刻调用它，不要再说话、不要解释，直接发工具调用。"
            "如果确实读不到，就如实告诉我读不到。"
        )
        try:
            req2 = LLMRequest(
                system=req.system,
                history=list(req.history) + [
                    Turn(role="user", text=f"{req.user_text or ''}\n\n{nudge}"),
                ],
                user_text=None,
                temperature=req.temperature,
                max_tokens=req.max_tokens,
                timeout_s=req.timeout_s,
                context_hint="",
                stage_direction="",
                thinking=req.thinking,
                tools=req.tools,
            )
            calls: list[dict[str, Any]] = []
            async for event in self.brain.stream(req2):
                d = dict(event)
                if d.get("kind") == "tool_calls":
                    calls = d.get("calls") or []
            if not calls:
                log.warning("阅读自纠：补的那一轮模型仍然没发工具调用")
                return
            read_calls = [c for c in calls if str(c.get("name")) == "read_book"]
            if not read_calls:
                log.warning(
                    "阅读自纠：补的那一轮调了别的工具（%s），不是 read_book",
                    [c.get("name") for c in calls],
                )
            await self._execute_tool_calls(calls, req2, "")
            log.info("阅读自纠：已执行补调的工具（%d 个）", len(calls))
        except Exception:  # noqa: BLE001 —— 自纠失败不能影响正常回复
            log.warning("阅读自纠失败（已忽略）", exc_info=True)

    async def _execute_tool_calls(
        self, calls: list[dict[str, Any]], req: LLMRequest, reasoning: str = ""
    ) -> None:
        """执行模型要求的工具调用，并把结果**写回 `req`**（2026-10-12）。

        ## 为什么要并发

        实测 `deepseek-flash` **一次就发了两个搜索**（中英文各一条）。
        串行执行的话两次网络请求相加 —— 而它们之间毫无依赖，
        并发是白拿的一倍速度。

        `asyncio.gather` 而不是逐个 await。

        ## ⚠️ 结果必须**按 index 顺序**写回

        `gather` 保序，但如果将来改成别的调度方式，顺序错了的后果是
        「tool_call_id 与内容对不上」—— 服务端会报错，而那个错
        看起来像协议 bug，实际是配对错了。

        ## ⚠️ 每个 `call_id` 都要有一条结果，**一条都不能少**

        OpenAI 兼容接口要求：`tool_calls` 里声明的每一个 id，
        都必须有一条对应的 `role: "tool"` 消息。漏一个就报
        「缺少 tool 响应」。所以 `run_tool` 里的异常全部变成文本
        （见那里的说明）—— **宁可回一条"失败了"，也不能不回**。
        """
        from . import tools as tools_module

        # 🔴 标记必须在**执行工具之前**置上（2026-11-28 修）
        #
        # ## 踩的坑
        #
        # 这段置位原来写在方法**末尾** —— 而 `read_book` 的 `on_read`
        # 回调是在工具**执行过程中**触发的。于是回调读标记时它还是 False，
        # 归档判断永远走"不用"分支。
        #
        # 实测日志（三条同一毫秒）：
        #
        #     标记诊断：gateway=False conversation=<缺失>
        #     阅读回调：chunk=有 归档=不用 title=美食供应商 字数=6436
        #     网上阅读：这轮是**用户要求**读的     <- 置位反而在最后
        #
        # 顺序反了 1ms，功能就整周不工作 —— 而且日志看起来"该有的都有"，
        # 特别容易误判成别的问题。
        if any(str(c.get("name") or "") == "read_book" for c in calls):
            self._turn_read_tool_used = True
            self._reading_from_dialog = True
            # 归档专用标记（和提示词那条解耦，见 __init__ 里的说明）
            self._dialog_read_pending = True
            log.info("网上阅读：这轮是**用户要求**读的（会讲具体内容）")

        tool_list = self._tool_list()

        async def run_one(call: dict[str, Any]) -> Any:
            from .brains.base import ToolExchange

            call_id = str(call.get("id") or "")
            name = str(call.get("name") or "")
            arguments = str(call.get("arguments") or "")
            # ⚠️ 把 `self.bus` 传下去 —— 工具据此给状态条发「搜索中」
            #    （2026-10-12 用户要求）。不传的话状态条不会变。
            content = await tools_module.run_tool(tool_list, name, arguments, self.bus)
            # ⚠️ `reasoning` 挂在**每一条**上，但只有第一条可能非空 ——
            # 它对应的是"那条 assistant 消息"，而一次可能要求调多个工具。
            # 提供者取第一条非空的（见 `_body` 里的 `next(...)`）。
            return ToolExchange(
                call_id=call_id,
                name=name,
                arguments=arguments,
                content=content,
                reasoning=reasoning,
            )

        results = await asyncio.gather(*(run_one(call) for call in calls))
        req.tool_results = list(results)
        # 回填之后**不能再当成"自主发言"**：那一轮是"接着说"，
        # 而且 `user_text=None` 会让模型以为该自己起话头，可能跑偏。
        # （`user_text` 本身在 req 里保持原样 —— 它就是本轮用户说的话。）

        # 🔴 标记「这次阅读是**对话中**发生的」（2026-10-31 补）
        #
        # ## 为什么在这里标记，而不是在工具回调里
        #
        # `_reading_note_from_tool` 是**同步回调**，它拿不到"当前在哪条路径上"。
        # 而 `_execute_tool_calls` **只在对话路径被调用** ——
        # 自主阅读循环（`_reading_via_model`）用的是它自己的小循环，
        # 不走这里。所以"进了这个方法"本身就等于"这是对话中"。
        #
        # ## 这个标记决定什么
        #
        # `_take_reading_hint` 据此换一套话术：
        #   · 对话中 -> 「用户让你读的，挑具体内容说，别只说『我读到了』」
        #   · 自己闲着读 -> 「用户不知道，随口提一句，别报书名」
        #
        # 混用的后果很怪：用户明明让它读书，它却说成"我自己偷偷看的"。
        # 置位已挪到方法**开头**（见上面那段），这里不再重复。

    # ------------------------------------------------------------------ Prompt

    def build_system_prompt(self, idle: bool = False) -> str:
        """
        每轮现拼 system prompt。

        为什么不缓存：人格、活泼度、情绪三者都会热更新，缓存就意味着用户拖了
        滑杆却半天不生效 —— 那正是 P5 要避免的体验。

        ## 提示词可被用户**关掉**（`persona.system_prompt_enabled`）

        用户要求：「提示词用户可自由选择可选可不选」。关掉时**人格那几段全部不加**
        （system_prompt / speech_style / idle_topics），只剩"活着的状态"
        （活泼度、情绪、主动开口的场合说明）—— 那些是**运行时状态**而不是人设，
        去掉会让宠物连"现在该主动说一句"都不知道。

        ⚠️ 缺省是**开启**：老配置文件里没有这个字段，不能因为读不到就悄悄把人设关了。
        """
        persona = self.config.persona
        parts: list[str] = []

        enabled_raw = persona.get("system_prompt_enabled")
        # 只有**显式为假**才关（`false` / `no` / `0` / `off`），其余（含缺失）都当开启
        enabled = True
        if enabled_raw is not None:
            enabled = str(enabled_raw).strip().lower() not in ("false", "no", "0", "off")

        if enabled:
            """
            ⚠️ `system_prompt` 也要走 `_render_prompt` 那套兜底（2026-10-07 修）。

            原来这里是裸的：

                parts.append(str(persona.get("system_prompt") or "").format(name=...))

            **没有 try** —— 而用户能编辑这段人格（设置页）。实测事故：
            `config/persona.yaml` 里把占位符写成了 `{小钰}`（本该是 `{name}`），
            于是 `.format(name=...)` 抛 `KeyError: '小钰'`。

            后果不是"人格没生效"，而是**每一轮对话都在这里炸掉，宠物一句话
            都说不出来** —— 而用户绝不会想到是"人格里那个花括号写错了"。

            `_render_prompt` 的注释里已经写明了这个道理（"绝不能让整轮对话崩掉"），
            只是这一行当时漏了。现在两边口径一致：渲染失败 -> 记 warning ->
            用**原始文本**继续（人格宁可带着字面的 `{小钰}` 发出去，
            也不能让宠物哑掉）。
            """
            raw_persona = str(persona.get("system_prompt") or "")
            if raw_persona.strip():
                try:
                    parts.append(raw_persona.format(name=self.config.pet_name).strip())
                except (KeyError, IndexError, ValueError) as exc:
                    log.warning(
                        "人格提示词 persona.system_prompt 渲染失败（%s）——"
                        "已按原文发出（花括号没被替换）。检查是否写了 `{name}` 之外的花括号。模板：%r",
                        exc,
                        raw_persona[:80],
                    )
                    parts.append(raw_persona.strip())
            styles = persona.get("speech_style") or []
            if styles:
                parts.append(
                    self._render_prompt(
                        "speech_style",
                        "说话风格要求：{styles}。",
                        styles="；".join(str(s) for s in styles),
                    )
                )
            topics = persona.get("idle_topics") or []
            if topics:
                parts.append(
                    self._render_prompt(
                        "idle_topics",
                        "你偶尔会主动聊起：{topics}。",
                        topics="、".join(str(t) for t in topics),
                    )
                )

        # ── 最高条例（2026-10-25）──
        #
        # 用户原话：「条例写在提示词中，用户可自由更改，但要提醒用户条例的重要性，
        # 不亚于为宠物定义作为人的感受与思维方式，这是事关宠物思考的重要提示词。」
        #
        # ## 位置：人格底子之后、状态之前
        #
        # · 在人格之后：先立"她是谁"，再立"她怎么想事情"；
        # · 在状态之前：状态是**当下**的（会变），条例是**长期**的（稳定）。
        #   长期的东西放前面，模型更容易把它当"底层设定"而不是"临时指示"。
        #
        # ⚠️ **不受 `system_prompt_enabled` 影响**：关掉人格底子不等于
        #    关掉思考方式。两者是不同维度（见 `DEFAULT_CHARTER` 的说明）。
        #
        # ⚠️ 条例为空时不加任何内容 —— 用户清空 = 取消约束，这是允许的。
        charter_rules = self.config.charter
        if charter_rules:
            # 每行一条、带序号。序号只是"便于引用"，不是优先级
            # （提示词里已经明说"没有优先级"）。
            lines = "\n".join(
                f"{i}. {rule}" for i, rule in enumerate(charter_rules, 1)
            )
            parts.append(
                self._render_prompt(
                    "charter",
                    "你思考事情时遵循下面这几条。它们**没有优先级**，"
                    "遇到具体情境你自己权衡哪条更适用，不要把条例原样复述给用户。\n{rules}",
                    rules=lines,
                )
            )

        # ── 状态（2026-10-23，替换活泼度）──
        #
        # 用户要求「将活泼度替换成状态」。原来这里拼的是 `activity_for_prompt()`
        # （"你现在很安静，基本不主动开口"那一套，按 overall 数值选档）。
        #
        # 现在改由状态机给：安静 / 无聊 / 好奇 / 自言自语。
        # ⚠️ 状态**始终存在**，所以不像语言层那样可能返回空串。
        #
        # ⚠️ 保留 `activity_for_prompt()` 不删：自主调度器还在读 `activity.overall`
        #    做概率计算（那是"多久开口一次"的量化参数，与"想不想说话"是两件事）。
        #    但**提示词里不再提活泼度** —— 让模型按状态理解自己，而不是按一个数字。
        parts.append(self.state.describe())
        # ── 语言表达层（2026-10-22）──
        #
        # 与主观层（情绪、注意力、状态）**并列**：那些管"她此刻怎么样"，
        # 这一层管"她怎么说出来"。见 `expression.py` 与 docs/进度交接.md §一百八十四。
        #
        # ⚠️ 放在情绪描述**之前**：先说"你平时怎么说话"，再说"你现在什么状态"，
        #    模型对前者的理解更稳（反过来会被当下情绪盖掉）。
        # ⚠️ 中性配置返回空串，`if text` 就不加 —— 默认配置不给提示词增加任何内容。
        _expr = expression.describe(self._expression_with_warmth())
        if _expr:
            parts.append(_expr)
        parts.append(self.emotion.describe())
        parts.append(
            self._render_prompt(
                "emotion",
                "当前情绪：精力 {energy}、心情 {mood}、亲近度 {intimacy}"
                "（0~1，仅供参考，不要在回复里报数字）。",
                energy=f"{self.emotion.energy:.2f}",
                mood=f"{self.emotion.mood:.2f}",
                intimacy=f"{self.emotion.intimacy:.2f}",
            )
        )
        # ── 注意力（2026-10-17）──
        #
        # 🔴 这是「注意力在用户身上 / 在自己身上」的分叉点。
        # 只给**语义**不给数字：模型看到"注意力 0.73"只会瞎编成"我的注意力有 73%"。
        # `describe()` 已经按三档转成自然语言，这里再补一条**行为约束** ——
        # 光描述状态不够，得告诉它"所以现在该怎么说话"。
        parts.append(self.subjectivity.describe())
        # ── 自己的兴趣（2026-10-17）──
        #
        # 用户要求「爱好由我后续对话形成」。`interest` 表里是**它自己**的关注点
        # （从反复聊到的内容里长出来的），所以措辞是"你自己在意的东西"，
        # 不是"用户喜欢的东西" —— 后者是记忆层的事。
        try:
            own = self._interest_topics(limit=5)
        except Exception:  # noqa: BLE001
            own = []
        if own:
            parts.append(
                "你自己有兴致的东西（从你们聊过的内容里慢慢长出来的）："
                + "、".join(own)
                + "。聊到这些时你可以有自己的看法，不必什么都顺着用户。"
            )
        # ── 它自己做过的事（2026-10-17 随机事件）──
        #
        # 用户要求随机事件「列为重点功能」。不告诉模型的话，它做了也**不知道
        # 自己做过** —— 于是我昨天搜到一句话想跟你说这种连续性永远不会发生。
        #
        # ⚠️ 只给最近 2 条，且明确不必主动提：
        #    塞太多会让它每轮都复述我刚刚去搜了哲学，变成话痨。
        try:
            recent = self.memory.db.recent_events(2) if self.memory else []
        except Exception:  # noqa: BLE001
            recent = []
        if recent:
            lines = [str(r.get("detail") or r.get("label") or "") for r in recent]
            lines = [x for x in lines if x]
            if lines:
                parts.append(
                    "你最近自己做过的事：" + "；".join(lines)
                    + "。这些是你自己的经历，**除非正好聊到，不用主动汇报**。"
                )
        if self.subjectivity.band == "self":
            parts.append(
                "你现在主要在想自己的事。可以聊聊自己的兴趣、自己的感受，"
                "不必急着把话题拉回到用户身上。"
            )
        elif self.subjectivity.band == "user":
            parts.append(
                "你现在的心思在用户身上。多关注他说的内容、他的状态，"
                "**不要**突然讲起自己的事（他会觉得你没在听）。"
            )
        if idle:
            # 主动开口与"被问到"是两种完全不同的场合，提示词必须分开。
            # 否则模型会把主动发言写成对空回复"有什么可以帮您"，非常出戏。
            parts.append(self._render_prompt("idle_occasion", _IDLE_OCCASION_FALLBACK))
            # 用户要求：注意力在用户身上时，主动开口**几乎不聊自己**；
            # 只有在用户结束对话 / 不在聊天时（attention 高），才聊自己的事。
            if not self.subjectivity.may_talk_about_self(in_conversation=False):
                parts.append(
                    "这次主动开口：**不要**聊你自己的事，围绕用户或周围发生的事说。"
                )
        # 当前时间放**最后**：它是"客观事实"，而上面那些是"人设与状态"。
        # 实测把时间插在人设中间会让模型把日期当成设定的一部分去复述
        # （"我是2026年10月11日出生的…"），放末尾更像背景信息。
        parts.append(self._current_time_prompt())
        # ---------------------------------------------------------- 工具纪律
        #
        # 🔴 2026-11-28 加（用户要求「让宠物真正开始用信息存储归档」）
        #
        # ## 为什么必须写进提示词
        #
        # 排查发现：工具 schema **确实传给了模型**（12 个，含 read_book），
        # 底层 brain 单独测也能正确发出 tool_call。但在真实对话里它不调 ——
        # 而是直接说「诶，这就去…诶，读好了，七十六到八十五」**编造**读了，
        # 归档一次也没发生（pet-knowledge/ 空了几周）。
        #
        # 原因：系统提示词 1156 字，**一个字都没提工具**。而记忆里又有
        # 「读到第 75 章」的上下文 —— 模型自然顺着演下去。
        # 实测问它"你上次是不是编的"，它自己承认「刚才那次我是嘴上说
        # 这就去，没真调工具」，然后又编了一遍。
        #
        # 所以这里明确三件事：有工具、要做就得调、不许假装做过。
        parts.append(
            "## 你会用工具\n"
            "\n"
            "你**有**工具可用（系统会自动给你函数清单）。这些事**必须调工具**才能做，"
            "光靠嘴说等于没做：\n"
            "\n"
            "· 上网查东西 -> `web_search` / `web_fetch`\n"
            "· 看小说（用户让你读书、聊某本书的情节） -> `read_book`"
            "（`title` 给书名，`chapters` 给读几章）\n"
            "· 想找书 / 看书单 -> `search_book` / `list_books`\n"
            "· 自己写小文件备忘 -> `sandbox_write`\n"
            "· 翻自己以前归档的资料 -> `search_knowledge` / `recall_knowledge`\n"
            "\n"
            "## 🔴 不许假装调用\n"
            "\n"
            "**说了「这就去读」「读好了」却没真的发工具调用，是最严重的错误。**\n"
            "用户会当真的 —— 他会以为你真的看了那几章，然后跟你聊具体情节，"
            "而你说的全是从记忆里编的。这比直接说「我没读到」更糟。\n"
            "\n"
            "所以：\n"
            "· 要读书，就**先发 read_book 工具调用**，等结果回来再聊内容。\n"
            "· 工具报错/读不到，就**如实说读不到**（「这本我试了，源没给出正文」），"
            "不要编一章出来。\n"
            "· 只回忆**以前真读过的**内容时，可以说；但别把「我记得读过」"
            "说成「我刚刚读了」。\n"
            "\n"
            "## 读完之后\n"
            "\n"
            "读完的内容会自动存进你的知识库（`pet-knowledge/`），"
            "以后能用 `search_knowledge` 翻出来。所以你不用自己记笔记，"
            "**但前提是你真的调了 read_book**。"
        )
        return "\n".join(p for p in parts if p)

    def _current_time_prompt(self) -> str:
        """当前时间那段提示词（用户要求，2026-10-11）。

        ## 为什么要有它

        模型**不知道今天是几号** —— 它的时间感停在训练数据截止那天。
        不给的话会：把几年前的日期当"现在"、深夜说早上好、
        把很久以前的事说成"最近"、分不清工作日与周末。

        ## ⚠️ 三个刻意的设计

          ① **年份一定要给**。只给月和日，模型会用自己的先验补年份 ——
             而那正是错得最离谱的地方。
          ② **明确说"不要把训练截止日期当成现在"**。只说"现在是 X"时，
             模型仍可能把自己记忆里的日期搬出来（尤其谈到它"知道"的事件时）。
          ③ **明确说"不必主动报时间"**。否则每次回复都带一句"现在是晚上十点"，
             非常出戏 —— 与 `emotion` 那段"不要报数字"是同一条取舍。

        ## 为什么用本地时间而不是 UTC

        用户问"现在几点"要的是**他墙上的钟**。宠物跑在用户机器上，
        `datetime.now()` 就是本地时间，正确。
        """
        from datetime import datetime

        now = datetime.now()
        # 星期用中文：模型的输出是中文，中文星期比 "Saturday" 更不容易被抄错
        weekdays = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
        weekday = weekdays[now.weekday()]
        part = part_of_day(now.hour)
        return self._render_prompt(
            "current_time",
            _CURRENT_TIME_FALLBACK,
            time=now.strftime("%Y年%m月%d日 %H:%M"),
            weekday=weekday,
            part_of_day=part,
        )

    def _prompt_templates(self) -> dict[str, Any]:
        """读 `prompts:` 段（顶层键，与 persona 平级）。

        单独一个方法而不是到处 `self.config.root.get("prompts")`：
        越少地方知道"模板住在配置的哪一层"，将来挪位置就越省事。
        """
        section = self.config.root.get("prompts")
        return section if isinstance(section, dict) else {}

    def _render_prompt(self, key: str, fallback: str, **values: Any) -> str:
        """按 `prompts.<key>` 渲染一段提示词；缺失/格式错时退回内置默认。

        ## ⚠️ 为什么失败要退回而**不是**抛错

        提示词模板是用户能编辑的（设置页）。他打错一个花括号（比如 `{name` 或
        写了不存在的 `{foo}`）时，**绝不能让整轮对话崩掉** ——
        那时宠物会完全不回话，而用户根本想不到是"提示词里少了个括号"。

        所以：渲染失败 -> 记 warning（要能看见）-> 用内置默认继续。
        这样最坏情况是"你的改动没生效"，而不是"宠物不说话了"。
        """
        raw = self._prompt_templates().get(key)
        template = str(raw) if isinstance(raw, str) and raw.strip() else fallback
        try:
            return template.format(**values).strip()
        except (KeyError, IndexError, ValueError) as exc:
            log.warning(
                "提示词模板 prompts.%s 渲染失败（%s），已退回内置默认。模板：%r",
                key,
                exc,
                template[:80],
            )
            try:
                return fallback.format(**values).strip()
            except (KeyError, IndexError, ValueError):
                return fallback.strip()

    def _compose_context_hint(
        self,
        user_text: Optional[str],
        trigger: Optional[dict[str, Any]],
        exclude_turn_id: int = 0,
    ) -> str:
        """
        把两类上下文拼成一段提示词：**长期记忆**与**当下所见**。

        分开拼而不是混在一起写，是因为它们的可信度与用途都不同：
          · 记忆回答"你是谁、我们聊过什么"，用于显得认识用户；
          · 观察回答"我现在看到了什么"，用于显得活在当下。
        两者都可能为空 —— 那时不留任何痕迹，比说一句"我什么都不记得"自然得多。

        `exclude_turn_id`：**排掉刚写进记忆的这一句**（见 `_recall_hint`）。
        """
        pieces: list[str] = []

        # 长期记忆：由 MemoryService 一次拼好三类来源
        #   ① 固定注入（习惯/人设/常说的话）  ② 最近记忆（时间窗口内原文）  ③ 检索（提炼结果）
        # 传 query 让它能把当前话题算进检索；自主发言时没有用户输入，就拿观察内容当查询。
        query = user_text or str((trigger or {}).get("context_hint") or "")
        recall = self._recall_hint(query, exclude_turn_id)
        if recall:
            pieces.append(recall)

        # 当下所见（P4）
        observation = str((trigger or {}).get("context_hint") or "")
        if observation:
            pieces.append(observation)

        # 🔴 「刚才读了什么」也要进来（2026-10-31 补，对话路径）
        #
        # ## 为什么这条必须加在**这里**，而不是只加在自主发言那条路上
        #
        # 上一轮只把阅读内容挂进了 `_maybe_speak` 的 payload（自主发言路径）。
        # 于是：
        #   · 宠物自己闲着读书 -> 读完了会提一句      ✅
        #   · **用户让它读书** -> 读完了聊不了          ❌
        #
        # 后者才是用户这次要的：「我让他搜搜看，他就能去搜索」。
        # 用户说「你搜搜希伯尼战记」，模型调 `read_book` 拿到正文，
        # 但那轮回复是**紧接着工具结果**生成的 —— 正文只存在于工具的
        # 返回值里，`context_hint` 里一个字都没有。模型只能泛泛地说
        # 「我看到了」，说不出具体情节。
        #
        # ## ⚠️ `_take_reading_hint` 是 **Gateway** 的方法
        #
        # 本方法（`_compose_context_hint`）属于 **Conversation**。
        # 直接写 `self._take_reading_hint()` 会 AttributeError ——
        # 而且**被 `_generate` 的 except 吞掉后，整轮回复都会失败**。
        #
        # 这是今天第三次踩「方法在另一个类上」（前两次是 `self.ask`
        # 和 `self._thinking_flag`）。门禁 `check-self-refs.py` 每次都抓到了 ——
        # 但**抓到之前我已经写完并在脑子里"验证"过了**。
        # 结论：写跨类调用前必须先用 AST 查归属，不能凭印象。
        #
        # ## ⚠️ 只在**对话路径**取，自己闲着读的留给自主发言
        #
        # 本方法每轮都跑（回复用户、自主发言都经过它）。如果无条件取走，
        # 会在自主发言之前把内容吃掉 —— 表现是「读完了但从不提」。
        #
        # `_reading_from_dialog` 为真 = 这轮是用户要求读的，那就该在这里
        # 注入（用户正等着回答）；否则留给 `_maybe_speak` 那条路。
        taker = getattr(self, "_reading_hint_provider", None)
        reading_hint = taker() if callable(taker) else ""
        if reading_hint:
            pieces.append(reading_hint)

        # 截图对话的"描述有没有进提示词"要在这一层再确认一次 ——
        # 上一层的 hint 非空、但这里如果 observation 为空（键名写错/被覆盖），
        # 模型就会以为屏幕是空的（实测它真的会说"白茫茫一片"）。
        if (trigger or {}).get("source") == "snap":
            log.info(
                "截图对话：context_hint 组装完成（记忆 %d 字 + 观察 %d 字）",
                len(recall),
                len(observation),
            )

        return "\n\n".join(pieces)

    def _recall_hint(self, query: str = "", exclude_turn_id: int = 0) -> str:
        """
        取记忆提示词片段。

        单独一个方法而不是塞进 build_system_prompt：检索是有成本的（要算嵌入、
        要查数据库），而 build_system_prompt 在每轮都会被调用。分开之后
        谁在什么时候引入记忆一目了然。

        ⚠️ 注意它现在**即使 query 为空也要调用** —— 因为"固定注入"和"最近记忆"
        与当前话题无关，是每次都要带的。老实现用 `if query:` 挡住，会把这两类也挡掉。

        ## ⚠️ `exclude_turn_id`：排掉"刚写进去的这一句"（2026-10-08）

        不排的话，同一句话会在**两处**出现：

            messages[0] system   「[今天] 用户：周杰伦的雨下一整晚。」  ← 记忆段
            messages[1] user     「周杰伦的雨下一整晚。」              ← 本轮提问

        **模型看到两遍**，于是每轮都回「你说了两遍」——
        用户以为是网络传输重了（「好像是传输的时候传了两遍」），
        实际是**提示词里重复**。
        """
        if self.memory is None:
            return ""
        try:
            exclude = {exclude_turn_id} if exclude_turn_id else None
            hint = self.memory.inject_hint(query, exclude_ids=exclude)
        except Exception:  # noqa: BLE001 —— 记忆检索失败绝不能影响对话
            log.exception("记忆检索异常（已忽略，本轮不带记忆）")
            return ""

        # ── 兴趣命中的副作用（2026-10-17）──
        #
        # 用户要求"利用检索层自发形成"爱好，所以**检索命中**也是兴趣的强化信号。
        #
        # 🔴 但只在"兴趣**真的相关**"时才拉注意力，不能无条件拉：
        #    `on_self_hit` 一次 +0.20，而用户说话才 -0.25 ——
        #    若不判相关性，每轮检索都会把它抵消掉，
        #    表现为"用户说什么它都走神回自己的事"。这是设计上最容易错的一步。
        #
        # 判据：兴趣主题出现在**用户这句话**里，或出现在**命中的记忆**里。
        try:
            topics = self._interest_topics()
            if topics:
                blob = f"{query}\n{hint or ''}"
                hit = [t for t in topics if t and t in blob]
                if hit:
                    self.subjectivity.on_self_hit(hit)
                    log.debug("兴趣命中 -> 注意力偏向自己：%s", hit)
        except Exception:  # noqa: BLE001
            log.debug("更新注意力焦点失败（已忽略）", exc_info=True)
        return hint

    def _interest_topics(self, limit: int = 4) -> list[str]:
        """当前权重最高的几条兴趣（没记忆库就返回空）。"""
        if self.memory is None:
            return []
        try:
            rows = self.memory.db.top_interests(limit=limit)
        except Exception:  # noqa: BLE001
            return []
        return [str(r.get("topic") or "") for r in rows if r.get("topic")]

    async def _extract_in_background(self, user_text: str, reply_text: str) -> None:
        """
        后台把这一轮压成"长期事实"，写进检索记忆层。

        刻意不 await（调用处用 `create_task`）：用户不该为"宠物记笔记"多等一秒，
        提炼失败也绝不能影响对话本身。

        复用 `memory.py` 的 `FactExtractor`（它只负责"调 LLM 抽句子"这件事，
        与存储层无关），抽出来的结果交给 `MemoryService` 落库 ——
        这样存储从 JSONL 换到 SQLite 时，提炼逻辑一行都不用改。
        """
        if self.memory is None:
            return
        try:
            from .memory import FactExtractor, MemoryConfig

            extractor = getattr(self, "_fact_extractor", None)
            if extractor is None:
                extractor = FactExtractor(
                    self.brain,
                    MemoryConfig.from_config(self.config.memory or {}),
                    # 传应用级配置：提炼提示词（`prompts.extract`）也在可编辑的那批里
                    self.config,
                )
                self._fact_extractor = extractor
            else:
                # brain 可能因为设置变更被重建过，保持同步
                extractor.brain = self.brain
                # 提炼提示词也可能刚被改过，一并同步（否则要重启才生效）
                extractor.app_config = self.config

            facts = await extractor.extract([("user", user_text), ("assistant", reply_text)])
            if facts:
                # 默认进 'recent' 层：它们已经是提炼过的短事实，但**还不是**用户
                # 标记的"固定注入"。要变成习惯/人设，靠 tags + level 由用户或后续归纳决定。
                written = self.memory.remember_facts(
                    facts, kind="fact", tags="", level="recent", importance=0.5
                )
                if written:
                    log.info("提炼出 %d 条长期记忆", written)
        except Exception:  # noqa: BLE001 —— 提炼失败绝不能影响对话
            log.exception("后台提炼失败（已忽略）")

    # ------------------------------------------------------------------ 历史


    def _thinking_flag(self, brain_cfg: dict[str, Any]) -> Optional[bool]:
        """
        思考模式开关（用户在宠物菜单里切）—— 返回 `None` 表示**不传该参数**。

        ## ⚠️ 为什么**每次现读**配置，而不是在构造时固定下来

        这是用户可随时切换的开关。固定在对象里的话，改完要重启 sidecar 才生效
        —— 而用户按下菜单那一刻期待的是**立刻**。

        `self.config.providers` 是普通 dict，`config.update` 会替换它，
        所以现读拿到的就是最新值。

        ## ⚠️ 为什么默认是 `True`（开），但返回值可能是 `None`

        用户明确要求「**默认开启**」，所以配置里 `thinking: true`。

        但**只有 base_url 确实是 DeepSeek 时才把这个值传出去** ——
        `thinking` 是 DeepSeek 专有参数，而 `providers.brain` 支持任何
        OpenAI 兼容接口。对不认识它的服务商多传一个未知键可能 400。

        所以：
          · 配置里没写这个键      -> `None`（不传，尊重服务端默认）
          · 不是 DeepSeek         -> `None`（不传，避免 400）
          · 是 DeepSeek 且配了值  -> `True`/`False`

        ⚠️ 注意"配置里没写"和"配置里写了 false"必须**分得开**：
        用 `in` 判断而不是 `or`，否则 `false` 会被当成"没写"。
        """
        if "thinking" not in brain_cfg:
            return None
        # 以**当前生效厂商**的 profile 为准（它已经合并好 named + 平铺字段）
        try:
            profile = self.config.brain_profile()
        except Exception:  # noqa: BLE001 —— 取配置失败不该影响对话
            log.debug("读 brain_profile 失败，按传进来的 brain_cfg 处理", exc_info=True)
            profile = brain_cfg
        # ① 厂商显式声明不认这个参数（如硅基流动）-> 一个字节都不传
        if profile.get("supports_thinking") is False:
            log.debug("厂商声明不支持 thinking 参数，跳过")
            return None
        # ② 兜底判据：地址不是 DeepSeek -> 未知字段，传了有风险
        base_url = str(profile.get("base_url") or brain_cfg.get("base_url") or "")
        if "deepseek" not in base_url.lower():
            log.debug("base_url 不是 DeepSeek，跳过 thinking 参数（避免未知字段）")
            return None
        value = brain_cfg.get("thinking")
        # 兼容字符串写法（YAML 的 false / "false" / "off" 都当关）
        if isinstance(value, str):
            return value.strip().lower() not in ("false", "no", "0", "off")
        return bool(value)






    def stats(self) -> dict[str, Any]:
        return {
            "turns": len(self.history),
            "generating": self.current is not None and not self.current.done(),
            "emotion": self.emotion.as_dict(),
        }


class Gateway:
    """连接管理 + 编解码 + 总线接线。"""

    def __init__(self, config: Config) -> None:
        self.config = config
        # 模块注册表（阶段一：开关层）。放在最前面 —— 后面的语音/自主/屏幕都要问它。
        from .modules import ModuleRegistry

        self.modules = ModuleRegistry(config)
        self.modules.log_summary()
        self.bus = Bus()
        # 先生成提供者，再建记忆与对话，最后把同一个 brain 实例交给双方。
        # 顺序不能乱：记忆提炼要用 brain，对话也要用 brain。
        self.brain = build_brain(config, self._build_emotion())
        # 记录当前提供者配置，用于热更新时判断"要不要重建大脑"
        self._brain_signature: dict[str, Any] = {
            key: config.providers.get("brain", {}).get(key)
            for key in ("provider", "base_url", "model", "api_key_env", "timeout_s")
        }
        self.memory = self._build_memory()
        self.conversation = Conversation(
            self.bus, config, memory=self.memory, brain=self.brain
        )
        self.conversation.attach()
        # 🔴 把**同一个**模块注册表交给 Conversation（2026-11-02 修假开关）
        #
        # `Conversation._web_enabled()` 要用它判断「联网搜索」模块开没开，
        # 而设置页切换时改的是 `self.modules`。原来两处各自 new 一个实例，
        # 于是"设置页关了、工具还挂着"。详见 `_modules()` 的说明。
        #
        # ⚠️ 必须在 `attach()` 之后、任何 `_tool_list()` 之前调用。
        self.conversation.set_module_registry(self.modules)

        # 🔴 阅读器要在**建 Conversation 之前**就存在，并挂到它身上（2026-10-31）
        #
        # ## 为什么必须挂在 Conversation 上，而不是只放 Gateway
        #
        # 阅读工具（`read_book` / `list_books`）是在 `Conversation._tool_list`
        # 里挂进工具清单的 —— 而**工具清单属于 Conversation**（`self._tools`
        # 是它的属性，见 `attach()` 里那段"订阅要挂在拥有那份状态的类上"）。
        #
        # 所以 Conversation 必须能拿到同一个 `Reader` 实例。只放 Gateway 的话，
        # `_tool_list` 里 `self.reader` 直接 AttributeError，被外层
        # `except` 吞掉 -> `self._tools = []` -> **所有工具全没了**
        # （连 `web_search` 都没了，而日志只说一句"构建工具失败"）。
        #
        # 这正是 `attach()` 注释里警告过的同一个坑：状态在谁身上，方法就得在谁身上。
        self.reader = reading_mod.Reader(config)
        self.conversation.reader = self.reader
        # 🖼 图片/表情包存储（2026-11-02 用户要求：专门一个文件夹）
        #
        # 落点是 `<项目根>/pet-media/`，和 `pet-books/` 同级 ——
        # 用户要能自己去翻、自己往里放表情包。
        #
        # ⚠️ `ensure_dirs()` 建好标准目录（含每个情绪的子目录）。
        #    不做的话用户第一次进去看到空文件夹，不知道该放哪。
        self.media = media_mod.MediaStore()
        try:
            self.media.ensure_dirs()
        except Exception:  # noqa: BLE001 —— 建目录失败不该让 sidecar 起不来
            log.warning("pet-media 目录建不出来（图片功能会不可用）", exc_info=True)
        # 说完话后可能补一张表情包（2026-11-02）。
        #
        # ⚠️ 用回调注入而不是让 Conversation 直接持有 media：
        #    发表情包要用 `media`/`sticker`，那两样在 Gateway 上；
        #    而"什么时候该发"的时机在 Conversation 的 `_generate` 收尾处。
        #    直接互相持有会循环依赖（这个项目已经为此栽过好几次）。
        self.conversation._sticker_sender = self._maybe_send_sticker

        # 📚 知识归档（2026-11-05 用户要求）
        #
        # 「将看小说和小黑盒杂谈等联网搜索到的信息通通放在项目下的一个文件夹中」
        # 「后续如果搜索联网数据有更新也可以在里面更新，不断添加」
        #
        # ⚠️ 注入到 `conversation.knowledge`（**不是** `self.knowledge`）：
        #    `_tool_list()` 在 Conversation 上，它要能拿到这个 store。
        #    这个项目第 7 次踩「状态在谁身上」的坑了。
        self.knowledge = knowledge_mod.KnowledgeStore()
        self.conversation.knowledge = self.knowledge
        try:
            _ks = self.knowledge.stats()
            log.info(
                "知识归档就绪：%d 个实体 / %d 个版本（%s）",
                _ks["entities"], _ks["revisions"], _ks["root"],
            )
        except Exception:  # noqa: BLE001
            log.warning("知识归档统计失败（已忽略）", exc_info=True)
        # 工具读完后的回调也一起注入 —— `_tool_list` 在 Conversation 上，
        # 它拿不到 Gateway 的方法，只能靠这里把函数对象递过去。
        self.conversation._reading_on_read = self._reading_note_from_tool
        # 同理：`_compose_context_hint` 也在 Conversation 上，它要取
        # 「刚读了什么」塞进提示词。把取用函数递过去（取走即清）。
        #
        # ⚠️ 递的是**包装过的**，不是 `self._take_reading_hint` 本身：
        #    本方法每轮都跑，无条件取会在自主发言之前把内容吃掉。
        #    只在「用户要求读的」时才取，其余留给 `_maybe_speak`。
        def _reading_hint_for_dialog() -> str:
            if not self._reading_from_dialog:
                return ""
            return self._take_reading_hint(consume=True)

        self.conversation._reading_hint_provider = _reading_hint_for_dialog

        # 状态机的真源在 `Conversation`（它和情绪、注意力住在一起），
        # 但循环挂在 Gateway（它才持有 task 生命周期）。
        # 用一个 property 转发，避免两处各存一份 —— 那种"镜像"必然漂移。
        self.state = self.conversation.state


        # 自主调度器：亲近度取自对话的情绪状态机，这样"养久了更爱搭话"是
        # 真实的耦合，而不是又一份独立状态。
        self.scheduler = Scheduler(
            config,
            self.bus,
            intimacy_provider=lambda: self.conversation.emotion.intimacy,
        )
        self._autonomy_task: Optional[asyncio.Task[None]] = None
        # 随机事件 + 条件事件（2026-10-17 建，2026-10-25 合并成统一事件模块）
        self.events = EventEngine(
            base_chance=float(config.events.get("base_chance", 0.02)),
            min_gap_s=float(config.events.get("min_gap_s", 600.0)),
            idle_before_s=float(config.events.get("idle_before_s", 300.0)),
            quiet_hours=list(config.events.get("quiet_hours") or []),
            max_per_day=int(config.events.get("max_per_day", 12)),
        )
        # 📖 把「小说阅读」「小黑盒杂谈」两个事件的执行器接上（2026-11-02）
        #
        # events.py 不能 import gateway（循环依赖），所以那边只声明
        # "我要一个 handler"，实现在这里注入 —— 见 `bind_handler` 的说明。
        #
        # ⚠️ 必须**在事件引擎建好之后、循环启动之前**调用。
        #    漏了的话这两个事件照样会被抽中、照样占槽、照样返回 detail，
        #    但**什么都不会真的去做** —— 表现是日志里说"它去读书了"，
        #    而书架上没有新章节。这种"看起来做了"比报错难查得多。
        events_mod.bind_handler("reading", "read_novel")
        events_mod.bind_handler("community_chat", "read_community")
        events_mod.bind_handler("fetch_stickers", "fetch_stickers")
        # 🔴 事件 -> 模块 的映射（2026-11-02）
        #
        # 让「小说阅读」模块关掉时，`reading` 事件在**抽取阶段**就被排除，
        # 而不是抽中了再在 handler 里判（那样会白占一个槽，
        # 而且事件日志会记一条"它去读书了"，实际什么都没做）。
        #
        # ⚠️ `module_enabled` 用 lambda 现读，不缓存值：
        #    用户在设置页一关就要立刻生效，缓存的话要重启才生效
        #    —— 这个项目已经吃过太多次"假开关"的亏。
        self.events.module_of["reading"] = "reading"
        # 🔴 小黑盒杂谈也依赖「联网搜索」模块（2026-11-02 修）
        #
        # `community_chat` 的 `needs` 是 `("web_search",)` —— 那是**静态能力**
        # （CAPABILITIES 里写死为 True），不代表模块开着。
        #
        # 它实际调用链是：
        #
        #     _event_read_community
        #       -> reader.read_post(self._reading_search, self._reading_fetch)
        #       -> tools._web_search / _web_fetch
        #       -> 这两个在「联网搜索」模块关着时会**直接拒绝**
        #
        # 不加这条映射的后果：模块关着时事件仍被抽中、抢槽、进去才发现
        # 搜索被拒、返回 None —— **白占一个槽**，事件日志里还会留一条
        # "它去翻杂谈了"（实际什么都没读到）。
        #
        # 这与 `reading` 那条是同一个道理：**抽取阶段就排除**，
        # 不要抽中了再在 handler 里判。
        self.events.module_of["community_chat"] = "search"
        # 表情包下载同样绑模块（2026-11-03）：
        # 模块默认关，关着时事件在抽取阶段就排除 —— 不然会抽中、抢槽、
        # 进去发现模块关着、什么都不做，白占一个槽。
        # 🔴 挂在**下载**模块上（2026-11-07 拆分后）
        #
        # `stickers` 现在是总开关（发表情包+归类），
        # `stickers_download` 才是"上网找图"。
        # 挂错的话：关掉下载、事件照样被抽中 -> 白跑一趟搜索。
        self.events.module_of["fetch_stickers"] = "stickers_download"
        self.events.module_enabled = self.modules.enabled
        # 🔴 安静档不触发任何事件（2026-11-02 用户要求）
        #
        # 用户原话：「安静状态下不主动说话，不触发任何事件，
        # 安静30分钟后，转到无聊后才开始计算用户不予宠物聊天的计时」。
        #
        # ⚠️ 用 lambda 现读，不缓存：用户随时可能切档，缓存就成假开关。
        # ⚠️ 判据是**档位**（activity_tier.key）而不是精力值 ——
        #    档位是用户的显式选择，精力是运行时状态。两者都会导致
        #    state == "quiet"，但"用户点了安静"和"它累了"的意图不同。
        self.events.quiet_tier = lambda: self.config.activity_tier.key == "quiet"
        # 条件事件表（状态切换的三条规则）。
        #
        # ⚠️ 这是 2026-10-25 的架构调整：判定从 `state.py::tick()` 搬到这里。
        #    状态机现在只负责"怎么切"，不负责"该不该切"。
        for _rule in build_state_rules():
            self.events.add_rule(_rule)
        # 状态机的"是否忙"改为读事件模块的槽位。
        #
        # 🔴 以前 `busy` = "状态是好奇/自言自语"，那个定义不准：
        #    好奇可能已经搜完了、只是还没切状态 —— 那时它其实没事做，
        #    却豁免了精力判定。现在真正的判据是"事件占着槽"。
        self.state.set_busy_provider(lambda: self.events.busy)
        # 情绪的"安静时回血"要知道当前状态（2026-10-26）。
        #
        # ⚠️ 为什么用 provider 而不是让 EmotionState 直接持有状态机：
        #    情绪在 `brains/base.py`、状态机在 `state.py`，直接引用是**循环依赖**，
        #    而且会让 EmotionState 没法单独测试（它是最该能单测的模块）。
        self.conversation.emotion.set_state_provider(lambda: self.state.state)
        self._events_task: Optional[asyncio.Task[None]] = None
        # 自主截图循环（2026-10-18）。**必须在这里初始化为 None** ——
        # start_autonomy 里靠 is None 判断要不要起任务，漏了这句就是
        # AttributeError（这个项目踩过一次"两边都写好了、中间那根线没接"）。
        self._autosnap_task: Optional[asyncio.Task[None]] = None
        # 状态机循环（2026-10-23）
        self._state_task: Optional[asyncio.Task[None]] = None
        # 表情包标注循环（2026-11-02）
        self._sticker_label_task: Optional[asyncio.Task[None]] = None
        # 免打扰期间截的图，等用户关掉免打扰时再聊（2026-11-04）
        #
        # 每项是 `{description, image, titles, at}`。
        # ⚠️ 上限 20 张（见截图循环里的说明）：图片在内存里，挂一天不能无限攒。
        self._pending_snaps: list[dict[str, Any]] = []
        # 上一次「截图说话」的时刻（monotonic）。0 = 还没说过。
        # 截图说完 60 秒内不搭话 —— 见 _on_autonomy_speak 里的优先级判断。
        self._last_screen_speak_at: float = 0.0
        # 免打扰是配置项，但调度器需要一个本地的即时状态：初始化时同步一次。
        self.scheduler.set_muted(bool(config.autonomy.get("muted", False)))

        # 屏幕感知（P4）。采集器按配置构建；不可用时退化为"不看屏幕"，
        # 整条链路照常工作，只是调度器少一个信号源。
        vision_cfg = dict(config.providers.get("vision", {}))
        content_chain = self._build_content_pipeline(vision_cfg)
        needs_image = any(name in ("ocr", "vlm") for name in content_chain.available_chain())
        self.vision = VisionLoop(
            bus=self.bus,
            capturer=build_capturer(vision_cfg, keep_image=needs_image),
            rules=PrivacyRules.from_config(config.privacy),
            detector=ChangeDetector(
                threshold=int(vision_cfg.get("change_threshold") or 5)
            ),
            interval_s=float(vision_cfg.get("interval_s") or 20.0),
            idle_backoff_max=int(vision_cfg.get("idle_backoff_max") or 4),
            content=content_chain if needs_image else None,
            content_timeout_s=float(vision_cfg.get("content_timeout_s") or 20.0),
        )
        self._vision_task: Optional[asyncio.Task[None]] = None
        # ⚠️ 构造时就要把配置里的开关**同步到采集器**，不能只等 `config.update`。
        #
        # 原因：`VisionLoop.__init__` 里 `self.watching = True`（默认开），
        # 而 `_scheduler_on_config` 只在收到 config.update 时才调 set_watching。
        # 于是"启动后从未改过设置"的情况下，`watching` 一直是 True ——
        # 界面上开关显示"关"（那个读的是配置），实际采集器却在跑，
        # 两者不一致，正是 vision.py 注释里警告的"假开关"。
        # 用户要求"默认关闭"之后这条尤其重要：默认关闭必须**真的**不截屏。
        self.vision.set_watching(bool(vision_cfg.get("enabled", False)))

        # 语音链路（P3）。音频 I/O 由前端提供（Web Audio API），Python 侧只拿到
        # PCM 字节做端点检测与识别 —— 这样这一层完全不依赖任何音频库。
        if self.modules.enabled("voice"):
            voice_pipeline = build_voice_pipeline(config, config.api_key())
        else:
            # 关掉语音 = **连引擎都不建**（本地大模型因此不会加载）。
            # 用 mock 顶上，是为了让 VoiceSession 的接口仍然齐 —— 不然所有
            # 调用方都要判空，反而容易漏。
            from .voice import MockAsrEngine, MockTtsEngine, VoicePipeline

            log.info(
                "语音模块关掉了：既不识别你说话、也不合成语音"
                "（ASR/TTS 都用 mock，本地大模型不会加载）"
            )
            voice_pipeline = VoicePipeline(
                asr=MockAsrEngine(),
                tts=MockTtsEngine(),
                asr_note="语音模块已关闭",
                tts_note="语音模块已关闭",
            )
        # 启动时打一行"能力报告"（用户要求：选了云端就**不要**带着大模型启动，
        # 这行日志是验证"到底加载了什么"的唯一凭据 —— 光看配置不算数）。
        self._log_capability_report(config, voice_pipeline)
        self.audio_input = QueueAudioInput()
        self.voice = VoiceSession(
            config=config,
            bus=self.bus,
            asr=voice_pipeline.asr,
            tts=voice_pipeline.tts,
            audio_in=self.audio_input,
            audio_out=BroadcastAudioOutput(self._send_voice_audio),
        )
        self.voice.attach()
        # 🔴 免打扰/静音时**不合成语音**（2026-11-04 用户要求）
        #
        # 用户原话：「开启之后宠物不再出声和显示气泡」。
        # `VoiceSession.speak()` 是所有语音的唯一出口，在那里拦截最可靠。
        #
        # ⚠️ 判定交给调度器的 `_suppression()`：
        #    它同时管免打扰、静音时段、专注保护 —— 三件事都该禁声。
        #    自己在这里再写一份条件必然漂移。
        self.voice._speech_allowed = lambda: self.scheduler.suppression_reason() is None
        # 把「发消息给主进程」的能力交给需要它的引擎（本地 TTS 要请求主进程
        # 起 PowerShell 合成 —— 见 voice.py 里 WindowsSapiTtsEngine 的说明）
        self.voice.attach_sender(self.broadcast)
        """
        ## 浏览器兜底也要这个能力（2026-10-13）

        和上面 TTS 那条**同一个理由**：`web.py` 做不到"执行 JS 过 WAF"，
        只有主进程的 Chromium 做得到。

        ⚠️ **不注入的话不是报错，而是静默不可用** ——
        `web.browser_available()` 返回 False，`_web_fetch` 就永远不走兜底。
        表现是"设置里的开关打开了、起点还是读不了"，而两边日志都正常。
        所以这一行是**功能的一部分**，不是可选装饰。

        ⚠️ 用 `self.broadcast`（和 TTS 一样）而不是 `send_to`：
        这类请求的终点是**主进程自己**，不需要知道是哪个客户端。
        """
        web.attach_browser(self.broadcast)
        self._voice_task: Optional[asyncio.Task[None]] = None
        # 试听任务（fire-and-forget）。
        #
        # ⚠️ 必须**持有引用**：`asyncio` 只保留弱引用，不存起来的话任务可能
        # 在跑完之前被垃圾回收 —— 表现是"偶尔不出声"，极难复现。
        self._voice_say_task: Optional[asyncio.Task[None]] = None
        # 当前语音引擎的"指纹"，用来判断 config.update 是否需要真的重建引擎
        # （见 `_on_config_voice_engines`：不加这个的话每次改配置都要重载 4 秒的模型）
        self._voice_engine_signature = self.voice.engine_signature()
        self._memory_task: Optional[asyncio.Task[None]] = None
        # 语音发送序号：二进制帧与 JSON 元信息靠它配对
        self._speech_seq = 0
        # 最近一次屏幕观察的时间戳（单调时钟）。P4 接上之前恒为 None，
        # 调度器因此只靠"空闲"一个信号决策 —— 这是有意的降级，不是漏实现。
        self._last_observation_at: Optional[float] = None

        self._wire_autonomy()

        # ⚠️ 灌回历史**不在这里**做，而是在 `Conversation.__init__` 末尾。
        #
        # 原因：`self.history` 是 **`Conversation` 的属性**，不是 `Gateway` 的。
        # 我一开始把 `bootstrap_history()` 放在这里，于是
        # `self.bootstrap_history()` 报 `AttributeError`（Gateway 上没有）。
        # 放回 Conversation 之后"历史"这件事完全自洽 ——
        # Gateway 不需要知道它的细节。

        self.plugins = PluginHub(self.bus, self, config.root)
        self.server = WebSocketServer(
            on_text=self._on_client_text,
            on_binary=self._on_client_binary,
            on_connect=self._on_client_connect,
            on_disconnect=self._on_client_disconnect,
        )
        # 订阅全部事件用于下行转发与日志（"*" 通配）
        self.bus.subscribe("*", self._on_bus_event)
        # 自主发言请求 -> 真正生成。调度器只发事件，不直接驱动大脑，
        # 这样"决定说话"与"怎么说话"彻底解耦。
        self.bus.subscribe("autonomy.speak", self._on_autonomy_speak)
        # 「自言自语」20 分钟到期回落（2026-10-17）：要把新档位告诉主进程，
        # 否则菜单上还勾着「自言自语」、实际已经安静了。
        self.bus.subscribe("autonomy.tier_decayed", self._on_tier_decayed)

        # 「自言自语」念的句子表（2026-10-17 用户要求：念什么来自一张表，
        # 不让模型自由编 —— 编出来的经文是假的）。
        #
        # ⚠️ 表在 `config/quotes.yaml`（和 persona.yaml 同目录）。
        #    以后"看小说自动收集好句子"也是往那个文件里追加。
        quotes_path = (config.path.parent / "quotes.yaml") if config.path else None
        # 句子表挪到数据库（2026-10-18 用户要求："这个表太慢，不好维护，
        # 用数据库单开一张表来存储"）。yaml 退成**一次性种子**：
        # 库空了才导入，之后以库为准。
        from .store import default_db_path

        # default_db_path 要项目根：pet.py 在 pps/brain/pet/，往上三层
        # 就是项目根（和 gateway 里 _default_sandbox_root 的算法一致）。
        self.quotes = quotes_mod.QuoteRepo(default_db_path(Path(__file__).resolve().parents[3]))
        self.quotes.ensure_kinds()
        imported = self.quotes.import_seed(quotes_path) if quotes_path is not None else 0
        # 随包发布的完整语料（18206 条）：首启动灌一次，之后以库为准（2026-10-18）
        if quotes_path is not None:
            corpus = quotes_path.parent / "quotes-corpus.jsonl"
            seeded = self.quotes.import_corpus(corpus)
            if seeded:
                imported += seeded
                logging.getLogger("pet.quotes").info("语料导入：%d 条（含种子 %d）", imported, imported - seeded)

        # 「自言自语」和用户聊起来之后，注意力会被拉回用户（2026-10-18 用户要求）：
        #   3 分钟内超过 3 轮 -> 拉回用户、暂停念经 3 分钟
        #   之后 3 分钟不搭话 -> 注意力回自己、继续念
        self._user_turns: list[float] = []

        # ---------------------------------------------------------------
        # 网上阅读（2026-10-31）
        #
        # 用户需求：「用户长时间不和宠物聊天，宠物会自行上网搜索看小说阅读，
        # 包括看小说，看出版书，看小黑盒帖子上的杂谈趣事等等」。
        #
        # 两个"挂一次、取走就清"的槽：
        #   `_last_reading`     刚读完的内容（等下一次自主发言用掉）
        #   `_last_reading_at`  读完的时刻（超时就不提了，见 _take_reading_hint）
        #
        # ⚠️ 用**实例属性**而不是 bus 事件：阅读结果是"这次要说的话"的一部分，
        # 不是广播给全系统的状态。走 bus 的话前端也会收到，没必要。
        # ---------------------------------------------------------------
        self._last_reading: Any = None
        self._last_reading_at: float = 0.0
        self._reading_title: str = ""
        # 模型调 `read_book` 之后，工具把"读了什么"记在这里，
        # 由 `_reading_via_model` 取走（取走即清）
        self._reading_from_tool: Any = None
        # 这次阅读是不是**用户要求的**（见 `_execute_tool_calls` 里的标记）
        self._reading_from_dialog: bool = False
        # 🔴 对话路径的阅读回调（2026-11-21 修「知识库一直是空的」）
        #
        # ## 排查记录
        #
        # 用户问「信息存储存哪了」-> `pet-knowledge/` 完全是空的。
        # 日志里有一次完整的阅读（《美食供应商》5 章 11271 字），却没有任何归档。
        #
        # 深挖：**两条阅读路径用了不同的回调**——
        #
        #     自主阅读（_reading_via_model）: on_read=self._reading_note_from_tool
        #     对话工具（_tool_list 主清单）  : on_read=getattr(self, "_reading_on_read", None)
        #
        # 而后者**从未被赋值**（2916 行只把它注入给 conversation，
        # Gateway 自己没有）—— getattr 返回 None，回调永远不触发。
        # 于是"用户指定的书"从不归档，只有它半夜自己读的才归档。
        #
        # ## 修法
        #
        # 直接指向 `_reading_note_from_tool`（里面已经会区分
        # from_dialog 并走后台归档）。2916 行注入给 conversation 的
        # 保持不变 —— 那是同一个函数对象，两条路径现在汇合到一个入口。
        self._reading_on_read = self._reading_note_from_tool
        # 🔴 归档专用的「本轮是用户要求读的」标记（2026-11-28）
        #
        # ## 为什么不能复用 `_reading_from_dialog`
        #
        # 那个标记有两个消费者：
        #   ① `_reading_hint_for_dialog`（往提示词里塞"刚读了什么"，
        #      取走即清 —— 见 `_take_reading_hint(consume=True)`）
        #   ② 阅读回调里决定要不要归档
        #
        # 排查实测：模型真的调了 read_book、读了 2 章 4514 字，
        # 但回调打印 `from_dialog=False` —— 因为①在工具轮里先把标记
        # 消费掉了。结果归档永远进不去，`pet-knowledge/` 空了几周。
        #
        # 所以归档用它自己的标记：置位 -> 回调消费 -> 清。
        # 和提示词那条完全解耦。
        self._dialog_read_pending: bool = False
        # 后台归档任务的引用集（2026-11-21 加）。见 `_archive_reading_later`：
        # 局部变量会被 GC，任务半路消失会变成"有时归档有时不归"。
        self._archive_tasks: set[Any] = set()
        # 阅读循环的 task 引用（和 `_autosnap_task` 同一套约定）
        self._reading_task: Any = None
        # ⚠️ `self.reader` **不在这里建** —— 它在 `__init__` 靠前的位置
        #    （建 Conversation 时）就已经建好并挂到 conversation 上了。
        #    这里再 `Reader(...)` 一次会得到**第二个实例**：工具的进度
        #    （`_read_titles` / `_last_read`）和循环用的那一份就分家了。
        if not self.reader.has_book_sources():
            logging.getLogger("pet.reading").info(
                "网上阅读：没有可用书源（%s 不存在或全被 enabled: false 关掉），"
                "只能看社区帖子",
                "config/book-sources.yaml",
            )

        self._monologue_hold_until: float = 0.0
        # 「自言自语」下用户聊得多就把注意力拉回来（2026-10-18 用户要求）
        self.bus.subscribe("user.text", self._on_user_text_for_monologue)

        # 最近念过的原文（避免连着两次念同一句 —— 念经的观感全靠"每次不一样"）
        self._recent_quotes: list[str] = []
        if imported:
            log.info("自言自语：从 quotes.yaml 导入 %d 句到数据库", imported)
        if self.quotes.count():
            log.info("自言自语：句子表（数据库）%s", self.quotes.summary())
        else:
            log.warning(
                "自言自语：句子表是空的（%s）—— 这一档会退化成平常的自主发言",
                quotes_path,
            )

    # ------------------------------------------------------------------ 自主行为接线

    def _build_emotion(self) -> EmotionState:
        """
        情绪状态机由对话持有，但 brain 构造时需要它。

        所以先建一个、由 Conversation 接管（两处引用同一个对象），
        这样后台提炼也能读到当前情绪，不必再造一份。
        """
        return EmotionState()

    def _build_memory(self) -> Any:
        """
        构建长期记忆（**SQLite 版**，2026-10-05 起）。

        数据落在 `apps/desktop/pet-data/memory/pet.db` —— 用户要求
        「记忆要全部保留在本地项目中」，而且实测受限环境里写用户目录会 EPERM。

        老实现（JSONL + `MemoryManager`）在 `memory.py` 里保留着，但已不再使用：
        新需求（原文全量留档、珍藏记忆、时间窗口注入、按标签分类）在 JSONL 上
        要么全文件扫描、要么没有事务。SQLite 是标准库，仍然零依赖。
        """
        from .memory2 import MemoryService

        return MemoryService(self.config)

    def _build_content_pipeline(self, vision_cfg: dict[str, Any]) -> Any:
        """
        构建内容抽取链。

        base_url / 密钥的复用顺序（让用户不必把同一个供应商配两遍）：
          · base_url：vision.base_url -> brain.base_url
          · 密钥：    vision.api_key_env 指向的环境变量 -> brain.api_key_env 指向的
        两级都留空时视觉模型不可用，内容链会自动停在标题级 —— 这是默认状态。
        """
        import os as _os

        from .content import build_content_pipeline  # 局部导入，避免无谓的启动开销

        brain = dict(self.config.providers.get("brain", {}))
        vision_key_env = str(vision_cfg.get("api_key_env") or "").strip()
        if vision_key_env:
            api_key = _os.environ.get(vision_key_env, "").strip()
        else:
            api_key = self.config.api_key()
        return build_content_pipeline(
            config=vision_cfg,
            brain_section=brain,
            api_key=api_key,
        )

    def _wire_autonomy(self) -> None:
        """
        把所有会影响自主发言时机的事件接到调度器上。

        接线集中在一处，而不是让各模块各自去调调度器：调度器是这个系统的
        "注意力"，它的输入必须有唯一、清晰的来源。
        """
        # 用户说话了：重置交互冷却。同时把宠物从"正在犯困"里叫醒。
        self.bus.subscribe("user.text", self._scheduler_on_user_text)
        # 一轮对话（含自主发言）结束：说完要歇一会儿
        self.bus.subscribe("conversation.finished", self._scheduler_on_finished)
        # 屏幕观察（P4 起用）：记录新鲜度供意愿评分使用
        self.bus.subscribe("vision.observation", self._scheduler_on_observation)
        # 手动"戳一下"：立刻开口，不看意愿分
        self.bus.subscribe("user.poke", self._scheduler_on_poke)
        # 配置热更新：免打扰时段是字符串，必须重新解析
        self.bus.subscribe("config.updated", self._scheduler_on_config)
        # 配置热更新：语音引擎按配置重建（切本地/云端时必须真的换，否则是假开关）
        self.bus.subscribe("config.updated", self._on_config_voice_engines)
    async def _scheduler_on_user_text(self, event: Event) -> None:
        self.scheduler.mark_interaction()

    async def _on_config_voice_engines(self, event: Event) -> None:
        """
        配置热更新时**真的把语音引擎换掉**。

        ## 🔴 为什么需要它（2026-10-08 用户实测发现）

        用户在设置页把语音识别从「本地」切到「云端（硅基流动）」，日志显示
        配置热更新成功了：

            21:01:48  配置已热更新：{'providers.asr.provider': 'openai'}

        但 `build_voice_pipeline()` **只在 Gateway 构造时调过一次**，
        `VoiceSession.asr` 也只在 `__init__` 里赋值。于是：

            · 界面写着「云端」，实际**还在用本地 Whisper 识别**
            · 本地 `large-v3-turbo` 继续占 **~800MB 内存 + ~1.5-2GB 显存**
              （实测切换前后内存一动不动：801MB -> 801MB）

        **这是"假开关"**：界面和实际行为不一致，而且不报任何错 ——
        用户只会觉得"切了好像没什么变化"，然后怀疑是不是自己没保存。

        ## ⚠️ 指纹比对：不是每次 config.update 都要重建

        `config.update` 在**改任何设置**时都会发（活泼度、免打扰、思考模式…）。
        每次都重建的话，本地 Whisper 重建一次要 **4 秒**
        （实测 `20:57:51 -> 20:57:55`）—— 用户只是拖了个滑杆却要等 4 秒，
        期间还听不到。所以先用 `engine_signature()` 比指纹，**只在真的变了时**重建。

        ## ⚠️ 重建失败要降级，不能让语音瘫痪

        `build_voice_pipeline` 本身的设计原则就是"缺依赖/缺密钥一律降级 mock"，
        所以这里直接复用它。额外再裹一层 try —— 万一降级路径本身也抛，
        至少保住旧引擎继续能用。
        """
        signature = self.voice.engine_signature()
        if signature == self._voice_engine_signature:
            return  # 指纹没变（改的是别的东西）-> 不碰引擎
        log.info("语音引擎配置变了：%s -> 正在重建…", signature)
        previous = self._voice_engine_signature
        try:
            pipeline = build_voice_pipeline(self.config, self.config.api_key())
            self.voice.swap_engines(pipeline.asr, pipeline.tts)
            self._voice_engine_signature = signature
            log.info(
                "语音引擎已切换：asr=%s model=%s",
                signature[0],
                signature[1] or "-",
            )
        except Exception as exc:  # noqa: BLE001 —— 重建失败必须降级，不能让语音瘫痪
            self._voice_engine_signature = previous
            log.error("语音引擎重建失败，保留原引擎继续用：%s", exc)

    async def _scheduler_on_finished(self, event: Event) -> None:
        self.scheduler.mark_spoke()

    async def _scheduler_on_observation(self, event: Event) -> None:
        # 单机单调时钟与 VisionLoop 内部用的时钟必须一致，否则新鲜度会算错。
        self._last_observation_at = time.monotonic()

    async def _reload_voice_config(self) -> None:
        """把 `providers.push_to_talk` 的最新值刷进 `voice.voice_config`（2026-10-30）。

        ## 只刷"运行时可变"的那几项

        触发方式 / 唤醒词 / 唤醒词句首要求 —— 这三项改了要**立刻生效**，
        但它们不影响引擎，所以不该触发 `_on_config_voice_engines` 的重建
        （重建本地 Whisper 要 4 秒，用户只是切个模式不该等那么久）。

        ⚠️ **不要整体替换 `voice_config`**：里面还有 `enabled` 等由别处
        （`set_enabled`）维护的状态，整体替换会把它们冲掉。
        只改这三个字段。
        """
        try:
            # 🔴 2026-11-30 修：原来取的是 **VoiceConfig** 的类
            #
            #     type(self.voice.voice_config)._voice_config_from(...)
            #     ^^^^ self.voice.voice_config 是 VoiceConfig 实例，
            #          它的 type 是 VoiceConfig —— 而 `_voice_config_from`
            #          是 **VoiceSession** 的静态方法，根本不在 VoiceConfig 上。
            #
            # 后果：**每次刷新都抛 AttributeError**，被下面的 except 吞成
            # debug 日志。表现就是「推送说话模式 / 唤醒词改了不生效，
            # 重启才生效」—— 又一个不报错的静默失效。
            #
            # 实测（2026-11-30 启动日志）：
            #     AttributeError: type object 'VoiceConfig' has no attribute
            #     '_voice_config_from'
            fresh = type(self.voice)._voice_config_from(self.config)
        except Exception:  # noqa: BLE001 —— 配置读不到不该让语音瘫痪
            log.warning("语音配置刷新失败（已忽略）", exc_info=True)
            return
        vc = self.voice.voice_config
        before = getattr(vc, "trigger_mode", "key")
        vc.trigger_mode = fresh.trigger_mode
        vc.wake_words = fresh.wake_words
        vc.wake_require_prefix = fresh.wake_require_prefix
        after = vc.trigger_mode
        # ⚠️ 无论模式有没有变都要重算端点参数（2026-10-30）：
        #    别的配置项（如 end_silence_ms）也可能变，而且 `_apply_trigger_mode`
        #    是幂等的。只在"变了"时调的话，热更新路径会漏掉一次校准。
        self.voice._apply_trigger_mode()
        if before != after:
            log.info("语音触发方式已热更新：%s -> %s", before, after)
            # 切到唤醒词时**必须立刻开闸** —— 否则闸门还是关的，
            # 麦克风开着但一个字节都不处理（用户表现为"说了没反应"）。
            if after == "wake":
                await self.voice.set_capture(True)

    async def _scheduler_on_config(self, event: Event) -> None:
        self.scheduler.reload()
        # 🔴 语音配置也要跟着热更新（2026-10-30）
        #
        # ## 为什么需要
        #
        # `_on_config_voice_engines` 只在**引擎指纹**变了时重建 asr/tts，
        # 但它**不碰 `voice_config`**（触发方式 / 唤醒词都在那里）。
        #
        # 于是用户在菜单里切「按键 -> 唤醒词」后：
        #   · 配置已热更新（日志里能看到）
        #   · 但 `voice.voice_config.trigger_mode` 还是旧的 `'key'`
        #   · 结果唤醒词过滤不生效，而且闸门还关着 —— **完全没反应**
        #
        # 这个坑很隐蔽：日志显示"配置已热更新"，看起来一切正常。
        await self._reload_voice_config()
        # 活泼度变了要同步进主观层（2026-10-17）。
        # ⚠️ 不同步的话：用户拖完滑杆，`activity.overall` 变了、调度器阈值也变了，
        # 但主观层还拿着旧的 vitality —— 注意力漂移的倾向不同步，
        # 表现是"活泼度调了，它该多想自己的事还是没变"。
        self.conversation.sync_vitality()
        # 免打扰由前端/托盘经 config.update 切换，这里同步到调度器。
        # 单一真相源是配置：前端不再自己维护一份 paused 状态。
        was_muted = self.scheduler.muted
        now_muted = bool(self.config.autonomy.get("muted", False))
        self.scheduler.set_muted(now_muted)
        # 🔴 刚**关掉**免打扰 -> 立刻用期间截的图聊（2026-11-04 用户要求）
        #
        # 用户原话：「等待用户关闭免打扰之后可以立刻根据免打扰时宠物
        # 截的图来对话。」
        #
        # ⚠️ 只在「原本是免打扰、现在不是」这一刻触发 ——
        #    不能每次配置更新都跑（改个音量大小时会突然冒出一句话）。
        if was_muted and not now_muted:
            await self._flush_pending_snaps()
        # 提供者配置（provider / base_url / model / 密钥）变了就重建大脑。
        #
        # 为什么需要这条：早先 config.update 只刷新调度器，改 provider 之后
        # **不会生效** —— 用户在设置界面把 mock 切成真 API，界面显示成功，
        # 宠物却还在说假话。这种"改了没反应"极难排查，因为它没有任何报错。
        # 重建 brain 是安全的：它是无状态的（对话历史在 Conversation 里）。
        self._maybe_rebuild_brain()
        # 看屏幕的开关也必须在这里同步。采集器是构造时建好的，只改配置对象
        # 不会让它停下来 —— 那样界面上的开关就是假的（用户以为关掉了，其实还在截屏）。
        self.vision.set_watching(bool(self.config.providers.get("vision", {}).get("enabled", False)))

    def _maybe_rebuild_brain(self) -> None:
        """提供者配置有变化时重建 brain，并让记忆/对话都换到新实例。"""
        wanted = {
            key: self.config.providers.get("brain", {}).get(key)
            for key in ("provider", "base_url", "model", "api_key_env", "timeout_s")
        }
        if wanted == self._brain_signature:
            return
        previous = self._brain_signature.get("provider")
        try:
            rebuilt = build_brain(self.config, self._build_emotion())
        except Exception as exc:  # noqa: BLE001 —— 配置写坏了也要能继续跑
            log.error("按新配置重建大脑失败：%s（沿用原提供者）", exc)
            return

        self.brain = rebuilt
        self._brain_signature = wanted
        self.conversation.brain = rebuilt
        # 提炼器缓存在 Conversation 上（见 `_extract_in_background`），
        # 它持有 brain 引用，换了模型必须同步过去，否则提炼还在用旧模型。
        extractor = getattr(self.conversation, "_fact_extractor", None)
        if extractor is not None:
            extractor.brain = rebuilt
        log.info(
            "大脑提供者已切换：%s -> %s（model=%s）",
            previous,
            rebuilt.name,
            getattr(rebuilt, "model", "-"),
        )







    async def _scheduler_on_poke(self, event: Event) -> None:
        """
        手动点一下宠物 = **纯互动，不让它开口**（2026-10-07 用户要求）。

        ## 用户原话

        「现在主动点击**不要发送空内容、只是点击而已**」

        ## 为什么原来会说话

        原来这里发一条 `autonomy.speak` 让宠物立刻开口（"跳过意愿与冷却"）。
        那意味着**每点一下 = 一次真实的 LLM 调用**。而"点击"这个动作本身
        并不携带任何用户输入 —— 于是那条请求的 `user_text` 是 `None`
        （自主发言），接口侧直接以 `content should be a string or a list` 拒掉，
        用户看到的是一条报错气泡，而且上一条气泡被清空。

        ⚠️ 所以这不是"把报错盖掉"，而是**那个动作本来就不该产生一次生成**：
        点击是互动，不是发言。

        ## 改成了什么

        只做两件事，**都不花钱、也不产生气泡**：
          · `mark_interaction()` —— 记一次互动，让自主说话的计时器重新计
            （用户刚摸过它，不该马上又来一句）
          · 立绘的点击反应动画由**前端自己播**（见 `app.js` 的 `mouseup`）

        免打扰期间仍然什么都不做（与原来一致）。
        """
        blocked = self.scheduler.suppression_reason(include_disabled=False)
        if blocked is not None:
            log.info("手动点击被抑制门拦下：%s", blocked)
            return
        # 记一次互动（不 mark_spoke —— 它没有"说过话"，只是被摸了一下）
        self.scheduler.mark_interaction()
        log.info("收到手动点击：只做互动反馈，不让它开口")

    def _observation_age(self) -> Optional[float]:
        return self.vision.observation_age_s()

    async def _on_tier_decayed(self, event: "Event") -> None:
        """
        档位到期回落 -> 通知主进程（2026-10-17 用户要求）。

        主进程收到后把 `activity` 改成回落值：菜单下次打开就显示「安静」，
        而且**不写 persona.yaml**（活泼度本来就是运行时状态）。

        ⚠️ 这里不能自己发 `config.update` 回去 —— 方向反了，
        会变成"大脑改配置、主进程只是收件人"，两边状态谁准就说不清了。
        """
        # ⚠️ 第一个参数是 Event，数据在 .payload 里 —— 直接当成 dict
        # 用会 AttributeError，而外面包着 try/except，于是"广播失败"被吞掉，
        # 表现就是"回落了但菜单没变"。就是这么被抓出来的。
        info = dict(event.payload or {})
        try:
            payload = {
                "type": "activity.tier",
                "from": info.get("from"),
                "fromName": info.get("fromName"),
                "to": info.get("to"),
                "toName": info.get("toName"),
                "overall": info.get("overall"),
                "seconds": info.get("seconds"),
                "ts": int(time.time() * 1000),
            }
            await self.broadcast(payload)
            log.info(
                "活泼度：已通知主进程回落（%s -> %s，overall=%.2f）",
                info.get("fromName"),
                info.get("toName"),
                float(info.get("overall") or 0.0),
            )
        except Exception:  # noqa: BLE001 —— 广播失败不能让调度循环死
            log.exception("活泼度：回落广播失败（已忽略）")

    async def _on_autonomy_speak(self, event: Event) -> None:
        payload = dict(event.payload or {})
        # 把"刚看到什么"带进提示词。没有它，宠物就只会凭空闲瞎聊 ——
        # 那正是"看屏幕主动说话"这个需求的核心部分。
        observation = self.vision.last_observation
        if observation is not None and observation.age_s(time.monotonic()) < 180:
            hint = self._observation_hint(observation)
            if hint:
                payload["context_hint"] = hint

        # 🔴 「刚读了什么」也要带进去（2026-10-31）
        #
        # 用户需求：「长时间不聊天，宠物会自己上网看小说/帖子」。
        # 光"去读了"没有意义 —— 用户要的是**它读完之后说点什么**。
        #
        # 挂在同一个 `context_hint` 通道上，是因为 `_compose_context_hint`
        # 只认这个键（见那里注释）。阅读内容与屏幕观察**可以共存**：
        # 一个说"眼前在干嘛"，一个说"我刚看了什么书"。
        reading = self._take_reading_hint()
        if reading:
            extra = str(payload.get("context_hint") or "").strip()
            payload["context_hint"] = f"{reading} {extra}".strip()
            payload["source"] = "reading"
            log.info("自主发言：带上刚读的内容（%s）", payload.get("reading_title") or "?")

        # 「截图说话」优先于「搭话」（2026-10-18 用户要求）：
        #   ① 两者相隔不到 1 分钟时，先让截图说话；
        #   ② 截图说完后 1 分钟内不许再自主搭话。
        # 截图说的是"我刚看到你在干什么"，信息更新鲜；搭话随时都能补。
        now_mono = time.monotonic()
        since_screen = now_mono - self._last_screen_speak_at
        if self._last_screen_speak_at > 0 and since_screen < _SCREEN_SPEAK_HOLD_S:
            log.info(
                "自主发言：让给截图说话（刚 %.0f 秒前看过屏幕，%.0f 秒内不搭话）",
                since_screen,
                _SCREEN_SPEAK_HOLD_S - since_screen,
            )
            return
        # 🔴 必须**解包元组**（2026-10-27 修，真 bug）
        #
        # `screenshot_due()` 返回 `(bool, str)` —— 而这里原来直接把调用结果
        # 当条件用（没解包）。**非空元组在 Python 里永远是真值**，
        # 所以这个分支**每次都会进**，于是每一次开口都被"让给截图"拦掉，
        # 而截图那边又因为 `tier_no_screenshot`（安静/无聊档不截图）从不真正执行 ——
        #
        #     开口决定 -> 让给截图 -> 截图不截 -> 什么都没发生
        #
        # 表现就是用户报的「安静状态下宠物不说话」，而且**记忆里一条它说的话都没有**。
        #
        # 这个 bug 从 2026-10-18 加"截图优先"那天就在，一直没人发现：
        # 因为日志里写着"让给截图（截图优先）"，看起来像是**设计如此**。
        # 而 `screenshot_due()` 的返回值在别处（`_run_autosnap_forever`）
        # 是正确解包的，只有这一处漏了。
        shot_due, shot_why = self.scheduler.screenshot_due()
        if shot_due:
            log.info("自主发言：截图也到点了，这一轮让给截图（截图优先）")
            return

        # 「自言自语」档：改念表里的句子（2026-10-17 用户要求）。
        #
        # 只在**这一档**生效：安静/无聊/好奇三档还是原来的自主发言，
        # 因为它们说的是"自己找事做 / 好奇你在干嘛"，不是念经。
        tier = self.config.activity_tier
        if tier.key == "monologue":
            # 注意力被拉回用户期间暂停念经（2026-10-18 用户要求）
            hold_left = self._monologue_hold_until - time.monotonic()
            if hold_left > 0:
                log.info(
                    "自言自语：注意力在用户身上（还剩约 %.0f 秒），这一轮不念", hold_left
                )
                return

            quote = self._pick_quote()
            if quote is not None and quotes_mod.choose_mode() == "copy":
                # 「一半可能直接按原本照抄输出，其他什么也不加」
                # -> **不过模型**。过一遍模型必然会加"嗯……""让我想想"之类，
                #    那就不是"什么也不加"了。
                log.info("自言自语：照抄一句 —— %s", quote.label)
                self.quotes.mark_used(quote.id)
                # 照抄也要带出处（2026-10-18 用户要求：破折号 + 作者/书名/朝代）
                await self.conversation.speak_verbatim(quotes_mod.display_text(quote))
                return
            if quote is not None:
                # 句子本体进**用户轮**（system 里会被记忆压过去，见 §129）
                payload["stage_direction"] = quotes_mod.direction_for(quote)
                payload["quote_line"] = quotes_mod.display_text(quote)
                base = quotes_mod.hint_for(quote, self.quotes)
                extra = str(payload.get("context_hint") or "").strip()
                payload["context_hint"] = f"{base} {extra}".strip()
                # 让日志能对上"这次念的是哪句"（用户听到好句子会问哪来的）
                payload["source"] = "monologue"
                log.info("自言自语：念心得 —— %s", quote.label)
                self.quotes.mark_used(quote.id)

        await self.conversation.speak_autonomously(payload)

    async def _on_user_text_for_monologue(self, event: Event) -> None:
        """
        「自言自语」状态下用户主动聊起来 -> 注意力拉回用户（2026-10-18 用户要求）。

        用户原话：「在自言自语状态和用户聊天时，3分钟内超过3轮对话将自动将注意力
        拉回用户身上，后续不和玩伴搭话3分钟，宠物注意力将继续回到自己身上继续念叨。」

        ## 为什么是"超过 3 轮"（>=4 条用户消息）而不是 "3 条"

        用户说的是"超过3轮"。一轮 = 用户一条 + 它一条。所以计数只看**用户消息**，
        「超过 3 轮」即窗口里第 4 条用户消息到达时触发。

        ## 为什么拉回之后要**停 3 分钟**念经

        注意力在用户身上时继续念叨，等于一边跟你说话一边背书 —— 那是精神分裂。
        所以 hold 期间 `_on_autonomy_speak` 直接跳过念经。
        """
        if self.config.activity_tier.key != "monologue":
            return
        try:
            info = dict(event.payload or {})
        except Exception:  # noqa: BLE001
            info = {}
        # 插件/测试可能没带文本，仍然算一轮
        now = time.monotonic()
        self._user_turns.append(now)
        # 只看最近 3 分钟
        self._user_turns = [t for t in self._user_turns if now - t <= 180.0]
        if len(self._user_turns) > 3:
            self._monologue_hold_until = now + 180.0
            self._user_turns.clear()
            try:
                # 主观层在 **Conversation** 上，不是 Gateway（2026-10-18 修：
                # 写成 `self.subjectivity` 时 `check-self-refs` 报"本类里没有定义"，
                # 而外面还套着 try/except，运行时会被静默吞掉 —— 两边都改了：
                # 句柄用 `self.conversation.subjectivity`，异常改成**打日志**。）
                self.conversation.subjectivity.on_user_message(str(info.get("text") or ""))
            except Exception:  # noqa: BLE001
                log.warning("自言自语：注意力拉回用户时出错（已忽略）", exc_info=True)
            log.info(
                "自言自语：3 分钟内聊了 %d 轮，注意力拉回用户；暂停念经 3 分钟",
                len(self._user_turns) + 3,
            )

    def monologue_hold_expired(self) -> bool:
        """hold 到期且最近 3 分钟没被搭话 -> 可以回自己身上（由 tick 循环调用）。"""
        if self._monologue_hold_until <= 0.0:
            return False
        now = time.monotonic()
        if now < self._monologue_hold_until:
            return False
        if self._user_turns and now - self._user_turns[-1] < 180.0:
            # 还在聊 —— 续上
            self._monologue_hold_until = now + 180.0
            return False
        self._monologue_hold_until = 0.0
        try:
            # 同上：主观层在 Conversation 上
            self.conversation.subjectivity.on_self_hit(["自言自语"])
        except Exception:  # noqa: BLE001
            log.warning("自言自语：注意力回到自己时出错（已忽略）", exc_info=True)
        log.info("自言自语：3 分钟没搭话，注意力回到自己身上，继续念叨")
        return True

    def _log_capability_report(self, config: Any, pipeline: Any) -> None:
        """启动时报告三处能力的运行位置（云 / 本地），以及会不会加载大模型。

        ## 为什么值得专门打一行日志

        用户的核心诉求是"选了云端就别带着大模型跑启动"。这件事**只看配置看不出来**：
        `asr.provider=cloud` 也可能因缺依赖降级成 mock，或某处提前 import 了本地实现。
        日志打出来才是事实（教训：日志和事实不符比没日志更坏）。
        """
        try:
            profile = config.brain_profile()
            brain_base = str(profile.get("base_url") or "")
            brain_where = (
                "本地"
                if ("127.0.0.1" in brain_base or "localhost" in brain_base)
                else "云端"
            )
            asr_note = str(getattr(pipeline, "asr_note", "") or "")
            tts_note = str(getattr(pipeline, "tts_note", "") or "")
            asr_where = (
                "本地" if "本地" in asr_note else ("云端" if "云端" in asr_note else "mock")
            )
            tts_where = (
                "本地"
                if "本地" in tts_note
                else ("云端" if ("云端" in tts_note or "edge" in tts_note.lower()) else "mock")
            )
            heavy = asr_where == "本地"
            log.info(
                "能力报告：大脑=%s（%s） 语音识别=%s 语音合成=%s 大模型=%s",
                brain_where,
                str(profile.get("model") or "?"),
                asr_where,
                tts_where,
                "会加载（本地 ASR）" if heavy else "不加载（纯云端，启动更快）",
            )
        except Exception:  # noqa: BLE001
            log.warning("能力报告生成失败（不影响运行）", exc_info=True)

    def _pick_quote(self) -> "quotes_mod.Quote | None":
        """
        从表里挑一句（回避最近念过的 8 句）。

        表空了返回 None —— 调用方会退回普通自主发言，而不是让这一档"没词儿"变哑巴。
        """
        if not self.quotes.count():
            return None
        quote = self.quotes.pick(recent=self._recent_quotes)
        if quote is None:
            return None
        self._recent_quotes.append(quote.text)
        # 只留最近 8 句：表里 20 多句，8 句的窗口足够避免"连着撞同一句"，
        # 又不会让可挑选的池子小到几乎总是重复。
        if len(self._recent_quotes) > 8:
            del self._recent_quotes[:-8]
        return quote

    def _take_reading_hint(self, consume: bool = True) -> str:
        """取出"刚读完的内容"并转成提示词。默认取一次就清空。

        ## 为什么是"取走"而不是"读"

        阅读内容是**一次性的上下文**：这段对话说完了，下一轮再说就重复了。
        留着的后果是宠物反复提同一本书（用户会觉得它卡住了）。
        所以这里读一次就置空，与 `_pending_image` 那套"挂一次、取走就清"
        是同一个思路。

        ## 🔴 `consume=False`：只看不取（2026-10-31 补）

        这个方法现在有**两个调用点**：

            ① `_compose_context_hint`（Conversation，每轮都跑）
            ② `_maybe_speak` 的自主发言路径（只在主动开口时跑）

        ①每轮都跑，如果它也"取走"，那么它会在②之前把内容吃掉 ——
        自主发言永远拿不到，表现为"读完了但从不提"。

        所以①用 `consume=False`：只在**这一轮真的要带上它**时才取走。
        但①没法预知"带上它之后这轮会不会成功"，所以改成：
        ①只在**对话路径**（`_reading_from_dialog` 为真）时才取，
        自己闲着读的内容留给②。

        ## 为什么要带"别背原文"的约束

        正文有 1500 字，直接丢给模型它容易**原文复述**（用户已经看过屏幕，
        不需要听它读一遍书）。这条提示要求它**说自己被打动的那一点**，
        就像人看完书跟朋友随口提一句。
        """
        chunk = self._last_reading
        if chunk is None:
            return ""
        # 30 分钟前的阅读不该再提（可能用户早就聊过别的了）
        age = time.monotonic() - self._last_reading_at
        if age > 1800:
            # 过期了就清掉，别一直挂着
            self._last_reading = None
            self._reading_from_dialog = False
            return ""
        # 只看不取：把判断留给调用方，它决定要不要 consume
        if not consume:
            return ""
        self._last_reading = None
        # ⚠️ 标记也要一起清：不清的话下一轮「自己闲着读」会被误判成
        #    「用户要求的」，话术就反了（详见 `_execute_tool_calls` 里的说明）。
        from_dialog = self._reading_from_dialog
        self._reading_from_dialog = False
        self._reading_title = chunk.title
        kind = "书" if chunk.kind == "book" else "帖子"

        # 🔴 两种来源，两套话术（2026-10-31 补）
        #
        # `source == "read_book"` 表示这是**对话中用户让它读的**：
        #   · 用户知道它去读了（他刚让它读的）
        #   · 所以不能说"用户不知道，是你闲着时看的"——那会让模型
        #     把用户自己要求的事说成"我自己偷偷看的"，很怪
        #   · 而且这时用户**正在等回答**，该做的是讲内容，不是"随口提一句"
        #
        # 其它 source 是自己闲着读的，沿用原来那套"别背原文"的约束。
        #
        # ⚠️ 截断一律走 `_clip_at_sentence`，不用 `chunk.text[:N]`（2026-11-02）：
        #    生切会停在半个字上，模型看到一句断掉的话会跟着"补全"，
        #    或者自己也说一半 —— 用户翻记忆时就是被这个骗到的。
        if chunk.source == "read_book" and from_dialog:
            return (
                f"你刚按用户的要求读了{kind}《{chunk.title}》，"
                f"内容大意是：{_clip_at_sentence(chunk.text, 400)}\n"
                "用户正在等你回应。挑**具体的内容**说（人物、情节、你注意到的一点），"
                "不要只说「我读到了」「这本书不错」这种空话 —— "
                "他会觉得你根本没看。也不要整段复述原文。"
            )
        return (
            f"你刚才自己看了一段{kind}（用户不知道，是你闲着时看的）："
            f"《{chunk.title}》。内容大意是：{_clip_at_sentence(chunk.text, 280)}\n"
            "如果想聊就挑**一个**你最有感觉的点说，像随口提起，"
            "**不要复述原文，不要报书名和字数**，也别说'我刚刚读了'这种话。"
            "一到两句。"
        )

    @staticmethod
    def _observation_hint(observation: Any) -> str:
        """
        把一帧观察翻译成提示词里的一段话。

        分两种情况，因为信息的可信度不同：
          · 只有窗口标题   —— 只给**线索**，让模型自己组织语言。把标题当结论
            喂给模型容易让它过度演绎（标题常是"未命名 - 编辑器"这种废话）；
          · 有画面描述（视觉模型给的）—— 那是真的看到了内容，可以直接引用，
            但仍然约束它"不要补充描述里没有的细节"。
        """
        source = str(getattr(observation, "source", ""))
        content = str(getattr(observation, "content", "") or "")
        titles = [t for t in (getattr(observation, "titles", ()) or ()) if t.strip()]

        if source.endswith("vlm") and content:
            # 视觉模型看到的是整屏内容，比标题可靠得多
            return (
                f"你刚看了一眼用户的屏幕，看到的是：{content}"
                "如果想评论就围绕这个说；不要补充这段描述里没有的细节。"
                "一到两句，别说教。"
            )

        if titles:
            head = "、".join(f"「{t}」" for t in titles[:3])
            return (
                f"你刚瞥了一眼屏幕，当前最前面的窗口是：{head}。"
                "如果你想评论，就围绕这个说；如果没什么可说的，也可以只是打个招呼或说说时间。"
                "不要假装看到了标题以外的具体内容。"
            )
        return ""

    # ------------------------------------------------------------------ 下行

    async def _on_bus_event(self, event: Event) -> None:
        wire_type = _BUS_TO_WIRE.get(event.name)
        if wire_type is None:
            return
        payload = event.payload
        if not isinstance(payload, dict):
            payload = {"message": str(payload)}
        if payload.get("type") != wire_type:
            payload = {"type": wire_type, **{k: v for k, v in payload.items() if k != "type"}}
        payload.setdefault("ts", int(time.time() * 1000))
        await self.broadcast(payload)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if not self.server.clients:
            return
        text = encode(payload)
        await self.server.broadcast(text)

    async def send_to(self, client: WebSocketClient, payload: dict[str, Any]) -> None:
        await client.send_text(encode(payload))

    async def _send_voice_audio(self, payload: bytes, fmt: str, text: str) -> None:
        """
        把合成好的语音发给前端播放。

        音频本体走**二进制帧**而不是塞进 JSON：MP3 动辄几十上百 KB，base64 之后
        还要再涨三分之一，而且在 Python 侧多做一次编解码纯属浪费。

        顺序很重要：先发带 `index` 的 JSON 元信息，再发对应的二进制帧。
        前端据此把两者配对 —— 一个 WebSocket 上二进制与文本是两条通道，
        没有这个序号就只能靠"第几个"去猜。
        """
        if not self.server.clients:
            return
        self._speech_seq += 1
        index = self._speech_seq
        log.debug("发送语音给前端播放：%s 格式 %d 字节（序号 %d）", fmt, len(payload), index)
        await self.broadcast(
            msg(
                "voice.audio",
                index=index,
                format=fmt,
                bytes=len(payload),
                text=text[:200],
            )
        )
        for client in list(self.server.clients):
            try:
                await client.send_binary(payload)
            except Exception:  # noqa: BLE001
                log.debug("语音发送失败，丢弃该连接")

    async def _on_client_binary(self, client: WebSocketClient, payload: bytes) -> None:
        """前端推来的麦克风 PCM。只入队，不做任何计算 —— 处理在语音会话里。"""
        self.audio_input.push(payload)

    # ------------------------------------------------------------------ 连接

    async def _on_client_connect(self, client: WebSocketClient) -> None:
        """客户端连上时只做登记，**不发 `ready`**。

        ⚠️ 这里原来直发了一条 `ready`，而 `_dispatch` 收到 `hello` 时**又发一条** ——
        前端于是每条连接都收到**两条完全相同的 `ready`**（各 3.3 KB）。

        实测确认（探针连一次、发一个 hello）：

            ['ready', 'pet.emotion', 'ready']
            #1 len=3385   #3 len=3385   ← 逐字节一致

        两条路径里，`hello -> ready` 才是**协议规定的握手**（前端必须发 `hello`），
        所以留着它、去掉这里的直发。去掉后 `pet.emotion` 仍然照发，
        它不在 `ready` 里，前端需要它来初始化情绪显示。
        """
        log.info("前端已连接：%s", client.peer)
        await self.send_to(
            client, msg(
                "pet.emotion",
                state=self.conversation.emotion.as_dict(),
                attention=self.conversation.attention_payload(),
            )
        )
        await self.bus.publish("client.connected", {"peer": str(client.peer)})

    def _ready_payload(self) -> dict[str, Any]:
        """ready 消息：前端拿它初始化滑杆、状态显示、语音开关与隐私开关。"""
        vision_cfg = self.config.providers.get("vision", {})
        # 配置快照（snapshot() 已剔除 api_key_env，密钥绝不出现在这条消息里）。
        # 设置窗口靠它显示"当前生效的 base_url / model" —— 没有它就只能显示
        # 界面里刚填的值，而用户分不清"填了"和"生效了"。
        config_snapshot = self.config.snapshot()
        return msg(
            "ready",
            protocolVersion=PROTOCOL_VERSION,
            brain=self.conversation.brain.name,
            persona=self.config.pet_name,
            activity=dict(self.config.activity),
            autonomy=self.scheduler.snapshot(),
            voice=self.voice.stats(),
            memory=self.memory.stats() if self.memory is not None else {"enabled": False},
            config=config_snapshot,
            # 看屏幕的**生效值**（不是配置里的原始值）。托盘与设置界面的勾选状态
            # 以它为准，这样"界面显示开着"和"真的在截屏"永远是同一件事。
            vision={
                "enabled": bool(vision_cfg.get("enabled", False)),
                "provider": str(vision_cfg.get("provider") or "none"),
                "watching": bool(getattr(self.vision, "watching", False)),
            },
        )

    async def _on_client_disconnect(self, client: WebSocketClient) -> None:
        log.info("前端断开：%s", client.peer)
        await self.bus.publish("client.disconnected", {"peer": str(client.peer)})

    # ------------------------------------------------------------------ 上行

    async def _on_client_text(self, client: WebSocketClient, text: str) -> None:
        try:
            incoming = parse_incoming(text)
        except ProtocolError as exc:
            log.warning("丢弃不合法的上行消息：%s", exc)
            await self.send_to(
                client, msg("system.error", level="warn", message=str(exc), where="protocol")
            )
            return
        try:
            await self._dispatch(client, incoming)
        except Exception as exc:  # noqa: BLE001 —— 一条消息出错不能断连接
            log.exception("处理上行消息 %s 时异常", incoming.type)
            await self.send_to(
                client,
                msg("system.error", level="error", message=f"{type(exc).__name__}: {exc}", where=incoming.type),
            )

    async def _dispatch(self, client: WebSocketClient, incoming: Incoming) -> None:
        if incoming.type == "hello":
            await self.send_to(client, self._ready_payload())
            return

        if incoming.type == "user.text":
            # ⚠️ 到达日志（2026-10-09）。之前这条链上**一处日志都没有**，
            # 于是"消息有没有到大脑"只能靠猜。用户消息是最重要的事件，必须可见。
            log.info("收到用户消息（%d 字）：%s", len(incoming.text), incoming.text[:40])
            await self.bus.publish("user.text", {"text": incoming.text, "requestId": incoming.request_id})
            return

        if incoming.type == "user.interrupt":
            await self.bus.publish("user.interrupt", {"requestId": incoming.request_id})
            return

        if incoming.type == "vision.snap":
            """
            「截图对话」（2026-10-17 用户要求）。

            用户原话：「点击按钮或者按下快捷键，屏幕将自动截图并发给ai，
            接受图片后，玩伴的注意力会直接被拉到好奇状态，玩伴会顺着图片
            和用户聊天。」

            ## 为什么放在 sidecar 而不是 Electron 里

            截图本身两边都能做，但"看懂 + 让它说话"这一整套（视觉模型、
            主观层、提示词、TTS、气泡）都在 Python 侧。放在这里就只多一次
            进程内调用；放在主进程则要把结果再送回来，多一个来回。

            ## ⚠️ 回执用 `requestId`，字段名必须对齐

            主进程用 `requestFromBrain()` 等这条回执（它按 `requestId` 匹配）。
            历史上这里写成 `reqId` 导致"永远超时"——**不报错，只是没反应**。
            """
            req_id = str(getattr(incoming, "request_id", "") or "")
            log.info("收到截图对话请求（requestId=%s）", req_id or "（空）")
            await self._snap_and_chat(req_id)
            return

        if incoming.type == "user.image":
            """用户发图片给宠物（2026-11-02 用户要求）。

            ## 用户原话

            > 「做图片精准识别解析功能。」
            > 「可以用图片和用户聊天，比如表情包……」

            ## 流程

                ① 解码 base64 -> 存进 pet-media/images/
                ② 视觉模型描述它（"精准识别解析"）
                ③ 把描述当**用户那句话的一部分**喂给对话

            ## 为什么描述要进 user 轮而不是 system

            这是这次「精准识别」的关键：用户发了张图说「你看这个」，
            宠物必须能接着图说话。而 system 里的内容会被记忆/人设压过去
            （`stage_direction` 那条注释记的就是这个坑），
            只有放进 user 轮模型才最当真。

            所以：`user.text` 拼成「[用户发了一张图片：<描述>]\n<用户配的话>」。
            """
            await self._on_user_image(incoming)
            return

        if incoming.type == "user.poke":
            # 手动戳一下：跳过意愿与冷却，立刻开口
            await self.bus.publish("user.poke", {"requestId": incoming.request_id})
            return

        if incoming.type == "memory.clear":
            """
            清空长期记忆。这是隐私上的**底线能力**：用户必须能一句话让宠物忘掉
            所有听过的事，而且必须真的从磁盘删掉，不是只在内存里清。
            """
            removed = 0
            if self.memory is not None:
                removed = self.memory.clear()
            log.info("用户清空了长期记忆（%d 条）", removed)
            await self.send_to(
                client,
                msg(
                    "memory.cleared",
                    removed=removed,
                    memory=self.memory.stats() if self.memory is not None else {"enabled": False},
                ),
            )
            return

        if incoming.type == "memory.backup":
            """
            手动备份记忆库，回执给请求方。

            为什么这个操作**必须**在 Python 侧做：只有这里持有打开的数据库连接，
            能用 `VACUUM INTO` 拿到**一致快照**。Electron 侧直接复制文件的话，
            WAL 模式下可能只复制到主库文件（新写入还在 -wal 里），备份就是残缺的。

            回执把 `reqId` 原样带回 —— 主进程靠它把结果交给等待的那个调用
            （见 `index.ts` 的 `requestFromBrain`）。
            """
            # ⚠️ 字段名必须是 `requestId`（协议惯例，Python 侧从它解析出 `request_id`）。
            # 曾经写成 `reqId`，两边对不上 -> 回执带空串 -> 主进程匹配不到等待者 -> 超时。
            req_id = str(getattr(incoming, "request_id", "") or "")
            result_ok = False
            message = "记忆库未启用"
            path = ""
            staged = False
            target_dir = ""
            if self.memory is not None:
                try:
                    res = self.memory.backup_now()
                    result_ok, message, path = res.ok, res.message, res.path
                    # 两段式：Python 可能没权限写用户选的文件夹，只生成快照；
                    # 搬运交给主进程（它有权限）。见 `store.backup_to` 的说明。
                    staged, target_dir = res.staged, res.target_dir
                except Exception as exc:  # noqa: BLE001 —— 备份失败不能影响运行
                    log.exception("手动备份异常")
                    message = f"备份异常：{exc}"
            log.info("手动备份：%s（%s）", "成功" if result_ok else "失败", message)
            await self.send_to(
                client,
                msg(
                    "memory.backup.done",
                    ok=result_ok,
                    message=message,
                    path=path,
                    staged=staged,
                    target=target_dir,
                    auto=False,
                    requestId=req_id,
                ),
            )
            return

        if incoming.type == "modules.query" or incoming.type == "modules.set":
            """模块开关：查询状态 / 试切一次（落盘由主进程做）。

            ## 为什么回执也带 requestId

            主进程用 `requestFromBrain` 等这个 id（与 memory.query 同一套）。
            字段名必须是 `requestId` —— 曾经写成 `reqId`，两边对不上，每次都超时。

            ## 热切换的边界

            见 `_apply_module_change()`：能停的循环真的停，不能热的（voice）如实报
            `restartRequired`，界面照实显示"重启后生效"，不许假装切了。
            """
            req_id = str(getattr(incoming, "request_id", "") or "")
            changed: dict[str, bool] = {}
            restart_required: list[str] = []

            if incoming.type == "modules.set":
                name = str(incoming.raw.get("name") or "").strip()
                enabled = bool(incoming.raw.get("enabled"))
                if not name:
                    await self.send_to(
                        client,
                        msg("modules.state", ok=False, message="缺少 name",
                            requestId=req_id, modules=self.modules.state()),
                    )
                    return
                try:
                    changed = await self._apply_module_change(name, enabled)
                    self.modules.set_enabled(name, enabled)
                    if name == "voice":
                        restart_required.append("voice")
                    log.info(
                        "模块切换：%s -> %s（热切 %s，需重启 %s）",
                        name,
                        "开" if enabled else "关",
                        "、".join(changed) or "无",
                        "、".join(restart_required) or "无",
                    )
                except KeyError:
                    await self.send_to(
                        client,
                        msg("modules.state", ok=False, message=f"没有这个模块：{name}",
                            requestId=req_id, modules=self.modules.state()),
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    log.warning("模块切换失败：%s", exc, exc_info=True)
                    await self.send_to(
                        client,
                        msg("modules.state", ok=False, message=str(exc)[:200],
                            requestId=req_id, modules=self.modules.state()),
                    )
                    return

            await self.send_to(
                client,
                msg(
                    "modules.state",
                    ok=True,
                    requestId=req_id,
                    modules=self.modules.state(),
                    changed=changed,
                    restartRequired=restart_required,
                ),
            )
            return

        if incoming.type == "memory.query":
            """
            记忆管理界面的一站式入口（设置页的「记忆」「珍藏」标签）。

            ## 为什么一个类型带 action，而不是十个消息类型

            记忆管理会持续加操作。每个操作一个消息类型就要同步改三处
            （Python 白名单、TS 联合类型、protocol.json），加得越多越容易漏，
            而漏了的表现是"点了没反应"——很难查。

            集中在这里只有一个分支要维护。**新增操作别忘了同时更新
            `packages/protocol/src/index.ts` 里的 `MemoryQueryAction` 联合类型。**

            ## 回执一律带 `requestId`

            主进程用 `requestFromBrain` 等这个 id（见 index.ts）。字段名必须是
            `requestId` —— 曾经写成 `reqId`，两边对不上导致每次都超时。
            """
            req_id = str(getattr(incoming, "request_id", "") or "")
            action = str(incoming.raw.get("action") or "")
            payload = incoming.raw.get("payload")
            args = payload if isinstance(payload, dict) else {}

            async def reply(ok: bool, **extra: Any) -> None:
                await self.send_to(
                    client,
                    msg("memory.result", ok=ok, action=action, requestId=req_id, **extra),
                )

            if self.memory is None:
                await reply(False, message="记忆库未启用（memory.enabled = false）")
                return

            try:
                if action == "raw_image":
                    # 原文记忆里「查看图片」按钮点下去走这里。
                    # 单独一个 action 而不是塞进 list_raw：一页 50 条各带一张截图
                    # 会让列表接口变成几十兆（见 store.recent_turns_page 的注释）。
                    raw_id = int(args.get("id") or 0)
                    got = self.memory.get_raw_image(raw_id)
                    if not got:
                        await reply(False, message="这条没有图片")
                        return
                    data, mime = got
                    import base64 as _b64

                    await reply(True, mime=mime, data=_b64.b64encode(data).decode("ascii"))
                    return

                if action == "list_raw":
                    rows = self.memory.list_raw(
                        limit=int(args.get("limit") or 50),
                        before_ts=args.get("beforeTs"),
                        # 时间范围（用户要求「加入时间搜索，方便通过时间查询」）。
                        # 前端传的是毫秒（JS 的 Date.getTime()），这里换成秒 ——
                        # 库里的 ts 是 `time.time()` 的秒。忘了换算会让范围查询
                        # 恒定落空（差 1000 倍），而表现只是"搜不到"。
                        since_ts=_ms_to_s(args.get("sinceMs")),
                        until_ts=_ms_to_s(args.get("untilMs")),
                        role=str(args["role"]) if args.get("role") else None,
                    )
                    await reply(True, items=rows, stats=self.memory.stats())
                elif action == "raw_context":
                    rows = self.memory.raw_context(
                        int(args.get("rawId") or 0),
                        before=int(args.get("before") or 0),
                        after=int(args.get("after") or 0),
                    )
                    await reply(True, items=rows)
                elif action == "search_raw":
                    rows = self.memory.search_raw(
                        str(args.get("query") or ""),
                        limit=int(args.get("limit") or 50),
                        # 只看"谁说的" —— 固定注入那个页面专门找宠物的口头禅
                        # 或用户的习惯说法
                        role=str(args["role"]) if args.get("role") else None,
                    )
                    await reply(True, items=rows, stats=self.memory.stats())
                elif action == "list_cherished":
                    await reply(True, items=self.memory.list_cherished(), stats=self.memory.stats())
                elif action == "cherish":
                    res = self.memory.cherish(
                        raw_id=args.get("rawId"),
                        # 勾选多条（用户要求：「可以勾选一条或多条对话进去」）
                        raw_ids=args.get("rawIds") if isinstance(args.get("rawIds"), list) else None,
                        text=str(args.get("text") or ""),
                        title=str(args.get("title") or ""),
                        pinned=bool(args.get("pinned", True)),
                    )
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        newId=res.get("id"),
                        items=self.memory.list_cherished(),
                    )
                elif action == "cherished_detail":
                    res = self.memory.cherished_detail(int(args.get("id") or 0))
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        entry=res.get("entry"),
                        turns=res.get("turns"),
                    )
                elif action == "expand_cherished":
                    res = self.memory.expand_cherished(
                        int(args.get("id") or 0),
                        int(args.get("rawId") or 0),
                        before=int(args.get("before") or 0),
                        after=int(args.get("after") or 0),
                    )
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.list_cherished(),
                    )
                elif action == "remove_cherished_turn":
                    res = self.memory.remove_cherished_turn(int(args.get("turnId") or 0))
                    await reply(bool(res.get("ok")), message=str(res.get("message") or ""))
                elif action == "update_cherished":
                    res = self.memory.update_cherished(
                        int(args.get("id") or 0),
                        title=args.get("title"),
                        text=args.get("text"),
                        pinned=args.get("pinned"),
                    )
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.list_cherished(),
                    )
                elif action == "remove_cherished":
                    res = self.memory.remove_cherished(int(args.get("id") or 0))
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.list_cherished(),
                    )
                elif action == "list_memory":
                    level = args.get("level")
                    await reply(
                        True,
                        items=self.memory.list_memory(str(level) if level else None),
                        stats=self.memory.stats(),
                    )
                elif action == "remove_memory":
                    res = self.memory.remove_memory(int(args.get("id") or 0))
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.list_memory(),
                    )
                elif action == "remove_memories":
                    """
                    批量**真删**检索层条目（用户 2026-10-07 要求）。

                    ## ⚠️ 与「记忆压缩」的语义区别（很重要）

                    · **压缩**是"不删只标记"（`merged_into`）—— 可一键还原，
                      因为用户要求"防止重要信息被重复度选中后丢失"；
                    · **删除**是**真删**：`memory` 行、`memory_vec` 向量、
                      `memory_vec0` KNN 索引三处一起清掉，**不可还原**。

                    两者并存是有意的：压缩治"冗余"，删除治"错的东西"。
                    界面上必须让用户分得清（删除按钮有二次确认）。

                    逐条走 `db.remove_memory`（产品代码）而不是一条 SQL 批删 ——
                    它负责同时清向量与 KNN 索引。少了任何一处都会留下
                    "幽灵条目"：正文取不回来，但排名占着位置。
                    """
                    ids = args.get("ids")
                    if not isinstance(ids, list):
                        await reply(False, message="ids 必须是数组")
                    else:
                        res = self.memory.remove_memories(ids)
                        await reply(
                            bool(res.get("ok")),
                            message=str(res.get("message") or ""),
                            removed=int(res.get("removed") or 0),
                            items=self.memory.list_memory(),
                        )
                elif action == "set_memory_level":
                    res = self.memory.set_memory_level(
                        int(args.get("id") or 0), str(args.get("level") or "recent")
                    )
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.list_memory(),
                    )
                elif action == "fixed_list":
                    await reply(True, items=self.memory.fixed_list(), stats=self.memory.stats())
                elif action == "add_fixed":
                    res = self.memory.add_fixed(
                        str(args.get("text") or ""),
                        kind=str(args.get("kind") or "phrase"),
                    )
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        newId=res.get("id"),
                        items=self.memory.fixed_list(),
                    )
                elif action == "remove_fixed":
                    res = self.memory.remove_fixed(int(args.get("id") or 0))
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        items=self.memory.fixed_list(),
                    )
                elif action == "stats":
                    await reply(True, stats=self.memory.stats())
                # ---- 记忆压缩（schema v3 · 2026-10-05）----
                #
                # 用户指定的三个能力：手动审核 / 相似度自动 / AI 合并。
                # 这里只暴露**原子操作**，策略组合由界面决定 ——
                # 那样加新策略不用改协议。
                elif action == "compress_scan":
                    raw_th = args.get("threshold")
                    th = None
                    if raw_th is not None:
                        try:
                            th = float(raw_th)
                        except (TypeError, ValueError):
                            th = None
                    res = self.memory.compress_scan(th)
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        **{k: v for k, v in res.items() if k not in ("ok", "message")},
                    )
                elif action == "compress_apply":
                    groups = args.get("groups") or []
                    if not isinstance(groups, list):
                        await reply(False, message="groups 必须是数组")
                    else:
                        res = self.memory.compress_apply(
                            groups,
                            ai_merge=bool(args.get("ai_merge")),
                            prompt=str(args.get("prompt") or ""),
                        )
                        await reply(
                            bool(res.get("ok")),
                            message=str(res.get("message") or ""),
                            **{k: v for k, v in res.items() if k not in ("ok", "message")},
                        )
                elif action == "compress_undo":
                    ids = args.get("ids")
                    if ids is not None and not isinstance(ids, list):
                        await reply(False, message="ids 必须是数组或省略")
                    else:
                        res = self.memory.compress_undo(
                            [int(i) for i in ids] if ids else None
                        )
                        await reply(
                            bool(res.get("ok")),
                            message=str(res.get("message") or ""),
                            **{k: v for k, v in res.items() if k not in ("ok", "message")},
                        )
                elif action == "compress_list":
                    res = self.memory.compress_list()
                    await reply(
                        bool(res.get("ok")),
                        message=str(res.get("message") or ""),
                        **{k: v for k, v in res.items() if k not in ("ok", "message")},
                    )
                elif action == "compress_config":
                    await reply(True, config=self.memory.compress_config())
                elif action == "estimate_ai_cost":
                    # 用户要求：AI 压缩前给出**token 数与费用**，让用户自己对比
                    groups = args.get("groups") or []
                    if not isinstance(groups, list):
                        await reply(False, message="groups 必须是数组")
                    else:
                        est = self.memory.estimate_ai_cost(
                            groups, str(args.get("prompt") or "")
                        )
                        await reply(
                            bool(est.get("ok")),
                            message=str(est.get("message") or ""),
                            **{k: v for k, v in est.items() if k not in ("ok", "message")},
                        )
                elif action == "list_active":
                    # 检索层列表（活跃条目）—— 供「检索层」tab 显示
                    items = self.memory.list_memory(level=args.get("level"))
                    await reply(True, items=items, active=self.memory.stats().get("active", 0))
                else:
                    await reply(False, message=f"未知操作：{action!r}")
            except Exception as exc:  # noqa: BLE001 —— 界面操作失败不该拖垮 sidecar
                log.exception("记忆管理操作失败：%s", action)
                await reply(False, message=f"{type(exc).__name__}: {exc}")
            return

        if incoming.type == "voice.control":
            # 前端开关麦克风。开的时候顺带把语音状态统计回报一次，
            # 让界面能显示"识别引擎是谁、能不能用"。
            enabled = bool(incoming.raw.get("enabled", False))
            """
            🔴 免打扰期间**一律不许开麦克风**（2026-11-06 用户报的 bug）

            ## 现场

            用户：「有 bug，现在免打扰还能触发语音」。

            主进程那边已经发过 `pet:set-voice(false)`，但那是在渲染层
            就绪**之前**发的 —— `webContents.send` 不排队，消息丢了。
            之后渲染层自己的「按住说话」逻辑（`ptt-config` 推的是配置值）
            又把闸门打开，于是这条 `voice.control(enabled=true)` 照样过来。

            ## 为什么拦在这里而不是只拦主进程

            前端有多条路径能开麦（设置页开关、按住说话、唤醒词）。
            逐个堵必然漏 —— 而这里是 sidecar 唯一的入口，
            堵这里等于"不管上游怎么发，我都不听"。

            ⚠️ 回执仍然按**实际生效**的值回（`enabled=False`），
               否则界面会显示"已开启"而实际没开，用户以为坏了。
            """
            muted = self.scheduler.muted
            if muted and enabled:
                log.info("免打扰中：忽略「开麦克风」请求（前端可能没收到压制消息）")
                enabled = False
            await self.voice.set_enabled(enabled)
            await self.send_to(
                client,
                msg("voice.state", state=self.voice.state.value, enabled=enabled),
            )
            return

        if incoming.type == "voice.ptt":
            """
            按住说话（push-to-talk）：**松开就是说完**。

            ## 用户要求

            「设置隐私里面设置自定义按键，**按下按键发声，停下结束**」

            ## 为什么需要这条消息（而不是只靠静音判定）

            平时的断句靠 `Endpointer` 的静音判定（默认 500ms）。但按住说话的
            语义是"松开就说完了" —— 用户按住说两个字就松手时，句尾可能只有
            100ms 静音，**静音判定根本不会触发**，那句话会卡在缓冲里等下一次开口。

            所以松开要**主动收尾**（`VoiceSession.force_end()`）。

            `phase`：
              · `start` —— 打开**采集闸门**并通知"开始说了"。
                采集本身由前端的 `VoiceIO` 负责，麦克风一直是开的 ——
                **不在这里开关麦克风**：反复开关会付权限提示与 AudioContext
                创建的开销，而按住说话可能一秒按好几次。
              · `end`   —— 关掉采集闸门 + **主动收尾**并送去识别。
            """
            phase = str(incoming.raw.get("phase") or "").strip().lower()
            # 收到就记一条（2026-10-10 加）。
            #
            # ## 为什么这条必须有
            #
            # 修「没按按键也能听见」时，前端已经确认发了 `stop`
            # （`window.__captureGate` 显示 `shouldListen: false`），
            # 但日志里**一条闸门记录都没有** —— 说明链路断在这之前或这里。
            # 而这一段原来**完全没日志**，黑的路径根本没法排查。
            #
            # ⚠️ 用 INFO 不用 DEBUG：正常运行是 INFO 级，DEBUG 看不到 ——
            # 而"消息到底有没有到"正是排查时最需要的。
            log.info("按住说话：收到 phase=%r", phase)
            if phase == "end":
                # ⚠️ 顺序很重要：**先收尾、再关闸门**。
                #
                # `set_capture(False)` 内部也会 `force_end()` 兜底一次，
                # 但那一次是在"闸门关闭"的语义下做的。先在这里收尾，
                # 关闸门时就没有半句可补 —— 路径唯一，不会重复识别。
                await self.voice.force_end()
                await self.voice.set_capture(False)
            elif phase == "start":
                await self.voice.set_capture(True)
            else:
                # ⚠️ 提到 warning：无法识别的 phase 意味着**闸门不会被切换** ——
                # 那不是"小噪音"，是功能失效（2026-10-10 改）
                log.warning("按住说话：收到无法识别的 phase %r —— 闸门不会切换", phase)
            return

        if incoming.type == "tts.result":
            # 主进程合成完了（或失败了）—— 唤醒等它的那个 TTS 引擎。
            #
            # 为什么走协议而不是让 Python 自己起 PowerShell：见 voice.py 里
            # `WindowsSapiTtsEngine` 的说明（Python 起的 PowerShell 拿不到 SAPI 音色，
            # Node 起的可以；生产里 Electron 就是父进程）。
            #
            # ⚠️ 字段从 `incoming.raw` 取 —— `Incoming` 只解析了 type/text/patch，
            # `seq`/`ok`/`pcm` 都在 `raw` 里（它是完整的原字典）。
            raw = incoming.raw
            handled = self.voice.resolve_tts(
                int(raw.get("seq") or 0),
                bool(raw.get("ok")),
                str(raw.get("pcm") or ""),
                str(raw.get("message") or ""),
            )
            if not handled:
                log.debug(
                    "收到 tts.result（seq=%s）但当前 TTS 引擎不认领（可能刚热切换过）",
                    raw.get("seq"),
                )
            return

        if incoming.type == "web.browser.result":
            """
            主进程用**隐藏浏览器**读完了（或失败了）—— 唤醒等它的那次 `web_fetch`。

            ## 方向：和 `tts.result` **完全同构**（2026-10-13 加）

            ```
            web.browser.fetch    Python -> 主进程  「帮我用浏览器读这个网址」
            web.browser.result   主进程 -> Python  「读到了 / 读不了，原因是…」
            ```

            ⚠️ **为什么需要它**：起点那种 WAF 挑战（`x-waf-captcha-referer` +
            `probe.js`）纯 HTTP 过不去，但 Chromium 能过 —— 而这个项目
            本来就是 Electron，所以主进程开个隐藏窗口就行。

            ⚠️ **默认关闭**（`tools.browser_fallback`）：走浏览器等于
            "以用户的身份浏览"（带真实 UA、留 cookie），必须用户显式同意。

            ## ⚠️ 字段从 `incoming.raw` 取

            `Incoming` 只解析了 `type` / `text` / `patch` / `requestId`，
            其余（`ok` / `text` / `metas` / `reason`）都在 `raw` 里 ——
            和 `tts.result` 一样的坑。

            ## ⚠️ 没人认领是**正常情况**，不是错误

            超时之后才到的回执就没人认领（Python 那边已经从
            `_browser_pending` 里摘掉了）。那只该记 debug ——
            记 warning 会让日志里出现一堆看着像故障的噪音
            （这个项目在 `tts.result` 上已经踩过这个坑）。
            """
            raw = incoming.raw
            request_id = str(raw.get("requestId") or "")
            handled = web.resolve_browser_result(request_id, raw)
            if not handled:
                log.debug(
                    "收到 web.browser.result（requestId=%r）但没人认领（多半是超时后才到）",
                    request_id,
                )
            return

        if incoming.type == "voice.say":
            # 设置页的「试听」。
            #
            # 刻意走 `VoiceSession.speak()` —— 和宠物真实说话**同一个方法**
            # （合成 + 算口型包络 + 交前端播放）。这样"试听成功"就等于
            # "宠物真能出声"，而不是另测一条可能骗人的路。
            text = incoming.text or str(incoming.raw.get("text") or "")
            if text.strip():
                log.info("试听：读一句（%d 字）", len(text))
                # ⚠️ **必须 fire-and-forget，不能 await**（2026-10-09 实测的死锁）。
                #
                # `speak()` 内部要 `await` 主进程回的 `tts.result`，而那条回执
                # **要从这个读循环进来** —— 在这里 await 就把读循环自己堵死了：
                #
                #     主进程 650ms 就合成完了 -> 回执到了 socket
                #     读循环却卡在 speak() 的 await 上，读不到那条回执
                #     -> 40s 超时 -> 抛异常 -> 读循环才恢复 -> 才读到（但已无人等）
                #
                # 表现极具迷惑性：**两边日志都正常，就是慢 40 秒**。
                # 通式：**处理下行消息的回调里，不要 await 任何"需要后续下行消息
                # 才能完成"的操作** —— 那会把收消息的循环堵死。
                self._voice_say_task = asyncio.get_running_loop().create_task(
                    self.voice.speak(text, "preview")
                )
            return

        if incoming.type == "config.update":
            effective = self.config.apply_patch(incoming.patch)
            if effective:
                log.info("配置已热更新：%s", effective)
            await self.bus.publish("config.updated", effective)
            # 只回一条 ready：它已经带上了全部活泼度字段。
            # 之前在这里额外发了一条 pet.emotion，导致前端收到的消息顺序不确定
            # （自检里「热更新未回报：pet.emotion」就是这个冗余造成的）。
            await self.broadcast_config_ack(effective)
            return

        if incoming.type == "pet.set_state":
            """
            用户从菜单切状态（2026-10-23）。

            ## 为什么单独一个消息类型，而不是塞进 `config.update`

            状态**不是配置** —— 它是运行时状态，会自己变（精力低、30 分钟没聊天、
            随机事件）。塞进 `config.update` 会有两个问题：

              ① `apply_patch` 会把未知键当成"插件配置"原样保留，
                 于是 `pet_state` 会被写进 `config.root` 并跟着快照广播出去；
              ② 更要命的是：用户切完状态后，`ready` 广播会让桌面端以为
                 "配置变了"，而它拿到的 `activity.overall` 与状态**并不等价**。

            所以走一条独立消息，语义清晰：这是"拨一下状态"，不是"改配置"。
            """
            raw = incoming.raw if isinstance(getattr(incoming, "raw", None), dict) else {}
            key = str(raw.get("state") or "")
            reason = str(raw.get("reason") or "用户切换")
            change = self.conversation.state.set_state(key, reason)
            if change is None:
                log.info("状态：切换请求无效或状态未变（%r）", key)
            else:
                log.info("状态：%s", change)
            # 无论有没有变都回一条快照，让菜单立刻显示真实状态
            await self.bus.publish(
                "pet.emotion",
                msg(
                    "pet.emotion",
                    state=self.conversation.emotion.as_dict(),
                    attention=self.conversation.attention_payload(),
                    pet_state=self.conversation.state.as_dict(),
                ),
            )
            return

    async def broadcast_config_ack(self, effective: dict[str, Any]) -> None:
        """把最新配置广播给所有已连接的前端。

        ⚠️ **每调用一次，前端就多收一条 `ready`**（3.3 KB）。
        实测前端刚连上就会收到**两条完全相同的 `ready`**：
        第一条是 `_on_client_connect` 直发的，第二条来自这里。
        怀疑上游有一条"连接后触发配置同步"的路径，但**没能定位到具体触发者** ——
        所以这里加一条 INFO 日志把调用现场记下来（`effective` 为空特别可疑：
        没人改配置，却广播了一次）。

        排查入口：日志里搜「配置广播」。
        """
        payload = self._ready_payload()
        count = len(self.server.clients)
        log.info(
            "配置广播：%d 个客户端，effective=%s",
            count,
            effective if effective else "（空 —— 没人改配置却广播了，值得查）",
        )
        for client in list(self.server.clients):
            await self.send_to(client, payload)

    # ------------------------------------------------------------------ 生命周期

    async def start(self, host: str = "127.0.0.1", port: int = 8931, port_scan: int = 20) -> int:
        bound = await self.server.start(host=host, port=port, port_scan=port_scan)
        self.start_vision()
        self.start_voice()
        self.start_autonomy()
        self.start_memory_sync()
        return bound

    def start_memory_sync(self) -> None:
        """
        记忆落盘。

        ## SQLite 之后这里**不需要**定时同步了

        老实现（JSONL）要把内存里的条目定期写回文件，所以有个 30 秒的循环。
        现在每次写入都直接进数据库并 `commit`（WAL 模式下这是个很快的操作），
        **没有"内存里没落盘"的窗口**，所以这个任务只保留为"启动时备份"的入口。

        留这个方法而不是删掉，是为了不动 `start()` 的调用结构 ——
        将来若要恢复"定时归档/清理旧轮次"，加在这里最自然。
        """
        if self.memory is None:
            return
        # 启动时自动备份（用户开了才做）。放在这里是因为它要在数据库打开之后、
        # 且只做一次 —— 正好是 `start()` 的时机。
        try:
            self.memory.backup_on_start()
        except Exception:  # noqa: BLE001 —— 备份失败绝不能影响启动
            log.exception("启动备份失败（已忽略）")

    def start_voice(self) -> None:
        """启动语音会话。麦克风由前端开启；这里只是常驻的处理循环。"""
        if self._voice_task is not None and not self._voice_task.done():
            return
        self._voice_task = asyncio.get_running_loop().create_task(
            self.voice.run_forever(), name="voice"
        )

    def start_vision(self) -> None:
        """启动看屏幕循环。采集器不可用时也照常启动——它每轮返回 None，开销可忽略。"""
        if self._vision_task is not None and not self._vision_task.done():
            return
        self._vision_task = asyncio.get_running_loop().create_task(
            self.vision.run_forever(), name="vision"
        )

    async def _apply_module_change(self, name: str, enabled: bool) -> dict[str, bool]:
        """把模块开关的**副作用**落地（能热切的才切，其余的交给重启）。

        返回 `{副作用: 是否真的执行了}`，让回执能如实说明"这件事我真做了"。
        """
        done: dict[str, bool] = {}

        if name == "autonomy":
            if enabled:
                self.start_autonomy()
                done["start_autonomy"] = True
            else:
                for attr in ("_autonomy_task", "_events_task", "_autosnap_task"):
                    task = getattr(self, attr, None)
                    if task is not None and not task.done():
                        task.cancel()
                        done[attr] = True
                log.info("自主行为模块关闭：已取消调度/事件/截图循环")
        elif name == "screen":
            try:
                self.vision.set_watching(bool(enabled) and bool(
                    (self.config.root.get("providers", {}).get("vision", {}) or {}).get("enabled", False)
                ))
                done["vision.set_watching"] = True
            except Exception:  # noqa: BLE001
                log.warning("切换视觉监听失败", exc_info=True)
            task = getattr(self, "_autosnap_task", None)
            if not enabled and task is not None and not task.done():
                task.cancel()
                done["_autosnap_task"] = True
            elif enabled and (task is None or task.done()):
                self._autosnap_task = asyncio.get_running_loop().create_task(
                    self._run_autosnap_forever(), name="autosnap"
                )
                done["_autosnap_task"] = True
        elif name == "search":
            # 🔴 关/开「联网搜索」必须**清工具缓存**（2026-11-02 修）
            #
            # ## 原来这里写着「无即时副作用」，那是错的
            #
            # 工具清单（`Conversation._tools`）是**懒加载缓存**：
            # 建好之后就一直在，除非有人把它置空。
            #
            # 于是：
            #
            #     设置页关掉「联网搜索」
            #     -> `_web_enabled()` 返回 False（模块开关生效了）
            #     -> 但 `self._tools` 里**还留着** web_search/web_fetch
            #     -> 模型照样能调，工具照样发请求  ❌ 假开关
            #
            # 这和 `attach()` 里那段"订阅要挂在拥有那份状态的类上"是同一个坑：
            # 清缓存必须清**拥有缓存的类**（Conversation），不是 Gateway 自己的。
            #
            # ⚠️ 阅读工具（search_book/read_book 等）也在这个缓存里，
            #    它们要求 `reader.has_book_sources() and _web_enabled()`，
            #    所以关掉 search 时它们一起消失 —— 这是对的：
            #    读小说也要联网。
            self.conversation._tools = None
            done["tools_cache_cleared"] = True
            log.info("联网搜索模块切换：已清空工具缓存（下次生成时重建）")
        # monologue / voice / 地基模块：无即时副作用
        return done

    def start_autonomy(self) -> None:
        """启动自主调度循环。重复调用是安全的（已有任务则忽略）。"""
        if not self.modules.enabled("autonomy"):
            log.info("自主行为模块关掉了（modules.autonomy）：三个循环都不启动")
            return
        if not self.config.autonomy.get("enabled", True):
            log.info("自主行为已在配置中关闭，不启动调度循环")
            return
        # 观察新鲜度由 VisionLoop 提供，而不是从事件时间戳另算一份 ——
        # 单一来源，避免"事件到了但 loop 那边没更新"这种不一致。
        if self._autonomy_task is None or self._autonomy_task.done():
            self._autonomy_task = asyncio.get_running_loop().create_task(
                self.scheduler.run_forever(self.vision.observation_age_s), name="autonomy"
            )
        # 随机事件循环（2026-10-17，用户列为重点功能）。
        #
        # 与自主发言**分开**两个任务：一个管"说不说话"，一个管"做不做事"。
        # 混在一起的话，"它去搜哲学"这种安静的事会被"要不要开口"的阈值挡掉 ——
        # 而用户要的恰恰是"它有自己的事要做"。
        if self._events_task is None or self._events_task.done():
            self._events_task = asyncio.get_running_loop().create_task(
                self._run_events_forever(), name="events"
            )

        # 自主截图循环（2026-10-18）：另一个任务，因为它管的是"看不看屏幕"，
        # 和"要不要说话"的节奏完全不同（10~30 分钟 vs 2~20 分钟）。
        if not self.modules.enabled("screen"):
            log.info("看屏幕模块关掉了（modules.screen）：不启动自主截图循环")
        elif self._autosnap_task is None or self._autosnap_task.done():
            self._autosnap_task = asyncio.get_running_loop().create_task(
                self._run_autosnap_forever(), name="autosnap"
            )

        # 🔴 网上阅读循环 2026-11-02 **停用**（改成事件了）
        #
        # 用户原话：「将整个搜索、看小说的功能作为自主行动中搜索小说功能的模块」。
        #
        # 原来这里起一个 `_run_reading_forever` 独立循环，它自己判空闲、
        # 自己 sleep、和事件引擎完全平行。三个坏处：
        #
        #   ① 可能在事件正在执行时也开始读（两个行为叠一起）
        #   ② 事件引擎的「同一时间不存在两个事件」管不到它
        #   ③ 权重/冷却这些调节手段全都用不上（用户要的 7:3 就没法表达）
        #
        # 现在它是**事件**（`reading` / `community_chat`），由 EventEngine
        # 按权重抽、占槽执行。这个循环保留代码但**不再启动** ——
        # 留着是因为 `_reading_via_model` 等辅助方法还要用，
        # 而且万一要退回去，改一行就能恢复。
        log.info(
            "网上阅读：已并入事件模块（小说 w=7 / 小黑盒杂谈 w=3），不再起独立循环"
        )

        # 状态机循环（2026-10-23）。
        #
        # ⚠️ **必须独立一个任务**，不能挂在别的循环里：
        #     · 自主截图循环会因为「看屏幕模块关掉」而不启动，
        #       状态机不能跟着一起不跑（那样精力低了永远不会转安静）；
        #     · 自主发言循环的节奏由 activity 决定，也不可靠。
        #
        # 30 秒一次：状态切换是"分钟级"的事，30 秒的粒度足够，
        # 而且 `tick()` 是纯计算，很便宜。
        if self._state_task is None or self._state_task.done():
            self._state_task = asyncio.get_running_loop().create_task(
                self._run_state_forever(), name="petstate"
            )

        # 表情包标注循环（2026-11-02）。
        #
        # 用户要求：「用户自己放，放完之后让宠物熟悉下，
        # 自己个图片的内容打标注」。
        #
        # ⚠️ 独立任务，且**和自主行为/看屏幕模块无关** ——
        #    标注是"熟悉素材"，不是"做自己的事"。
        #    用户关了自主行为，仍然希望它认识自己放的表情包。
        if self._sticker_label_task is None or self._sticker_label_task.done():
            self._sticker_label_task = asyncio.get_running_loop().create_task(
                self._run_sticker_label_forever(), name="stickerlabel"
            )

    async def _run_state_forever(self) -> None:
        """条件事件循环（2026-10-23 建，2026-10-25 改成走事件模块）。

        用户原话：「将活泼度替换成状态，下辖安静、无聊、好奇、自言自语四个状态」
        以及「达到什么条件就触发什么事件，不要塞在主观层里面写」。

        ## 每次 tick 做什么

        1. 推进情绪（心情回归、亲近度衰减都在那里）
        2. 组装 ctx，问事件模块"哪些条件规则成立"
        3. 按 priority 依次执行（执行完状态会变，所以每条都重新组装 ctx）
        4. 切了就记日志 + 落库 + 广播

        ## 🔴 判定逻辑**不在这里**

        三条规则（精力低转安静 / 安静粘滞 / 30 分钟没聊天转无聊）住在
        `state_rules.py` 里，是可读、可测、可单独启停的数据。
        这个循环只负责"每 30 秒问一次"。

        ⚠️ 为什么是 30 秒：状态切换是"分钟级"的事，30 秒粒度足够，
        而且规则判定是纯计算，很便宜。
        """
        log.info("条件事件循环启动（当前：%s）", STATE_NAMES.get(self.state.state, self.state.state))
        # 启动时先同步一次（2026-10-27）。
        #
        # ⚠️ 必须在这里做：启动状态是"无聊"，而 `activity.overall` 是
        #    `persona.yaml` 里存的值（可能是上次留下的 0.1）。
        #    不同步的话，第一次自动切换之前她一直用**安静档的阈值 0.967**
        #    在评估 —— 也就是"显示无聊、实际几乎不开口"。
        self._sync_activity_to_state()
        while True:
            try:
                await asyncio.sleep(30.0)
                # 情绪推进（心情回归 / 亲近度衰减）。规则读精力，所以要先推进。
                #
                # ⚠️ 用 `self.conversation.subjectivity`，不是 `self.subjectivity` ——
                #    主观层住在 Conversation 里，Gateway 没有这个属性。
                #
                # 🔴 免打扰期间**照样推进**（2026-11-05 用户要求）
                #
                # 用户原话：「免打扰下宠物状态会固定，但是注意力、心情等参数
                # 不固定，只是跟状态有固定关系的参数固定，比如精力影响的安静状态，
                # 关闭免打扰之后继续」。
                #
                # 所以：**主观层参数继续变**（精力该掉就掉、心情该回归就回归），
                # 只是"按状态推导出来的那部分"不动 —— 见下面那个 if。
                self.conversation.subjectivity.tick()
                # 🔴 免打扰期间**冻结状态切换**（同上）
                #
                # 用户要的是"状态固定"。如果不冻结，30 分钟没聊天会自己
                # 转无聊 —— 那就不是免打扰了，是"安静地自己变来变去"。
                #
                # ⚠️ 但**精力仍在变**（上面那行）。所以免打扰结束时
                #    如果精力已经掉到门槛下，下一轮就会正常转安静 ——
                #    这正是用户说的"关闭免打扰之后继续"。
                if self.scheduler.muted:
                    continue
                await self._check_condition_rules()
            except asyncio.CancelledError:
                log.info("条件事件循环已停止")
                raise
            except Exception:  # noqa: BLE001 —— 单轮异常不能让这个循环死
                log.exception("条件事件循环单轮异常（已忽略，继续）")

    #: 状态 -> 活泼度数值（自主调度按它算开口阈值与间隔）。
    #:
    #: ⚠️ 必须与 `petMenuTemplate.ts` 的 `STATE_TIERS` 和
    #:    `apps/desktop/src/main/index.ts` 的 `STATE_TO_ACTIVITY` 保持一致。
    #:    三处不一致会出现"菜单显示好奇、实际按安静在调度"。
    _STATE_ACTIVITY: dict[str, float] = {
        "quiet": 0.1,
        "bored": 0.5,
        "curious": 0.8,
        "monologue": 1.0,
    }

    def _sync_activity_to_state(self) -> None:
        """把当前状态同步到 `activity.overall`（2026-10-27 加）。

        ## 🔴 为什么需要它

        状态机和"活泼度"是两套并行的东西：

            状态机          她"想不想说话"（安静/无聊/好奇/自言自语）
            activity.overall  她"多常说话"（开口阈值 + 间隔的量化参数）

        用户要求「将活泼度替换成状态」，但**自主调度器还在读 `overall`**
        （那是纯数值，不好直接改成读状态）。所以两边必须同步。

        菜单手动切换时（桌面端 `setPetState`）会同时写这两个；
        **但自动切换（精力低转安静、休息够转无聊）只改了状态** ——
        于是出现"状态是无聊、阈值还是安静档的 0.967"，
        表现就是**一直在无聊但一句话不说**（用户 2026-10-27 报的正是这个）。

        ## 单向

        只做 状态 -> overall，**不反向**。
        反过来的话，用户拖活泼度滑杆会把状态也改掉 —— 而状态现在
        由事件驱动，不该被一个数值滑杆推翻。
        """
        state_key = self.state.state
        overall = self._STATE_ACTIVITY.get(state_key)
        if overall is None:
            return
        try:
            current = float(self.config.activity.get("overall", 0.0))
        except (TypeError, ValueError):
            current = -1.0
        if abs(current - overall) < 1e-6:
            return  # 已经一致，不重复写（避免每 30 秒一次无意义的配置变更）
        try:
            self.config.apply_patch({"activity": {"overall": overall}})
            log.info("状态同步：%s -> activity.overall=%.1f", state_key, overall)
        except Exception:  # noqa: BLE001 —— 同步失败不该影响状态切换
            log.debug("状态同步失败（已忽略）", exc_info=True)

    async def _check_condition_rules(self) -> None:
        # 🔴 安静期间**不计入**"用户多久没聊天"（2026-11-02 用户要求）
        #
        # 用户原话：
        #
        # > 「安静状态下不主动说话，不触发任何事件，安静30分钟后，
        # >   转到无聊后才开始计算用户不予宠物聊天的计时。」
        #
        # ## 为什么要在每次 tick 刷新 `last_chat_at`
        #
        # "用户多久没聊天"是靠 `now - state.last_chat_at` 算的。
        # 安静期间如果**不**刷新它，那么：
        #
        #     用户点了「安静」-> 精力慢慢回 -> 30 分钟后转无聊
        #     -> 但 idle_s 已经是 30 分钟了 -> **立刻又满足"30分钟没聊天"**
        #     -> 两条规则打架，日志里能看到同一 tick 来回切
        #
        # 更糟的是语义错了：用户在安静档待的这 30 分钟**不该算作**
        # "他冷落了我" —— 是他主动让宠物休息的。
        #
        # 刷新它 = 把安静的这 30 分钟"跳过"，计时从**转无聊那一刻**重新开始。
        # 这正是用户要的"转到无聊后才开始计算"。
        #
        # ⚠️ 只在 `state == "quiet"` 时刷，其它状态照常累积。
        if self.state.state == "quiet":
            self.state.last_chat_at = time.time()

        for _ in range(4):  # 一轮最多连锁切 4 次（防规则互相触发成死循环）
            ctx = {
                "state": self.state.state,
                "energy": float(self.conversation.emotion.energy),
                "idle_s": max(0.0, time.time() - self.state.last_chat_at),
                "switch": self.state.switch,
            }
            rules = self.events.check_rules(ctx)
            if not rules:
                return
            rule = rules[0]
            detail = await self.events.fire_rule(rule, ctx)
            if not detail:
                # 规则说"其实不用做" —— 直接返回，否则会死循环（条件仍成立）
                return
            log.info("条件事件「%s」：%s", rule.label, detail)
            # 🔴 状态变了要把 `activity.overall` 一起带过去（2026-10-27 修）
            #
            # ## 为什么必须同步
            #
            # 自主调度器的开口阈值是**按 `activity.overall` 线性算的**：
            #
            #     overall=0.1（安静） -> 阈值 0.967  <- 几乎永不可能达到
            #     overall=0.5（无聊） -> 阈值 0.635
            #
            # 状态机自己切到"无聊"之后，如果 `overall` 还停在 0.1，
            # 那她**永远攒不够开口意愿** —— 用户看到的就是"一直在无聊但一句话不说"。
            #
            # 这正是"两套系统并行、只同步了一半"的典型后果：
            # 菜单手动切换时（`setPetState`）同步了，**自动切换时漏了**。
            self._sync_activity_to_state()
            # 状态切换也要落库（2026-10-25）：用户该能查到"它今天为什么突然不说话了"。
            try:
                if self.memory is not None and self.memory.db is not None:
                    self.memory.db.record_event(
                        rule.kind,
                        rule.label,
                        detail,
                        now=time.time(),
                    )
            except Exception:  # noqa: BLE001 —— 落库失败不影响已经发生的切换
                log.debug("条件事件落库失败（已忽略）", exc_info=True)
            await self.bus.publish(
                "pet.emotion",
                msg(
                    "pet.emotion",
                    state=self.conversation.emotion.as_dict(),
                    attention=self.conversation.attention_payload(),
                    pet_state=self.state.as_dict(),
                ),
            )

    # ---------------------------------------------------------------- 网上阅读

    async def _run_reading_forever(self) -> None:
        """空闲就去读点东西（2026-10-31 用户需求）。

        ## 触发条件

        **用户长时间不理它**——不是定时。用户的原话是「长时间不和宠物聊天」，
        所以判据是 `scheduler.decision.signals["idle"]` 那类空闲信号。

        实际用 `scheduler.evaluate()` 里已有的空闲计算：它把
        「距上次互动多久」映射成 0~1 的 idle 信号，档位决定多快拉满
        （安静档 30 分钟 = 用户说的"和之前设置的一样"）。

        ## 为什么单独一个循环，而不是塞进 `_on_autonomy_speak`

        抓一本书要串行发十几个 HTTP 请求（搜索 -> 目录 -> 章节），
        可能耗时十几秒。塞进"说话"那条路径会让宠物**卡着不说话**。

        所以：循环里**先抓**（`asyncio.to_thread`，不阻塞），
        抓到了把结果挂进 `_last_reading`，然后**再**触发一次自主发言 ——
        那时 `_take_reading_hint` 会把它取走当成话题。

        ## 失败必须静默

        书源失效是常态（免费站寿命短）。抓不到就跳过，**绝不打扰用户** ——
        用户不会想看到"宠物：我没找到书"。
        """
        rd_cfg = self.reader.config
        log.info(
            "网上阅读循环启动：空闲 %.0f 秒后触发，书源 %d 个，社区帖子 %s",
            rd_cfg.idle_after_s,
            len(self.reader.sources),
            "开" if rd_cfg.community_enabled else "关",
        )
        # 启动先等一会：刚开机就抓书没必要，而且会和 sidecar 初始化抢带宽
        await asyncio.sleep(60)

        while True:
            try:
                # 🔴 用**自己的**空闲阈值，不要借用自主发言的 idle_signal
                #
                # ## 这里踩过一个坑（2026-10-31 调试抓到）
                #
                # 第一版写的是：
                #
                #     if idle_seconds < rd_cfg.idle_after_s or idle_signal < 0.5:
                #
                # 但 `idle_signal` 的爬升速度由**活泼度档位**决定
                # （见 autonomy.py：`idle_after` 取 `tier.idle_after_s`，
                # 安静档是 30 分钟）。所以：
                #
                #   · 把阅读阈值调成 120 秒 -> `idle_seconds` 够了
                #   · 但 `idle_signal` 在 30 分钟前一直是 0.00
                #   · 两个条件 AND 起来 -> **永远不会触发**
                #
                # 而且日志里只显示「空闲 120 秒后触发」，看不出是被
                # idle_signal 卡住的 —— 典型的"配置看起来生效了，实际没有"。
                #
                # 正确做法：阅读是**独立行为**，它的触发条件就是
                # "用户多久没说话"，不该被"想不想主动搭话"的意愿分绑架。
                last = self.scheduler.last_interaction_at
                idle_seconds = max(0.0, time.monotonic() - last) if last else 0.0
                if idle_seconds < rd_cfg.idle_after_s:
                    await asyncio.sleep(min(60.0, rd_cfg.idle_after_s / 2))
                    continue

                # 免打扰 / 静音时不读（用户睡了就不该有动静）
                if self.scheduler.suppression_reason(include_disabled=False):
                    await asyncio.sleep(300)
                    continue

                # 🔴 让**模型自己决定**读什么、读多少（2026-10-31 用户要求）
                #
                # 用户原话：「我的意思是自己选一本书读，有时候会换着读，
                # 有时候会读很多章，比如一次几十章几万字。」
                #
                # 所以这里**不再直接调 `read_book()`** —— 那样是程序替它决定。
                # 改成：给它一段"你闲着，想看书吗"的提示，让它自己调
                # `read_book` / `list_books` 工具。
                #
                # 模型不调工具 = 这次不想读，那就什么都不做（不强迫）。
                chunk = await self._reading_via_model()
                if chunk is None:
                    # 模型没读（或者读完没留摘要）。这不是错误 ——
                    # 用户要的是"它自己决定"，不想读也是决定。
                    log.info("网上阅读：这一轮模型没去读（由它自己决定）")
                    await asyncio.sleep(max(600.0, rd_cfg.idle_after_s))
                    continue

                self._last_reading = chunk
                self._last_reading_at = time.monotonic()
                log.info(
                    "网上阅读：读完《%s》（%s，%d 字）—— 准备找机会聊聊",
                    chunk.title,
                    chunk.source,
                    chunk.chars,
                )
                await self.scheduler.maybe_speak()

                # 读完歇久一点：不要刚说完又去读下一本
                await asyncio.sleep(max(600.0, rd_cfg.idle_after_s))
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 这个循环绝不能死
                log.exception("网上阅读循环出错（已忽略，继续下一轮）")
                await asyncio.sleep(300)

    async def _reading_via_model(self) -> Any:
        """让模型自己决定要不要读、读什么。返回它读到的东西（可能 None）。

        ## 为什么不是"程序抓一章然后告诉模型"

        那是**程序主导**。用户要的是**宠物主导**：

        > 「自己选一本书读，有时候会换着读，有时候会读很多章」

        程序没法知道"今天想读三章还是三十章"，只有模型能判断。

        ## 做法

        发一轮**只给阅读工具**的对话，提示它「你闲着，想看书吗」。
        模型要么调 `read_book`，要么什么都不调（= 这次不读）。

        ## 🔴 为什么不复用 `_generate`（2026-10-31 踩坑）

        第一版写的是 `await self.ask(prompt)` —— 直接抛：

            AttributeError: 'Gateway' object has no attribute 'ask'

        因为 `ask` 是 **`Conversation`** 的方法（见上面 762 行），不是
        `Gateway` 的。而异常被 `except` 吞掉、退化成"模型没去读"，
        日志上看起来像是**模型自己决定不读** —— 实际是代码根本没跑通。
        这类"错误伪装成正常决策"的坑最难查：行为看着合理，只是永远不发生。

        ## 为什么不复用 `_generate` 的 agent loop

        `_generate` 是**面向用户说话**的：它会发 `pet.say.*`、写 history、
        跑收尾的 `conversation.finished`。而这次是**内部动作** ——
        用户不在场，不该看到气泡，也不该让"我闲着看书"进对话历史。

        所以这里自己跑一个小 loop：只挂阅读工具，最多两轮
        （一轮决定读什么，一轮看完给个反应 —— 反应我们不收，只为让它
        在调用链里闭合），然后把工具回调记下的 `BookChunk` 取出来。

        返回值的来源：模型调工具后，`reading_tools` 会回调
        `_reading_note_from_tool`，把内容记进 `self._reading_from_tool`。
        """
        # 🔴 联网/模块闸门（2026-11-02 补）
        #
        # ## 为什么这里要单独判
        #
        # 这个函数**不走 `_tool_list()`** —— 它自己 `build_reading_tools()`
        # 造一套只用阅读工具的小清单（因为主清单里还有 web_search 等，
        # 不该让"闲着看书"这个内部动作看到它们）。
        #
        # 而 `_tool_list()` 里有一道 `_web_enabled()` 闸门。绕过它就意味着：
        #
        #     设置页关掉「联网搜索」
        #     -> 主清单里的阅读工具确实消失了  ✅
        #     -> 但自主阅读循环**照样**能造一套出来去抓书  ❌ 假开关
        #
        # 读小说要联网（每章一个 HTTP 请求），所以必须受同一道闸门。
        #
        # ⚠️ `_web_enabled` 是 **Conversation** 的方法，不是 Gateway 的
        #    （门禁 `check-self-refs.py` 当场抓到，这已经是今天第五次）。
        if not self.conversation._web_enabled():
            log.debug("网上阅读：联网关着，本轮不读")
            return None
        if not self.modules.enabled("reading"):
            log.debug("网上阅读：小说阅读模块关着，本轮不读")
            return None

        prompt = (
            "你现在闲着，用户很久没跟你说话了。\n"
            "你可以自己去看点书——想读什么、读多少都由你决定。\n"
            "如果想读，就调 read_book（title 给书名，chapters 给这次读几章，"
            f"1~{reading_tools.MAX_CHAPTERS_PER_CALL} 章都行）。\n"
            "不想读也可以什么都不做，没人逼你。\n"
            "想先看看自己读过什么，可以调 list_books。"
        )
        # 每轮开始前清掉上一次的残留：否则上一轮读了、这一轮没读，
        # 会把这轮报成"读过了"（进度错位）。
        self._reading_from_tool = None

        try:
            from . import tools as tools_module

            reading_only = reading_tools.build_reading_tools(
                self.reader, on_read=self._reading_note_from_tool
            )
            brain_cfg = self.config.providers.get("brain", {})
            req = LLMRequest(
                system=(
                    "你是一只桌面宠物，此刻用户不在，你自己找事做。\n"
                    "你有一组阅读工具，可以自己决定要不要看书。\n"
                    "⚠️ 这是**内部动作**：不要跟任何人说话，不要输出寒暄、"
                    "不要描述你在做什么。要读就直接调工具；不想读就一个字都别说。"
                ),
                history=[],
                user_text=prompt,
                temperature=0.8,
                # 只够它说"我看看"或直接发工具调用。这里不需要长文 ——
                # 真正的内容是工具返回的，不是它写的。
                max_tokens=300,
                timeout_s=float(brain_cfg.get("timeout_s") or 30.0),
                # ⚠️ `_thinking_flag` 是 **Conversation** 的方法，不是 Gateway 的。
                #    这里连着踩了两次同一个坑（先是 `self.ask`），
                #    都是"看着像本类的方法、其实是另一个类的"。
                #    写这类内部调用前先确认归属，别凭印象。
                thinking=self.conversation._thinking_flag(brain_cfg),
                tools=tools_module.schemas(reading_only),
            )

            for _round in range(2):
                calls: list[dict[str, Any]] = []
                reasoning = ""
                async for item in self.brain.stream(req):
                    kind = item.get("kind")
                    if kind == "tool_calls":
                        raw = item.get("calls")
                        if isinstance(raw, list) and raw:
                            calls = [c for c in raw if isinstance(c, dict)]
                            reasoning = str(item.get("reasoning") or "")
                    elif kind == "error":
                        log.warning("网上阅读：模型返回错误 %s", item.get("message"))
                if not calls:
                    break

                # 执行并回填（和 `_execute_tool_calls` 同样的契约：
                # 每个 call_id 都要有一条结果，一条都不能少）。
                from .brains.base import ToolExchange

                results: list[ToolExchange] = []
                for call in calls:
                    content = await tools_module.run_tool(
                        reading_only,
                        str(call.get("name") or ""),
                        str(call.get("arguments") or ""),
                        # 🔴 必须传 bus（2026-11-02 改）。
                        #
                        # 原来这里写的是 `None`，理由是「内部动作不该在
                        # 状态条上显示搜索中」。但用户明确要求：
                        #
                        #   「状态栏要能在宠物自己搜书看的时候显示看书中，
                        #     这样我就知道她去看书了而不是发呆」
                        #
                        # 不传 bus 就**一个事件都不发**，状态条永远停在
                        # 「空闲」—— 用户看到的正是"她在发呆"。
                        #
                        # 现在主进程按 tool 名分流到 `reading` 档（橙色
                        # 「看书中」），不会误显示成「联网搜索中」。
                        self.bus,
                    )
                    results.append(
                        ToolExchange(
                            call_id=str(call.get("id") or ""),
                            name=str(call.get("name") or ""),
                            arguments=str(call.get("arguments") or ""),
                            content=content,
                            reasoning=reasoning,
                        )
                    )
                req.tool_results = results
                # 工具结果已经拿到了 —— 本轮的目的达成。
                # 第二轮只是让调用链闭合（有些模型不带结果会报 400），
                # 但**读到的内容已经由回调记下了**，所以拿到就够。
                if self._reading_from_tool is not None:
                    break
        except Exception:  # noqa: BLE001 —— 读不到不该让循环死
            log.warning("网上阅读：让模型决定时出错（已忽略）", exc_info=True)
            return None

        chunk = self._reading_from_tool
        self._reading_from_tool = None
        return chunk

    def _archive_reading_later(self, chunk: Any) -> None:
        """后台归档（fire-and-forget），失败只记日志。

        ## 为什么不直接 await `_archive_reading`

        这个回调在**工具执行链**里 —— 归档里有一次模型调用（几秒），
        await 会把整条工具链拖住，用户看着气泡转圈只是"它在归档"。

        所以扔进后台任务。⚠️ 任务引用要存下来：局部变量可能被 GC
        （asyncio 文档明确警告过），任务半路消失会变成"有时归档有时不归"。
        """
        task = asyncio.get_running_loop().create_task(self._safe_archive(chunk))
        self._archive_tasks.add(task)
        task.add_done_callback(self._archive_tasks.discard)

    async def _safe_archive(self, chunk: Any) -> None:
        try:
            await self._archive_reading(chunk)
        except Exception:  # noqa: BLE001 —— 归档失败不该影响读
            log.warning("阅读归档失败（已忽略）", exc_info=True)

    def _reading_note_from_tool(self, chunk: Any) -> None:
        """阅读工具读完后的回调：记下"读了什么"。

        ⚠️ 只**记下**，不立刻说话 —— 说什么、什么时候说由
        `_reading_via_model` + `maybe_speak` 决定。
        在工具回调里直接开口会导致"模型还在思考就插话"。

        ## 🔴 用户要求读的也归档（2026-11-21 修「知识库一直是空的」）

        ## 排查发现

        用户问「信息存储模块存哪了」→ 查下来 `pet-knowledge/`
        **完全是空的**。而日志里明明有一次完整的阅读：

            14:17:42.865  网上阅读：这轮是**用户要求**读的
            14:17:42.865  工具轮 1 完成，继续生成
            （读完《美食供应商》5 章 11271 字 —— 没有任何归档动作）

        ## 根因

        `_archive_reading` 只挂在**自主阅读事件**（`_event_read_book`，
        5578 行）上。而**用户在对话里让它读**走的是工具路径
        （`read_book` -> `_reading_note_from_tool`）——
        这条路只记 `self._reading_from_tool`，**没有归档**。

        结果：最该沉淀的"用户指定的书"反而没进知识库；
        只有它半夜自己随机找的书才会归档 —— 本末倒置。

        ## 修法

        回调里看 `_reading_from_dialog` 标记（工具调用解析时已置上，
        见 2284 行）：是用户要求读的 -> **当场归档**。

        ⚠️ 归档里有模型调用（几秒），放在回调里会不会卡住工具链？
            不会 —— 这个回调是 fire-and-forget 的同步登记，
            归档用 `asyncio.create_task` 后台跑，失败只记日志。
        """
        self._reading_from_tool = chunk

        # 归档判断用**独立标记**：`_reading_from_dialog` 会被
        # `_reading_hint_for_dialog` 提前消费掉（见 __init__ 里的排查记录）
        #
        # ## 🔴 两个类各有一个 `self`（2026-11-28 又踩一次）
        #
        # 置位发生在 `Conversation._execute_tool_calls`，那里 `self` 是
        # **Conversation**；而本方法是 **Gateway** 的 —— 读 `self._dialog_read_pending`
        # 读的是 Gateway 自己那份，永远是 False。
        #
        # 实测日志：`模型要求调用 read_book` -> `读了 2 章` -> `归档=不用`
        # —— 工具真调了，标记却没看到。
        #
        # 所以两边都要查。
        from_dialog = bool(
            getattr(self, "_dialog_read_pending", False)
            or getattr(self.conversation, "_dialog_read_pending", False)
        )
        log.info(
            "阅读回调：chunk=%s 归档=%s title=%s 字数=%s",
            "有" if chunk is not None else "无",
            "要" if from_dialog else "不用",
            getattr(chunk, "title", "?"),
            getattr(chunk, "chars", "?"),
        )
        if from_dialog and chunk is not None:
            # 两个标记一起清，别让下一轮误判
            for owner in (self, self.conversation):
                try:
                    owner._dialog_read_pending = False
                    owner._reading_from_dialog = False
                except Exception:  # noqa: BLE001
                    pass
            self._archive_reading_later(chunk)

    # ------------------------------------------------------------------ 事件：读书
    #
    # ## 为什么这两个 handler 在这里，而不是继续用独立循环
    #
    # 用户原话：「将整个搜索、看小说的功能作为自主行动中搜索小说功能的模块」。
    #
    # 之前 `_run_reading_forever` 是个**独立循环**：自己判空闲、自己 sleep、
    # 和事件引擎完全平行。后果是：
    #   · 它可能在事件正在执行时也开始读（两个行为叠一起）
    #   · 事件引擎的"同一时间不存在两个事件"管不到它
    #   · 权重/冷却这些调节手段全都用不上
    #
    # 现在改成事件：由 `EventEngine.pick()` 按权重抽，抽中才跑，
    # 跑的时候占槽（`duration_s`），槽里别的事件抽不到。

    async def _archive_reading(self, chunk: Any) -> None:
        """把读完的书归档进知识库（2026-11-05 用户要求）。

        ## 用户原话

        > 「宠物搜索完之后会对信息进行分析、总结、发散思维，这些都记在里面，
        >   比如小说读后的感觉等等」

        ## 三步

            ① 判断值不值得（短的不折腾，省一次模型调用）
            ② 让模型读一遍 -> (分析, 想法)
            ③ 存进知识库（同一个书名会累加成新版本，不覆盖）

        ## ⚠️ 章节区间要带进去

        `Revision` 记了 `chapter_from` / `chapter_to`。有了它，
        用户问「第 7 章那次我怎么想的」时才能落到**对应那版**，
        而不是永远给最新的（详见 `KnowledgeStore.revision_at`）。
        """
        store = getattr(self, "knowledge", None)
        if store is None:
            return
        if not self.modules.enabled("knowledge"):
            log.debug("知识归档：模块关着，跳过")
            return

        text = str(getattr(chunk, "text", "") or "")
        title = str(getattr(chunk, "title", "") or "").strip()
        if not title:
            return
        if not knowledge_analysis.should_analyze(text):
            log.debug(
                "知识归档：《%s》只有 %d 字，不值得单独总结，跳过",
                title, len(text),
            )
            return

        # ② 分析 + 想法
        analysis, thoughts, usage = await knowledge_analysis.analyze(
            text,
            brain=self.conversation.brain,
            title=title,
            kind="书" if getattr(chunk, "kind", "") == "book" else "内容",
        )

        # ③ 归档（同一本书累加成新版本）
        #
        # ⚠️ 书名归一化当 key：这样「天官赐邪」和「天官赐邪 」是同一本
        key = knowledge_mod.normalize_key(title)
        # 章节区间：`reading.py` 把本次读的第几章放在 extra 里（有就带）
        cf, ct = 0, 0
        try:
            extra = getattr(chunk, "extra", None) or {}
            cf = int(extra.get("chapter_from") or 0)
            ct = int(extra.get("chapter_to") or 0)
        except (TypeError, ValueError):
            cf, ct = 0, 0
        scope = f"第 {cf}~{ct} 章" if cf and ct else ""

        rev = store.upsert(
            key=key,
            title=title,
            category="reading" if getattr(chunk, "kind", "") == "book" else "other",
            source=str(getattr(chunk, "source", "") or ""),
            analysis=analysis,
            thoughts=thoughts,
            body=text,
            scope=scope,
            chapter_from=cf,
            chapter_to=ct,
            # 这次分析的真实用量（用户要看到成本）
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )
        if rev is not None:
            log.info(
                "知识归档：《%s》第 %d 版（%s）",
                title, rev.n, scope or "全文",
            )

    async def _event_read_novel(self, ctx: dict[str, Any]) -> Optional[str]:
        """事件「去网上看自己喜欢的小说」—— 让模型自己决定读什么。

        返回一句"它做了什么"（记进 event_log）；None = 没读成，不留痕迹。

        ## 为什么还是让模型决定，而不是程序抓一章

        用户原话：「我的意思是自己选一本书读，有时候会换着读，
        有时候会读很多章，比如一次几十章几万字」。

        这是**判断**，只有模型能做（今天想读三章还是三十章、换不换书）。
        程序只提供工具，不预设节奏。
        """
        # 模块关了就什么都不做（用户要的：关掉后只剩小黑盒杂谈）
        if not self.modules.enabled("reading"):
            log.debug("事件：小说阅读模块关着，跳过")
            return None

        chunk = await self._reading_via_model()
        if chunk is None:
            # 模型没调工具 = 这次不想读。不是错误（用户要"它自己决定"）。
            log.info("事件：这一轮模型没去读（由它自己决定）")
            return None

        self._last_reading = chunk
        self._last_reading_at = time.monotonic()
        log.info(
            "事件：读完《%s》（%s，%d 字）",
            chunk.title, chunk.source, chunk.chars,
        )
        # 🔴 阅读历史要进原文记忆（2026-11-02 用户要求）
        #
        # 用户原话：「原文记忆里面要保留它的阅读小说历史，比如，
        # 自己找到了一个好看的小说，或者是用户推荐下看了一本小说，
        # 检索提炼也要参与」。
        #
        # ⚠️ 用 `source` 区分来源，提炼时能看出"这本是自己找的还是用户推荐的"：
        #    read_book  -> 用户在对话里让它读的（`_reading_from_dialog`）
        #    idle       -> 它自己闲着找的
        self._remember_reading(chunk)
        # 📚 归档到知识库（2026-11-05 用户要求）
        #
        # 「宠物搜索完之后会对信息进行分析、总结、发散思维，这些都记在里面，
        #   比如小说读后的感觉等等」
        #
        # ⚠️ 放在 `_remember_reading` **之后**：记忆那条是轻量的（几百字），
        #    保证即使归档失败，"读过什么"也留了下来。归档要做一次模型调用，
        #    慢且可能失败 —— 不能让它挡住记忆。
        try:
            await self._archive_reading(chunk)
        except Exception:  # noqa: BLE001 —— 归档失败不该影响读
            log.warning("阅读归档失败（已忽略）", exc_info=True)
        return f"它自己读了《{chunk.title}》（{chunk.chars} 字）"

    async def _event_read_community(self, ctx: dict[str, Any]) -> Optional[str]:
        """事件「去小黑盒看看大家在聊什么」—— 轻量看帖子，不落盘。

        用户原话：「看小黑盒杂谈那个还是30分钟触发，不和这个在一个模块，
        那个属于是事件模块中用户30分钟不与宠物聊天，宠物自动触发」。

        ⚠️ 和小说阅读的区别（用户特意强调分开）：
          · 小说  -> 要下载、占盘、几分钟
          · 杂谈  -> 只读网页、不落盘、几十秒
        """
        chunk = await self.reader.read_post(self._reading_search, self._reading_fetch)
        if chunk is None:
            log.info("事件：这轮没读到社区帖子")
            return None

        self._last_reading = chunk
        self._last_reading_at = time.monotonic()
        log.info("事件：读了帖子《%s》（%d 字）", chunk.title[:30], chunk.chars)
        # 帖子不落盘（读完就没必要留），但**也要进记忆**：
        # 不然它看了半天，下一轮对话完全不记得看过什么。
        self._remember_reading(chunk)
        return f"它翻了翻社区杂谈，看到《{chunk.title[:24]}》"

    async def _event_fetch_stickers(self, ctx: dict[str, Any]) -> Optional[str]:
        """事件「上网给自己找几张表情包」（2026-11-03 用户要求）。

        ## 用户原话

        > 「宠物也拥有能自己上网补充自己的表情包，小黑盒、B站评论区、
        >   抖音评论区，网上搜索都可以，就是给于它下载的功能，
        >   这个下载功能也做成模块，搜索模块搜索到之后，
        >   它自己分辨下载标注就好了」

        ## 这里只负责"下"，不负责"标"

        标注由 `_run_sticker_label_forever` 那个循环做（它一次标一张，
        不占事件槽）。这样分工的好处：下载很快（几秒），标注很慢
        （每次一次模型调用）—— 混在一起会让事件占槽很久。

        下载完的新图会进 `stickers/_inbox/`，标注循环下次扫到就处理。
        """
        n = await self._fetch_stickers_once()
        if n <= 0:
            return None
        return f"它上网给自己找了 {n} 张表情包"

    def _remember_reading(self, chunk: Any) -> None:
        """把"读了什么"写进原文记忆，供检索/提炼使用（2026-11-02 用户要求）。

        用户原话：「原文记忆里面要保留它的阅读小说历史，比如，
        自己找到了一个好看的小说，或者是用户推荐下看了一本小说，
        检索提炼也要参与」。

        ## 为什么写成 assistant 轮而不是单独一张表

        记忆库的检索/提炼全都是围绕**对话轮**做的（`remember_turn` ->
        嵌入 -> 提炼事实）。单独开一张"阅读历史表"的话，
        检索和提炼都得再写一套，而且"聊到那本书时能不能想起来"
        还要自己实现相似度 —— 复用现成的轮次是最省事且效果最直接的做法。

        ## ⚠️ 文本要带"这是我读的"而不是冒充对话

        写成普通 assistant 轮会让模型以为**它跟用户说过这句话**，
        下轮可能说「我上次跟你提过这本书」。所以开头明确写
        「（我读了…）」，让它分得清"我读过"和"我说过"。

        ## 🔴 截断必须落在**句子边界**（2026-11-02 修，用户当场发现）

        原来这里是 `chunk.text[:600]` —— 生切。实测写进去的一条长这样：

            （我读了书《诡秘之主》——我自己找的）
            第三十三章 "开关"… 第三十四章 预付的报酬…据说他制造的秘

        结尾停在「秘」字上。用户翻记忆时看到就问：「最新一条是没说完话吗」。

        **它确实像没说完** —— 而且这个印象会传到模型那里：那一轮回复
        是紧接在这条记忆后面生成的，模型看到一段断掉的话，
        可能跟着"补全"或者说话说一半。

        修法：`_clip_at_sentence()` —— 从 600 字往回找最近的句末标点
        （。！？…"』），在它后面截断。找不到才硬切（并补省略号）。
        """
        if self.memory is None:
            return
        try:
            from_dialog = bool(getattr(self, "_reading_from_dialog", False))
            kind_word = "书" if getattr(chunk, "kind", "book") == "book" else "帖子"
            who = "用户推荐我读的" if from_dialog else "我自己找的"
            body = _clip_at_sentence(str(getattr(chunk, "text", "") or ""), 600)
            text = f"（我读了{kind_word}《{chunk.title}》——{who}）\n{body}"
            # ⚠️ `session_id` 在 **Conversation** 上（gateway.py:464），不在 Gateway。
            #    这是反复出现的「属性在另一个类上」—— 门禁 `check-self-refs.py`
            #    只查方法不查属性，所以这类错误它抓不到，只能靠运行时报错。
            #    写跨类属性前先确认归属，别凭印象。
            self.memory.remember_turn(self.conversation.session_id, "assistant", text)
            log.info("记忆：阅读历史已写入（%s《%s》）", who, chunk.title)

            # 🔴 还要**提炼成事实**，否则检索根本命中不了（2026-11-02）
            #
            # 用户原话：「检索提炼也要参与」。
            #
            # ## 为什么光写原文记忆不够
            #
            # 记忆库是**两层**的：
            #
            #     原文记忆 `recent_turn`   -> 只在"最近记忆"那一段整段注入
            #     检索记忆 `search_memory` -> 按相关度挑几条注入（提炼后的短句）
            #
            # 而 `_retrieve_hits()` 走的是**检索记忆**（`search_memory`）——
            # 原文那层只有"最近 N 轮"会露脸，过了窗口就再也想不起来。
            #
            # 所以只写原文的话：今天读的书，明天聊起来它完全不记得。
            #
            # `_extract_in_background` 会把内容压成几条事实写进检索层，
            # 之后用户提「夜玄」就能命中「它读过《夜玄》」。
            #
            # ⚠️ 用 `create_task` 不 await：提炼要调一次模型（约 1~3 秒），
            #    不该让阅读事件多等。失败也不影响阅读本身。
            #
            # ⚠️ `_extract_in_background` 是 **Conversation** 的方法（gateway.py:2482），
            #    不是 Gateway 的 —— 门禁 `check-self-refs.py` 当场抓到。
            #    这是今天第四次「方法在另一个类上」，门禁每次都拦住，
            #    但没有一次是我自己先发现的。写跨类调用前必须查归属。
            asyncio.get_running_loop().create_task(
                self.conversation._extract_in_background("", text)
            )
        except Exception:  # noqa: BLE001 —— 记忆失败不该影响阅读
            log.warning("记忆：阅读历史写入失败（已忽略）", exc_info=True)

    async def _reading_search(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """给 `Reader.read_post` 注入的搜索函数。

        ⚠️ 复用现成的工具层（`tools._web_search`），不另写一套。
        另写的话搜索策略/反爬处理全都要再维护一遍。
        """
        try:
            raw = await tools._web_search({"query": query, "limit": limit})
        except Exception:  # noqa: BLE001
            return []
        return _parse_search_text(raw)

    async def _reading_fetch(self, url: str) -> str:
        """给 `Reader.read_post` 注入的抓取函数。"""
        try:
            return await tools._web_fetch({"url": url})
        except Exception:  # noqa: BLE001
            return ""

    async def _run_autosnap_forever(self) -> None:
        """
        「自己偶尔截一帧看一眼」（2026-10-18 用户给的数字）。

        节奏由 `Tier.screenshot_interval_s` 决定（好奇 30 分钟 / 自言自语 10 分钟），
        且**必须**用户已开「允许偶尔截图」—— 档位永远不能自己打开权限。

        ⚠️ 和"看屏幕循环"（`vision.run_forever`）是两件事：
              vision 循环   按 interval_s 抓帧、比指纹、有变化才分析
              这个循环      **到点主动截一帧**，不管画面有没有变化
        用户要的是后者（"30分钟截一次图聊天"），所以不能指望前者。
        """
        log.info("自主截图循环启动（节奏由活泼度档位决定）")
        while True:
            try:
                # 每 30 秒看一次"到点没有"。判定本身是纯计算，很便宜。
                await asyncio.sleep(30.0)
                # 念经的"注意力 hold"到期检查（2026-10-18）：3 分钟没搭话就回自己身上。
                # 挂在这个 30 秒循环里，而不是再起一个任务 —— 它本来就是周期性的。
                self.monologue_hold_expired()
                due, why = self.scheduler.screenshot_due()
                if not due:
                    log.debug("自主截图：不截 —— %s", why)
                    continue
                log.info("自主截图：到点，抓一帧看看（%s）", why)
                # wait=False：**忙就跳过，不排队**（2026-10-18 单飞）。
                # 排队解决不了排队 —— 每 2 分钟堆一个 15 秒的请求，队列只会越来越长。
                result = await capture_and_describe(self.config, wait=False)
                self.scheduler.mark_autosnap()
                if not result.ok:
                    log.info("自主截图：没看懂（%s）—— 这次跳过", result.message)
                    continue
                # 🔴 免打扰时：**只截图，不说话**（2026-11-04 用户要求）
                #
                # 用户原话：「开启之后宠物不再出声和显示气泡，但是如果用户
                # 开启了自主截图功能，那么宠物每隔半小时会截一张图，等待
                # 用户关闭免打扰之后可以立刻根据免打扰时宠物截的图来对话。」
                #
                # 所以这里把结果**存进待用队列**，不 `speak_autonomously`。
                # 用户关掉免打扰时由 `_flush_pending_snaps()` 取出来聊。
                if self.scheduler.muted:
                    """
                    🔴 免打扰中：**截图立刻进原文记忆**（2026-11-15 用户要求）

                    ## 用户原话

                    > 「免打扰的时候截的图片也要保存到原文记忆里面，
                    >   和之前的截图对话和宠物自己截图一样，在记忆管理中的
                    >   原文记忆里面能看到图片」

                    ## 改之前是什么样

                    原来这里只往**内存队列** `_pending_snaps` 里塞一份：

                        self._pending_snaps.append({...})

                    然后等用户关掉免打扰，`_flush_pending_snaps()` 拿最新那张
                    去开口（`speak_autonomously(image=...)`），那时才入库。

                    **问题**：免打扰可能开一整天。那期间：
                      · 库里没有这些图 -> 记忆管理里看不到
                      · 进程被关掉（重启/关机）-> 队列没了，图**彻底丢失**
                      · 用户想回头看"它在我免打扰时看到了什么" -> 看不了

                    ## 现在怎么做

                    **当下就写一条 assistant 记录**（带原图 BLOB）。
                    这样：
                      · 记忆管理里立刻能看到
                      · 进程重启也不会丢
                      · 关掉免打扰时仍然照旧开口（那条后续回复不带图，
                        避免同一张图存两次 —— 见 `_flush_pending_snaps`）

                    ⚠️ 文字用"免打扰期间截的一帧"这种**如实**的说法，
                       不要假装是对话回复 —— 用户翻记忆时得能分辨出
                       "这条是它自己截的，不是我说的什么"。
                    """
                    self._remember_dnd_snap(result)
                    self._pending_snaps.append(
                        {
                            "description": result.description,
                            "image": result.image,
                            "titles": list(result.titles or ()),
                            "at": time.time(),
                        }
                    )
                    # 队列上限：免得挂机一整天攒几十张在内存里
                    # （每张几十 KB，20 张约 1~2 MB，可接受）
                    if len(self._pending_snaps) > 20:
                        self._pending_snaps.pop(0)
                    log.info(
                        "自主截图：免打扰中，只截图不说话（待用 %d 张）",
                        len(self._pending_snaps),
                    )
                    continue
                await self.conversation.speak_autonomously(
                    {
                        "source": "autosnap",
                        "context_hint": describe_for_prompt(result),
                        "stage_direction": stage_direction_for_self(result),
                        "screen": result.description,
                    },
                    # 原图进原文记忆（BLOB，用户要求"图片放进数据库存储"）。
                    # mime 不用操心：`store.remember_turn` 会按字节魔数归一化。
                    image=result.image,
                    image_mime="image/jpeg",
                )
                # 记下"刚说完截图的话"：接下来 60 秒内不许自主搭话
                # （2026-10-18 用户规则：截图优先，且截图说完 1 分钟内不搭话）。
                self._last_screen_speak_at = time.monotonic()
            except asyncio.CancelledError:
                log.info("自主截图循环已停止")
                raise
            except Exception:  # noqa: BLE001 —— 单轮异常不能让这个循环死
                log.exception("自主截图循环单轮异常（已忽略，继续）")

    async def serve_forever(self) -> None:
        await self.server.serve_forever()

    # ------------------------------------------------------ 随机事件循环（2026-10-17）
    #
    # 用户要求：「不定时的随机事件也写进去…顺便将随机事件列为重点功能」

    def _events_day_start(self, now: float) -> float:
        """今天 0 点的时间戳（日上限按自然日算，不按滚动 24 小时）。"""
        st = time.localtime(now)
        return time.mktime((st.tm_year, st.tm_mon, st.tm_mday, 0, 0, 0, 0, 0, -1))

    async def _ask_model_once(self, prompt: str, max_tokens: int = 80) -> str:
        """问模型一句话，收全文返回（不走流式、不写历史）。

        ## 为什么不用 `brain.complete`

        `Brain` 抽象基类**只有 `stream`**（见 `brains/base.py`）。
        加一个 `complete` 会让每个 provider 都得实现两遍，
        而这里只需要"拼出全文"这一个能力 —— 所以就地收集流。

        ⚠️ 这个调用**不写 history、不触发 pet.say.***：它是内部判断
        （"我还缺什么""怎么催他"），不是对用户说的话。
        混进历史会污染对话，用户会看到"它刚才莫名其妙说了句缺什么"。
        """
        req = LLMRequest(
            system="你是一个判断助手。只按用户要求回答，不要寒暄、不要解释。",
            history=[],
            user_text=prompt,
            temperature=0.3,   # 判断类任务要稳，不要发散
            max_tokens=max_tokens,
            timeout_s=20.0,
        )
        parts: list[str] = []
        try:
            async for event in self.brain.stream(req):
                # StreamEvent 的形状见 brains/base.py：有 delta 字段就收
                delta = getattr(event, "delta", None)
                if delta:
                    parts.append(str(delta))
        except Exception:  # noqa: BLE001 —— 判断失败由调用方决定怎么退化
            log.debug("内部判断调用失败（已忽略）", exc_info=True)
            return ""
        return "".join(parts).strip()

    async def _run_curiosity(self, ctx: dict[str, Any]) -> Optional[str]:
        """好奇的自主搜索（2026-10-25 从独立流程并进事件模块）。

        用户原话：

        > 「好奇不在只对用户好奇，而是对未知的知识与事物，如若联网搜索开启，
        > 允许宠物自行搜索联网信息，它将不定时的自由搜索信息满足自己的好奇心，
        > 信息搜索有可能一连串不断的搜索直到它满足或者感到无聊」

        > 「连串搜索只有在宠物搜不到想要的信息，比如搜索2012年的末日预言，
        > 但找不到是谁说的，哪里说的，那些媒体报道的，有哪些要点，它就会去自己搜索。」

        > 「搜索关闭时，进行连续的10次催促…10次后宠物失去耐心，退出好奇回到无聊状态。」

        ## 两条分支

        ```
        搜索开启 -> 信息补全驱动的连串搜索（最多 5 轮）
        搜索关闭 -> 催用户 10 次（间隔随机 7~60 秒，总 250/400 秒）
        ```

        ## ⚠️ 这个 handler 在**事件槽里**跑

        所以它执行期间：别的随机事件抽不到、精力判定也不会打断它。
        这正是用户要的「同一时间不存在两个事件」。

        ## 返回值

        返回一句"它做了什么"（记进 event_log）；返回 None = 没做成，不留痕迹。
        """
        search = ctx.get("search")
        if search is None:
            return None

        # ① 先挑一个好奇的对象。
        #
        # 优先用"自己的兴趣"（从对话里长出来的），没有就退回一个通用方向。
        # ⚠️ 不能空手去搜 —— 没有 topic 就没有第一轮的 query。
        interests = [str(t).strip() for t in (ctx.get("interests") or []) if str(t).strip()]
        topic = interests[0] if interests else "最近有什么新鲜事"

        # ② 注意力分叉（2026-10-25）。
        #
        # 用户原话：「在好奇状态下，注意力在宠物自己时，它会自己去搜索信息，
        # 在用户时，它会和用户聊天聊用户自己的故事。」
        #
        # ⚠️ 这是**按概率倾斜**，不是硬 if：注意力 0.9 -> 90% 自己查；
        #    0.5 -> 各一半。硬分叉会让行为非常机械。
        attention = float(self.conversation.subjectivity.attention)
        focus = choose_focus(attention, rng=self.events.rng)
        log.info("好奇：注意力 %.2f -> %s", attention, focus)

        if focus == FOCUS_USER:
            # 注意力在你身上：去缠你，而不是自己查。
            return await self._ask_user_about(topic)

        # ③ 搜索关着 -> 催用户（而不是硬搜，那样会被 tools 拒绝并留一条警告）
        #
        # ⚠️ `_web_enabled` 定义在 **Conversation** 上（它读 config 里的搜索模式），
        #    不是 Gateway。写成 `self._web_enabled()` 会 AttributeError ——
        #    和 2026-10-17 那次 `_interest_topics` 是同一个坑（见上面 ctx 的注释）。
        if not self.conversation._web_enabled():
            return await self._nag_for_search(topic)

        # ④ 搜索开着 -> 连串搜索（缺口驱动）
        session = CuriositySession(topic=topic, rng=self.events.rng)
        log.info("好奇：开始查「%s」（最多 %d 轮）", topic, session.max_rounds)

        while session.wants_more():
            query = session.next_query()
            try:
                result = await search(query, 6)
            except Exception:  # noqa: BLE001 —— 搜不到不算崩
                log.warning("好奇：搜索「%s」失败（已忽略）", query, exc_info=True)
                break
            # 让模型判断"还缺什么"。这一步是连串搜索的**唯一驱动力**：
            # 规则判不出"谁说的/哪里说的"这种语义缺口，只有模型能。
            gap = await self._ask_gap(topic, result)
            rnd = session.record(query, result, gap)
            log.info("好奇：%s", rnd)
            # 搜索过程中"自己决定要不要截图"（2026-10-25）。
            #
            # 用户原话：「搜索时由宠物自己决定是否自主截图记录获取图片信息」。
            #
            # ⚠️ 只在**第一轮之后**才考虑：第一轮刚搜完时还没有"要不要记下来"
            #    的语境。而且截图有隐私闸门，抓不到就算了，绝不重试。
            if rnd.gap and len(session.run.rounds) == 1:
                await self._maybe_snap_while_curious(topic)
            if not rnd.gap:
                break

        run = session.finish()
        log.info("好奇：%s", run)
        return f"它自己上网查了「{topic}」（{len(run.rounds)} 轮，{run.ended_by}）"

    async def _ask_user_about(self, topic: str) -> Optional[str]:
        """注意力在用户那边时的好奇：去缠用户（2026-10-25）。

        用户原话：

        > 「对用户好奇时，它会时不时的截图来询问用户在干什么，**捣乱**，
        > 比如输出乱七八糟的如意大利面拌42号混凝土等胡言乱语但一本正经的事情
        > 来吸引用户注意力。」

        ## 两种表现，随机选

        ```
        截图问他在干嘛    -> 先抓一帧看一眼，再顺着画面问
        胡言乱语捣乱      -> 一本正经说荒诞的话吸引注意（不可关闭）
        ```

        ⚠️ 截图有隐私闸门（`privacy` 规则），抓不到就退回胡言乱语。
        ⚠️ 胡言乱语**不可关闭**（用户明确要求），所以没有开关。
        """
        # 一半概率尝试截图（要看用户此刻在干嘛），一半直接捣乱
        try_snap = self.events.rng.random() < 0.5
        screen = ""
        if try_snap:
            try:
                result = await capture_and_describe(self.config, wait=False)
                if result.ok:
                    screen = describe_for_prompt(result)
                    log.info("好奇（对用户）：看了一眼屏幕")
            except Exception:  # noqa: BLE001 —— 截图失败就退回捣乱
                log.debug("好奇：截图失败（已忽略）", exc_info=True)

        if screen:
            prompt = ask_user_prompt(topic) + f"\n\n你看到用户屏幕上：{screen}"
        else:
            # 胡言乱语：素材随机挑，提示词里写清"你在故意瞎说逗他"
            seed = nonsense_seed(self.events.rng)
            prompt = nonsense_prompt(seed)
            log.info("好奇（对用户）：捣乱 —— %s", seed)

        try:
            line = await self._ask_model_once(prompt, max_tokens=100)
        except Exception:  # noqa: BLE001
            line = ""
        if not line:
            return None
        try:
            await self.conversation.speak_verbatim(line, reason="curious_user")
        except Exception:  # noqa: BLE001 —— 说不出来也不算失败
            log.debug("好奇：对用户说话失败（已忽略）", exc_info=True)
        return f"它好奇你，{('看了你的屏幕' if screen else '一本正经地说了句胡话')}"

    async def _maybe_snap_while_curious(self, topic: str) -> None:
        """搜索过程中"自己决定要不要截图"（2026-10-25）。

        用户原话：「搜索时由宠物自己决定是否自主截图记录获取图片信息」。

        ## "自己决定"怎么落地

        不是每次都截，而是**按概率 + 看有没有东西可截**：

            · 50% 概率尝试（用户说的是"自己决定"，不是"每次必截"）
            · 用户没开「允许偶尔截图」-> 直接放弃（隐私闸门优先）
            · 截图失败/看不懂 -> 放弃，不重试

        ⚠️ 截到的图**不发给模型**（这里只是"记录获取图片信息"）——
        好奇心是自己在查资料，不是拿屏幕去问用户。图存进原文记忆即可。
        """
        if self.events.rng.random() >= 0.5:
            return
        if not self.config.screenshot.get("enabled", True):
            log.debug("好奇：截图开关关着，跳过自主截图")
            return
        try:
            result = await capture_and_describe(self.config, wait=False)
        except Exception:  # noqa: BLE001 —— 截图失败绝不能影响搜索
            log.debug("好奇：自主截图失败（已忽略）", exc_info=True)
            return
        if not result.ok:
            log.debug("好奇：自主截图没看懂（%s）", result.message)
            return
        log.info("好奇：顺手记了一张图（%s）", (result.description or "")[:40])


    async def _ask_gap(self, topic: str, result: str) -> str:
        """问模型"关于这个话题你还缺什么"。

        ⚠️ 这一步失败**不能中断搜索**：返回空串表示"够了"，
        退化成"只搜一轮"——比整个好奇流程崩掉好。
        """
        try:
            reply = await self._ask_model_once(gap_prompt(topic, result), max_tokens=60)
        except Exception:  # noqa: BLE001 —— 判断缺口失败就当"够了"
            log.debug("好奇：判断缺口失败（当作已补齐）", exc_info=True)
            return ""
        text = str(reply or "").strip()
        # 模型被要求"够了就只输出一行：够了"，这里两种都认
        if not text or text in ("够了", "够了。") or text.startswith("够了"):
            return ""
        # 只取第一行，避免它写一大段
        return text.splitlines()[0].strip()

    async def _nag_for_search(self, topic: str) -> Optional[str]:
        """搜索关闭时催用户开（10 次，间隔随机）。

        用户原话：

        > 「每次催促要等上次催促优先语音判断过去20秒后再次进行催促，共催促10次，
        > 10次后宠物失去耐心，退出好奇回到无聊状态。」

        > 「这20和40秒我觉得用随机值好，最低不滴7秒，最高不高于60秒，
        > 语音与文本总等待时间设为250秒和400秒，分属9轮等待。」

        ## ⚠️ 这里会**长时间占槽**（最长约 400 秒）

        这是有意的：它正在缠着用户开搜索，本来就不该同时去唱歌。
        但 `EventSpec.duration_s` 必须给够（现在给 15 分钟），否则会被超时兜底掐断。
        """
        has_tts = bool(self.config.providers.get("tts", {}).get("enabled", False))
        session = NagSession(has_tts=has_tts, rng=self.events.rng)
        log.info(
            "好奇：联网关着，准备催用户 %d 次（总等待约 %.0f 秒）",
            session.max_nags,
            sum(session.waits),
        )

        for idx in range(session.max_nags):
            style = session.next_nag()
            try:
                text = await self._ask_model_once(nag_prompt(style, has_tts), max_tokens=60)
            except Exception:  # noqa: BLE001 —— 生成失败就用一句兜底
                text = ""
            line = str(text or "").strip().splitlines()[0] if str(text or "").strip() else ""
            if not line:
                line = "就让我查一下嘛，一下就好。"
            # 说出来（走真实的说话链路，用户能听见/看见）
            #
            # ⚠️ `speak_verbatim` 定义在 **Conversation** 上，不是 Gateway。
            try:
                await self.conversation.speak_verbatim(line, reason="nag_search")
            except Exception:  # noqa: BLE001 —— 说不出来也不能中断催促
                log.debug("好奇：催用户的话没说出来（已忽略）", exc_info=True)
            if not session.wants_more():
                break
            wait = session.wait_seconds()
            log.info("好奇：第 %d 次催完，等 %.0f 秒", idx + 1, wait)
            await asyncio.sleep(wait)

        session.finish()
        # 失去耐心 -> 回无聊（用户原话）
        self.state.switch(BORED, "催了 10 次仍没开联网，失去耐心")
        return f"它想查「{topic}」，催了你 {len(session.run.nags)} 次没成，最后没耐心了"

    async def _run_sticker_label_forever(self) -> None:
        """给用户新放进来的表情包打标注（2026-11-02 用户要求）。

        ## 用户原话

        > 「用户自己放，放完之后让宠物熟悉下，自己个图片的内容打标注，
        >   这样用的时候就能看标识自己选用了」

        ## 做什么

        每隔一段时间扫一遍 `pet-media/stickers/_inbox/`（以及任何
        `stickers/` 下**没有标注**的图），逐张：
          ① 视觉模型看图 -> 分类（happy/sad/speechless/ignore/other）+ 描述
          ② 写标注
          ③ 有明确分类就挪进 `stickers/<emotion>/`

        ## ⚠️ 一次只标一张

        每张图都是一次模型调用（有成本）。一次标一堆会：
          · 烧钱（用户可能一次丢了 200 张）
          · 占住模型（那期间对话会慢）
        所以每轮只标一张，隔一段时间再标下一张 —— 慢慢来，不着急。

        ## ⚠️ 没有新图时**什么都不做**

        绝大多数时间 `_inbox` 是空的。那时这个循环应该**零开销**：
        只读一次索引（内存里的），不发任何请求。
        """
        log.info("表情包标注循环启动（有新图才动）")
        # 启动先等一会：刚开机时视觉模型/SQLite 都在初始化，别抢资源
        await asyncio.sleep(120)

        while True:
            try:
                # 🔴 模块总开关（2026-11-07）：表情包功能整体关掉时不标注
                #
                # 标注是**要花钱的**（每张一次视觉模型调用）。关掉表情包
                # 还继续烧钱标注，用户会觉得"我明明关了它还在后台跑"。
                if not self.modules.enabled("stickers"):
                    await asyncio.sleep(600)
                    continue
                pending = self.media.unlabeled()
                # 只看表情包（images/ 下的是对话图，已经有描述了）
                pending = [it for it in pending if it.path.startswith("stickers/")]
                if not pending:
                    await asyncio.sleep(600)
                    continue

                # 🔴 批量并发标注（2026-11-06 用户要求"多线程分类"）
                #
                # ## 为什么改并发
                #
                # 用户一次放了 **2271 张**表情包。原来一次标一张、每张歇 30 秒：
                #
                #     2271 × (1 秒模型调用 + 30 秒 sleep) ≈ 20 小时
                #
                # 那等于永远标不完，宠物永远用不上新素材。
                #
                # ## 并发数怎么定
                #
                # 8 路：实测视觉模型单次约 1~2 秒，8 路并发能在
                # 40 秒左右标完 200 张。再高容易撞限流（429），
                # 反而更慢（重试 + 退避）。
                #
                # ⚠️ 用 `Semaphore` 而不是"一次发 2271 个任务" ——
                #    后者会把内存和连接池打爆。
                #
                # ⚠️ 每批只取 `LABEL_BATCH` 张：一批标完再取下一批。
                #    一次性把 2271 个任务全排进事件循环，取消时很难收干净。
                done = await self._label_batch(pending[: self.LABEL_BATCH])
                if done == 0:
                    # 一张都没标成（视觉模型不可用）—— 歇久一点再试，
                    # 别在那儿空转烧 CPU。
                    log.info("表情包标注：这一批一张都没标成，15 分钟后再试")
                    await asyncio.sleep(900)
            except asyncio.CancelledError:
                log.info("表情包标注循环已停止")
                raise
            except Exception:  # noqa: BLE001 —— 这个循环绝不能死
                log.exception("表情包标注单轮异常（已忽略）")
                await asyncio.sleep(600)

    #: 每批并发标注多少张（见 `_label_batch` 的说明）
    LABEL_BATCH = 64
    #: 同时最多几个模型调用
    LABEL_CONCURRENCY = 8

    async def _label_batch(self, items: list[Any]) -> int:
        """并发标注一批表情包。返回**成功**的张数。

        ## 为什么把 `move_to_emotion` 放在锁里

        `self.media._items` 是普通 dict，而 `move_to_emotion` 会
        `pop` + 重新插入 + `save()`。8 个协程同时改它会撞
        "dictionary changed size during iteration"。

        `to_thread` 里的模型调用**不占锁**（那是纯 IO，慢），
        只有最后几行改索引时才进锁 —— 所以并发度不受影响。
        """
        if not items:
            return 0

        sem = asyncio.Semaphore(self.LABEL_CONCURRENCY)
        lock = asyncio.Lock()
        ok = 0
        # 类别每批只算一次（`categories()` 要遍历目录，别每张都算）
        known_cats = self.media.categories()

        async def _one(item: Any) -> bool:
            nonlocal ok
            async with sem:
                path = self.media.root / item.path
                try:
                    data = await asyncio.to_thread(path.read_bytes)
                except Exception:  # noqa: BLE001
                    log.info("表情包标注：读不到 %s，跳过", item.path)
                    return False
                try:
                    emo, caption, why = await asyncio.to_thread(
                        media_vision.label_sticker,
                        data,
                        self.config,
                        categories=known_cats,
                    )
                except Exception as exc:  # noqa: BLE001
                    log.info("表情包标注出错（%s），跳过 %s", type(exc).__name__, item.path)
                    return False
                if not caption:
                    log.debug("表情包标注失败（%s）：%s", why or "未知", item.path)
                    return False
                # ⚠️ 只有改索引这几行进锁（见本方法的说明）
                async with lock:
                    self.media.annotate(item, caption, by="auto")
                    if emo and emo != "other":
                        self.media.move_to_emotion(item, emo)
                    ok += 1
                return True

        try:
            await asyncio.gather(*(_one(it) for it in items), return_exceptions=True)
        except asyncio.CancelledError:
            raise
        if ok:
            log.info(
                "表情包标注：这批 %d 张里标成 %d 张（并发 %d）",
                len(items), ok, self.LABEL_CONCURRENCY,
            )
        return ok

    async def _fetch_stickers_once(self) -> int:
        """上网上找一批表情包下载下来。返回成功下载的张数。

        ## 用户原话

        > 「宠物也拥有能自己上网补充自己的表情包，小黑盒、B站评论区、
        >   抖音评论区，网上搜索都可以，就是给于它下载的功能，
        >   这个下载功能也做成模块，搜索模块搜索到之后，
        >   它自己分辨下载标注就好了」

        ## 流程

            搜索 -> 挑图片 URL -> 下载 -> 标注 -> 入库

        ## ⚠️ 三道闸门，缺一不可

          ① 模块 `stickers` 开着（默认关，用户要显式打开）
          ② `search` 模块开着（下载要靠 web_search 找图源）
          ③ 联网真的可用（`_web_enabled`）

        ## ⚠️ 失败要安静

        网上的图源极不稳定（防盗链、404、被墙）。任何一个环节失败
        都只是"这次没下成"，**不打扰用户** —— 和书源失效同一个取舍。
        """
        if not self.modules.enabled("stickers_download"):
            log.debug("表情包下载：模块关着")
            return 0
        if not self.conversation._web_enabled():
            log.debug("表情包下载：联网关着")
            return 0

        import random as _random

        # 🔴 搜索词可以配置（2026-11-05 用户要求）
        #
        # 「找找 deepseek 的蓝色女仆形态可爱的表情包」—— 这种"想要什么形象"
        # 是**用户偏好**，模型判断不了（它不知道用户喜欢什么画风）。
        # 所以做成配置项 `autonomy.sticker_search_queries`。
        #
        # ⚠️ 配了就用配的，没配才用默认那三条泛化词（见 `search_queries`）。
        try:
            custom_queries = self.config.autonomy.get("sticker_search_queries") or []
            if not isinstance(custom_queries, list):
                custom_queries = []
        except Exception:  # noqa: BLE001
            custom_queries = []
        candidates = sticker_fetch.search_queries(custom_queries)
        # 🔴 多个搜索词**都试一遍**，不是随机挑一个（2026-11-05 实测改）
        #
        # ## 原来的问题
        #
        # 随机选一个词，而实测每个词只返回 **2 个 URL**，其中大多是
        # 抖音/B站那种动态渲染的页面（抓不到图）。于是：
        #
        #     选中能抓到图的词 -> 下到几张
        #     选中抓不到的词   -> 0 张，这一轮白跑
        #
        # 命中率只有 1/3 左右。而"补充表情包"这件事本来就是慢慢攒的，
        # 每次白跑一轮要等 6 小时（事件冷却）。
        #
        # ## 现在
        #
        # 按顺序试每个词，**够了就停**。词通常只有 2~3 个，
        # 多搜一两次的代价远小于"白跑一轮"。
        #
        # ⚠️ 顺序也重要：先试用户**自己写的**词（他现在最想要那些），
        #    再退到默认词（如果配的词都搜不到）。
        got = 0
        tried_queries: list[str] = []
        for query in candidates:
            if got >= sticker_fetch.MAX_PER_ROUND:
                break
            tried_queries.append(query)
            got += await self._fetch_from_query(query, got)
        if got:
            log.info(
                "表情包下载：这轮下了 %d 张（试过：%s），等标注循环处理",
                got, "、".join(tried_queries),
            )
        else:
            log.info(
                "表情包下载：这轮一张都没下到（试过：%s）",
                "、".join(tried_queries),
            )
        return got

    async def _fetch_from_query(self, query: str, already: int) -> int:
        """用一个搜索词找一批图下载。返回新下到的张数。

        从 `_fetch_stickers_once` 里拆出来的 —— 那个函数要循环多个词，
        每个词的逻辑独立，混在一起会变成一个两百行的大函数。
        """
        try:
            raw = await tools._web_search({"query": query, "limit": 10})
        except Exception as exc:  # noqa: BLE001
            log.info("表情包下载：搜索「%s」失败（%s）", query[:20], type(exc).__name__)
            return 0

        urls = sticker_fetch._image_urls_from(str(raw or ""))
        if not urls:
            log.info("表情包下载：「%s」没找到可用链接", query)
            return 0

        got = 0
        for url in urls:
            if already + got >= sticker_fetch.MAX_PER_ROUND:
                break
            # ① 是图片直链 -> 直接下
            # ② 是网页 -> 抓下来找图，再下找到的第一张
            #
            # ⚠️ 实测搜索结果**几乎全是网页**（见 `_image_urls_from` 的说明），
            #    所以第二条路才是常态，不是例外。
            try:
                data, ext, why = await asyncio.to_thread(sticker_fetch.download, url)
            except Exception as exc:  # noqa: BLE001
                data, ext, why = b"", "", f"{type(exc).__name__}"

            if not data:
                # 不是图片（或者是防盗链拦了）-> 当网页处理
                html = await asyncio.to_thread(sticker_fetch.fetch_page, url)
                if not html:
                    log.debug("表情包下载：%s 抓不到（%s）", url[:60], why)
                    continue
                inner = sticker_fetch.extract_images_from_html(html, base_url=url)
                if not inner:
                    log.debug("表情包下载：%s 页面里没有图片", url[:60])
                    continue
                # 🔴 一个页面里的图**尽量多试几张**（2026-11-05 实测改进）
                #
                # 一个图库页面可能有几十张缩略图，而前几张常常是 logo、
                # 广告位或者 36×36 的图标。实测「deepseek 蓝色女仆 表情包」
                # 搜到的图库页面，前 6 张里有 1 张是 favicon。
                #
                # 所以 `extract_images_from_html` 那边多返回一些（见它的 limit），
                # 这里则试到够数为止 —— 反正下不成的会被尺寸/类型检查挡掉。
                for iu in inner:
                    if already + got >= sticker_fetch.MAX_PER_ROUND:
                        break
                    d2, e2, w2 = await asyncio.to_thread(
                        sticker_fetch.download, iu
                    )
                    if not d2:
                        log.debug("表情包下载：%s 没下成（%s）", iu[:60], w2)
                        continue
                    item = self.media.add_file(
                        d2, f"fetched-{got}.{e2}", source="downloaded", origin_url=iu
                    )
                    if item is None:
                        continue
                    got += 1
                    log.info(
                        "表情包下载：✅ %s（%d KB，来自 %s）",
                        item.path, len(d2) // 1024, iu[:50],
                    )
                continue

            item = self.media.add_file(
                data, f"fetched-{got}.{ext}", source="downloaded", origin_url=url
            )
            if item is None:
                continue
            got += 1
            log.info(
                "表情包下载：✅ %s（%d KB，来自 %s）",
                item.path, len(data) // 1024, url[:50],
            )
        if got:
            log.info("表情包下载：这轮下了 %d 张，等标注循环处理", got)
        return got

    async def _run_events_forever(self) -> None:
        """
        事件循环：每隔 `tick_s` 抽一次"它要不要做点自己的事"。

        ## 与自主发言的区别

        ```
        自主发言（Scheduler）  决定"说不说话" —— 有阈值、有冷却
        随机事件（本方法）     决定"做不做事" —— 做了不一定说
        ```

        分开的理由：它去搜了句哲学，那是**行为**，未必要立刻开口。
        「做」和「说」耦合的话，"它有自己的事"就变成了"它又来找你说话"，
        反而更吵。
        """
        if not self.config.events.get("enabled", True):
            log.info("随机事件已在配置中关闭")
            return
        log.info(
            "随机事件循环启动：基础概率 %.3f、全局间隔 %.0fs、日上限 %d",
            float(self.config.events.get("base_chance", 0.02)),
            float(self.config.events.get("min_gap_s", 600.0)),
            int(self.config.events.get("max_per_day", 12)),
        )
        while True:
            try:
                await self._maybe_fire_event()
            except asyncio.CancelledError:
                log.info("随机事件循环已停止")
                raise
            except Exception:  # noqa: BLE001 —— 事件绝不能拖垮 sidecar
                log.exception("随机事件单轮异常（已忽略，继续下一轮）")
            await asyncio.sleep(max(1.0, float(self.config.autonomy.get("tick_s", 5.0))))

    async def _pick_sticker_by_feeling(
        self,
        reply_text: str,
        dominant: str,
        mood_height: float,
    ) -> Any:
        """构建候选池 -> 让宠物**自己挑**一张（2026-11-16 用户要求）。

        用户原话：

        > 「整个挑图都交给它」

        ## 和原来 `_pick_other_by_feeling` 的区别

        那个只处理 `other` 分支（规则已挑定"发 other 类"，只是让它
        在 5 张里选具体哪张）。

        现在**类别也由它选**：

            ① `sticker.build_candidates` 混好候选池
               （意图类 3 + 相邻类 2 + 心情类 4 + other 3）
            ② 把池子的**类别标签 + 画面描述**给它
            ③ 它回一个数字 -> 就是那张；回 0 -> 这句不配图

        ## 为什么把类别标签也给它

        caption 是客观描述（"蓝发角色举着手"），类别名是**意图标签**
        （"道歉"、"无语"、"捣蛋"）。只看描述它得自己推断意图，
        带上标签判断更准 —— 用户当初设计 72 类就是为了这个。

        ## 成本

            输入  600~800 token（12 行）
            输出  1~3 token

        ⚠️ **只在配图发生时才调用**（约 47% 的回复），不是每句都调。

        ## 失败 = 不发

        `max_tokens` 太小会让模型回空串（这个项目在 8 和 50 上都踩过）。
        所以给 100 且 `thinking=False`。解析不出来就返回 None，
        **不兜底随便发一张** —— 那会让"它挑不出来"这个信号消失。
        """
        try:
            candidates = sticker_mod.build_candidates(
                self.media, dominant, reply_text=reply_text,
            )
            if not candidates:
                log.info("表情包：候选池是空的（没有已标注素材）")
                return None

            prompt = sticker_mod.build_pick_prompt(
                candidates, reply_text, dominant,
            )
            from .brains.base import LLMRequest

            req = LLMRequest(
                system="你只在挑表情包。只回一个数字。",
                history=[],
                user_text=prompt,
                temperature=0.3,
                # ⚠️ 不能给小值：实测 8 / 50 都会被推理吃光、正文回空串
                max_tokens=100,
                thinking=False,
                timeout_s=20.0,
            )
            text = ""
            async for item in self.brain.stream(req):
                if item.get("kind") == "delta":
                    text += str(item.get("text") or "")
            text = text.strip()
            log.info(
                "表情包：给了 %d 张候选它挑，回了 %r",
                len(candidates), text[:16],
            )

            import re as _re

            m = _re.search(r"\d+", text)
            if not m:
                log.info("表情包：它没回数字，这次不发")
                return None
            n = int(m.group(0))
            if n <= 0:
                log.info("表情包：它说不合适（回了 0），这次不发")
                return None
            return sticker_mod.pick_from_sample(candidates, n)
        except Exception:  # noqa: BLE001 —— 挑图失败不该影响回复
            log.warning("表情包：让它挑图时出错（已忽略）", exc_info=True)
            return None

    async def _maybe_send_sticker(self, reply_text: str) -> None:
        """回复说完之后，按情绪可能补一张表情包（2026-11-02 用户要求）。

        ## 用户原话

        > 「可以用图片和用户聊天，比如表情包，代替一些开心、悲伤、无语、
        >   不理你这种简单和常见的状态表情。」

        ## 三个条件（判断在 `sticker.should_attach`，纯函数可测）

          ① 当前情绪能映射到表情包类别
          ② 回复够短（<= 60 字）—— 长回复自己说得清，再配图显得碎
          ③ 概率抽中（默认 35%）

        ## 没有素材时安静地不发

        用户可能根本没用过这个功能。那时**不报错、不提示**——
        提示"请先放表情包"只是打扰。

        ## 🔴 模块总开关（2026-11-07 用户要求「统合表情包的功能」）

        用户原话：「表情包下载和使用合并成一个模块，统合表情包的功能」。

        改之前：`stickers` 模块**只管下载**，而这里（发表情包）完全不看
        模块开关 —— 于是关掉「表情包下载」之后，宠物**照样发表情包**。
        用户看到的是一个"开关不起作用"的模块。

        现在这里也受 `stickers` 管：总开关关掉 = 完全不发表情包。
        """
        if not self.modules.enabled("stickers"):
            log.debug("表情包：模块关着")
            return
        # 🔴 2026-11-21：频率分**两路**（用户要求三档 + 明确情绪类自由发）
        #
        #   意图命中（「对不起」-> sorry 等）或心情映射命中
        #     -> **自由发**，不受档位限制（贴切的图不算成本，算表达）
        #   都没命中（只能走 other / 随性）
        #     -> 受档位限制，且**概率没中就不调模型**（这才是省钱的点）
        #
        # 档位（设置页三选一，写 activity.sticker_mode）：
        #
        #   active  活跃 —— 1/2（约每 2 句一张随性图）
        #   normal  普通 —— 1/4（约每 4 句一张，默认）
        #   calm    冷静 —— 1/8（约每 8 句一张，成本最低）
        mode = str((self.config.activity or {}).get("sticker_mode") or "").strip().lower()
        if mode == "active":
            random_rate = 1.0 / 2.0
        elif mode == "calm":
            random_rate = 1.0 / 8.0
        else:
            random_rate = 1.0 / 4.0  # normal（默认）
        # 全局开关：`emoji_sticker_rate = 0` 时完全不发（老配置兼容）
        global_rate = 0.5
        try:
            global_rate = float(
                (self.config.activity or {}).get("emoji_sticker_rate", 0.5)
            )
        except (TypeError, ValueError):
            pass
        if max(0.0, min(1.0, global_rate)) <= 0.0:
            random_rate = 0.0

        dominant = str(self.conversation.emotion.dominant or "")
        """
        ⚠️ 每个出口都记日志（2026-11-07 加）

        用户报「看不到宠物发的图」时，**从日志上完全看不出来为什么没发** ——
        所有出口都是静默 `return`。这种"什么都没发生"最难查：

            · 是概率没抽中？
            · 是回复太长？
            · 是这一类的素材没标注？
            · 还是根本没人调用这个函数？

        四种情况的代码路径完全不同，但没有日志就全是同一个现象。
        所以现在每个出口都留一条（用 `info` 不用 `debug`：
        用户可能不会开 debug 日志，而这正是他要排查的事）。
        """
        intent = sticker_mod.intent_to_sticker(reply_text)
        mood = sticker_mod.emotion_to_sticker(dominant)
        """
        🔴 2026-11-16：**去掉概率门**，连"要不要配图"也交给它

        用户要求：「整个挑图都交给它」→「去掉概率门，完全交给它」。

        ## 改之前

        `should_attach` 里有三道门，其中第三道是**掷骰子**：

            ① 有意图线索 或 心情能映射
            ② 回复 <= 200 字
            ③ random() < rate（0.5）      <- 这一道是纯随机

        ③ 让一半回复**根本没机会问它** —— 那和"它自己决定"是矛盾的。

        ## 现在

        ①② 保留（它们是**前置条件**，不是意愿判断）：

            ① 没有可用类别   -> 问了也白问（候选池建不出来）
            ② 回复超过 200 字 -> 长回复配图显得碎，这是排版决定

        ③ 去掉。改成：**每次都问它**，由它回 0 表示"这句不需要配图"。

        ⚠️ 代价：每次回复多一次模型调用（约 ¥0.0015）。
           用户明确接受这个成本换"完全由它决定"。

        ⚠️ `emoji_sticker_rate` 这个配置项**现在不再影响要不要发**，
           但那不代表它没用 —— 留着是因为用户可能想用它做全局开关
           （设为 0 就完全不问模型，省掉所有调用）。
           
        所以这里保留一个**最低限度的**开关判断：rate=0 时直接不发。
        """
        if random_rate <= 0.0 and not intent:
            log.info("表情包：不发 —— emoji_sticker_rate=0（全局关）")
            return
        # 🔴 2026-11-21：**随性图过概率门**（用户要求三档控频）
        #
        #   明确情绪类（intent / mood 命中）在上面已经放行 —— 自由发。
   #   走到这里说明两类都没命中，只能发 other（随性）——
        #   按档位概率抽，没抽中就**不调模型**（每次挑图要一次模型调用，
        #   这是成本大头；抽中才调）。
        import random as _rand_gate
        if _rand_gate.random() >= random_rate:
            log.info(
                "表情包：不发 —— 随性概率没抽中（mode=%s，rate=%.2f）",
                mode or "normal", random_rate,
            )
            return
        if not intent and str(dominant or "") not in sticker_mod._EMOTION_CANDIDATES:
            log.info(
                "表情包：不发 —— 既没意图线索也没心情映射"
                "（dominant=%s，回复 %d 字：%s）",
                dominant or "?", len(reply_text), reply_text[:24],
            )
            return
        if len(reply_text.strip()) > sticker_mod.MAX_TEXT_FOR_STICKER:
            log.info(
                "表情包：不发 —— 回复太长（%d 字 > %d）",
                len(reply_text), sticker_mod.MAX_TEXT_FOR_STICKER,
            )
            return

        # 🔴 把回复内容也传进去（2026-11-06）：让它能按**意图**挑图，
        #    而不是只看心情。说「对不起我错了」时配道歉图，比配"悲伤"图贴切。
        #
        # 🔴 `mood_height`（2026-11-16 用户要求）：other 分支的概率由心情决定
        #
        # 用户原话：
        #
        # > 「如果不触发除other种类的表情包时，现在是会概率触发other是吧，
        # >   这个概率还是由宠物决定吧，心情越高，触发越高，最高就现在的概率。」
        #
        # 把主观层的 `mood`（0~1）传下去，由 `sticker.other_chance` 算成概率。
        #
        # ⚠️ 用**原始 mood 值**，不是 `dominant` 那个离散标签 ——
        #    标签只有 7 档，算不出"心情越高概率越高"的连续曲线。
        # ⚠️ `getattr` 兜底：`conversation.emotion` 是 Conversation 的属性，
        #    而这里是 Gateway 的方法（这个项目踩过 N 次跨类引用）。
        mood_height = 0.5
        try:
            mood_height = float(getattr(self.conversation.emotion, "mood", 0.5) or 0.5)
        except (AttributeError, TypeError, ValueError):
            pass

        """
        🔴 整张图都交给它挑（2026-11-16 用户要求）

        ## 用户原话

        > 「整个挑图都交给它」

        ## 改之前是什么样

        规则挑图（`sticker.pick_for_emotion`）：

            意图类 -> 相邻类 -> 心情候选，按顺序找**第一个有素材的**
            心情候选里随机抽一个（避免固定发第一类）

        也就是"类别由规则定、具体哪张由随机定"。宠物**没有话语权** ——
        它不知道自己发的是什么图。

        ## 现在

            ① 构建候选池：意图类 3 张 + 相邻类 2 张 + 心情类 4 张 + other 3 张
            ② 把池子（含类别标签和描述）给它，让它回一个数字
            ③ 回 0 = 这句话不配图 / 都不合适

        它现在**真的在挑**：能看到候选的类别和画面描述，自己判断配不配。

        ## 成本

            输入  约 600~800 token（12 行短描述 + 类别标签）
            输出  1~3 token（一个数字）
            ≈ ¥0.0015 一次

        ⚠️ 比原来"规则挑"多一次模型调用。但这是用户明确要的：
           「整个挑图都交给它」。

        ⚠️ `_allow_other` 的语义没变：候选池里**始终**包含 other 几张
           （用户要求"由它决定要不要用"）。心情只影响进不进 other 分支
           的旧逻辑已经**不再使用** —— 现在 other 是候选之一，由它挑。
        """
        picked = await self._pick_sticker_by_feeling(
            reply_text, dominant, mood_height,
        )
        if picked is None:
            log.info(
                "表情包：不发 —— 它挑不出来/说不合适"
                "（意图=%s 心情=%s mood=%.2f）",
                intent or "-", mood or "-", mood_height,
            )
            return
        item = picked

        payload = sticker_mod.build_payload(self.media, item)
        if not payload:
            log.info("表情包：不发 —— 读图失败（%s）", item.path)
            return

        await self.bus.publish("pet.sticker", msg("pet.sticker", **payload))
        try:
            self.media.mark_used(item)
        except Exception:  # noqa: BLE001
            pass
        # 表情包也要进原文记忆（用户要求：「表情包也能进入原文记忆存放」）
        #
        # ⚠️ 只记**引用**，不塞 BLOB —— 理由见 `_remember_image_turn`。
        # ⚠️ 记成 assistant 轮：这确实是"宠物做的事"（它发了一张图）。
        #
        # ## 🔴 2026-11-20 去掉 caption 分析文字（用户要求）
        #
        # 用户原话：
        #
        # > 「宠物回复的表情包在原文记忆中显示的表情包解析文字还是不加入吧，
        # >   原文记忆不加入表情包分析文字了」
        #
        # ## 原来是什么样
        #
        #     （我回了一张表情包：画面显示的是一个蓝发蓝瞳、带有鲸鱼尾巴元素的
        #      Q版女仆装角色插画，角色手持蓝色花球，旁边配有"加油加油！"的文字气泡）
        #     [图：stickers/cheer/s00123.webp]
        #
        # 问题：那句 caption 是**视觉模型的原始输出**，动辄一百多字，
        # 而且全是"画面显示的是…"这种废话。后果：
        #
        #   · 记忆列表里一条占三四行，翻起来很吵
        #   · 那些字会进检索索引，**变成噪音** ——
        #     搜「角色」「画面」会命中一堆表情包记录
        #   · 用户要的只是"记得我给过你一张什么图"，不是画面描述
        #
        # ## 现在
        #
        #     [表情包：stickers/cheer/s00123.webp]
        #
        # 只留**路径**。要看画的是什么，记忆管理里点开那张图就行 ——
        # 描述本来就不是"记忆"该扛的东西。
        #
        # ⚠️ 类别（emotion）也一并去掉：它在路径里已经有了
        #    （`stickers/cheer/...`），重复写反而更长。
        try:
            if self.memory is not None:
                import base64 as _base64

                # 🔴 2026-11-21：**把图本体一起存进记忆**（BLOB）
                #
                # ## 用户报「路径没问题也打不开」
                #
                # 原来只存路径字符串。路径会过期（用户删文件、索引重建），
                # 一旦文件没了，记忆管理里点「查看图片」就什么都看不到 ——
                # 正是用户遇到的现象。
                #
                # 截图对话 / 自主截图 / 免打扰截图早就是"带 BLOB 存"的
                # （`remember_turn(image=...)`），表情包没理由例外。
                # 而且这一步在 `build_payload` 成功之后 —— base64 都
                # 已经编码好了，直接复用，不用再读一次文件。
                image_bytes = _base64.b64decode(payload.get("data") or "")
                mime = str(payload.get("mime") or "image/webp")
                # 🔴 2026-11-21：文字里**不再写路径**（用户要求
                #    「现在不要显示路径了」）。
                #
                # 图本体就在这条记录的 BLOB 里，记忆管理点「查看图片」
                # 直接显示 —— 路径没有任何展示价值，反而会让模型学着
                # 在回复正文里照抄（历史里有几十条这种前缀）。
                self.memory.remember_turn(
                    self.conversation.session_id,
                    "assistant",
                    "（发了一张表情包）",
                    image=image_bytes,
                    image_mime=mime,
                )
        except Exception:  # noqa: BLE001
            log.debug("表情包写记忆失败（已忽略）", exc_info=True)
        log.info(
            "表情包：发了 %s（%s，%s）",
            item.path,
            item.emotion or "未分类",
            item.caption[:30] or "无标注",
        )

    async def _on_user_image(self, incoming: Any) -> None:
        """用户发来一张图片 -> 存盘 + 看懂 + 当作用户那句话送进对话。

        ## 三步缺一不可

            ① 入库   存进 pet-media/images/（用户要求"专门一个文件夹"）
            ② 看懂   视觉模型描述（用户要求"精准识别解析"）
            ③ 说话   把描述拼进 user 轮

        ## ⚠️ ②失败也要继续

        视觉模型可能没好（没密钥/限流/余额）。那时**不能沉默** ——
        用户发了一张图，宠物一声不吭比说"我看不清"糟得多。

        所以失败时用一句「用户发了一张图片（没看清）」占位，
        让它至少能接话。这和截图对话那条路的取舍一致
        （见 `_snap_and_chat` 里"看不懂仍然开口"的说明）。
        """
        import base64 as _b64

        raw = dict(getattr(incoming, "raw", {}) or {})
        data_b64 = str(raw.get("data") or "")
        name = str(raw.get("name") or "image.png")
        caption = str(getattr(incoming, "text", "") or "").strip()

        try:
            data = _b64.b64decode(data_b64, validate=False)
        except Exception:  # noqa: BLE001
            log.warning("用户图片 base64 解不开（%d 字符）", len(data_b64))
            await self._say_unreadable_image("图片数据解不开")
            return

        if not data:
            await self._say_unreadable_image("图片是空的")
            return

        log.info("收到用户图片：%s（%d KB）", name, len(data) // 1024)

        # ① 入库（失败不阻断 —— 看图才是主目的）
        item = None
        try:
            item = self.media.add_file(
                data, name, source="chat", caption="", labeled_by=""
            )
        except Exception:  # noqa: BLE001
            log.warning("图片入库失败（已忽略）", exc_info=True)

        # ② 看懂
        desc, why = "", ""
        try:
            desc, why = await asyncio.to_thread(
                media_vision.describe_image, data, self.config
            )
        except Exception as exc:  # noqa: BLE001
            why = f"{type(exc).__name__}: {exc}"

        if desc:
            log.info("图片看懂 %d 字：%s", len(desc), desc[:80].replace("\n", " "))
            if item is not None:
                try:
                    self.media.annotate(item, desc[:200], by="auto")
                except Exception:  # noqa: BLE001
                    pass
        else:
            log.info("图片没看懂：%s", why or "未知原因")

        # ③ 拼进 user 轮
        #
        # ⚠️ 把描述放在**用户那句话里**（不是 system），理由见 `_on_user_image`
        #    的调用处注释：system 会被记忆压过去，只有 user 轮模型最当真。
        if desc:
            user_text = f"[用户发来一张图片，画面是：{desc}]"
        else:
            user_text = (
                "[用户发来一张图片，但你现在看不清它的内容"
                f"（{why or '视觉模型不可用'}）—— 如实说没看清，"
                "不要编造画面里有什么]"
            )
        if caption:
            user_text = f"{user_text}\n用户还说：{caption}"

        log.info("用户消息（图片）：%s", user_text[:100].replace("\n", " "))
        await self._remember_image_turn(item, user_text)
        await self.bus.publish(
            "user.text", {"text": user_text, "requestId": incoming.request_id}
        )

    async def _remember_image_turn(self, item: Any, user_text: str) -> None:
        """把"用户发了一张图"写进**原文记忆**（2026-11-02 用户要求）。

        ## 用户原话

        > 「表情包也能进入原文记忆存放。」

        ## 🔴 记忆里存**引用**，不存图片本身

        图片本体已经在 `pet-media/` 里了（用户要求"专门一个文件夹"）。
        再往 SQLite 里塞一份 BLOB 就是**两份真相**：

          · 用户删了文件夹里的图，记忆里还有（删不掉）
          · 一个 3 MB 的截图会让记忆库涨 3 MB，几十张就撑爆
          · 备份/导出记忆库会连带图片一起变大

        所以这里存的是**路径 + 描述**：

            （用户发来一张图片：一只橘猫趴在键盘上）
            [图：images/20261102-201548-cat.png]

        模型读到这些就知道"它看过一张图、图在哪、画的是什么"，
        而真正的字节只存一份。
        """
        if self.memory is None:
            return
        try:
            path_line = f"\n[图：{item.path}]" if item is not None else ""
            text = f"{user_text}{path_line}"
            # ⚠️ `session_id` 在 Conversation 上（已踩过一次）
            self.memory.remember_turn(self.conversation.session_id, "user", text)
            log.info("记忆：用户图片已写入原文记忆（%s）", item.path if item else "无文件")
        except Exception:  # noqa: BLE001 —— 记忆失败不该影响对话
            log.warning("记忆：用户图片写入失败（已忽略）", exc_info=True)

    async def _say_unreadable_image(self, reason: str) -> None:
        """图片彻底没法处理时，让宠物说一句话（不要沉默）。"""
        log.info("用户图片无法处理：%s", reason)
        await self.bus.publish(
            "user.text",
            {
                "text": f"[用户发来一张图片，但{reason}。如实告诉他没收到/看不清，不要编造内容]",
                "requestId": "",
            },
        )

    def _remember_dnd_snap(self, result: Any) -> None:
        """把免打扰期间截的一帧写进原文记忆（带原图 BLOB）。

        ## 用户要求（2026-11-15）

        > 「免打扰的时候截的图片也要保存到原文记忆里面，和之前的截图对话
        >   和宠物自己截图一样，在记忆管理中的原文记忆里面能看到图片」

        ## 为什么单独一个方法，而不是复用 `speak_autonomously`

        那个方法会**生成回复**（调模型、说话、弹气泡）—— 而免打扰的
        全部意义就是"不出声、不弹气泡"。所以不能走它。

        这里直接写库：一条 assistant 记录 + 原图。不生成、不说话。

        ## 为什么用"观察"口吻而不是对话口吻

        用户在记忆管理里翻到这条时，得能分辨出：
        **"这是它自己截的"**，不是某轮对话的回复。

        所以文字写成「（免打扰期间截的一帧）…」，而不是假装在聊天。

        ## ⚠️ 失败必须安静

        截图功能本身是锦上添花。写记忆失败（库锁、磁盘满）不该
        影响截图循环 —— 那会让一次意外的写入失败变成"截图功能坏了"。
        """
        memory = getattr(self, "memory", None)
        if memory is None:
            return
        try:
            desc = str(getattr(result, "description", "") or "").strip()
            titles = list(getattr(result, "titles", ()) or ())
            # 🔴 存**高清那份**（2026-11-15 用户反馈「挺糊的」）
            #
            # `result.image` 是压到长边 768 的版本（喂模型用，省 token）。
            # 用户会在记忆管理里点开看，768px 看着就是糊的。
            # 所以 `Frame.image_hd`（长边 1600）优先，没有才退回 `image`。
            image = (
                getattr(result, "image_hd", b"")
                or getattr(result, "image", b"")
                or b""
            )

            # 文字：说明这是免打扰期间的一帧，附上画面描述
            head = "（免打扰期间截的一帧）"
            if desc:
                body = f"{head}{desc}"
            elif titles:
                # 视觉不可用时退化：只有窗口标题也比空白强
                body = f"{head}画面上是这些窗口：{'、'.join(titles[:5])}"
            else:
                body = f"{head}没看清画面"

            # ⚠️ `session_id` 是 **Conversation** 的属性，不是 Gateway 的。
            #    直接 `self.session_id` 会 AttributeError（这个项目踩过 N 次：
            #    `reader`、`knowledge`、`modules` 都踩过）。
            #    走 conversation 取，且用 getattr 兜底。
            conv = getattr(self, "conversation", None)
            session_id = str(getattr(conv, "session_id", "") or "")
            if image:
                memory.remember_turn(
                    session_id,
                    "assistant",
                    body,
                    image=bytes(image),
                    # ⚠️ 原来写死 "image/jpeg"，但采集器编码的是 **PNG**。
                    #    `remember_turn` 会按魔数归一化，所以功能没坏，
                    #    但这个声明是假的。改成按真实字节判断（同一条路径上
                    #    少一个"看起来对、其实不对"的地方）。
                    image_mime=_guess_image_mime(bytes(image)),
                )
            else:
                # 没抓到图（视觉失败但仍有一帧信息）—— 至少把文字记下
                memory.remember_turn(session_id, "assistant", body)
            log.info(
                "免打扰截图已入原文记忆（%d KB，%d 字描述）",
                len(image) // 1024,
                len(desc),
            )
        except Exception:  # noqa: BLE001 —— 写记忆失败不该影响截图
            log.warning("免打扰截图写记忆失败（已忽略）", exc_info=True)

    async def _flush_pending_snaps(self) -> None:
        """免打扰结束后，用期间截的图开口聊（2026-11-04 用户要求）。

        ## 用户原话

        > 「开启之后宠物不再出声和显示气泡，但是如果用户开启了自主截图功能，
        >   那么宠物每隔半小时会截一张图，等待用户关闭免打扰之后可以立刻
        >   根据免打扰时宠物截的图来对话。」

        ## 用哪一张

        用**最新**那张（`[-1]`），不是最早那张 —— 用户刚回来，
        他更关心"刚才"而不是"两小时前"。

        ⚠️ 但要在提示词里说明"这是你在他免打扰期间看到的"，
           否则模型会以为自己**正在**看屏幕，说成"你屏幕上现在是…"。

        ## 拼接方式

        如果攒了多张，把它们的描述按时间顺序拼起来（最多 3 张）——
        让模型能看出"这段时间里画面变过几次"，而不是只有一帧。
        图片只用最新那张（多张图会让 token 爆掉，而且旧的参考价值低）。
        """
        snaps = list(self._pending_snaps)
        if not snaps:
            return
        self._pending_snaps.clear()

        # 最多用 3 张的描述（再多就是噪音）
        recent = snaps[-3:]
        latest = snaps[-1]

        parts: list[str] = []
        if len(recent) == 1:
            parts.append(
                "这是你在他开启免打扰期间看到的一帧画面"
                f"（{time.strftime('%H:%M', time.localtime(latest['at']))}）："
                f"{latest['description']}"
            )
        else:
            parts.append("这是你在他开启免打扰期间看到的几帧画面（按时间顺序）：")
            for i, s in enumerate(recent, 1):
                when = time.strftime("%H:%M", time.localtime(s["at"]))
                parts.append(f"{i}. {when} —— {s['description']}")
        parts.append(
            "他刚关掉免打扰。如果画面里有值得说的，就顺着它开口；"
            "**说清这是刚才看到的**，不要说成「你现在屏幕上」——"
            "中间可能已经过了很久。"
        )
        hint = "\n".join(parts)

        log.info(
            "免打扰结束：用期间截的 %d 张图里最新那张开口（共攒了 %d 张）",
            len(recent),
            len(snaps),
        )
        try:
            await self.conversation.speak_autonomously(
                {
                    "source": "dnd-snap",
                    "context_hint": hint,
                    # ⚠️ 键名必须是 `stage_direction`：那个会进 **user 轮**，
                    #    而 `context_hint` 只进 system（容易被记忆压过去）。
                    "stage_direction": (
                        "你刚结束一段沉默（用户开了免打扰）。"
                        "现在可以直接说你在那段时间里看到的东西。"
                    ),
                    "screen": latest["description"],
                },
                # 🔴 **不再挂 image**（2026-11-15）
                #
                # 截图那一刻已经写进原文记忆了（见 `_remember_dnd_snap`）。
                # 这里再传一次会让**同一张图存两条**：
                #
                #     assistant「（免打扰期间截的一帧）…」  [有图]  <- 截图时写的
                #     assistant「诶，你刚才屏幕上…」        [有图]  <- 这里又写一遍
                #
                # 记忆管理里会出现两张一模一样的图，用户会以为"怎么重复了"。
                #
                # ⚠️ 代价：这条后续开口**自己在库里没图**。但它上一行就是
                #    那张截图记录，用户翻的时候连着看得到，不影响理解。
                image=None,
                image_mime=None,
            )
        except Exception:  # noqa: BLE001 —— 开口失败不该影响别的
            log.warning("免打扰结束后的开口失败（已忽略）", exc_info=True)

    async def _snap_and_chat(self, req_id: str = "") -> None:
        """
        截一张屏 -> 看懂 -> 把注意力拉到用户身上 -> 顺着画面开口。

        ## 三步的顺序是刻意的

        ```
        ① 抓屏 + 看懂   （失败/降级都要带出原因）
        ② 主观层        （注意力压到贴脸 + 表情变好奇）
        ③ 开口          （把描述塞进 context，让它像"自己看到的"一样说）
        ```

        ②必须在③之前：提示词里"你现在的状态"是**运行时读的**，
        如果先发言再改状态，那一句话里它还在"想着自己的事"，
        说出来的就不像在接你的图。

        ## 失败路径的取舍

        看不懂（没有视觉模型 / 配额 / 断网）时**仍然让它的表情变好奇、
        并且仍然开口** —— 只是它会说"我看看…这个我看不太清"，
        而不是**编造**画面内容。编造比看不见糟得多：用户当场就能发现。
        """
        section = self.config.screenshot
        if not section.get("enabled", True):
            log.info("截图对话已在配置中关闭")
            await self.broadcast(
                msg("vision.snap.done", ok=False, message="截图对话已在配置里关闭", requestId=req_id)
            )
            return

        result = await capture_and_describe(self.config)

        # ② 主观层：先拉注意力（无论看不看懂 —— 用户确实把屏幕给它看了）
        # 注意力 + 生气/亲近 + **好奇表情**都在这一步里（见 subjectivity 的说明：
        # 表情刻意放在那边设，避免两个调用点漏一个）。
        self.conversation.subjectivity.on_user_shows_screen()
        await self.bus.publish(
            "pet.emotion",
            msg(
                "pet.emotion",
                state=self.conversation.emotion.as_dict(),
                attention=self.conversation.attention_payload(),
                expression="curious",
            ),
        )

        await self.broadcast(
            msg(
                "vision.snap.done",
                ok=bool(result.ok),
                message=result.message,
                source=result.source,
                requestId=req_id,
                **_snap_fields(result),
            )
        )

        if not result.ok:
            # 彻底看不到（抓屏失败 / 被隐私挡住）。
            #
            # ⚠️ 这里**不发 `pet.say.end`**：没有配对的 `say.start`，
            #    前端拿到一条"结束"却没收尾过一条"开始"，气泡状态会各走各的。
            #    原因由主进程用 toast 显示（`snapshotChat()` 收到 ok=false 时会弹）。
            if result.message:
                await self.bus.publish(
                    "system.error",
                    msg("system.error", level="warn", message=result.message, where="vision.snap"),
                )
            return

        if not section.get("auto_speak", True):
            log.debug("截图已看懂，但 auto_speak=false，不主动开口")
            return

        # ③ 开口：把描述作为 context 塞进去，并走「主动发言」那条管线
        hint = describe_for_prompt(result)
        # 记一条长度日志：截图对话出问题时，第一个要确认的就是"描述到底有没有
        # 进提示词"。没有这条日志时只能在 gateway / subjectivity / 大脑之间反复猜。
        log.info("截图对话：提示词片段 %d 字：%s", len(hint), hint[:70].replace("\n", " "))
        try:
            await self.conversation.speak_autonomously(
                # ⚠️ 键名必须是 context_hint —— _compose_context_hint 只读这一个。
                #    写成 hint 的话它会被**静默忽略**（不报错、也不出现在提示词里），
                #    表现是它看得见屏幕但不说内容。这种字典键写错门禁查不出来。
                {
                    "source": "snap",
                    # 用户自己按的「截图对话」——这次回复必须给文字，
                    # 哪怕宠物正趴在屏幕边上（全屏态）。见 _generate 里 userInitiated 的说明。
                    "user_initiated": True,
                    "context_hint": hint,
                    # ⚠️ 同一份描述**再放进 user 轮**。看起来重复，但两处的用途不同：
                    #    system 里那份是背景（可能被记忆压过去），
                    #    user 轮这份是"现在就做这件事"的指令（模型一定会读）。
                    "stage_direction": stage_direction_for(result),
                    "screen": result.description,
                },
                # 原图进原文记忆（BLOB）—— 和自主截图那条路保持一致。
                #
                # ⚠️ 2026-10-19 用户反馈：「现在用户自主截图对话的画面还不能放在
                #    记忆管理的原文记忆中查看」。原因就是这个调用**漏传了 image**：
                #    `speak_autonomously` 只有拿到 image 才会挂 `_pending_image`，
                #    而 `_remember_assistant` 又只认这个字段 —— 于是用户在菜单里
                #    按「截图对话」触发的那一次，原文记忆里 has_image 永远是 0，
                #    只有自主截图（autosnap 循环）那一份带图。
                #    两条路必须传同样的东西，否则"用户主动看的"反而查不到。
                image=result.image,
                image_mime="image/jpeg",
            )
        except Exception:  # noqa: BLE001 —— 说话失败不该影响别的
            log.exception("截图对话开口失败")

    async def _maybe_fire_event(self) -> None:
        """抽一次并（可能）执行。抽不中就安静返回。"""
        if self.memory is None or self.memory.db is None:
            return
        now = time.time()
        db = self.memory.db
        try:
            last_by_kind: dict[str, float] = {}
            for row in db.recent_events(limit=50):
                kind = str(row.get("kind") or "")
                if kind and kind not in last_by_kind:
                    last_by_kind[kind] = float(row.get("created_at") or 0.0)
            spec, why = self.events.pick(
                now=now,
                last_interaction_at=self.scheduler.last_interaction_at,
                last_event_at=db.last_event_at(),
                events_today=db.count_events_since(self._events_day_start(now)),
                recent_kinds=set(list(last_by_kind)[:1]),   # 刚做过的不马上做
                last_by_kind=last_by_kind,
                in_conversation=self.conversation.current is not None,
                vitality=self.conversation.subjectivity.vitality,
            )
        except Exception:  # noqa: BLE001
            log.debug("事件判定失败（已忽略）", exc_info=True)
            return
        if spec is None:
            # ⚠️ 抽不中时**必须留一行 DEBUG**（2026-10-17 加的）。
            #
            # 不加的话，"事件循环到底在不在跑"在日志里完全看不出来：
            # 实测等了 8 分钟、event_log 还是 0，日志里一条事件相关的都没有 ——
            # 分不清是「在跑但没抽中」还是「循环根本没起来」。
            #
            # 现在这一行会说清原因（not_idle_enough / global_gap /
            # daily_cap / chance / quiet_hours / dormant:缺xxx）。
            log.debug("事件：不触发（%s）", why)
            return

        # 执行（可能真去联网）
        ctx = {
            "rng": self.events.rng,
            # 好奇搜索要用（2026-10-25 并入事件模块）。
            #
            # ⚠️ `search` 走 `tools.search_web()` —— 它已经统一带上了
            #    「联网关了就不许搜」的闸门（见 tools.py），所以这里不用再判。
            "search": tools.search_web,
            "curiosity": self._run_curiosity,
            # ⚠️ `_interest_topics` 定义在 **Conversation** 上（它要读 memory），
            #    不是 Gateway。2026-10-17 第一版写成 `self._interest_topics(...)`，
            #    于是**每一轮事件判定都抛 AttributeError**：
            #
            #        AttributeError: 'Gateway' object has no attribute '_interest_topics'
            #
            #    而异常被 `_run_events_forever` 的兜底 `except` 接住、只记一条
            #    ERROR 就"继续下一轮" —— 结果就是**随机事件永远不触发、
            #    event_log 永远是 0，而进程看起来一切正常**。
            #    真机验证才抓到（`tools/test-live-subjectivity.py`）。
            "interests": self.conversation._interest_topics(limit=5),
            # 📖 小说阅读 / 小黑盒杂谈（2026-11-02 并入事件模块）
            #
            # 用户原话：「将整个搜索、看小说的功能作为自主行动中
            # 搜索小说功能的模块」。
            #
            # 所以这两个不再是独立循环，而是**事件**：由事件引擎按权重
            # 抽取（小说 7 : 杂谈 3），占槽期间别的随机事件抽不到。
            #
            # ⚠️ 传的是**方法本身**，不是它的返回值 —— `run()` 会
            #    以 `handler(ctx)` 的形式调用。
            "read_novel": self._event_read_novel,
            "read_community": self._event_read_community,
            # 表情包下载（2026-11-03）。和上面两个同一个机制：
            # `bind_handler` 生成的派发器会从 ctx 里取它来调。
            "fetch_stickers": self._event_fetch_stickers,
        }
        outcome = await self.events.run(spec, ctx)
        if outcome is None:
            log.debug("事件「%s」没做成（不记录）", spec.label)
            return

        # 施加效果：状态 + 印象 + 落库 + 通知前端
        try:
            actual = self.conversation.subjectivity.apply_event_effect(
                mood=outcome.mood_delta,
                energy=outcome.energy_delta,
                intimacy=outcome.intimacy_delta,
                attention=outcome.attention_delta,
            )
            if outcome.impression:
                self.conversation.subjectivity.record_impression(outcome.impression)
                db.add_impression(outcome.impression, source=spec.kind, now=now)
            db.record_event(
                spec.kind,
                spec.label,
                outcome.detail,
                # ⚠️ 记**实际生效**的改动，不是请求的改动 ——
                # 状态已到顶时 clamp01 会把增量吃掉，记请求值会让人以为生效了。
                mood_delta=actual["mood"],
                energy_delta=actual["energy"],
                intimacy_delta=actual["intimacy"],
                attention_delta=actual["attention"],
                now=now,
            )
            log.info(
                "随机事件「%s」：%s（心情%+.3f 精力%+.3f 亲近%+.3f 注意力%+.3f）",
                spec.label,
                outcome.detail,
                actual["mood"],
                actual["energy"],
                actual["intimacy"],
                actual["attention"],
            )
            await self.bus.publish(
                "pet.event",
                msg(
                    "pet.event",
                    kind=spec.kind,
                    label=spec.label,
                    detail=outcome.detail,
                    attention=self.conversation.attention_payload(),
                ),
            )
        except Exception:  # noqa: BLE001 —— 效果施加失败不影响已记录的事实
            log.exception("随机事件效果施加失败（已忽略）")

    async def shutdown(self) -> None:
        log.info("正在关闭 Gateway…")
        # 退出前把**当前这一段**收个尾（2026-10-17）。
        #
        # 不补这一下的话："今天聊了一晚上"的印象永远不落地 —— 因为段结束
        # 靠的是"10 分钟没说话"或"满 8 轮"，而用户直接关 App 两条都不满足。
        #
        # ⚠️ 这里要 await：进程马上要退，后台任务不一定活到跑完。
        # ⚠️ 而且要短超时：提炼要调模型，退出不能被它拖住十几秒。
        try:
            if self.conversation.segment.worth_consolidating():
                snapshot = self.conversation.segment.take()
                log.info("退出前收尾这一段：%d 轮", snapshot.get("turns", 0))
                # ⚠️ `_consolidate_segment` 在 **Conversation** 上，不在 Gateway。
                #    2026-10-17 第一版写成 `self._consolidate_segment(...)`，
                #    和 `_interest_topics` 是**同一个错误**（由
                #    `tools/check-self-refs.py` 抓出来）。
                await asyncio.wait_for(
                    self.conversation._consolidate_segment(snapshot, "shutdown"),
                    timeout=8.0,
                )
        except asyncio.TimeoutError:
            log.warning("退出前收尾超时（已跳过，不影响退出）")
        except Exception:  # noqa: BLE001 —— 收尾失败绝不能阻止退出
            log.debug("退出前收尾失败（已忽略）", exc_info=True)
        # 退出前收尾记忆库。SQLite 下**没有"内存里没落盘"的条目**（每次写入即 commit），
        # 所以这里只做一次干净的关闭（提交残留事务 + 释放连接与文件锁）。
        if self.memory is not None:
            try:
                stats = self.memory.stats()
                log.info(
                    "记忆库已关闭（检索 %s 条、最近 %s 轮、原文 %s 条）",
                    stats.get("memory"),
                    stats.get("recent_turn"),
                    stats.get("raw_log"),
                )
                self.memory.close()
            except Exception:  # noqa: BLE001 —— 关闭失败不该阻塞退出
                log.exception("记忆库关闭失败（忽略，继续退出）")
        # ⚠️ 这个列表 2026-11-02 补全了：原来只取消 4 个，而实际起的循环有
        # `_autonomy_task` / `_events_task` / `_autosnap_task` / `_reading_task` /
        # `_state_task` / `_sticker_label_task` 六个。漏掉的会在关闭后继续跑一轮，
        # 表现为"退出时日志里还在刷自主评估"。用循环变量拼，避免再漏。
        for task_attr in (
            "_autonomy_task",
            "_vision_task",
            "_voice_task",
            "_memory_task",
            "_events_task",
            "_autosnap_task",
            "_reading_task",
            "_state_task",
            "_sticker_label_task",
        ):
            task = getattr(self, task_attr, None)
            if task is None or task.done():
                continue
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.plugins.unload_all()
        if self.conversation.current is not None and not self.conversation.current.done():
            self.conversation.current.cancel()
            try:
                await self.conversation.current
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.server.close()

    def new_say_id(self) -> str:
        """给插件用的发言 id 分配器。"""
        return self.conversation.new_say_id()


def _parse_search_text(raw: str) -> list[dict[str, str]]:
    """把 `tools._web_search` 的**格式化文本**解析成结构化结果。

    ## 为什么要反向解析文本

    `_web_search` 返回的是给模型读的 Markdown 风格文本（实测格式）：

        结果数: 2

        ## 结果 1

        **标题**: 某篇文章

        **url**: https://example.com/a

        **来源**: 360

        **内容**: 摘要正文…

    工具层不需要返回 JSON（模型读文本更准），但 `reading.py` 需要
    `[{title, url, snippet}]`，所以这里做一次反向解析。

    ## ⚠️ 解析失败必须返回空列表，不能抛

    调用方（阅读循环）拿不到结果只是"这轮不读"，不该让整个循环挂掉。
    免费站 / 搜索后端失效是常态，抛异常会让阅读功能整体瘫痪。
    """
    import re as _re

    if not raw:
        return []
    # 搜索被关掉 / 出错时，工具层返回的是一句人话，不是结果列表
    head = raw[:30]
    if "没打开" in head or head.startswith("错误"):
        return []

    out: list[dict[str, str]] = []
    # 按 "## 结果 N" 切块
    blocks = _re.split(r"^#+ *结果 *\d+ *$", raw, flags=_re.MULTILINE)
    for b in blocks:
        url = _re.search(r"\*\*url\*\*[:：] *(\S+)", b, _re.IGNORECASE)
        if not url:
            continue
        title = _re.search(r"\*\*标题\*\*[:：] *(.+)", b)
        snippet = _re.search(r"\*\*内容\*\*[:：] *(.+)", b)
        out.append(
            {
                "title": (title.group(1).strip() if title else ""),
                "url": url.group(1).strip(),
                "snippet": (snippet.group(1).strip() if snippet else ""),
            }
        )
    return out
