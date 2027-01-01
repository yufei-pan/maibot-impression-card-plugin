# 印象卡片 (Impression Card)

为麦麦引入一套**欢乐向**的好感度 / 印象系统：群友可以查询自己（或他人）的「印象卡片」，
麦麦可以凭自己的喜好给人加减分、写印象笔记。一切数值都没有上下限——高分会顶出雷达边界、
负分会穿过圆心凹陷进去，好感量表条也能越过 `scale_min`–`scale_max` 两端。

> 这是一个 meme 向的插件，不必太当真。

> [!NOTE]
> 如果运行docker版请确保MaiBot已经升级到1.0.4或以上，本插件需要使用MaiBot内置playwright浏览器来渲染图片

## 功能一览

- **`/卡片`**（别名 `/card`、`/印象卡片`、`/impression_card`）：生成并发送一张印象卡图片。
  - `/卡片` 查自己；`/卡片 @某人` 或 `/卡片 名字` 查他人（可在配置里关闭查他人）。
  - 可选 **`雷达:N`**（或 `radar:` / `top_n:` / `雷达数:`）指定雷达图显示几个得分最高的维度；省略则用配置 `radar_top_n`（默认 5）。
  - 默认仅渲染已存档案。设 `[light_refresh] enabled = true` 会先用较短窗口的最近聊天做一次 LLM 增量微调（deltas），再渲染。微调**不会**发【系统通知】；持久印象笔记长于卡面上限时**不会被覆盖**。后台更新走 `[proactive]` 定期提醒 + `nudge_impression`。
  - 卡片布局（T 字型）：**顶部 title bar** = 头像+昵称（左）· 标题（中）· 好感度数字（右）；
    其下一条 **横向好感量表条**（映射 `scale_min`–`scale_max`，可双向越界）；
    **下方主区域** = 左侧多维属性**雷达图**、右侧放大的**印象笔记**。
- **`/刷新印象`**（别名 `/refresh_impression`）：结合记忆与最近聊天重新评估某人，再发卡（同样支持 `雷达:N`）。印象笔记长于卡面上限（`size_limit`）时保留原文，只重算分数。模型没给出可用的结果时档案不改动，并照实说没有刷新。
- **`/印象卡片帮助`**（别名 `/impression_card_help`、`/卡片帮助`、`/card_help`）：发送命令与雷达维度用法说明。
- 麦麦可调用的工具（LLM tools）：
  | 工具 | 作用 |
  | --- | --- |
  | `adjust_score` | 给某人某项加 / 减分（可负），按配置以【系统通知】播报 |
  | `set_score` | 直接把某项设为指定值（重置 / 校准） |
  | `append_impression` | 追加人物印象笔记（超长后台 LLM 精简） |
  | `rewrite_impression` | 覆盖人物印象笔记 |
  | `get_impression_detail` | 以 Markdown 返回某人的完整档案 |
  | `nudge_impression` | 用较小近期聊天对已有档案做增量微调（deltas，可选微调简介）。立即返回，LLM 在后台写入；没有档案时不要调用。对方最近没在当前聊天说过话则不改动 |
  | `refresh_impression` | 结合长期记忆 + 最近聊天 + 既有数据重算分值与简介；长笔记保留原文 |
  | `send_impression_card` | 向当前聊天主动发送印象卡片图片（同 `/卡片`；可选 `refresh_first`、`radar_top_n`） |

  > 工具的 `target` 传对方 QQ 号、昵称、别名、群名片或 person_id。群聊里必须写明（宿主不告诉工具是谁在说话），只有私聊可以省略（=对方）。纯数字先当有人用着的账号（宿主登记过，或最近在当前聊天发过消息的），再按名字找。`dimension` 传 `total`（好感度总值）或某个维度 key。

- **重名**：名字对得上不止一个人时，命令和工具都不会替你猜，会先问是哪一位；知道 QQ 号就用 QQ 号，命令里也可以 @ 对方。先看谁现在叫这个名字；没有人，才看谁以前叫过。
  - 比名字时不看大小写、全角半角、空格和符号：`Tom` 和 `tom`、`夜` 和 `「夜」`、`小明` 和 `小明✨` 都算同一个名字。只由符号组成的名字照原样比。
  - 现在的称呼：最近在当前聊天发过言的人，最新一条消息带着的昵称和群名片（看最近 512 条）；还有在 WebUI 里另外给 ta 起的别名。
  - 以前的称呼：宿主第一次见到的昵称、宿主记着的群名片、ta 更早的消息里的名字（也只看最近 512 条）、卡片上存的名字。别的群里的名片在本群不算数。
  - 群名片和昵称一样算数。同名的那个人很久没说话也算，只要 ta 最后一次在这里发言时还叫它（认不出的情况见下面的已知限制）。
- **改了昵称**：宿主只记第一次见到的昵称，之后不更新，取消了群名片也不记，所以要看消息。例如小明改名叫老王、阿强改名叫小明，两人改名后都在这里发过言（并且还在最近 512 条里），「小明」就是原来的阿强。宿主建档时把第一次的昵称当别名，这样的别名不算另外起的，卡片上也不显示。读不到最近的消息时，按名字找的一律不猜，会请你改用 QQ 号或 @。
- **已知限制**（详情和办法见 [docs/limitations.md](docs/limitations.md)）：
  - 旧卡片里可能记着别人的事（0.4.0 以前混进的，0.4.2 以前按名字记错人的）；刷新不保证清掉，长笔记更是原样保留，要清就删掉重建。
  - 很久没在这里说话的同名人，有时不追问，认成现在叫这个名字的那位。
  - 同名的人不再说话了，这个名字还是每次都要问；给还在的那位换个称呼或另起别名就好。
  - 名字看起来一样、用的字不一样时，算两个名字，不会追问。
  - 麦麦自己把话里的人认错了，插件看不出来；评分时也可能认错。
  - 聊天里别人说某人说过、做过什么，评分时可能当真。
  - 合并过的两个账号，按别名找会说重名。
  - 只打过命令、还没有卡片的人，最近没在当前聊天出现过就只能 @。
  - 旧版本给没人用的号码建的卡片，按号码仍找得到。
- **@ 机器人**（宿主 1.4 起；更早的宿主只认以 `/` 开头的消息）：`@麦麦 /卡片` 查的是你自己；`@麦麦 /卡片 @张三` 查张三。

- **定期提醒（`[proactive]`）**：默认每 **300 秒** 扫描聊天流；每个流默认每 **6 小时** 最多提醒一次。只对间隔内**有过新消息**的聊天唤醒规划器（第一次见到某流只记下时间、不触发）。简报（附发言者的账号，好让规划器区分重名的人）写入内部上下文后调用 `maisaka.proactive.trigger`；默认意图要求**少说话**，小幅更新用 `nudge_impression`。设 `[proactive] enabled = false` 可关闭。

## 数值与维度

- **好感度（总值）**始终存在、独立加减，用顶部数字 + 横向量表条展示，可越界。
- **子项维度**可在 `config.toml` 的 `[[dimensions]]` 里任意增删改，默认内置 **22 项**
  （混合养成 / 抽象 meme / RPG 属性，数量对齐大阿尔卡纳）：熟悉、信赖、欢乐、省心、贴贴、抽象、
  含金量、合拍、安心、慷慨、智力、魅力、活跃、幸运、混沌、中二、缘分、直觉、不羁、神秘、虔诚、希望。
  - 各子项均为**正向表述**（越高越好）：加分=认可，扣分=不满。
  - 默认不在 config 里写维度即用内置 22 项，插件升级新增维度也能自动用上。
  - 改 `label` / 顺序而保持 `key` 不变**不会丢数据**；改 `key` 视为新维度（旧值默认保留）。
  - 新增维度、未评分项、未生成用户的**默认值由 `default_score` 配置**（出厂默认 5）。
  - 图表参考区间由 **`scale_min` / `scale_max`** 配置（出厂默认 0–10）；冷启动 / 刷新 prompt 会注入当前配置值。
- **雷达图维度选取**（`radar_top_n`，默认 5）：
  - 取得分最高的 N 项；若最低分为负数，则显示最高 N−1 项 + 最低 1 项。
  - 命令 / 工具可临时覆盖：`雷达:N` 或 `radar_top_n` 参数（0 表示用配置值）。

## 印象笔记与持久化

- **`size_limit`（默认 256 字符）**：卡面右侧印象笔记的显示上限。
- **`impression_note_size_limit`（默认 81920 字节）**：`persistent_impression` 开启时的数据库存储上限；超出后强制 LLM 精简并写回。
- **`persistent_impression`（默认开启）**：
  - 库中可累积长文（在 `impression_note_size_limit` 内）；`append_impression` / `rewrite_impression` 逻辑相同。
  - 生成卡片时若超出 `size_limit`，**临时**用 LLM 精简卡面显示，**不改数据库**。
  - 长于 `size_limit` 的笔记，刷新和微调都**只改分数、不换掉它**；不想要了，就让麦麦改写（`rewrite_impression`）。不超过的，刷新时照旧重写。
  - 建档或刷新时，模型写的新简介超过 `size_limit` 的，先精简到上限以内再存（精简不成就截断），不当成长笔记（关掉 `persistent_impression` 时也一样）。开着时，微调把笔记写过 `size_limit` 的，按长笔记算。
  - 超出 `impression_note_size_limit` 时，后台 LLM 精简并**写回数据库**（与 append / rewrite 无关）。精简期间笔记又被改过，或模型没能压到上限以内，就保留原文，等下次写入再试。
  - 建档、刷新或微调期间（模型要想几十秒）工具又改了分数或笔记，保留改过的；微调的增量加在当时的分数上。
- **关闭 `persistent_impression`**：忽略 `impression_note_size_limit`，沿用旧行为——以 `size_limit` 为唯一上限，超出后在写入时后台精简入库；卡面读库，还超长时（精简没成功）临时精简或截断。

## 图片格式

卡片本身**没有任何合成动画效果**。是否出动图，**只取决于用户头像本身是不是动图**：

- 头像是动图（多帧 gif / webp / apng）→ 把头像各帧合进卡片，输出动图（`animated_format`：`animated_webp` 默认 / `apng` / `gif`）。
- 头像是静态图、拉不到头像、或关掉 `animate_with_avatar` → 输出静态单张（`static_format`：`webp` 默认 / `png` / `jpg`）。

其它 `[image]` 项：`max_avatar_frames`（动图头像取帧上限，超出抽样）、`avatar_frame_fallback_ms`、
`loop`、`jpg_quality`、`webp_quality`、`background_color`（jpg/gif 填充底色）、`send_as_emoji`（走表情通道）。

> 实现：`render.html2png` 只出一张 PNG。动图路径下，卡片先把头像位置用纯色块（色键）渲染一次，
> 再由 Pillow 把头像每帧贴进色键区域——形状由模板自身的圆角/边框决定，对自定义模板也通用，且**只渲染一次浏览器**。

## 卡片外观

`[card]` 的 `card_template` 指向 HTML 模板（相对插件目录），内置三套：

- `assets/parchment.html` — 羊皮纸
- `assets/holo.html` — 全息科技
- `assets/cute.html` — 可爱贴纸

指向你自己的 HTML 即可完全自定义。模板可用的占位符与必须保留的 SVG 着色类，见各内置模板顶部注释。

## WebUI 配置提示

每个配置项都带中文 `description`，WebUI 默认在鼠标悬浮该项标签时弹出中文说明。

## 数据存储

- 存于 MaiBot 给插件的数据目录 `data/plugins/com.0-hz.impression-card/` 下的 SQLite（默认 `affinity.sqlite3`，完整路径看启动日志「印象卡片插件已加载」那一行，在「数据=」后面），按 `person_id` 主键。更新或卸载插件不会动它。
- MaiBot 1.4.0 起新装的，还有在 WebUI 里新建的 Bot，`plugins/` 和 `data/` 在每个 Bot 自己的 `bots/<编号>/` 下面。用 Docker 的：照官方的 `docker-compose.yml`，日志里的 `/MaiMBot/plugins/` 在宿主机上是 `data/MaiMBot/plugins/`，`/MaiMBot/data/plugins/` 是 `data/MaiMBot-plugin-data/`，`/MaiMBot/bots/` 是 `data/MaiMBot-bots/`。
- `store_path` 填相对路径的，从这个数据目录算起；填绝对路径的，照填的用。还填着旧默认值 `data/affinity.sqlite3` 的，当作默认。
- **跨私聊 / 群聊共用一份**：同一个人在哪都查到同一张卡。

0.4.3 及更早把它放在插件目录里（默认 `data/affinity.sqlite3`）。升级后第一次启动会自动搬过来，搬不过去就接着用旧的那份，日志里会说明，下次启动再试。

> [!IMPORTANT]
> 从 0.4.3 及更早升级前，先把插件目录里的 `data/affinity.sqlite3` 复制一份到插件目录外面（`store_path` 改过的，复制它指的那个文件）。上传 ZIP 或从 Git 仓库覆盖安装、先卸载再安装、自己换掉插件文件夹，还有在 WebUI 里更新没有 `.git` 的插件目录，都可能在新版本启动之前就把旧目录删掉或换掉，新版本只能从空的开始。
>
> 更新后卡片没了的：停下 MaiBot，用复制的那份盖掉启动日志里「数据=」后面写的那个文件（文件名照那里的），再启动；更新后才建的卡片不在里面。没有先复制的，看看插件目录旁边的 `.update_backups` 里有没有旧目录；ZIP 覆盖和卸载不留旧目录。

换回 0.4.3 或更早：先把插件换成旧版本，再停下 MaiBot，把 `affinity.sqlite3` 从数据目录移回插件目录的 `data/` 里（没有这个文件夹就新建；旧版本已经启动过的，盖掉它新建的那份。`store_path` 填过别的相对路径的，移回插件目录里同样的位置；这项设置跟着旧目录没了的，先填回去），再启动。

## 关于「从记忆系统调取信息」

新用户（库里没有）或刷新时，麦麦会结合以下来源生成各维度分值与简介（长笔记保留原文，只重算分值）：

1. **`PersonInfo.memory_points`**（若仍有数据）
2. Host 能力 **`knowledge.search`**（底层 A_Memorix）：用 ta 的昵称、别名、群名片和账号检索，**只采用点名说到 ta 的条目**
3. 全部已知身份指代（QQ 号、昵称、别名、群名片等）
4. 当前聊天最近 24 小时的记录（默认最多 512 条，`recent_messages_limit` 可配）；**ta 在其中说过话才会采用**（只打命令、戳一戳或入群这类通知不算，也不给模型看）。谁说的按账号认：和 ta 同名的别人写成「另一个小明」（引用标的是谁、这条消息 @ 的是谁，认得出时也这样写；引用的原话里提到的名字照原样），好让模型不把那个人的言行算到 ta 头上

宿主返回的记忆只有正文，不写是谁的，所以插件按称呼筛选，并告诉模型这些条目也可能在说别人或同名的人。代价是：

- 没写名字的记忆（例如「喜欢吃辣」）用不上；宿主每条只给前 160 个字，名字在后面的也认不出。
- 只按宿主记着的称呼找：别名、第一次见到的昵称、群名片，加上卡片存过的名字和账号。麦麦记事时用的是给 ta 起的别名（没另起过的话就是第一次的昵称），ta 改名后也不变；只写了新昵称的记忆可能用不上。提示词会说明：麦麦记事用过的名字（别名、第一次见到的昵称）和卡片上存的名字，以前叫过、现在不叫了的，在长期记忆和旧笔记里指的是 ta，在最近的聊天里可能是别人。旧群名片和更早消息里的昵称不这样说明。
- 字母、数字或汉字不足两个的称呼（单字、纯符号）不参与检索和筛选（「安」会命中「晚安」），这样的人靠别名、群名片或账号来认。
- 建档时的别名或卡片存过的名字，若宿主记着它是别人的称呼（别名、第一次的昵称、群名片），就不再用它检索和筛选长期记忆，写在这个名字下的记忆会算给那个人；ta 自己也叫这个名字时除外。按名字找人不受这一条影响。
- 中文没有词界：昵称恰好是常用词时，仍可能混进无关条目。含有这个名字的别人的称呼（「张小明」之于「小明」）会排除。

`[cold_start]` 下还可调 `memory_search_limit`、`memory_max_items`、`memory_max_chars` 控制写入 prompt 的长期记忆规模。刷新印象时有独立的重评指引（`refresh_guidance`），避免分数惯性膨胀。

> 无需修改 MaiBot 主程序：记忆检索走内置 `knowledge.search` 能力（已在 `_manifest.json` 声明）。

## 权限与网络边界

### 刷新印象权限

- **`refresh_admin_only`（默认 `true`）**：仅管理员可使用 `/刷新印象` 主动重算印象。
- **`admin_qq_ids`**：管理员 QQ 号列表，例如 `["123456789", "987654321"]`。
- `/卡片` 不受限；新用户查卡触发的冷启动生成也不受限。
- 麦麦调用的工具（`nudge_impression`、`refresh_impression`、`send_impression_card` 等）不受此限制。
- 设为 `refresh_admin_only = false` 可恢复所有人可用 `/刷新印象`。

> **从 v0.2.1 升级**：v0.2.2 起 `/刷新印象` 默认仅管理员可用。升级后请在 `config.toml` 的 `[general]` 中配置 `admin_qq_ids`（你的 QQ 号），或设 `refresh_admin_only = false` 恢复旧行为；未配置时所有人使用 `/刷新印象` 会收到提示。`/卡片` 与麦麦工具不受影响。

声明的 `capabilities`（见 `_manifest.json`）全部是 Host SDK 暴露的能力字符串，无一处冗余：

- **`database.get`**：读取 Host 内置 `PersonInfo` 表（身份解析、群名片匹配、`memory_points` 冷启动和刷新）、`Individual` 表（现在的别名；1.4.0 及以前的宿主没有）和 `Messages` 表（按名字只找到一个人时，再看有没有别人最后一次发言时也叫它；每次只取一条消息，只用里面的账号、昵称和群名片）。
  好感度数据另存于插件自己的本地 SQLite（见上面的「数据存储」），二者不同，`database.get` 仅用于读
  这三张表，**确为必需**。冒烟测试 `test_manifest_capabilities_cover_usage` 会校验声明与源码用量一致。
- **`person.get_value`**：仅在冷启动和刷新加载长期记忆时读取**唯一一个 key —— `memory_points`**（`PersonInfo`
  里没有该字段时的回退路径），不读取任意 Person 字段。
- 其余 `person.get_id` / `knowledge.search` / `llm.generate` / `render.html2png`
  / `send.*` / `config.get` / `chat.get_all_streams` / `message.count_new` / `message.get_recent`
  / `message.get_by_time_in_chat`（最近的聊天、大家现在的昵称和群名片、定期提醒的发言者）/ `maisaka.context.append`
  / `maisaka.proactive.trigger` 各有明确用途。

**出站网络**：插件唯一的对外请求是拉取 QQ 头像 —— `GET https://q1.qlogo.cn/g?b=qq&nk=<QQ号>&s=640`。

- 协议 / 主机 / 路径**全部硬编码**，URL 中唯一被替换的 `<QQ号>` 必须先通过纯 ASCII 数字校验
  （`_is_qq_user_id`），调用方无法注入 scheme / host，**不存在 SSRF 面**；只对平台属于 QQ 系
  （`qq`/`qqguild`/`napcat`）的用户发起。
- 发出的唯一数据是对方 QQ 号；8s 超时；失败即静默回退占位头像。
- Host SDK **没有「出站网络」这一 capability**（`capabilities` 是封闭枚举，httpx 直接由插件进程发起、
  不经 Host 令牌），因此 `_manifest.json` 无从声明；改以本节文档化来源与校验策略。
- 需要纯离线 / 隐私场景，设 `[image] fetch_avatar = false` 即彻底关闭该请求。

## 配置

所有可调项见 `config.default.toml`。除 `[[dimensions]]` 外的字段**留空 / 注释掉即用内置默认**；
插件升级调整默认时，留空字段会自动跟随新值。

LLM 调用（冷启动 / 刷新印象 / 查询微调 / 简介精简）的 `cap.call` RPC 超时由 `[general] llm_rpc_timeout_ms` 控制，默认 **120000**（120 秒）。查询微调与冷启动共用该超时，没有单独的 timeout 配置项。会在返回前等待 LLM 的工具和命令（`refresh_impression`、`get_impression_detail`、`send_impression_card`、`/卡片`、`/刷新印象`）向 Host 声明的调用上限是 `llm_rpc_timeout_ms × 2 + 10000`：按评分一次、精简一次（模型把新简介写长了，或者卡面要精简长笔记）算。精简一次压不到上限时会再试（`max_compact_attempts`，默认 3 次），模型又很慢的话可能超过这个上限。`nudge_impression` 立即返回，不占这个上限。改 `llm_rpc_timeout_ms` 后需要重载插件，Host 才会用新的调用上限。

`[proactive]` 控制定期提醒：`interval_hours`（默认 6）是每个聊天流的提醒间隔；`poll_seconds`（默认 300）是扫描间隔；只对间隔内有过消息的活跃聊天触发；默认意图少说话。`enabled = false` 关闭扫描循环。

## 安装

1. 把本目录放进（或软链到）`MaiBot/plugins/`（MaiBot 1.4.0 起新装的，还有在 WebUI 里新建的 Bot，是 `MaiBot/bots/<编号>/plugins/`）。
2. 依赖：`httpx`、`pillow`（见 `_manifest.json`）。卡面中文渲染使用插件内置 `assets/fonts/` 的 Noto Sans SC（woff2），**无需访问 Google Fonts 或外网**。
3. 启动 MaiBot 自动加载，或在 WebUI 中管理。

## 开发 / 测试

离线冒烟测试（不依赖 Host）：

```bash
PYTHONPATH=../maibot-plugin-sdk python tests/smoke_test.py
```

覆盖：能力声明与源码一致、配置一致性、维度解析、SVG 生成（雷达 + 量表条双向越界）、
模板占位符渲染、头像帧解析与色键合成、身份 / 别名解析、雷达 top_n 选取、长期记忆 helper 等。

## License

MIT
