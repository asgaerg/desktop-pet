# v0.4.1 — 删掉「退出全部实例」+ 气泡可常驻

**发布日期**：2026-11-30

这一版只有两件事，但都是用户直接提的：

1. **删掉「退出全部实例」** —— 单实例锁可靠之后它只剩误导
2. **气泡存在时间下限抬到 10 秒、上限取消**（填 0 = 永不消失）

顺带修掉一个**存量 bug**：语音配置热更新从未生效。

---

## 一、删「退出全部实例」

### 为什么可以删

这个按钮存在的前提是"多开挡不住"。当年的记录写着：

> 单实例锁一旦陈旧会让程序静默退出 0）。代价是用户反复双击会堆出很多实例
> —— 实测同时跑 11 个，屏幕上叠在一起，看起来像各种诡异 bug。
> 而"一次只关一个"对用户毫无意义：他看得见的是十几个窗口，得关十几次。

2026-10 已经把单实例换成**自己实现**的（锁文件 + PID 存活检查）——
因为 Electron 的 `requestSingleInstanceLock()` 在本环境**恒返回 false**，
根本不在工作。

既然多开真被挡住了，这个按钮就从"救命"变成"误导"：它暗示
"屏幕上可能有好几只宠物"。

### 删了哪些地方

| 文件 | 删掉的东西 |
|---|---|
| `settings.html` | 「退出全部实例」整个设置块 |
| `settings.js` | `ui.quitAll` 引用 + 点击绑定 |
| `preload/settings.ts` | `quitAll` 通道 + API 方法 |
| `trayTemplate.ts` | `quit-all` 菜单项 + 类型联合成员 |
| `petMenuTemplate.ts` | 「退出全部实例」菜单项 |
| `index.ts` | 托盘传参 / 菜单处理器 / IPC / `quitAll()` 函数 |
| `tray.ts` · `petMenu.ts` | `onQuitAll` / `quitAll` 类型字段 |

**`quitCoordinator` 保留** —— 它还负责退出请求文件的收尾（`clear`/`stop`）
和跨实例兜底广播。万一某个旧版本实例还在跑，仍能被通知到；只是界面上
不再提供这个按钮。

顺手改了「退出程序」的说明：原来是「只结束**当前这一个**实例」，
既然不会有多个，"当前这一个"这个限定反而奇怪。改成「结束宠物并退出程序」。

### 托盘菜单：5 项 → 4 项

```
显示/隐藏宠物 · 宠物大小 > · 设置… · 退出
```

测试断言从「5 项 + 2 分隔线」改成「4 项 + 2 分隔线」，
并加了一条**反向断言**（`quit-all` 不能回来）。

---

## 二、气泡存在时间：10 秒 ~ 无限

原来 1 秒 ~ 120 秒。

| 常量 | 原来 | 现在 |
|---|---|---|
| `BUBBLE_LINGER_MIN_MS` | 1 000 | **10 000** |
| `BUBBLE_LINGER_MAX_MS` | 120 000 | **86 400 000**（24h，只做防呆） |
| `BUBBLE_LINGER_INFINITE_MS` | — | **0**（新增哨兵） |

`clampBubbleLinger()` 分三段：

```
n <= 0        -> 0（无限，原样保留哨兵）
0 < n < 10s   -> 抬到 10s
n >= 10s      -> 原值，最大钳到 24 小时
```

`bubbleWindow.scheduleHide()` 遇到 `ms <= 0` **不设计时器** ——
气泡会一直停在屏幕上，直到下一条内容把它替换掉。日志会留一条
`[气泡] 存在时间=无限，不设计时器`，方便排查"气泡怎么不消失"。

设置页输入框：`min="0" max="86400"`，说明文字讲清「填 0 = 永不自动消失」。

### ⚠️ 为什么哨兵用 `0` 而不是 `Infinity`

```js
JSON.stringify(Infinity)   // "null"
```

设置是落盘成 JSON 的。用 `Infinity` 存进去，重启读回来是 `null`，
**静默退回默认值** —— 典型的"改了不生效"。`0` 是合法 JSON 数字，
而且"0 秒存在时间"本来也不成立，拿来当哨兵不会歧义。

---

## 三、顺带修掉一个存量 bug：语音配置热更新从未生效

验证重启时，日志里冒出来：

```
AttributeError: type object 'VoiceConfig' has no attribute '_voice_config_from'
  fresh = type(self.voice.voice_config)._voice_config_from(self.config)
```

`self.voice.voice_config` 是 `VoiceConfig` 实例，它的 type 是 `VoiceConfig`；
而 `_voice_config_from` 是 **`VoiceSession`** 的静态方法。

后果：**每次刷新都抛异常**，被 `except` 吞成 `debug` 日志。表现就是
「按住说话的触发模式 / 唤醒词改了不生效，要重启才生效」——
又一个不报错的静默失效（和 `history_token_budget` 没进白名单、
`emoji_sticker_rate` 只写盘不热更是同一族）。

修法两处：

```python
fresh = type(self.voice)._voice_config_from(self.config)   # 改取 VoiceSession
log.warning("语音配置刷新失败（已忽略）", exc_info=True)      # debug -> warning
```

把 debug 提到 warning 是刻意的：这类"被 catch 吞掉的配置失效"
必须能在日志里一眼看到。

---

## 四、测试

| 门禁 | 结果 |
|---|---|
| 后端自检 | 215/215 |
| 主进程 | 617/617（+5，托盘菜单断言 + 反向断言） |
| 渲染层 | 27/27 |
| 协议一致性 | 11/11 |

重启后确认 `_voice_config_from` 的 AttributeError 已消失。

---

## 五、安装包

```
DesktopPet-0.4.1-online-setup.exe
```
