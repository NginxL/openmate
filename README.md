# OpenMate

OpenMate 是一组开源（MIT）的 [Persona](https://github.com/nwverse/persona) 扩展，把聊天软件接进 Persona：私聊和群消息进收件箱和知识库，Persona 的助手和 Agent 可以在聊天软件里替你出面。助手以你身份主动发的每一条消息都要你先在手机上确认。有四种消息不再逐条确认，发出后会记进 Persona 的“以你身份发出的消息”记录（发出后扩展立刻退出等少数情况下，可能缺记一条）：你自己发起的「！」请求（原 `/agent`）的回复；你勾选的群里有人真正 @ 你时的自动代答；飞书文档评论里 @ 你时的文档代答（默认关闭，要单独打开）；Persona 渠道在你指定的一个会话里的回答和问题（默认没有指定，一条都不发）。

第一个扩展是**飞书**（`openmate-feishu`）。第二个是**微信**（`openmate-wechat`，一期做「！」请求、群里自动代答和收图片等媒体，见下文）。钉钉以后再做。

> **现状**：一期的平台无关核心（协议、存储、收件箱、会话页、知识库归档、扫码登录流程、写操作、「！」请求）和连接飞书的 LarkAgentX 后端（一期 1b）都已经完成，有完整的自动测试（后端用假的 LarkAgentX 测，另有不联网、不登录的真实 LarkAgentX 冒烟测试）。作者的账号每天在真实使用：飞书和微信的扫码登录、收发消息、「！」请求、群里自动代答、今天页都在用；文档代答还没有在真实账号上跑过。
>
> 飞书数据防泄漏（DLP）审核扣下的消息，飞书不会把正文发给这个客户端，OpenMate 也不会去绕过：被拦截的写明“被安全策略拦下”，审核中的过一会儿再读。

## 和 Persona 的关系

- **仓库就是扩展市场**：根目录的 `persona-extensions.json` 是市场索引，在 Persona 里添加市场 `github:NginxL/openmate` 就能搜到并安装。发布包放在 `packages/<id>/<版本>/` 里，带 sha256 和大小，发布后不再改动。
- **标准的 Persona 扩展**：每个扩展有自己的 `persona-extension.json`，程序通过 Persona 公开的扩展协议和连接器协议（标准输入输出上的 JSON 行）和 hub 通信。飞书扩展的连接器 id 是 `matefeishu`，工具名都以 `matefeishu_` 开头，可以和其他飞书扩展同时安装。
- **登录信息只存在 hub 里**：扫码得到的凭据通过连接器的 `secrets.*` 加密保存在 hub 的数据库里，从不写进文件或日志。
- 需要 Persona hub 构建号 202611110000 或更新。

## 飞书扩展能做什么

| 功能 | 说明 |
| --- | --- |
| 登录 | 扫码登录，支持飞书和 Lark（国际版），可以配置代理 |
| 收件箱 | 最近 3 天、最多 200 个会话：私聊里没回的、群里 @我 没回的、群里的新消息。私聊每个会话一条；群里话题外说的话是这个群的一条（id 照旧是会话 id），每个话题再各一条：话题里的上下文、“我回复了就算结束”、会话页（可往前翻、可在页里回复）和回复（发进这个话题）都只算这个话题；普通群里话题的根消息是在群聊主界面说的，仍算在群的那条里，我在这个话题里回复了，群的那条也算结束；话题模式的群每个话题一条。没有 @我 的群消息按规则直接判为噪音，不调用模型；在飞书里设了“消息免打扰”的群，没有 @我 的消息直接算已读、不留在待处理里（存不存进知识库按 Persona 知识库对免打扰群的设置，读不到免打扰状态的群按免打扰算；@我 的照常分拣，之后的闲聊不顶掉它；读不出免打扰状态时照旧）。设置“照常分拣的群”里列的群，没有 @我 的消息也交给 AI 分拣（免打扰也一样）；设置“不交给收件箱 AI 的私聊”里列的私聊照常进收件箱，但不调用模型，一律算“要你处理”，条目里也不带消息内容（打开会话看），实时快照里也不带它的预览。两项默认都空。我最后回复了就算结束。你在飞书里做过的事作为证据交给 Persona（`owner_response`，由 Persona 判断算不算处理完）：你的回复原文；或者你在私聊、@我 的最新几条未回消息上加的表情（🤔、❌ 这类「！」请求自己的表情不算）。可以写自己的分拣规则 没回复过的条目还带最新一条消息的全文（`last_text`，最多 4000 字符；设为不交给收件箱 AI 的私聊不带），Persona 盯消息的关键词按它匹配，不只看 200 字预览。 |
| 收件箱回复 | 以你本人身份发出，同一条回复只发一次。Persona 建议的回复里带了要 @ 的人（id 和名字）时发成真 @（按会话成员核对，对不上就不发并说明）；用了 Markdown 子集的按飞书富文本发，规则同 `matefeishu_send` |
| 中转站（StarkMesh） | 中转站页和侧栏用量条显示号池额度和账号状态，需要配置 StarkMesh 地址和只读管理密钥。「StarkMesh 后台告警」默认关闭，开启后每 5 分钟检查一次，需要批准新增的「发通知」权限。Persona 网页端要打开系统通知才能收到提醒 |
| 会话页 | 每页最多 50 条，可以往前翻，本地没有的旧消息会从飞书补拉；图片 4 MB 以内可以预览。带格式的消息（加粗、斜体、列表、引用、标题、代码、链接）按安全的 Markdown 显示：消息里的每个字都转义，链接只认 http/https；命令、@、知识库归档、引用和给模型看的上下文仍用纯文本。富文本里的内嵌图片和普通图片一样能预览、能用 `matefeishu_media` 下载 |
| 知识库 | 按游标增量归档聊天记录，附件 20 MB 以内按需下载。群的免打扰状态随批次交给 Persona（读不到按免打扰算）。飞书消息带上表情回应（哪种表情、几个人、有没有你，不带别人是谁）；你之后在飞书里自己加或撤表情，那条消息会重新交给 Persona 更新（OpenMate 给 /agent 请求打的 🤔 ✅ ❌ 不算你的）。微信不变 |
| 本地消息保留 | “本地消息保留天数”默认是 0（一直保留），设为 1 到 3650 后每 6 小时清一次本机缓存。每个会话至少留最新 300 条，最近一天收到或补拉的也留着。知识库还在读时，只删超过天数且它已经读过的消息。读取进度 7 天没动，或开启 7 天后知识库从没读过，就按设定天数清理。收件箱、「！」请求的上下文和知识库补导入只能看到留下的消息。会话页和消息工具往前翻会从飞书补拉，被删的话题开头和被引用的消息也会按需取回 |
| 知识库选群 | 飞书声明了 Persona 的“历史”能力：在 Persona 的“设置 → 知识库选择 → 单项设置 → 添加聊天”里选来源“飞书（OpenMate）”，能搜到这个扩展存过的会话，添加后打开“全部保存”，这个群以后的消息就全部进知识库（不打开时只存 @我 和我发言前后的消息）。旧消息可以用 Persona 的历史导入补进来，只能补扩展登录以来存下的部分 |
| 只读工具 | `matefeishu_status`、`matefeishu_chats`、`matefeishu_messages`（可按时间段和关键词查，会自己往前补读历史）、`matefeishu_search`（搜人和群）、`matefeishu_docs`（通过管理端的 lark-cli 只读集成搜文档）、`matefeishu_members`（列出一个群里的人和机器人：用户 id、在这个群里显示的准确名字、是人还是机器人；真 @ 时用，列表缓存 5 分钟，登录登出时清掉）、`matefeishu_starkmesh`（中转站额度：还剩多少号、多久重置、哪些号不可用，早报用它）、`matefeishu_message_emotions`（一个会话里最多 50 条本地已有的消息：正文里的内嵌表情（消息里读成「[表情:KEY]」）和每种表情回应有几个人，不说是谁）、`matefeishu_media`（按消息 id 以现在登录的账号把图片或文件下载到本机临时目录（每次重新下载，25 MB 以内），返回本地路径；`matefeishu_messages` 和 /agent 上下文里带图片或文件的消息写着「看图：matefeishu_media message=…」） |
| 飞书自带的搜索和已读 | `matefeishu_search_messages`：用飞书自己的搜索按关键词、会话、发送人、@我 的、时间段搜消息，可以翻页、可以从最早开始搜；飞书搜索不可用或限流时退回本机存过的消息（结果里会注明）。`matefeishu_context`：按消息 id（或会话加位置）看一条消息前后的几条，本地没有的从飞书读来显示（不存进本机）。`matefeishu_read_state`：一条消息有几个人读了、谁读了谁没读。`matefeishu_search_docs`：用飞书自己的搜索找云文档和知识库页面（不经过 lark-cli，`matefeishu_docs` 不变）。`matefeishu_chats` 可以只列飞书里还有未读的会话（`unread_only`），并标出未读条数 |
| 收件箱跟飞书同步 | 你在飞书里读到了最新一条，或者把会话放进「完成」，这个会话在收件箱里就不再待处理；Persona 定期问哪些条目可以收起（`inbox.settle`），OpenMate 先向飞书读一次这些会话的已读位置和「完成」状态，再按原因回答：在飞书里已读、你已回复、已退群或读不到、免打扰群里没 @你、被你排除。话题里的回复只按“你已回复”收起。`snapshot.get` 从本机数据在 3 秒内给出未读会话的快照（私聊和 @你 的一组，其他群一组，免打扰的群不列）：未读只数收件箱里还开着的条目，和 `matefeishu_chats` 的 `unread_only` 一样，只在收件箱读的那一段里数（私聊最近 60 条，群最近 300 条） |
| 收件箱和知识库排除 | 扩展设置里的「收件箱和知识库排除的会话」（会话 id，最多 100 个，默认不填）和「全部私聊不进收件箱和知识库」（默认关）：排除的会话不进收件箱、实时快照、知识库归档、知识库选群和历史导入，收件箱里已有的条目按“已排除”收起；打开「全部私聊…」时，还没读到详情、不知道是私聊还是群的会话先按私聊排除，读到后再放进来。不影响「！」请求、自动代答和助手的消息工具。不填就和以前一样 |
| 机器人私聊仅供参考 | 「机器人和应用的私聊归为仅供参考」默认关；打开后，和机器人、应用的私聊在收件箱里归为“机器人消息”，按“仅供参考”放，不交给 AI 分拣 |
| 历史导入的锚点 | Persona 历史导入问“我发过言、@我 的位置”（`history.anchors`）时，先用飞书自己的搜索从最早开始找，搜索不可用时退回本机存过的消息；被限流时让 Persona 过一会儿再问。只给本机存过的消息（历史导入只能补扩展登录以来存下的部分），翻页时沿用第一页的会话和时间范围 |
| 写操作 | `matefeishu_send`、`matefeishu_send_dm`：每次都在手机上确认全文和发给谁；同一个请求只执行一次；结果不确定时绝不重发；飞书明确拒收（4xx、回包状态非 0、负数消息 id）时报出飞书的错误码和说明（不带正文），这条请求可以重发。在话题群里不带回复对象发的新消息（文字、带 @、带格式、图片）标成新话题。正文可以用 Markdown 的一个子集排版，发成飞书富文本：`**粗体**`、`[文字](https://链接)`、`- ` / `1. ` 开头的列表（不嵌套）、`` `行内代码` ``、围栏代码块、`# ` 标题（显示成加粗的一行）、`> ` 引用；一种都没用就照旧按纯文本发。确认卡上标明按富文本发送、用到哪些格式，下面是写的原文（链接地址可见）。`at` 和正文里的「@名字」照旧变成真 @，但带格式发送时，写在代码、链接或裸链接里的「@名字」不算，那个人的 @ 单独放在最前面一段（纯文本照旧）；含 @ 的那一段里的行内代码按原样（带反引号）显示，确认卡上会注明。可以带一张本机图片（`image`：/tmp 下的 PNG 或 JPG，10 MB 以内），确认卡上写明图片名、大小和 SHA-256，文字发出后紧跟着单独发出；确认后图片变了就整条不发。暂不支持发普通文件。`matefeishu_react`（以你本人身份给一条消息加上或撤掉一个表情回应）、`matefeishu_mark_read`（以你本人身份把会话标成已读到别人发的某条消息，确认卡上写明对方可能会看到你已读；自己发的、系统消息、话题里的回复、本地没有位置的都不行）：同样每次都在确认卡上确认，同一个请求只执行一次，做完回读核实，核实不了就报“结果不确定”或报错，不自动重试。收消息、翻历史、轮询都不会自动标已读 |
| 编辑消息 | `matefeishu_edit`：以你本人身份修改你自己 24 小时内发的一条文字消息（对方会看到“已编辑”）。只在你明确要求修改时使用；每次都在确认卡上写明会话、原文全文和改后全文；同一个请求只执行一次；改完回读核实，核实不了就报“结果不确定”，不自动重发。不撤回消息 |
| 发送身份选项（`outbound_send`） | Persona 助手要往飞书会话发消息时，确认卡或发送人选择里多一个“以你本人身份发（飞书 · OpenMate）”的选项；还是要你在手机上选定并确认，OpenMate 才发，绝不在没确认时发出。会话按开放平台的 `oc_…` id 认：飞书在会话记录里带了这个 id，OpenMate 把它和自己的会话对上（只认你最近打开过、收到过消息的会话，认不出就显示为不可选并写明原因）。发送只用确认时那个账号，换了账号就不发；同一个请求只发一次，结果不确定时如实说不确定、不重发。要 @ 的人在这个会话的成员里按 id 或唯一的名字找，做成真 @，找不到或重名就不可选；不能 @所有人。要回到原话题里但认不出原消息时不可选（不会发成一条孤立的新消息）；只是引用回复而认不出原消息时，作为新消息发并在选项上注明。以 OpenMate 的命令开头的消息（`/agent …`、`/stop`）不可选，以你的身份发出会被当成你自己下的命令；以 `！` 开头、按上面的规则算请求或停止的，只在打开了“启用「！」请求”或发到“Persona 渠道会话”时不可选。不认识这项能力的旧版 Persona 会忽略它，其余功能照常 |
| `！`（原 `/agent`） | 你自己在飞书里发以 `！` 开头的消息（全角“！”或半角“!”都行，后面可以直接跟字，例如 `！看下这个报错怎么回事`；感叹号后面要写着事情：紧跟半角标点或符号的不算（`!=`、`![图](…)`、`!?`、`!:`；`@` 和 `#` 可以，例如 `！@张三 帮我回他`、`！#123 看下`），只有标点、表情的也不算（`！？`、`！。。。`、`！😂`、`！[捂脸]`）；全角的书名号、引号、括号、冒号开头可以（`！《周报》总结一下`、`！：看下`，开头的全角冒号和 `/agent：` 一样会去掉）；开头连着两个以上感叹号的不算，句中的感叹号也不算；不以“/”开头，群里别的机器人不会当成自己的命令；以前的 `/agent …` 和设置里另设的前缀、别名照样能用），或者发一条真正 @ 你自己的消息（`@自己 …`，@ 后面的话就是要办的事；不以“/”开头，群里别的机器人不会当成自己的命令；设置“@自己 也交给 Agent”默认打开，可关），交给 Agent 处理并以你的身份回复到提问的地方（富文本消息：标题行之后开头写 `/agent` 也算；`！` 只认普通文字和没有标题、开头就是 `！` 的富文本，有标题的富文本、开头是手打的 @、原生引用块或代码块的消息，以及卡片、文件里的 `！` 都不算，`！` 后面带的代码块随请求交给 Agent，代码块里的字不算停止；被飞书拦截或读不出来的消息不接单、不停止，`/agent` 也一样；助手经确认卡片、收件箱等以你身份发出的消息，读回来时不当成请求，扩展中途重启也一样；里面的内嵌图片最多 4 张、每张 3 MB 以内随请求一起交给 Agent 看）：话题里问的回到话题；话题里勾了“也发到群里”的，回复同样回到话题、也发到群里，并引用这条请求；群聊主界面问的（包括引用回复），在主界面引用回复这条请求（设置“「！」请求在群主界面时开话题回复”打开后改为在这条请求下开话题回复，默认关）；私聊里是引用回复，AI 标记放在回复最后一行（话题折叠时直接显示答案；设置“AI 标记位置”可改回第一行）；同一话题里接着发会进同一个会话（那个会话在 Persona 里被删了时，新开一个会话、带上话题里的上下文接着处理，不报错；新开也失败时群里只说“这条请求没能开始处理，请稍后重新发送。”）；助手已经把活派给 Agent（建了待办、Agent 还在做）时，话题里你自己的追问直接转给那个 Agent，话题里回一句“已转给正在做这件事的 Agent”，结果照常经助手回到话题（写“问 Persona”“问助手”、任务结束了、Agent 不在了，就照旧交给助手；设置“话题里的追问直接转给干活的 Agent”可关）；`/stop`、`/停止`、`/停` 可以停下（也可以写成 `！停`、`！stop`、`！停止`）。别人发的默认不理；设置“可以用前缀发请求的其他人”“谁都可以用前缀发请求的会话”里列的人或会话发的以前缀（默认 `/agent`）、前缀的别名或路由前缀开头的消息，像你自己发的一样处理（Agent 会被告知提问的不是你本人；他们的 /stop 不算数；他们以 `！` 开头的不算，`！` 只认你自己发的），默认都空。设置“按前缀交给不同的 Agent”（默认空）可以让 `/c` 这样的前缀用指定的启动器、在指定的电脑上开对话。请求上的表情说明状态：🤔 处理中，✅ 做完了，❌ 失败或超时（停下就撤掉 🤔；这一轮一句话没说就结束、在 Persona 里被停下、被后面的追问接过去的，也只撤掉 🤔，不打 ✅；同一话题里前一条的 ❌ 不会被后一条的 ✅ 盖掉；三个表情都能在设置里换）。上一轮还没结束时在同一话题里追问，回一句“上一条还在处理中，这条已经接着发给它了”。追问已经结束（答完、失败或停下）的请求时，把 Persona 里那个对话重新标成未读（Persona 不支持时不影响追问）。请求引用的消息和话题第一条里的图片也一起交给 Agent（先放请求自己的，一共最多 4 张，只认同一个会话的，下载不了的跳过）。`/stop`、路由列表命令后面跟着 @自己 时照旧按命令处理。中途进度只占一条消息、原地更新，最终结果另发一条新回复（会提醒你），那条进度消息标成已完成。助手把活派给 Agent（建了待办）后还没给最终回复就结束了这一轮时，请求不会自动收尾：🤔 留着，这一轮最后说的话只作为进度消息显示、不当成答案；最终回复来了才标 ✅；它派出的待办都结束了（或过了 24 小时）就把 🤔 换成 ✅，不再另发消息；读不到待办时也按还没结束算。回复默认就是答给提问的人；要真正 @ 群里的人或机器人，回复工具的 `at` 只收 `matefeishu_members` 核实过的 id 和名字，正文里打的「@名字」只是普通文字。回复不经手机确认，每一条都记进 Persona 的“以你身份发出的消息”记录，所以安装时 Persona 会提示这个扩展会“以你的身份发消息” |
| 「！」请求路由的可选项 | 都默认关，不写就和以前一样。“按前缀交给不同的 Agent”的一行后面可以写：`conv=global`（这个命令在所有会话、话题里共用一个 Persona 对话，会把不同会话的内容放进同一个对话）、`conv=chat`（每个飞书会话一个对话，距上一条请求超过 `ttl=小时数` 后新开，默认 72，重启后不丢）、`conv=scoped`（和自己的私聊一直接着同一个对话，其他私聊每个会话一个，群里每个话题一个；认不出和自己的私聊时私聊各管各的）、`group=名字`（几个命令共用）、`reset=--new`（写了这个标记就新开）、`ack=一句话`（接单文字，写在行尾）；这一行和“「！」请求的模型简称”的一行都可以写 `fallback=备选1,备选2`、`retries=次数`、`backoff=下限-上限`、`cooldown=秒数`：临时错误（408、425、429、5xx、过载、hub 说可重试）在同一个候选上按同一个操作重试，电脑不可用、没登录、启动器不兼容这类拒绝直接换下一个候选，hub 说可能已经送达的既不重试也不换；换到备选后在飞书里说一句“主路由「…」当前不可用，已自动降级到「…」”。接着已有对话的追问出错时不会新开对话（对话在 Persona 里被删掉的除外）。“路由列表命令”填了（例如 `/rt`）之后，你自己单独发这条命令就回一条当前的路由列表，不调模型、不开对话。“「！」请求和路由命令在哪些会话里接”可以按私聊、群聊分别给「！」请求和路由命令设允许或禁止的会话（一行一条：`群聊 agent allow 会话id…`、`私聊 routes deny 会话id…`）；不写就和以前一样，某一类写错只让那一类一个会话都不接；不接的请求不打表情、不发接单文字、不交给助手，日志里不写会话 id。 |
| 启动被拒绝时的提示 | Persona 用协议里的错误码拒绝开对话时（409 的 `no_machine`、`machine_pending`、`machine_unhealthy`、`node_outdated`、`claude_missing`、`not_logged_in`、`claude_not_logged_in`、`codex_not_logged_in`、`codex_invalid_config_model`、`launcher_incompatible`、`launcher_missing`、`launcher_kind_missing`、`model_not_offered`，503 的 `terminal_not_ready`），飞书里回“这次没能开始处理（错误码 …）：原因和下一步”。电脑、启动器、模型的名字只留纯名字（不带路径、主机名、地址、链接、@ 和 Markdown），电脑那边带来的原话不转述。别的错误照旧。 |
| Persona 渠道 | 在 Persona 的“设置 › 渠道”里显示为“飞书（OpenMate）”（绑定、账号、开关跟着连接器走），不用装官方 larkx 也能把飞书当成 Persona 的一个渠道。只在你指定的一个会话里生效：扩展设置里的“Persona 渠道会话”填会话 id（问 Persona 助手“飞书里 xx 群的 chat id”即可，要是这个扩展收到过消息的会话），请用只有你自己的群；默认留空，留空时渠道什么都不收也不发。那个会话就是你和 Persona 的对话，相当于官方飞书机器人的私聊：你自己说的每一句都交给 Persona 统一的渠道流程（开头的 `！` 或 `/agent` 可写可不写；默认进主对话，可在“设置 › 渠道”改目标；`/new`、`/status` 等 Persona 渠道命令也能用），回答以你的身份回到提问处（话题里问的回到话题，主界面问的引用回复）；`/stop`、`/停止`、`/停`（或 `！停`、`！stop`、`！停止`）打断渠道正在跑的对话。Agent 要你回答或批准时（渠道驱动的对话，或“设置 › 渠道”里打开了“所有 Agent 的问题”），问题以你的身份发到这个会话，直接回复就是作答；你在 App 等别处答了，这条问题会自动撤回。别的会话里的 `/agent`、进度原地更新、自动代答、话题追问转给 Agent 都和原来一样 |
| 历史补收 | 首次登录和每次重连后补收最近会话里漏掉的消息。普通群话题里的回复（比如机器人在话题里回的卡片）不在群聊主界面里：话题推送和话题更新通知都会收；用 `matefeishu_messages` 按话题读时，会先从飞书补读这个话题最新的回复 |
| Persona 消息页 | 在 Persona App 的「消息」里显示飞书（来源 `matefeishu`）：会话列表、飞书里置顶的会话、分页历史（本地没有的旧消息从飞书补拉，话题里的回复不混进主界面）、图片和文件、表情回应数；卡片只读出看得见的文字，按钮不能点。可以发文字、在会话里引用回复、单独发一张图片（PNG 或 JPG，10 MB 以内）或一个文件（30 MB 以内）、加或撤表情。只接受你自己登录的、有完整权限的设备发起的写；发之前核对账号（换了账号就不发）和会话；同一个 `client_id` 只发一次，重试拿到第一次的结果，结果不确定时如实报不确定、不重发；发出的内容记进 Persona「以你身份发出的消息」记录，算你自己写的（读回来是你自己的话，不当成工具发的）。数据变了会通知 App 刷新。设置「消息页默认只看置顶会话」默认关，打开后列表顶层只列飞书里置顶的会话，其余收进一行「其他会话（N）」，点开是只读的会话清单。App 端要在「设置 › 消息」里打开（每台设备默认关）。不做：标已读、按人发私聊、@人、发进话题、图片和文件带引用 |
| 卡片 | 机器人发的卡片读成标题加正文：新版卡片（JSON 2.0）不再读成“Upgrade to the latest app version…”，按钮不算，链接只留文字（不留地址和参数），卡片里 @ 你算 @我 |

### 将飞书群绑定到 Persona 会话

在飞书页打开「会话绑定 › 找群」，选择一个已有的 Agent 会话或助手对话。一个群绑定一个会话，多个群可以共用同一个会话。群里你自己发的 `！`（或 `/agent`）请求或真实的 `@自己` 会转到该会话，附带上次转交后最多 40 条群消息及本次引用。「问 Persona」和「问助手」继续走原来的入口。同一个群如果设了「Persona 渠道会话」，其他普通消息继续走渠道。

同一会话的请求按顺序处理，每个绑定每小时最多转交 20 次。会话用 `matefeishu_agent_reply` 指定请求后，回复才会以你的身份发回群里。`/stop` 停止跟进当前群请求，Persona 会话可以继续运行。绑定页可以查看状态或解绑。

### `/cdx` 和 `/agy`

启用「！」请求后，可以在扩展设置里分别打开 `/cdx`（GPT-6.2 Sol，ultra）和 `/agy`（Gemini 4 Neon XHigh）。两项默认关闭，只接收你自己实时发出的命令。绑定群和 Persona 渠道群里的命令会开启对应的助手对话，同一话题下再次使用同一个命令会继续该对话。可以在话题里发 `/stop`，也可以引用请求发 `/stop`。

限额按账号计算，追问也计入次数。`/cdx` 默认每小时 6 次、每天 30 次、同时运行 2 个对话，`/agy` 默认每小时 5 次、每天 20 次、同时运行 1 个对话。回复标记显示实际使用的模型。

`/agy` 等待 Persona 确认卡时仍占用并发名额，最长等待 25 小时。
飞书和微信各自统计请求次数和并发数。

### 代答用完整能力

扩展设置里的「代答用完整能力」（`auto_reply_full`）在飞书默认打开、微信默认关闭。打开后，已启用的群自动代答和飞书文档代答会像「！」请求一样查消息、知识库、文件、日志和代码，查清楚后再回复。需要你拍板、承诺、给个人意见，或查完仍没有把握时，群代答会起草回复，在 Persona 网页弹出确认卡片，你批准后才发。如果你启用了 Persona 飞书机器人并打开「所有 Agent 的提问」，飞书机器人私聊里也会收到卡片，在任一处处理后，另一处会同步。你自己在群里回复了这个请求，待确认的卡片会自动撤掉。遇到同类问题时，文档代答会把查到的情况和建议回复留在 Persona 会话里。关闭完整能力后用访客会话，群代答只看最近的群消息，文档代答只看评论和文档正文节选。

飞书群自动代答也接机器人的 @（沿用同一个按群开关，不另设开关）：机器人 @ 你，并且是在向你提问、要你确认或补充信息时，才按上面的规则代答（能查到的直接回，要你拍板或没把握的起草走确认卡片）；只汇报进度、结果或介绍能力的消息不回，Agent 判断不需要回复时也可以什么都不发。回复带“AI 代答”标记并真正 @ 那个机器人；没有代答标记（自己清空了标记设置）时不代答机器人。同一话题（或同一串引用）里对机器人的代答每天最多 3 次，另外照旧算进每个群每小时、每天的上限。私聊和只 @所有人 照旧不代答。

### 群里的代答在话题里回复

飞书扩展设置里的「群里的代答在话题里回复」（`auto_reply_in_thread`）默认关，和以前一样：群主界面有人 @ 你时，AI 直接发的代答在那条消息下开话题，起草后经你批准的代答在主消息流里引用那条消息发出。打开后，批准的草稿也在被 @ 的那条消息下开话题回复，确认卡片上写明“在这条消息下开话题回复”，代答都不发到群主界面；本来就在话题里的 @ 只回到这个话题，勾了“也发到群里”的也不同步到群里。按 @ 到达时的设置算：中途改设置，已经在处理的那次照旧。只管开了自动代答的普通群；私聊、话题群、文档评论代答和「！」请求（看“「！」请求在群主界面时开话题回复”）照旧。

## 安装（Mac 上的管理端）

前提：管理端是一台 Mac（自带 `python3`，3.9 或更新）。扩展本身只用 Python 标准库；连接飞书靠 LarkAgentX，它和它的依赖要你**自己装**在一个 Python 里（本仓库不分发它）。

1. 安装 LarkAgentX，必须是这个扩展适配的提交 `97ad48e69e34bd8c78ee30f795b7c3759dd81659`（扩展启动时会检查，版本不对会在状态里说明）：

   ```sh
   git clone https://github.com/cv-cat/LarkAgentX.git ~/larkx/LarkAgentX
   git -C ~/larkx/LarkAgentX checkout 97ad48e69e34bd8c78ee30f795b7c3759dd81659
   python3 -m venv ~/larkx/venv
   ~/larkx/venv/bin/pip install -e ~/larkx/LarkAgentX
   ~/larkx/venv/bin/pip install python-socks   # 系统代理是 SOCKS 代理时需要（Mac 上常见）
   ```

   版本是从检出目录的 git 记录读出来的，所以请用 `pip install -e <检出目录>`（或者 `pip install git+https://github.com/cv-cat/LarkAgentX@97ad48e69e34bd8c78ee30f795b7c3759dd81659`）安装；别处构建的 wheel 看不出版本，会被拒绝。

2. 添加市场：

   ```sh
   personad extension market add github:NginxL/openmate
   ```

   也可以在 Persona 的 设置 › 扩展 › 管理市场 里添加。

3. 安装：

   ```sh
   personad extension search openmate            # 列出 market:<市场 id>/openmate-feishu
   personad extension install market:<市场 id>/openmate-feishu
   ```

   安装预览里会列出“以你的身份发消息”：这是「！」请求的回复（见上表），只有你在扩展设置里打开“启用「！」请求”后才会发生。

4. 关闭沙箱。非官方市场的扩展默认在沙箱里运行，读不到你家目录里的 LarkAgentX：

   ```sh
   personad extension sandbox openmate-feishu off
   ```

5. 设置 LarkAgentX 的 Python，写绝对路径（在扩展设置页填也可以）：

   ```sh
   personad extension config openmate-feishu larkx_python=$HOME/larkx/venv/bin/python
   ```

   hub 用系统的 `python3` 启动扩展，扩展读到这个设置后，会换成 `<larkx_python> -I` 重新启动自己（hub 发来的初始化信息里有 hub 的令牌，只通过管道交给新进程，不经过命令行、环境变量或文件）。路径不对、不能执行或 Python 低于 3.9 时，连接器状态会显示“未配置”和原因。

6. 可选：代理。默认用系统代理设置；要单独指定，就在扩展设置的“代理”里填 `http://` 或 `https://` 开头的地址（不支持在这里填 SOCKS），只对这个扩展生效。区域在“区域”里选飞书或 Lark（国际版），换区域后要重新扫码。

7. 扫码登录：设置 › 连接器 › 飞书（OpenMate） › 登录，用飞书手机 App 扫码并确认。登录信息只交给 hub 加密保存，扩展不往磁盘写任何凭据。

8. 可选：
   - 在扩展设置里打开“启用「！」请求”，选它在哪台电脑、用哪个启动器运行；
   - 在“收件箱分拣规则”里用自己的话写分拣规则；
   - 文档搜索需要管理端开启 lark-cli 只读集成（管理端配置里的 `lark.cli.extensions: true`）。

## 微信扩展（一期）

`openmate-wechat`（连接器 `matewechat`）支持以下功能。

- **`！`（原 `/agent`）**：你自己在微信任意会话里（手机或任何设备）发以 `！` 开头的消息（和飞书同一套规则：全角半角都行，后面可以直接跟字；感叹号后面要写着事情，紧跟半角标点或符号（`@`、`#` 除外）的、只有标点或表情（`！？`、`！[捂脸]`）的、连着两个以上感叹号开头的都不算；卡片、文件和聊天记录的摘要里的不算；引用请求再发一条 `！…` 是一个新请求、新开对话，和引用请求发 `/agent …` 一样；`！停`、`！stop` 和 `/stop` 一样是停下；`/agent …` 照样能用；另设的前缀和“前缀的别名”也和飞书一样），Agent 用你的全部权限处理，以你的身份把结果回复到原会话。要先在设置里打开“启用「！」请求”。微信不能编辑消息、没有表情回应：接单时先引用你的消息发一句“接单提示”（默认“🤖 处理中...”，可改可关），然后只回复一次最终结果，没有中途进度。连接 AgentWechat 时，撤回请求会停止运行；还没回复且接单提示发出不到两分钟时，也会撤回接单提示。
- **`/cdx` 和 `/agy`**：启用「！」请求后可分别打开这两个命令，默认都关闭。你自己实时发出的每条命令都开一个新对话，结果引用该条消息回复。默认模型和账号限额与飞书相同。`/stop` 可以引用请求或接单提示发送，私聊里也可以直接发。
- **群里自动代答**：在 Persona 的“微信”页里勾选的群，有人真正 @ 你（不是手打名字）时，AI 可以以你的身份引用并 @ 对方回复一次（不发“接单提示”，那句只给你自己的「！」请求）；只 @所有人、私聊、公众号不代答；每群每小时、每天有上限。微信默认用访客会话，可打开「代答用完整能力」。
- **Persona 渠道**：和飞书一样，在“设置 › 渠道”里显示为“微信（OpenMate）”，只在扩展设置“Persona 渠道会话”指定的一个会话里收发（默认留空，什么都不收也不发）。那个会话里你自己说的每一句都交给 Persona。你在 App 里答了的渠道问题会留在微信会话里。
- **图片、语音、视频、文件**：收到后自动下载到扩展的数据目录（`media/`），消息文字里写着本地路径，`matewechat_messages` 和「！」请求的上下文里都能看到，图片可以直接给 AI 读：`[图片] 本地文件：/…/123.jpg`。语音存成 WAV（设置“语音转文字命令”后附上文字）；视频给封面、25 MB 以内的视频文件，装了 ffmpeg 时再抽 3 张截图；文件 25 MB 以内下载并保留原名。合并转发的聊天记录直接展开成文字。下载不了（过期、超过 25 MB、微信专有格式等）时保留占位并写明原因；`matewechat_media` 可以按消息 id 重新下载。本地副本 30 天后清理。下载用的 CDN 地址和密钥只存在扩展自己的数据库里，不进 hub、日志或消息文字。需要 matewechat-native 0.1.10 或更新；在此之前收到的消息没有留下下载信息，看不到内容。本地副本总共超过 2 GB 时先删最旧的。普通文件按消息里的大小和 MD5 校验。已知限制：微信 CDN 下载请求按微信协议以明文 HTTP 发送（与官方客户端相同，文件本身 AES 加密）；同时最多下载两个附件，网速极慢时后面的附件可能等下载名额超时，过后可用 `matewechat_media`（again=true）再取。

连接微信的是本仓库 `native/matewechat-native`（Rust）编译出的小程序，它用 [thisnick/agent-wechat](https://github.com/thisnick/agent-wechat)（MIT）的协议库 `wechat-protocol`（crates.io 2.7.0，只用公开接口）。扩展首次启动时从本仓库的 GitHub release 下载它，并按扩展里钉死的 SHA-256 校验；第三方许可全文见 `native/THIRD-PARTY-NOTICES.md`。只支持 Apple 芯片的 Mac，请在手机旁边的 Mac 上用，不要放在服务器上。和飞书扩展一样，装好后要在 hub 机器上关掉它的沙箱（`personad extension sandbox openmate-wechat off`）：沙箱里它打不开自己的数据库，也起不了连微信的程序。

## 风险，请先读

- **LarkAgentX 不是官方接口。** 它用的是逆向出来的飞书网页协议，随时可能失效，也可能触发账号风控（例如被要求重新登录或被限制使用）。如果用的是公司账号，请先自己判断是否合适。
- **与飞书 / Lark 官方无关。** OpenMate 是独立的开源项目，不是飞书或 Lark 的产品，也没有得到它们的认可；图标是本项目自己画的。
- **不分发 LarkAgentX。** 本仓库和发布包里都不包含 LarkAgentX，需要你自己安装并遵守它的条款。
- **微信扩展用的也是非官方协议。** 它以一台新电脑的身份登录你的微信：你已登录的电脑版微信可能会下线；账号被限制的可能无法排除，请自己判断。与腾讯官方无关，“微信”是腾讯的商标。
- 所有发出的消息都以你本人的身份出现；写操作每次都需要你在手机上确认。下面四种消息不再逐条确认，发出后会记进 Persona 的“以你身份发出的消息”记录（极少数情况下可能缺记一条）：
  - 「！」请求（飞书里也包括 @ 你自己的消息）：只响应你自己发的消息；
  - 群里自动代答：只在你勾选的群、有人真正 @ 你时回复，每群每天有上限。
  - 文档代答：飞书文档评论里 @ 你时回复，默认关闭，要在设置里单独打开；它经 lark-cli 发出，发之前核对 lark-cli 登录的账号和飞书登录的账号同名（目前只能比对显示名，同名的另一个账号拦不住）。
  - Persona 渠道：只发到你在设置里指定的“Persona 渠道会话”（默认没有，就一条都不发），内容是 Persona 对你在那里说的话的回答、Agent 要你回答或批准的问题和 Persona 的提示；在“设置 › 渠道”里打开“通知”“同步”后还有推送。

## 开发

```text
core/openmate_core/            各平台共用：JSON 行协议、SQLite 存储、收件箱 / 会话页 / 归档、写操作日志、/agent、hub API 客户端、测试用 FixtureBackend
extensions/openmate-feishu/    飞书扩展：清单、启动脚本（按 larkx_python 重新启动）、LarkAgentX 后端、LarkAgentX 版本检查、助手说明、图标
extensions/openmate-wechat/    微信扩展：清单、启动脚本、matewechat-native 后端（JSON 行）、下载与 SHA-256 校验、助手说明、图标
native/matewechat-native/      连接微信的 Rust 程序：扫码登录、在线收消息、发文字（真实 @ 和引用）、查名字、下载媒体
scripts/package.py             打包、算 sha256、生成 persona-extensions.json（--check 检查是否最新）
scripts/test.sh                跑全部测试
tests/                         用假的平台后端和假的 hub 驱动完整的 JSON 行协议
```

- 只用 Python 3.9+ 标准库，没有第三方依赖；LarkAgentX 后端用的是你自己装的 LarkAgentX 和它的依赖。
- `scripts/test.sh` 跑全部测试（`python3 -I`）；`PYTHON=/usr/bin/python3 scripts/test.sh` 可以指定解释器。后端的测试用假的 LarkAgentX（`extensions/openmate-feishu/tests/fakelarkx`），不联网；`OPENMATE_LARKX_PYTHON=$HOME/larkx/venv/bin/python scripts/test.sh` 会再对真实的 LarkAgentX 跑冒烟测试（同样不联网、不登录）。
- 改了代码要发布时，先改扩展的版本号，再运行 `python3 -I scripts/package.py`，把新包和索引一起提交。已经发布的版本不可改动。
- `OPENMATE_BACKEND=fixture` 让扩展用内置的假后端运行（不连网、不需要账号），可以用来跑 Persona 自己的连接器一致性测试。
- **代码来源**：主要依据 Persona（MIT）公开的协议文档和本仓库的功能清单编写；为了和上游行为一致而直接用到其他项目代码的地方，都在代码注释里注明出处。LarkAgentX 只通过它的公开接口调用。仓库里不放任何公司内容。

## English

OpenMate is a set of open-source (MIT) [Persona](https://github.com/nwverse/persona) extensions that bridge chat apps
into Persona: direct and group messages flow into the Inbox and knowledge base, and Persona's assistant and Agents can
answer in the chat app as you. Every message the assistant sends as you is confirmed on your phone first. Four kinds
of message go out unconfirmed, and are recorded in Persona's sent-as-user ledger after they go (one can be missing when
the extension exits right after sending; the connector declares `sends_as_user`):
the replies to your own requests that start with `！` or `!` followed by what they ask (not by ASCII punctuation other than @ and #, nor by punctuation or emoji alone), never someone else's (or `/agent`, as before; on Feishu also a message of yours that really @-mentions yourself,
`@me …`, unless the setting `agent_self_mention` is off); the automatic answers when someone really @-mentions you in a group you
marked (a guest conversation, capped per group and day); and, off unless you turn it on, the answers to a Feishu
document comment that @-mentions you (through lark-cli, only while lark-cli's account has the same display name: another account of the same name
is not told apart yet); and what Persona's channel (listed under Settings › Channels) says in the one chat you
name in the setting `channel_chat` (your conversation with Persona, as a bot's direct chat is): the answers to what you say there, and the questions and
approvals an Agent waits on (taken back in Feishu once answered elsewhere); no chat is named by default, and then
nothing is sent. The first extension is Feishu / Lark (`openmate-feishu`, connector
`matefeishu`); the second is WeChat (`openmate-wechat`, connector `matewechat`: phase one is the `！` requests, answering
real @-mentions in the groups you mark, and pictures, voice notes, videos, files and forwarded chat records fetched
into local files the assistant can read, over this repository's `native/matewechat-native`, built on thisnick/agent-wechat's
MIT `wechat-protocol` library, downloaded from this repository's release and pinned by SHA-256; unofficial protocol,
Apple-silicon Macs only); DingTalk comes later. The repository is itself a Persona extension market: add
`github:NginxL/openmate` in Persona. The Feishu link goes through LarkAgentX, an unofficial reverse-engineered web
protocol that you install yourself, at commit 97ad48e69e34bd8c78ee30f795b7c3759dd81659 (checked at start; install it
with `pip install -e <checkout>`, plus python-socks when the system proxy is SOCKS), in a Python you name in the
setting `larkx_python`: the extension re-executes itself there with `-I`. Turn the sandbox off for it on a Mac manager.
It may break or trigger account risk controls. OpenMate is not affiliated with Feishu or Lark and does not distribute
LarkAgentX. The core and the LarkAgentX backend are complete and tested (against a stand-in of LarkAgentX, plus an
offline smoke test against the real one), and in daily use on the author's own accounts (sign-in, messages, `！` requests,
group answers, the Today page; the document answers have not run on a real account yet). Messages Feishu's data-loss
policy holds back never reach this client and are not worked around: a blocked one says so. Feishu also shows up in Persona's Messages (source `matefeishu`, turned on per device under Settings ›
Messages): chats, pinned chats, paged history, pictures, files and reaction counts; what you type there yourself
(a text, a quoted reply, a picture or a file, a reaction) goes out as you, only from your own full-access device,
once per `client_id` (an unknown outcome is reported, never resent), and is recorded in the ledger as your own words.
Run the tests with
`scripts/test.sh` (standard library only).
