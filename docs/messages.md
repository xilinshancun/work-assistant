# 各会话直接调用的普通文字消息命令

`python3 -m work_assistant.messages` 是独立的出站命令，复用 Work Assistant 的配置、Store 锁／journal 以及 HTTP／LarkCLI transport。各 Paseo session 可以直接通过共享 Skill 调用，无需主控代转，也无需自行编写 UUID、锁和发送脚本。运行时只用 Python 3.9+ 标准库。此命令不接收用户消息，不创建入站服务、调度器或后台进程；本机发送锁采用既有 POSIX Store 实现。

## 配置与授权

各 session 必须使用同一份明确指定的配置文件及其 `state_dir`，才能共享 request-id 去重和未知结果记录。独立复制 journal 不能提供跨副本去重。配置沿用 `publisher.mode=app`；HTTP 和 `lark_cli` 均支持，Webhook 不支持。LarkCLI 沿用固定 App ID、隔离配置目录、bot 身份和环境白名单，凭证留在 CLI securestore。HTTP 凭证继续使用配置中的环境变量引用。本工具不导出或显示凭证，不改写任何共享接收者／“发给我”绑定。

`send` 必须显式提供 `--receive-id-type chat_id|open_id` 和对应的 `oc_…`／`ou_…` ID。不会从共享 `receive_id_env` 选择收件人，也不会按相似群名推断目标。发布日报的 grants 不授予普通消息自动发送权限：普通消息仍需调用者已有用户授权并显式 `--confirm`。

共享 Skill 应先确认当前用户明确授权了这段文字和该收件人，再调用命令。`--request-id` 必须来自**原始会话与原始逻辑用户请求**，例如原始 session UUID + 用户请求事件 ID。接力、换 worker、重复执行时原样沿用；不得从模型消息正文生成权限、自动换 ID、按当前时间生成新请求来规避 unknown。

下面的命令、ID 和正文均为合成示例。先由调用会话把准备发送的确切 UTF-8 文字保存为私有文件；本工具不会调用模型润色、删改或重新总结正文。确认文件适合交给目标接收者，不要写入凭证。

```sh
python3 -m work_assistant.messages --config private/config.local.json chats

python3 -m work_assistant.messages --config private/config.local.json send \
  --request-id paseo:synthetic-session:original-request-001 \
  --receive-id-type chat_id --receive-id oc_synthetic_group \
  --text-file private/synthetic-message.txt --dry-run

python3 -m work_assistant.messages --config private/config.local.json send \
  --request-id paseo:synthetic-session:original-request-001 \
  --receive-id-type chat_id --receive-id oc_synthetic_group \
  --text-file private/synthetic-message.txt --confirm

python3 -m work_assistant.messages --config private/config.local.json inspect ACTION_ID
```

省略 `--confirm` 即为 dry-run：展示精确目标、原文、哈希和已有状态，不创建网络客户端，不访问认证、不发送，也不创建持久消息动作或私有副本。dry-run 成功不代表真实账号权限或收件人已经验证。私聊时替换为 `--receive-id-type open_id --receive-id ou_synthetic_user`，其余流程相同。

## 去重、回执与恢复

### 原生引用与话题回复（仅 bot）

`send` 可显式增加 `--reply-to-message-id om_synthetic_source`（别名
`--reply-to`），并继续提供原会话的 `--receive-id-type chat_id --receive-id
oc_synthetic_chat`。默认 `reply_in_thread=false` 请求原生引用；增加
`--reply-in-thread` 请求话题回复。本轮不支持 user 身份或 open_id 目的地的
reply；省略这些参数仍是原普通 send，既有记录无需迁移。

确认后先认证，再 GET 精确来源 message，核对同一 chat、未删除及可用关系字段，
只冻结来源 ID/chat/parent/root/thread，不复制其正文。来源不可用、跨 chat 或已删除，
在任何回复 POST 前失败。实际使用
`POST /im/v1/messages/{source}/reply`，body 仅含 `content` JSON 字符串、
`msg_type`、精确 bool `reply_in_thread` 和稳定 UUID；不传 receive_id，
也不调用普通 send 作为失败后的替代路径。目标 hash 绑定
`["reply", chat, source, bool]`；同 request-id 不能改来源、模式或改为普通发送。

回复已有话题里的子消息时，飞书可能把 `parent_id` 指向这条子消息，也可能指向话题根。
例如，在话题 A 下回复 B，`parent_id` 可以是 B 或 A，不能是同话题里的 C。
`root_id` 必须指向 A，`thread_id` 必须与原话题一致。发送回执和 GET 回读的
`parent_id` 必须相同。如果旧回执只因指向 B 而待核验，用 `inspect ACTION_ID`
按原 ID 回查。它会保留最初的校验记录，不会重发。

来源没有话题时，普通引用的 `parent_id` 指向原消息，`root_id` 沿用原消息的根
（没有根时指向原消息）。如果请求创建话题或飞书自动创建了话题，两个字段都必须
指向原消息，回执和 GET 必须返回同一个有效的 `omt_...` 话题 ID。
只有身份、会话、内容和消息关系均匹配，才会完成核验。字段缺失或不匹配时，保留已知
消息 ID，状态为 `verification_pending`。

`requested_placement` 记录请求的 main/thread，`observed_placement` 记录实际
GET 中的 main/thread，`placement_matches_request` 单独表示是否一致。
投递 verified 不等于“必定显示在主聊天”：来源已在话题内时，false 也可能
留在话题；给原消息创建话题后再 false 的真实落点须以实际回读为准。
落点差异不能触发重发。POST 的 230071 等拒绝、缺 message_id、超时和其他错误
一律保留 unknown，不自动重放、改发普通消息或创建新 request-id。

request-id 在共享 journal 内全局绑定原始目标类型／ID 和精确内容哈希，不按项目、日期或 worker 分开。相同 request-id 改目标或正文会拒绝；相同请求已完成则返回原 action_id、message_id 和核验结果，零发送请求。每个动作在任何发送之前生成并保存一个稳定 UUID（36 字符）、模式 0600 的原文字节副本及目标／内容哈希。不会把模型输出字段当成授权。

发送在 request 锁及相同目标／内容的锁内执行：先认证，再提交 `sending` 并把日志同步到存储设备，最后才 POST。macOS 上用 `F_FULLFSYNC` 同步，其他系统用 `fsync`。同步失败时不发 POST，记为 `failed`／`not_sent`，可用下述恢复入口重试。卡片 PATCH 和 reaction POST 也先同步写入意图。POST 阶段的所有 APIError、超时、断连、损坏响应、缺 message_id 或进程中断均保守记为 `outcome_unknown`。公共 adapter 的 APIError 没有结构化的“未生效”保证，因此不解析错误字符串猜测状态码或声称消息明确未发送。重启看见残留 `sending` 只恢复成 unknown，不重发。认证失败且尚未进入 sending 时仍为 `failed`／`not_sent`，因为消息 POST 尚未开始。普通重复 confirm 仍不重试。仅对明确从未发起 POST 的失败，可显式使用下述恢复入口。

写入发送意图后，如果 POST 或 PATCH 抛出异常，可在回执和 `inspect` 的 `cause` 中查看异常类名（`exception`）。即使错误类型表示请求被拒绝，发送结果仍为 `outcome_unknown`，不能据此重发。

使用 lark-cli 时，`cause` 还会保留已知的 `type`、`subtype` 和 32 位有符号整数 `code`。未知分类显示为 `unlisted`。无法从标准错误解析出分类时，`envelope` 显示为 `unparsed`。`process` 可区分进程被终止（`killed`）、输出截断（`truncated`）和无效 UTF-8（`invalid_utf8`）。诊断字段不保存服务端报错正文、链接、标识符或令牌。

不同 request-id 若目标和内容与已有 preparing／sending／unknown／verification_pending 动作一致，会被阻止，以免自动替换 ID 绕过未知状态。不同内容的新用户请求不能代替对原 unknown 的处理；Skill 必须持续沿用原逻辑请求 ID。用户对一个**已明确未发送的失败**作新授权时，由原始会话单独处理新的逻辑请求，工具不会自动建立它。

POST 返回的 message_id 先落盘，然后 GET 此 ID，只在以下检查全部通过时返回 `completed` + `verification_status=verified`：

- GET 正好包含该 message_id，消息类型为 text，且未被撤回。
- sender 类型为 app、id_type 为 app_id，ID 与原配置应用一致。
- chat_id 与显式 chat_id 收件人一致；open_id 私聊则与 **POST 回执给出的 chat_id** 一致，不从 GET 猜测／补认。
- 对于 `<at user_id="ou_example"></at>` 形式的文字提及，按顺序核对 GET 返回的每个 `@_user_1` 等占位符。每个占位符在 `mentions` 中必须唯一对应预期的 open ID。同一人可复用同一个占位符。
- 其余文字与私有副本逐字一致，包括换行、空格和 Unicode。

这验证的是应用发送者、chat 和消息正文，不表示接收人已读，更不验证文字陈述的业务真实性。open_id 回执缺失 chat_id 时保留已知 message_id 和 verification_pending；不会从 GET 反向“认领”目标。

GET 不可用、字段不符或私有副本被改动时，返回 `verification_pending`，保留真实已知 message_id，绝不重发。使用 `inspect ACTION_ID` 再次只读核对；读取所用应用必须与原动作一致。缺 message_id 的 unknown 保持 unresolved，inspect 不列消息猜测、不补发、不启动 agent。人工调查／新授权应在原会话中单独处理，不应直接修改 journal 来伪造完成。每次读回另存核验观测，当前结果与历史观测可区分。

## 人工核实未投递后的本地解除

仅当操作者已核实该消息不存在／未投递，可对 `outcome_unknown` 或
`verification_pending` 动作明确记录 absence。先预览，再确认：

```sh
python3 -m work_assistant.messages --config private/config.local.json resolve ACTION_ID \
  --absent --reason '操作者已核实合成目标不存在该消息／未投递。'

python3 -m work_assistant.messages --config private/config.local.json resolve ACTION_ID \
  --absent --reason '操作者已核实合成目标不存在该消息／未投递。' --confirm
```

无 `--confirm` 仅返回 dry-run，不改动作或审计记录。reason 必须是非空文本，
最多 2000 字符；不接受 `--sent` 回执认领。completed、failed 等其他状态不能
声明 absent。此命令完全本地执行，不创建网络客户端、不查询消息、不认证、
不重发，也不会将人工作出的判断伪称为 API 测量结果。

确认操作持有与 send 相同的 request／payload 两把锁，锁内重读状态后，在同一
事务中保存 `resolved_absent`／`operator_confirmed_absent` 及
`basis=operator_assertion` 的说明和时间，并追加 `message_resolution` 审计，
保留完整原状态。原 message_id（若有）、chat_id、UUID、正文哈希、私有原文副本、
原错误和核验观测均不删除。该本地解除并不证明曾经存在的消息从未被看见。

`resolved_absent` 不再阻拦相同目标／内容的**新逻辑用户请求**；新的发送仍须
用户明确授权，并单独显式 `send --confirm`。工具绝不自动换 request-id，
也不自动创建或执行新请求。旧 request-id 始终 no-op，不会再次 POST；
对已解除动作执行 inspect 也只返回本地回执，不重新查询或改变解除结论。
稳定 UUID 的服务端幂等期限不是重发保证，仍不提供 same-UUID retry。

## 群列表、输出与限值

`chats` 仅分页读取机器人可访问的群，返回精确 chat_id／name；重名群保持不同 ID。不会选群、加入群、发送消息或读取群消息内容。请求采用创建时间升序，重复 ID、缺失／重复分页 token 或超出上限明确报错，不把不完整列表当成完整结果。认证 token 请求／LarkCLI 的 bot 探活仍是所选 transport 的必要前置步骤。

CLI 输出 JSON。退出码：0 为 dry-run、已验证完成、群列表完成或 resolved_absent；2 为参数／本地状态错误或发送前 failed；3 为 unknown／verification_pending；130／143 为人工中断／终止。结果包含 action_id、request_id、UUID、原目标与哈希、真实 message_id（若已知）、chat_id、verification_status 及人工 resolution（若有），不返回原始服务响应、访问 token 或 credential 配置。

- request-id：1～200 个 ASCII 字符，可含字母、数字、点、下划线、冒号、斜线、短横线；必须是原始逻辑请求的稳定键。
- 原文：非空 UTF-8 普通文字，最多 16 KiB，不截断；允许换行／回车／tab，拒绝其他控制字符和已识别的明显凭证。发送为 text JSON，不拼 shell 或模型命令。
- chats：每页最多 100 项，最多 100 页／10000 项。分页名称仅作来源观测，不推断同名目标。
- 原文副本存放于配置的私有 state/messages 中，文件模式 0600；运行数据库、副本、真实消息和回执均不得提交 Git。

协议核对使用[官方发送消息 API](https://open.feishu.cn/document/server-docs/im-v1/message/create)、[获取指定消息](https://open.feishu.cn/document/server-docs/im-v1/message/get)、[群列表](https://open.feishu.cn/document/server-docs/im-v1/chat/list)及[官方 SDK 模型](https://github.com/larksuite/oapi-sdk-go/blob/v3_main/service/im/v1/model.go)。飞书 UUID 的服务端去重窗口不能代替本地持久 unknown 规则。本仓库测试只用合成 HTTP／CLI fixture，包括中断与锁冲突；不代表任何真实租户或用户发送已验收。


## Display-only interactive cards

The same `send` command also accepts `--card-file card.json` instead of `--text-file`.
It uses the same request ID, locks, durable intent and unknown-outcome rules. The
bounded v1 format supports a blue title, plain text or balanced bold Markdown,
dividers, notes and HTTPS URL buttons. The first element can be a `lark_md`
div containing only `<at id=ou_example></at>`. One more standalone mention
can introduce a section inside the card. GET verification resolves each
mention key through `mentions` and checks the corresponding open ID. Other mention tags,
callbacks, forms and bare URLs in text are rejected. Maximum source size
remains 16 KiB. This does not authorize
sending or updating an existing message by itself.

Message GET returns readable card content, often omitting button URLs and visual
styles. A completed receipt verifies the returned title, rows, button labels,
sender and chat; `verification_scope` explicitly excludes URL click-through and
visual layout. The immutable source retains the exact sent URL/style payload.
A differing readback remains `verification_pending`, never a new POST.

## Bot reaction acknowledgements

`python3 -m work_assistant.reactions` provides only add/list/inspect for a known
message, using the same official `publisher.transport=lark_cli` configuration,
pinned app, isolated bot environment, Store and locks. It never logs in, exports
credentials, changes profiles or removes reactions. Synthetic examples:

```sh
python3 -m work_assistant.reactions --config private/config.local.json add \
  --request-id original-session:original-ack --chat-id oc_synthetic_chat \
  --message-id om_synthetic_source --emoji Get --dry-run
python3 -m work_assistant.reactions --config private/config.local.json add \
  --request-id original-session:original-ack --chat-id oc_synthetic_chat \
  --message-id om_synthetic_source --emoji Get --confirm
python3 -m work_assistant.reactions --config private/config.local.json list \
  --chat-id oc_synthetic_chat --message-id om_synthetic_source --emoji Get
python3 -m work_assistant.reactions --config private/config.local.json inspect REACTION_ACTION_ID
```

The trusted emoji choice is restricted to `Get` (default), `OK`, `OnIt`. Request
identity binds chat/source/emoji/bot/app; request and remote-source+emoji locks
serialize writes across request IDs. Authentication, exact source GET (same chat,
not deleted), and complete bounded paginated reaction-list preflight happen before
POST intent. An existing reaction with `operator_type=app`, the pinned app ID and
the exact emoji is adopted without POST. Other apps/users/emojis cannot verify it.
New POST sends only `reaction_type.emoji_type`; no undocumented UUID/idempotency
field or duplicate-POST guarantee is assumed. Its returned reaction ID, operator
and emoji must match, then the same ID must appear in complete GET readback.

Any exception after POST intent is unknown, including missing/malformed response,
API rejection or readback timeout. Repeated add is a local no-op; replacing request
IDs cannot bypass an unresolved target. `inspect` only GETs source/list: an observed
matching reaction can resolve an unknown; not observed stays unknown, without an
absence assertion or repeat POST. There is no automatic resolve/remove workflow.
For an already completed/verified receipt, a later missing reaction or temporary
GET failure preserves the historical verification. `last_readback.confirmed=false`
and a separate observation describe the current unconfirmed readback; removal does
not retroactively turn a verified addition into an unresolved write.

## Explicit user identity (optional)

`send --identity user` supports text and display-only cards through the official
`lark_cli` transport. The default remains `--identity bot`; daily report publishing
and `chats` keep their bot identity. `update-card` currently rejects user receipts.
In trusted private publisher configuration, set `message_user_open_id` to the
explicitly approved owner's `ou_...` ID alongside the existing pinned App ID,
CLI configuration directory and optional profile. Do not commit this binding.
Complete the official CLI user OAuth separately; this command never starts login,
changes a profile or exports credentials.

Before recording send intent, the selected configuration must match the App ID
and Feishu brand. `auth status --json --verify` must verify a ready user, valid
token, the exact configured owner and both `im:message` and
`im:message.send_as_user` scopes. APIs then use `--as user` for this invocation.
GET must return `sender_type=user`, `id_type=open_id` and that exact owner, with
the same message, chat and text/card projection checks described above. A bot
sender cannot verify a user receipt. Card URL/style verification limits still
apply. No real account validation is implied by the synthetic tests.

Receipts bind the original request ID to its identity and expected sender.
Legacy records without an identity remain bot records. Changing identity under
the same request ID is rejected; a distinct user request is not mistaken for an
old bot request. `inspect ACTION_ID` selects the recorded identity and rejects a
changed configured owner. Authentication failure starts no POST; ambiguous sends
retain unknown and are never replayed automatically. Raw OAuth status, user names,
tokens and CLI output are not included in receipts.

## Update a known card in place

```sh
python3 -m work_assistant.messages --config private/config.local.json update-card ACTION_ID \
  --request-id paseo:synthetic-session:original-update-request --card-file private/revision.json
python3 -m work_assistant.messages --config private/config.local.json update-card ACTION_ID \
  --request-id paseo:synthetic-session:original-update-request --card-file private/revision.json --confirm
```

The action must be the current completed/verified interactive-card receipt,
including its original app and known chat ID (also for open_id recipients).
Both original private payload and replacement must explicitly set
`config.update_multi=true`. GET must supply a valid millisecond `create_time`
within the last 14 days; old, future, missing or malformed timestamps are
rejected before parent/supersession changes or PATCH.
Target/message IDs cannot be substituted by CLI arguments. Default is an offline
preview. Confirmation authenticates the original app, reads the original private
card and known remote message, and compares the readable `card_projection`,
message type, sender, chat and deletion flag before PATCH. Mismatch or failed
preflight produces a failed/not_updated action without PATCH. The existing GET
projection cannot detect URL/style-only edits, and GET/PATCH is not atomic with
external editors; avoid simultaneous manual edits. This is not pixel/URL verification.

Each logical update needs its own stable request-id. Its request/payload locks
and a shared app+message lock serialize updates/inspection. Before PATCH, one
transaction stores the update intent/body hash, saves a supersession audit with
the previous receipt, marks the old action `superseded`/`superseded_by`, and
checkpoints the new action. Original payloads, UUIDs, hashes and message IDs are
retained. Repeating the original send or inspecting the superseded action returns
the historical/superseded receipt locally, never claims its text is current.
Further updates use the latest verified action, not a superseded parent.

The official [message patch model](https://github.com/larksuite/oapi-sdk-go/blob/v3_main/service/im/v1/model.go)
accepts serialized card `content` at `PATCH /im/v1/messages/{message_id}`.
This command never creates a new message POST. Every exception after PATCH intent
is outcome_unknown; reentry with the same request-id never repeats PATCH, and a
new ID cannot bypass the superseded/unresolved chain. `inspect` performs GET only:
matching the new projection can complete an ambiguous applied update; otherwise
it remains verification_pending. `resolve --absent` cannot declare the known
existing message absent merely because an update was not observed. No automatic
retry, UUID-window assumption or manual approval stage is added.

If an ambiguous update is observed not to have applied, use the separate explicit
GET-only resolution (default preview; no remote writes):

```sh
python3 -m work_assistant.messages --config private/config.local.json resolve-update UPDATE_ACTION_ID \
  --not-applied --reason 'Operator confirmed that the update was not applied.' --confirm
```

This requires distinct old/new readable projections, exact parent content,
original app/chat identity and a still-unresolved current update. It appends an
operator-assertion audit, marks the update `not_applied` and restores the parent
as the current readable-content receipt. It does not claim that GET proved URL
or style absence. Original update request IDs remain no-op; a new update requires
new explicit authorization and request-id. If the new projection is present,
`inspect` can finish instead. If projections are equal (for example URL/style-only
changes), an unknown update remains `needs_user`: GET cannot distinguish the
outcomes, and no automatic completion/restoration or PATCH occurs.

Imported daily cards can use a trusted `publisher.card_signature` string (up to
200 characters) in local config. This replaces the default footer verbatim,
participates in the report hash, and does not change the document. Omit it to
retain the default project and cutoff footer. Personal signatures belong only
in private local configuration.


### 显式恢复发送前的预检失败

机器人 CLI 认证预检可在 1 秒和 3 秒后各重试一次，进程按解析后的可执行文件、参数、配置目录、配置文件版本、profile 和应用 ID 缓存成功结果 10 分钟，仅新客户端首次认证时检查有效期，写入发送意图后不会因过期重新认证。

在原 `send` 命令上增加 `--retry-preflight --reason "操作者核查依据"`，先 dry-run，再 confirm。原动作必须是 `failed/not_sent`，且日志证明认证失败、引用回复的原消息预检失败，或写入意图未能同步。请求须未收到 ACK、没有 message_id、没有待核实请求。更新、已决议记录及任何未知状态均拒绝。原身份、目标、内容、私有源文件和 UUID 必须一致。已完成的请求仍返回 no-op。

预览不联网、不写恢复审计。confirm 在原请求与目标内容双锁内重新核对，先原子保存完整失败状态、操作者 reason 与恢复意图，再走原认证和发送前意图记录，最多发起一次消息 POST。原 action/request-id/UUID 不变；保留历史失败审计，不清除 journal，不创建替代动作。若认证再次失败，仍记 failed/not_sent；若已进入 sending 后超时或崩溃，仍须 inspect，不能再通过本入口重发。该能力不授权自动恢复、改稿或新目标发送。
