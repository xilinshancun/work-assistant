# Opt-in Feishu intake

This foreground command handles the owner's direct messages and group mentions.
It is disabled when `inbound` is absent or `enabled` is false. Guest access in
approved groups requires a separate opt-in and works only on macOS with
`/usr/bin/sandbox-exec`. Install Claude Code and sign in before enabling guests.

Intake does not alter daily schedules, report rendering, publishing or
outgoing-message authorization.
Incoming text, posts and images cannot authorize edits, publishing, credential reads,
access to other chats or retries of uncertain actions.

Use [the synthetic example](../examples/config.inbound.example.json) as a template
in ignored private local configuration. Configure your own official Lark CLI
securestore/profile and application, owner open_id, approved test chat and existing
project ID with an explicit `read` grant.
Use an existing project directory. Keep the old `worktree_root` setting outside
the project while resolving tasks launched by earlier versions.
Keep the same durable `state_dir` for every instance of this application; its
per-app flock and event/message deduplication live there. Never run another copy
with a different state directory to bypass an unresolved action.

Install and authenticate official `lark-cli` separately, and configure the app's
long connection, `im.message.receive_v1` subscription, bot feature, owner access
and the appropriate DM/group-mention permissions in your own tenant. This module
does not change subscriptions/scopes in the application console. With the default `inbound.host=paseo`, Paseo must be
installed and its local daemon authenticated/configured separately. It discovers
the standard macOS executable when `paseo_argv` is omitted, otherwise uses PATH;
the example deliberately uses PATH. With `host=none`, skip the Paseo setup.
Quick answers, guest answers and the local ledger still work. When an owner
question needs deeper analysis, the reply explains that no host is configured.
Host selection is part of the authorization hash. Finish pending actions
before switching hosts.

Set `inbound.gpt_provider` to an existing Paseo provider. By default,
`codex` and `codex-b` are allowed. To allow another trusted alias, add it to
`inbound.gpt_provider_aliases` in your private configuration. For example,
set the list to `["codex-example"]` before selecting `codex-example`.
The list defaults to `[]` and accepts up to eight aliases. Each must start
with `codex-` or `gemini-` followed by 1–16 lowercase ASCII letters or digits.

Select a model with `gpt_model` or use `PROVIDER/MODEL`. Check that the
provider supports the model, `high` thinking and the selected permission mode.
If the provider lacks the default `auto-review` mode, set `gpt_mode` to `auto`
for the standard approval flow. Intake never switches accounts or providers.

For the owner, `group_routing` is `auto`. DeepSeek Harness (DSH) gets up to 20 seconds
to answer without tools or pass the question to Paseo GPT. If DSH fails, the
question goes to Paseo GPT. Set `group_routing` to `direct` to send every owner
group mention straight to Paseo GPT, including greetings. Owner DMs without
images still use DSH first. Image questions bypass DSH. Both paths share the same limit of one active Paseo task.

### Plain replies, conversation history and mentions

By default (`final_style: "text"`) a thinking card shows progress, and the
answer arrives as an ordinary text message in the same topic. Feishu cannot turn
a card into a text message, so the listener sends the answer, checks it by
reading it back, and only then recalls the card. A failed recall is retried
three times. After that the card changes to “已回复”. If the send result is
unknown or the send failed, the card stays and says so. `final_style: "card"`
keeps the answer inside the card, as described below for
`group_final_delivery`.

Before any model runs, the listener reads the conversation once:

| Where the message is | What is read |
| --- | --- |
| Topic | The newest 50 messages and the topic's first message |
| Main group chat, asked by the owner | Up to 15 messages from the last 2 hours |
| Main group chat, asked by anyone else | Only the quoted message |
| Direct message | Up to 15 messages from the last 24 hours |

The two newest text attachments in that range (`.md`, `.txt`, `.csv`, `.json`,
`.yaml`, `.log`, at most 256 KiB each) are included. When the conversation is
longer than the model's budget, the first message, the quoted message and the
newest messages are kept, and the model is told that older ones are missing.
When reading fails, it is told that too.

The bot identity needs the `im:message.group_msg` permission to list group
messages. Without it Feishu returns 230027. If the owner has logged in to
`lark-cli` for the same app with `im:message.group_msg:get_as_user`, the
listener then reads the same conversation with that login. This login is used
for listing only. Set `history_owner_login` to `false` to forbid it, or
`history` to `false` to turn reading off. `history_budget_s` (default 40) limits
the time spent.

The model sees participants as `P1`, `P2` and so on, never their IDs. It writes
`@P2` for the person or bot who should act next, and the listener turns that
into a real mention when it opens a line. Inside a sentence it becomes the
person's name. Only participants of this conversation can be mentioned, at
most five. Without a valid `@P` the reply mentions the asker. When the owner asks
the assistant to handle a topic, the answer is written to the other party
directly, and only what the owner must decide is addressed to the owner.

Mentioning the bot with no text inside a topic, or as a reply, means “handle
this conversation”. A second deep task waits for the first for up to 20 minutes
instead of being refused.

### Fast answers with two deep models

Set `group_routing` and `p2p_routing` to `triage` to let a fast Gemini model look
at each owner message first. It needs these settings:

```json
{
  "group_routing": "triage",
  "p2p_routing": "triage",
  "triage_argv": ["/absolute/path/to/agy"],
  "triage_model": "gemini-4-hydrogen-low",
  "triage_timeout_s": 20,
  "gpt_model": "gemini-4-carbon-high",
  "gpt_hard_model": "claude-opus-5-5-high"
}
```

| Message | Result |
| --- | --- |
| Greeting, general knowledge, rewriting or translation | The fast model answers |
| Project files, code, progress, current facts or an image | Deep task with `gpt_model` |
| Root-cause analysis, architecture or another hard problem | Deep task with `gpt_hard_model` |
| Names a model, such as `用 opus` or `use carbon` | Deep task with that model |

A timeout, an invalid reply or low confidence starts a deep task with `gpt_model`.
So does a quick answer to a message that mentions project state or current facts.
Both models run under `gpt_provider`, with the same read-only task contract.

Set `triage_lookup_words` to private project names that always need a lookup.
Set `deep_read_roots` to the project directories a deep task should search first.
The request asks a deep task to finish in about 2 minutes, with about 12 lookups
for `gpt_model` or 30 for `gpt_hard_model`. Models can overrun this, so the
listener also enforces time limits, counted from launch:

| Setting | Default | Effect |
| --- | --- | --- |
| `deep_wrap_up_s` | 90 | Asks a `gpt_model` task to answer now with what it knows |
| `deep_hard_wrap_up_s` | 240 | The same for a `gpt_hard_model` task |
| `deep_stop_grace_s` | 120 | Stops the task this long after the wrap-up request |

`gpt_thinking` (`low`, `medium` or `high`) sets the thinking level for `gpt_model`.
It defaults to `high`. Hard tasks always use `high`.

The fast CLI has tools that can read local files, and `--sandbox` does not block
them. Triage denies its file, command, URL and MCP tools by rule. It also discards
the run if the event stream shows any tool step. The message goes through stdin,
so it does not appear in the process list. Triage runs in the message loop, so
other messages can wait up to `triage_timeout_s` (5 to 30 seconds).

The default `group_scope` of `test` limits group replies to `test_chat_id`.
Choose `all` only if the owner wants replies visible in every group the bot joins.
Both scopes require a bot mention by ID. By default only the owner can ask.
Changing the scope does not replay ignored messages.

To allow guest questions, merge the following synthetic example into `inbound`.
Replace all three absolute paths and the model before enabling it. Users and
bots in allowed groups can get answers drawn from the directory set in
`guest_read_root`. The grants for `project_id` do not cover this directory.
Check that the entire audience may see those answers.

Keep the CLI config, journal and private history outside the read root.
Each guest run uses `~/.local/share/work-assistant/guest-runs/<key>`.
The read root cannot equal, contain or sit inside the `guest-runs` directory.

```json
{
  "guest_enabled": true,
  "guest_read_root": "/Users/example/work/example-project",
  "guest_claude_argv": ["/Users/example/.local/bin/claude"],
  "guest_claude_config_dir": "/Users/example/.claude-guest",
  "guest_model": "example-model",
  "guest_owner_label": "Alex", "guest_project_label": "示例项目",
  "guest_card_note": "",
  "owner_escalation": true, "owner_escalation_max_per_hour": 6,
  "guest_read_exclude": ["scratch"], "guest_read_deny": [],
  "guest_read_cache_ttl_s": 120, "guest_search_budget_s": 20,
  "guest_timeout_s": 300, "max_inflight_guest": 2,
  "guest_max_per_hour": 20, "bot_window_s": 600,
  "bot_max_per_window": 5, "bot_max_consecutive": 5, "bot_idle_reset_s": 600,
  "max_images": 4, "max_image_bytes": 10485760,
  "image_budget_s": 60, "guest_max_image_total_bytes": 15728640,
  "group_ack_policy": "card", "group_final_delivery": "patch",
  "group_mention_back": true, "p2p_ack_policy": "card",
  "thinking_tick_s": 15, "thinking_max_ticks": 40, "thinking_tick_timeout_s": 15,
  "thinking_slow_tick_s": 60, "thinking_total_ticks": 160
}
```

The first five fields enable and configure guests. The optional
`guest_owner_label` identifies the owner in the guest prompt.
The prompt includes `guest_project_label` and the model may repeat it in
replies, so leave it unset if guests should not see the project name.
Omit or leave either label empty for generic wording.
The prompt asks the model to answer directly and omit sources, project and
workspace names, paths, tools and access details.

Set `guest_card_note` to show a short note above the guest answer. An omitted
or blank value leaves out the note and divider unless the listener needs to
flag missing images (“部分图片未能读取”) or a shortened answer (“内容较长，已截断”).
The listener rejects
`guest_card_note` values containing `http://` or `https://` in any letter case.

All three optional fields accept printable strings of up to 32 characters
after trimming spaces. Line breaks, `<` and `>` are forbidden. Keep actual
values in private configuration. At load time the listener masks links and
paths in the note and uses “负责人” if cleaning would change the owner label.
These fields grant no access.

**Decisions for the owner.** A guest answer can flag parts that only the
owner can approve, supply or carry out. The guest prompt tells the assistant
to list requests for commitments and to leave acceptance or approval to the
owner. For example, if a guest asks who can
sign off on a date, the answer can list “确认签字人” under the owner's
mention. The listener sends the owner a separate “待你确认” DM after the
group attempt, even if it cannot verify the group reply. Whether Feishu
notifies a person when a PATCH adds a mention remains unverified. The DM
provides a separate notification channel.

The DM includes the group, message time, asker role, up to 300 characters
of the question, the items and an “打开群聊” button. The listener waits for
the group delivery result before sending the DM. The DM distinguishes a
verified reply, a reply that never went out and a reply with unknown delivery.
If the reply never went out, it asks the owner to respond directly.
An unambiguous parent or root match in the local outgoing journal can add
a session prefix. Internal inbound records are excluded. The button opens
the source group.

- `owner_escalation` defaults to `true`. The listener takes the owner mention
  and DM recipient only from the trusted `owner_open_id`. The display label
  defaults to “负责人”. `group_mention_back` controls the mention of a human asker.
- `owner_escalation_max_per_hour` defaults to 6 across all groups and topics.
  Each frozen forwarding intent counts for one hour, even if delivery fails
  or remains unknown. Each sender can use up to `max(1, cap // 2)` slots
  in that hour, subject to the global cap. At the default limit, one sender
  can use three slots. Set the cap to zero or the switch to `false` to keep
  the list in the group without mentioning or messaging the owner.
- The listener parses one decision block from guest runs started with
  `guest_prompt_version` 2 or later. It keeps any text after the block in
  the answer. Malformed markers disable forwarding. Older runs keep their
  original text. The listener displays up to five distinct items as plain
  text, choosing items with readable text first, and reports how many more
  it omitted. If links, paths, IDs or keys make every item unreadable, the
  group card and the DM give only the number of hidden items and ask the
  owner to check the original message. The hourly caps still apply.
- Masking is pattern-based. Chinese directory names are hidden after a known
  root such as `/data` or `~/`, up to whitespace, punctuation or a word that
  resumes the sentence, such as “由谁” or “是否”. A last segment that starts
  in ASCII and has no file extension ends at its first Chinese character.
  In a URL, a Chinese segment is hidden only between two slashes. Feishu IDs
  are recognized by length and digits, so code names such as `om_id` stay.
- Treat the items as model suggestions. They cannot select recipients,
  authorize work or launch a task. The guest keeps read-only access.

The settings hash excludes both forwarding options. The listener freezes
the decision with the group answer. `inbound inspect` shows the decision,
intent and DM receipt. An uncertain DM is never retried. Group history
includes the items and DM status. A failed DM leaves the group answer intact.

Numeric values shown are defaults. The journal counts accepted events.
Excess requests get no reply.
Each guest user may ask 20 questions per hour across chats. Each bot or app
may ask five per 600 seconds across chats. The consecutive limit applies
separately to the main chat and each topic in that chat. After five consecutive
requests from any combination of bots, that conversation needs an accepted
human message or an idle gap longer than `bot_idle_reset_s` to reset the sequence. If omitted,
this interval follows `bot_window_s`. The per-sender limit still applies.

Guests use a separate FIFO queue and never occupy the owner's Paseo slot.
Each run also needs Git and `/usr/bin/python3`. Set `guest_claude_argv` to
a list containing one absolute path. Use the native installer binary
(`~/.local/bin/claude`, with `~` expanded) or a self-contained binary outside
HOME. The guest has a fixed `PATH` of `/usr/bin:/bin:/usr/sbin:/sbin`.
The sandbox does not support npm or nvm installations under HOME.

Check both layers of protection before rollout.

1. Claude receives no built-in tools. Its only tools come from a read-only
   MCP server that lists, reads and searches files and reads recent commits.
   The listener disables slash commands and replaces ASCII `@` with `＠` in
   untrusted input to prevent automatic file expansion.
2. The macOS sandbox denies reads under HOME except the directory itself,
   `guest_read_root`, the current run, the configured CA file and the Claude
   configuration directory. It also allows reads of the resolved Claude
   executable. It grants read access to `~/.local/bin` or `~/.local/share/claude`
   only if that directory contains the configured or resolved executable.
   The profile lets the guest read metadata of the folders above the read
   root, but not list them, because git needs to resolve the full path.
   Claude can read and write its configuration directory for authentication.
   Read exceptions there deny access to `CLAUDE.md`, `projects`, `sessions`,
   `file-history`, `skills`, `commands`, `plugins`, `shell-snapshots`, `session-env`,
   `backups` and `todos`. Use a dedicated guest config directory if possible.
   The guest has no write tools. Under HOME, the profile allows writes only
   to the Claude configuration directory and the current run directory.
   It always denies writes to `guest_read_root` but otherwise does not restrict
   writes outside HOME. Paths outside HOME remain readable except
   `guest_deny_paths`, which defaults to `/private/tmp` and `/Volumes`.
   **Network access remains open.**

The file `settings.json` in `guest_claude_config_dir` is optional. If present,
it must be a valid JSON object. The listener loads only string values
from its `env` object. Both `TMPDIR` and `CLAUDE_CODE_TMPDIR` point into the private run directory.
On restart the listener checks the group leader and run path before adopting
or stopping a process. It never relaunches the guest. If identity checks fail,
the listener records the first failure time and keeps the slot. If identity
is still unknown 60 seconds after the configured guest timeout, it sends a
generic diagnostic, records `identity_unknown` and keeps the run directory.
The event needs attention even after the diagnostic is delivered.

Each poll revisits `guest_cleanup_pending` records. The listener waits if
identity is unknown, stops an identified guest, and removes the run directory
only after the process is gone. Pending cleanup still counts toward
`max_inflight_guest`. The journal keeps the failure category, exit status
when available and byte counts. Replies never include raw diagnostics.

The reader answers initialization before indexing. Call `list_files("")`
to see immediate children of the root, then use a prefix such as `server/`.
Each child is a unit with its own 120-second cache. Set `guest_read_exclude`
to the exact child names to skip. The list defaults to `[]`, so no child is
excluded by name unless you list it. The example excludes `scratch`.
A repository contributes up to 20,000 tracked files, excluding submodules.
Git uses the validated metadata directory and work tree. In other directories
the reader visits at most 20,000 entries per unit, up to 32 levels deep.
It skips nested repositories and directory symlinks. Regular files directly
under the root are also eligible. When a nested repository or a limit cuts
a walk short, listings and searches set `truncated` and report up to 20
directory paths with reasons in `pruned` for the requested prefix. Check `total` in a listing because
the output limit can also truncate the returned paths.

Hidden components, dependency and environment directories, key material and
credential filenames are filtered. Whole words such as `tokens` exclude
data files such as `tokens/gh.txt`. The name `tokenizers` can contain a
catalog, and recognized source files such as `tokens/colors.css` remain
eligible. Review the [exact rules](../work_assistant/project_reader.py) before
granting access. Each case-insensitive root-relative glob in `guest_read_deny`
also applies to descendants. For example, `server/docs/private/` hides that
subtree, and `server` hides the entire unit, including commit history.
The reader compares deny and exclude rules using Unicode NFC so that
equivalent spellings of accented names receive the same protection.

File reads and search hits reject symlinks, binary files and files above 2 MiB.
A listed path can therefore fail to open. The reader replaces recognized
tokens, credential assignments, URL passwords and PEM private keys with
`[REDACTED]` before returning text. Redaction is pattern-based. It can miss
credentials and hide ordinary values. As an extra safeguard, if the reader
examines more than 50,000 sensitive keys on one line, it masks the line
from the start of the 50,001st value to the end. Exclude sensitive paths
and rotate any real key found in the project.

The reader searches only permitted files. For repository searches, Git
validates the work tree and lists tracked files. Python matches the query
in the reader, using the same rules for all directories. The query never
goes to Git because some builds interpret parts of a fixed string as a
regular expression through PCRE.

Guest search accepts literal substrings of 1 to 200 characters, without
line breaks or NUL. Use `case_insensitive=true` to ignore case. For example,
in `api_key="[REDACTED]"`, a search for `api_key` finds the line. A query
cannot match the mask or span its boundary. A hit normally shows up to
400 characters of the redacted line. In a case-insensitive search, a
character such as `ß` can match two characters (`ss`). The reader widens
the window if needed to show the entire match. An ellipsis (`…`) marks
each cut. Regular expressions were removed because matches, errors and
timeouts on the original file could reveal hidden values.

Search shares `guest_search_budget_s` seconds (20 by default) across matching
units. Set it to an integer from 5 to 120. The whole guest run still has a
separate `guest_timeout_s` limit (300 seconds by default). When you run the
reader directly, `--search-budget` accepts 1 to 120 seconds and defaults to 10.

Check `truncated`, `pruned` and `unsearched` before concluding that a search
covered the project. If Git metadata is broken or the repository root is
wrong, the reader refuses to walk the repository as a plain directory.
Search reports `index_error` in `unsearched` and file listings report it
in `pruned`. The owner must fix the repository before it can be read.
A file listing also reports `index_error` if indexing a unit times out.
In either case, the reader continues with the other units.

To find a conversation, open **YYYY-MM-DD · 群聊记录** in Paseo and choose
its Markdown file in **Files**. Each accepted group exchange and owner DM
has one file, including quick answers, guest answers and notices. The date
comes from the message time in `inbound.timezone` at acceptance. For example,
a synthetic question at 09:15 in the 示例组 topic appears under that day's
folder with a name starting `09-15-00 · 示例组 · 话题`. Set `group_names`
for recognizable names. Unnamed groups display 群聊. Only owner deep tasks
also appear as agent tabs. Guest runs stay in their sandbox.

**Daily workspace.** The listener creates one workspace per day, shortly after
the day's first record, whoever asked. A background thread does this, so a slow
or stopped Paseo delays no receipt, card or answer. It only handles today in
`inbound.timezone` and does nothing with `host=none`. After a failed attempt it
waits 10, 30, 130, 300 and 900 seconds, then 30 minutes between attempts, and
stops after 20 attempts that day. Restarting the listener retries at once but
does not reset the 20. If the day ends first, or all attempts fail, open the
dated folder as a workspace yourself. A later deep task that day can also create
it. If you archive today's workspace, only a deep task creates a replacement.

Set `group_history_dir` to a private directory outside the source repository
and guest read root. It defaults to `<state_dir>/inbound-history`. Set
`paseo_project_id` to group the daily workspaces under an existing Paseo
project. Keep `project_id` pointed at the local project with the read grant.
The listener opens only dated subfolders, never the service directory itself.
Day directories use mode 0700. Generated Markdown and `index.json` use 0600.
Treat both as private, replaceable views. Filenames and agent titles include
a shortened question. The ledger omits Feishu IDs and generated mentions.
It shows the frozen reply body even when delivery is uncertain. Check the
header for 处理中 (pending), 已回复 (verified answer), 未答出 (verified, but
the reply only reports that the run failed), 结果待确认 (unknown) or
未完成 (incomplete). An answer that asks the owner to confirm something counts
as 已回复. A proven unsent draft carries the label 回复未发出.
A separate line tracks the owner DM for decision items.
A projection failure records `history_error` without resending the reply.

**Migration.** Make any change to `group_history_dir` in the same restart as
this deployment. Older hashes included the directory. Resolve older in-flight
work under its original settings first. With the listener stopped, preview
the rebuild and check the counts before applying it: `days` for records per
day, `legacy` for exports to archive, `legacy_source_missing` for exports to
archive whose original question or answer file is gone, and `kept` for exports
to leave in place. The exports under `legacy_source_missing` may hold the only
copy of that text, so keep `_legacy/`.
If you use the Paseo plugin, reload it before restarting the listener. The
earlier plugin cannot open a day that contains 未答出.

```sh
python3 -m work_assistant.inbound ledger rebuild --day 2026-06-01 --config config.local.json
python3 -m work_assistant.inbound ledger rebuild --day 2026-06-01 --apply --config config.local.json
```

Omit `--day` for all dates. Rebuild reads the local journal and private
artifacts. A missing artifact leaves a status summary. Records written before
acceptance times existed are included when they have a stored question or a
final status. After regeneration, an old text export in the configured root
moves into `_legacy/` only if this run wrote its record to a day folder.
Exports without such a record stay where they are.
Keep the original journal. Rebuild neither sends messages nor creates
workspaces. Open a rebuilt folder manually for a historical date.

After reviewing local configuration and enabling it explicitly:

```sh
python3 -m work_assistant.inbound run --config config.local.json
python3 -m work_assistant.inbound status --config config.local.json
```

`run` is foreground, holds the app flock and starts exactly one official
`lark-cli event consume im.message.receive_v1 --as bot`. Configuration App ID is
verified by the existing CLI transport and `/bot/v3/info` supplies the distinct
bot open_id. No secret/token is exported. The consumer inherits the same isolated
CLI environment as outgoing API calls, with stdin PIPE held open. It is ready only
after the exact stderr marker `[event] ready event_key=im.message.receive_v1`.
Do not set `--quiet`: stderr sequence gaps/dropped events become durable diagnostic
records. Raw stderr is not retained. stdout has a dedicated bounded reader; each
line is validated and journaled before model work. Either stream drains and skips lines above
1 MiB and records a diagnostic. Consumer exit ends the service without restart. SIGTERM stops
only the owned consumer process; agents already launched remain inspectable.

The official stream is **at-most-once** at this integration boundary. The bus
acknowledges upstream before consumer persistence, has no durable replay, and
drops old events under backpressure. This module cannot promise receipt while
stopped or during overflow. Dedicated journaling narrows that loss window; it
does not turn the official bus into a durable queue.

Events are flattened JSON lines. `content` is already human-readable text, not
another JSON envelope. `message_id` (not event_id) plus configured App ID supplies
the durable deduplication key. Mentions use `mentions[].id`, never display names.
Only a user with the configured owner's open_id can send a DM. Group senders
can be users, bots or apps. The listener ignores
its own messages, unauthorized senders, malformed events and messages outside
the configured time window.

If an authorized person sends an unsupported message type, more than 8,000
characters or an empty question after the mention is removed, the listener
quotes the message once with instructions for correcting it. This notice
uses its own durable request ID `inbound:KEY:notice` and counts toward the
sender's rate limit. It starts no classifier or model. Bots and rate-limited
senders receive no notices. The same clock tolerance applies to notices and
questions. A timestamp up to `future_skew_s` seconds ahead of the listener's
clock (30 by default) is within the window.

Ignored records retain minimal metadata, and malformed
records only a line hash/reason; unrelated message text is not copied. Accepted
text is saved to a private 0600 artifact and referred to by hash. Unknown fields
cannot change project, recipients, providers or authority.

Inside a Feishu topic, the usual sender, scope and mention rules still apply.
The listener binds replies and reactions to the triggering message, including
a topic's first post with a `thread_id` and no `root_id`. The source must match
the event's topic before a reply or reaction. Quoted cards use
`reply_in_thread=false` because Feishu keeps them inside the existing topic.
Text answers to bots set `reply_in_thread=true` in a topic and false in the
main group.
The listener checks the same thread ID on the reply and on every card update,
including “已回复” and “结果待确认”. History headers include “话题” and the ID suffix.

For owner requests, the listener can read the parent (`reply_to`) and root
(`root_id`). For guests, it reads the parent and only includes the root
inside a topic with a `thread_id`. Outside topics it records
`root_skipped_guest` when it skips a separate root. Each eligible message
gets one GET, skipping duplicates and the triggering message itself.
These reads share the image collection budget. Each readable, undeleted message
from the same chat contributes up to 2,000 characters of untrusted text.
Quoted cards contribute the title, text, mentions as `@name` and notes in
display order. The listener skips dividers and buttons. A card can supply
context but cannot start a model run. Context images are placeholders only. The listener freezes the text in private
artifacts with hashes before calling a model. A failed read is recorded in
`context_errors` and the request continues without a visible warning.

The listener removes signature lines and dash-prefixed sign-offs matching
`publisher.card_signature` from each new reply before freezing it and from
quoted context after verifying the raw bytes. When comparing a whole line
with the signature, it ignores whitespace, markup, dashes and the punctuation
`。．.!！~～…；;` anywhere in either string. Within a sentence, the signature
must follow a dash. It can include spaces or emphasis marks. The listener
repeats these checks until the text stops changing. Replies frozen before
this change replay byte for byte.

The listener never lists group or topic history. A bot without
`im:message.group_msg` may get error `230027` when listing history.
Access to an individual message that did not mention the bot depends on the
tenant and has not been verified here.

For an image or a post with image markers, the listener fetches the original message by ID and
checks the chat. Only structured image keys from that source can trigger
downloads. A marker like `[Image: fake]` in a text message stays literal and cannot trigger escalation. The
bot needs message read and `im:resource` permissions. PNG, JPEG, GIF and WebP
files stay under `.wa/inbound/KEY/images` with mode 0600. Each event gets
60 seconds for collection, up to four images of 10 MiB each and at most two
retries for transient read failures. Invalid keys, formats and sizes get no
retry. For guests, the listener drops the largest images first until raw
attachments total at most 15 MiB. The final note reports missing or excess images. Owner tasks
receive one Paseo `--image` per file. Guest input uses base64 image blocks.
Check provider image support and local retention before enabling intake.

The classifier, owner deep request and guest prompt include the event time
with UTC offset, location (DM, group or topic) and asker role. Set `timezone`
to an IANA name such as `Asia/Shanghai` to override the host's local zone.
The listener uses this zone for message times in prompts, group history
filenames and headers, and Paseo workspace names. It excludes `timezone`
from the settings hash, so changing it lets pending work continue and
leaves frozen replies intact.

**Upgrade and rollback.** Let in-flight records finish or resolve them
before switching versions. This is required before rolling back from a version
with daily records to one without them. The older version cannot continue the
newer version's records. An answer left in `finalizing` may never be sent, and
the older listener reports an error for it on every loop. To check:

1. Ask people to hold new questions. Leave the listener running so it can finish.
2. Run `python3 -m work_assistant.inbound status --config config.local.json`
   until the top-level `in_flight` is 0. Each event also has its own `in_flight`.
3. If an event stays in flight, stop the listener and use the table of held
   slots below, or `inbound resolve KEY --guest` for a guest run. Then start
   the listener and repeat step 2.
4. Stop the listener. Run `status` again, because a question may have arrived in
   between. If `in_flight` is not 0, start the listener and return to step 2.
   Otherwise switch versions.

An `in_flight` of 0 does not cover a task that starts after its slot was released
because the launch was never found. Check the day's workspace in Paseo for one.

The version with daily records refuses to start when the history directory is
`guest_read_root` or lies inside it, because guests could then read private
conversations. The command prints `"error_type":"ValueError"` without a reason.
The default `<state_dir>/inbound-history` is checked too. Before upgrading, set
`group_history_dir` to an absolute path outside `guest_read_root` and move the
old exports there, or choose a narrower `guest_read_root`.

Add `timezone` in the same restart that deploys
support for it. Before rolling back to `13fe2ae` or earlier, remove
`owner_escalation` and `owner_escalation_max_per_hour`. For `2960f08` or
earlier, also remove `timezone`.

When DSH runs, it returns only `wa.inbound.v1` with exact `schema,decision,answer,confidence,reason`
fields. Tool use, malformed JSON, nonfinite/low confidence or failure escalates.
Questions about project state/files/execution always escalate conservatively.
Quick answers to owner questions carry the note “未查询项目状态 · 未执行操作”.
The listener records the decision before replying.
A deep task follows the configured acknowledgement policy and sends at most one
final reply to the original chat. Text acknowledgements and separate final replies use
`messages.send` with stable `inbound:KEY:ack` and `inbound:KEY:final` request IDs.
All send verification and unknown-outcome rules are inherited. An unknown ack is
never reposted, but does not itself prevent deep processing. At most one unresolved
deep task is admitted; other requests receive a busy final and remain needs_user.

Before each deep task the listener lists active workspaces and looks for the
day's recorded workspace ID, so renaming the workspace has no effect. If a
successful listing no longer contains that ID, the workspace was archived or
removed. The listener then uses the sole remaining workspace for that folder,
or creates one. A failed listing never counts as absence. After an ambiguous
or interrupted creation, the listener waits 120 seconds and lists again before
it may create a workspace. The background thread and deep tasks share this record
and a lock, so they never create two at once. If Paseo completes the first
request more than 120 seconds late, the day can end up with an extra workspace.
The listener keeps using the recorded one, and you can archive the other. If
several workspaces share the day folder and none is the recorded one, archive
all but one and ask again.

Handling guest messages, quick answers and notices never calls Paseo. Both queries
before a launch, the workspace listing and the label lookup, time out after
10 seconds, and creating a workspace after 20. While the background thread is
working on the workspace, a deep task checks again every 2 seconds.
If one fails, or an earlier creation is still settling, the question waits while
other messages continue. The listener retries after 2, 10, 30 and 120 seconds.
Nothing has been launched at this point. It then replies “暂时连不上 Paseo”.
Start Paseo and ask again.

The launch command itself may take up to 30 seconds. Other receipts and answers
wait during that time. A launch that times out or is killed has an unknown
outcome, because Paseo may still start the task.

If a launch has an unknown outcome, the listener only looks up its label.
It never launches the task again.
When a successful lookup still finds nothing ten minutes after the launch, the
task slot is released and the asker gets “没有查到这次深度任务”. The original task
can still start after that, and its answer will not be delivered. Before asking
again, check the day's workspace in Paseo. Otherwise two tasks may run at once.

Archiving the workspace while a task runs also releases the slot.
Three cases still hold the slot until a person acts. Stop the listener before
running `inspect` or `resolve`, because all three use the same lock. Start it
again afterwards.

| `inbound inspect KEY` shows | What to do |
| --- | --- |
| The agent is waiting for a permission or has another unfinished turn | Archive the agent in Paseo, then run `inbound resolve KEY --finished --reason "..." --confirm` |
| An error, and the agent was deleted from Paseo | Run the same `--finished` command. It checks that the label is gone |
| Several agents in `label_matches` | Delete them in Paseo, then run `inbound resolve KEY --absent --reason "..." --confirm` |
Owner DMs and group tasks share this workspace as their working directory.
The listener saves the request privately, checks for an existing agent by
`wa_event=KEY` and records launch intent before `run --workspace`. Only a
sanitized short title and trusted file instructions enter the command line.
Each task has a private `tasks/<id8>/` folder. The agent may read the granted
project. The current read-only grant forbids code changes. A future task
with explicit edit permission would need a separate worktree under its folder.

To add another host, implement [Host](../work_assistant/hosts/base.py) and
register it in [hosts](../work_assistant/hosts/__init__.py) and configuration
validation. Resolve a day folder before starting a task. Bind inspection,
tool logs and explicit stop to the original task ID and working directory.
Use label lookup to reconcile a missing launch acknowledgement. Distinguish
a proven non-start (`NotStarted`), an ambiguous mutation (`Unknown`), a
transient read error (`QueryError`) and an invalid response (`ProtocolError`).
Only read-only checks may repeat after an unknown outcome.

Paseo's `created` acknowledgement is not task completion. After launch only the
known ID is polled; no `send` or new prompt occurs during recovery. Caller PASEO_*
scope is excluded from child CLI environment to avoid inheriting another session.

Paseo does not expose a structured final via `logs --json`; it is human text.
`run --output-schema` is deliberately forbidden because it cannot combine with
`--no-wait` and internally sends retry prompts. Instead the request specifies the
sole writable result artifact `.wa-inbound-result.json` inside the task folder:

```json
{"schema":"wa.inbound.result.v1","key":"inbound_SYNTHETIC","nonce":"RANDOM_NONCE","outcome":"answered","answer":"Synthetic result"}
```

The artifact must be the agent's final action. It is opened O_NOFOLLOW, checked
as a regular file up to 256 KiB and parsed as strict JSON. The listener checks
the exact key and random nonce and runs `outbound_guard` on the full answer.
Deep answers must contain 1 to 20,000 characters of nonblank plain text. The artifact alone never
proves success: an initial `inspect` must be idle, `wait ID --timeout 1s --json`
must report idle, and an independent fresh `inspect --json` must again report
Status=idle and PendingPermissions=[]. Running snapshots return immediately so
the listener can process new messages while the agent runs. Timeouts keep
waiting without a new prompt.

While a task runs, each status check has 10 seconds in total, and so does each
label lookup or tool log read. After a failure the listener pauses that kind
of query for that task for 10, 30, 60 and then 120 seconds, so an answer can appear up to
two minutes after Paseo recovers. A timeout proves nothing about the task. It
never ends the task, releases its slot or sends a message, however often it
happens. The slot stays taken until Paseo answers. Other transient failures,
such as a nonzero exit, are counted. A successful query clears the count, and
ten failures without a success in between send one diagnostic final, after
about 14 minutes.

Malformed protocol or mismatched agent/workspace identity still stops immediately.
This read-only recovery never retries `run` or message writes. Agent wait timeouts keep
waiting without prompts; error/permission states yield needs_user diagnostics,
never the artifact answer. Missing/invalid final also yields needs_user without
repair prompts. The new task directory starts empty. Any entry besides the
exact result file is recorded as an unapplied change and requires review.
Old running tasks retain their frozen worktree, HEAD and Git status checks.
No changes are applied, merged or cleaned automatically.

The immutable request permits the deep GPT to use one level of CC/Codex children
only in the same task folder, inheriting the identical read/external-effect
restrictions and prohibiting grandchildren. Both permission modes rely on these
instructions for read-only behavior. Agents run as the same OS user and may
access other local files or services. Only owner messages can enter this path. Choose the group scope
with the audience in mind. Model output cannot increase
any configured grant.

Inspect and resolve without a new prompt:

`run` holds the application flock throughout its lifetime. Stop the foreground
listener before running `inspect` or `resolve`; those commands acquire the same
flock. Stopping intake does not stop/relaunch a Paseo agent already dispatched.

```sh
python3 -m work_assistant.inbound inspect inbound_KEY --config config.local.json
python3 -m work_assistant.inbound resolve inbound_KEY --absent --reason 'Operator independently checked original creation' --confirm --config config.local.json
```

To stop a guest or revisit a pending cleanup, use the original event key.

```sh
python3 -m work_assistant.inbound resolve inbound_KEY --guest --reason 'Operator is closing the guest run' --confirm --config config.local.json
```

The command rechecks identity, stops a matching guest if necessary, removes
the run directory and records the operator reason. It sends no reply.
If identity remains unknown, cleanup stays pending and the slot stays occupied.

When creation intent lacks an ID, inspection uses only the original label and
cwd: exactly one match may be adopted for polling, zero remains unknown and
multiple matches need user investigation. No new `run` is allowed. `--absent`
requires a nonempty operator reason and zero label results, records an audited
operator assertion and closes that event; it does not retry/create or accept
the same message again. Any genuinely new action needs new explicit user input.
Message unknowns are inspected/resolved via the existing `work_assistant.messages`
commands using the recorded action ID; never replace a request ID to resend.
An agent waiting for a permission retains the sole deep-task slot. An agent that
stopped with an error or was archived releases it. After
the operator has dealt with that original agent through Paseo and it is normally
idle or stopped, `inbound resolve KEY --finished --reason 'Operator checked original task'
--confirm` verifies that terminal state and releases only the local slot. It does
not read/send its result, recreate it, resume it, or replace an earlier diagnostic
final. An agent that is still running cannot be cleared this way.

All automated tests use synthetic events, fake model/CLI/transport fixtures and
temporary local Git repositories/processes. Installed CLI help/source determines
the documented protocol, but fixtures are not proof of live subscription,
permissions, final formatting, delegation or message delivery in your tenant.

Quick and deep answers for the owner use the shared display-only card format.
Each card has a blue “快速回答” / “深度分析” header, a small gray status note,
a divider and the answer in `plain_text` (Markdown symbols are not interpreted).
The listener limits the answer body to 4,500 characters and the entire
UTF-8 payload to 16 KiB. It reserves space for mentions, the header and
notes where applicable, and the entire decision list. Only the body can be
shortened to fit. When
shortening an answer, it prefers the last paragraph break that keeps at
least 2,250 characters, then the last line break meeting that threshold.
Otherwise it cuts at the limit. The note adds “内容较长，已截断”.
Owner DMs with `p2p_ack_policy=text` can fall back to a text reply when the
card validator rejects content such as a bare HTTP URL. Recovery preserves
the original format.

Quick notes state that no project state was queried and no operation executed.
Deep notes distinguish completed analysis from a result needing confirmation;
isolated unapplied changes are explicitly labeled as not applied or merged.
Guest and card-mode answers strip HTTP(S) schemes. In groups and topics
the listener mentions the asker by default, using the original sender's
open ID. It escapes mentions in model output. DMs contain no mentions.

- People get a card that quotes the question. The initial progress card
  and any notices start with the asker mention. The answer usually replaces
  the progress card. Whether a PATCH notifies that person again is unverified.
- Bots subscribed only to mentions need a new message that mentions them.
  Card updates produce no new message event. For new bot or app questions,
  the listener sends one quoted answer starting with the bot mention.
  It uses `msg_type=text`, so Feishu text formatting applies. It sets
  `reply_in_thread=true` in topics. The bot gets no progress card or ticks.
  It gets a reaction first unless `group_ack_policy=none` skips the reaction.
  The answer can also mention the owner for a decision. GET verification
  checks each mention key against the expected open ID and compares all
  remaining text exactly.
- The per-bot window and consecutive-message limits apply before any
  reaction or reply. Once a chain reaches `bot_max_consecutive`, even
  alternating bots receive no further mentions until the chain resets.
  Bots never receive correction notices.

Set `group_mention_back=false` to disable the mention of a human asker.
Bot text replies always mention the bot so it can receive the answer.
Legacy events keep their frozen delivery modes and mentions. A legacy bot
event still awaiting its first acknowledgement with no frozen mention
gets the asker mention under the default policy.

Group failure messages direct the owner to local records. Agent and event
IDs remain in the journal and in the owner's private diagnostics.

Before final intent, the exact payload bytes/hash and `final_msg_type` are frozen
in `final.json` (interactive) or `final.txt` (text). Recovery reads that original
format rather than rebuilding the card. Legacy plans without `final_msg_type`
remain text, retaining their bytes/hash and stable `inbound:KEY:final` request ID.
Interrupted or unknown final intent never automatically resends either format.

New reply intents pin the trusted event's original `message_id` and chat, never a
model-selected message or the ack's ID. Group text acknowledgements request a topic
reply; p2p acknowledgements use the supported non-threaded quote path. The text is
“收到，正在处理；完成后会回复这条消息。”, without internal workspace details.
Separate quick, deep and clarification replies to people request a native quote of the original user
message with `reply_in_thread=false`. The shared messages adapter verifies the
source by GET before POST, journals its relationships and verifies the returned
parent/root/thread alongside identity, chat and content. Reply failure never
falls back to ordinary chat send.

Requested main/thread placement and observed placement are separate receipts.
When an event has no thread ID, creating a topic for an acknowledgement can
affect where the final reply appears. Synthetic protocol tests
do not prove live visual placement, and no main-chat guarantee is claimed before
deployment validation. Such a difference is recorded, never repaired by reposting.
The planned final freezes `final_delivery` with the payload format/hash; the
send intent stores that same delivery context. Legacy frozen plans/intents without
delivery fields retain their original ordinary-send behavior. Completed/unknown
old actions are not migrated or replayed.

People in groups and the owner in DMs default to a quoted progress card. Choose
`group_ack_policy=card` to keep a main-group exchange in the main group and
a topic exchange in its topic. The legacy `thread` option opens a topic for
a deep-task acknowledgement in the main group and can move the answer
there too. Use `none` to omit the acknowledgement or `reaction` for an emoji.
In every mode, people in groups receive the answer as a card.

With `p2p_ack_policy=card` (default), even a quick answer replaces the verified
DM progress card. The same PATCH fallback and unknown-outcome rules apply.
Set `p2p_ack_policy=text` for a separate text acknowledgement on deep tasks
and a separate final reply. The listener freezes the acknowledgement mode
per event and preserves existing intents and skips.

The progress card starts with “正在思考” and a “处理中” or “排队中” note.
Updates show elapsed time. Once steps are available the title changes to
“正在处理”. Up to four groups of steps appear, with repeated steps combined
(for example, “查看文件 ×2”) and an ellipsis on the current one.
The listener reads up to 1 MiB of guest stream output per update. For an
owner's running deep task, it reads the last 40 tool log lines with
`paseo logs ID --filter tools --tail 40`. Only fixed labels appear on the
card. The progress record stores categories, counts and a stream offset,
without tool inputs or partial answers. A failed log read keeps the last
steps and does not count toward the task's query failure limit. Log reads have
their own pauses of the same lengths, and stop while status queries are failing.

The listener updates at most once per poll. The first `thinking_max_ticks`
updates (40 by default) use `thinking_tick_s` (15 seconds). Further updates
use `thinking_slow_tick_s` (60 seconds). Both intervals have a 10-second
minimum. `thinking_total_ticks` caps regular updates across both phases
(160 by default). Setting either count to zero disables all progress
updates, including the last frame. The initial card and answer still appear.

For new cards, one last frame shows “正在处理 · 已超过 N 分钟” once the
count limit is reached or the combined time budget expires. With defaults
the budget is 40 × 15 seconds plus 120 × 60 seconds, or 130 minutes.
Cards created before slow updates were introduced stop at the original
fast limit or once the combined time budget has passed. They receive no
last frame.

The bot needs message update permission. Progress PATCH calls use the shorter
of `thinking_tick_timeout_s` (15 seconds by default) and the CLI timeout. Tool
log reads use the shorter of `thinking_tick_timeout_s` and 10 seconds.
If the initial group POST is known never to have started, the listener tries
a reaction. An unverified initial card or progress update stops further
updates and leaves the answer as a separate quoted reply.

With `final_style` set to `card` and `group_final_delivery` set to `patch` (the default), the answer replaces
the verified progress card in place using `messages.update_card`. This
produces no new receive event. If the journal proves the PATCH never started,
the listener retries the same request ID and frozen card after 2, 5 and 10
seconds. It processes other events between attempts and keeps the retry
count across restarts. Before each attempt, it checks for an absent action
or a known pre-send state without an update intent, acknowledgement or
pending request. After the third failed retry, the listener checks the
journal under lock and closes any interrupted preflight before sending
one separate quoted reply using `inbound:KEY:final-reply`.
An uncertain PATCH leaves `final_unknown` and stops further group delivery.

In the December 23 incident the final PATCH failed before the shared
action row existed. CLI authentication happens after creating that row.
The original exception type was not recorded. For a failure before that
row, `patch_attempts` now records the exception class and omits its message.

For human askers, set `group_final_delivery` to `new_message` to send a
separate quoted reply from the start. In either separate-reply case, the
listener marks the progress card “已回复” after verifying the answer. This
update has its own retry count and the same preflight safeguards. If the
answer is uncertain, it tries once to mark the card “结果待确认”. Neither
update can resend the answer.

Separate group replies (including bot text) and owner decision DMs also
use the 2, 5 and 10 second delays. Before each attempt the listener locks
the request and checks the shared journal. It can resume a send if the
entry is absent, still `preparing`, or records an interruption or a known
preflight failure before POST. The request ID, target and bytes stay fixed.
The sender commits `sending` before POST. From that point on, an uncertain
send stays unknown and the listener never repeats it. If the lock or
journal remains unavailable, the listener also leaves the result unknown.
Three unsuccessful retries of a proven unsent group reply leave the event
at `final_failed`. Progress ticks receive no retries.

The bot's read-only CLI authentication checks (`config show` and
`GET /bot/v3/info`) each allow two retries after 1 and 3 seconds, subject
to the request deadline. An app or brand mismatch stops the check immediately.
The process reuses a successful check for 10 minutes for the same CLI binary,
arguments, profile, configuration directory, config file version and app ID.
Only a new client's first check consults this cache. Expiry never triggers
authentication after a write intent. Failed checks are never cached.

The event freezes its delivery choice. The listener reads `guest_card_note`
when it builds the final card. Delivery and mention preferences, tick settings and
`guest_card_note` are excluded from the authority hash. Apart from the owner
forwarding options, guest settings, sender rate limits and image settings
affect that hash. Finish pending work before
changing them.

With `reaction`, a newly accepted group event freezes its `ack_mode` and trusted
`ack_reaction` (`Get` by default; only `Get`, `OK`, `OnIt`) before classification.
It first tries one bot reaction on the original user's message, for both quick
answers and escalations; it sends no separate text/topic ack. The durable stream
reader still only journals events: reaction work runs in the foreground processing
loop before routing, so network calls do not block the event-reader thread. This is
receipt acknowledgement, not a claim that investigation or execution is complete.

The independent intent uses exactly `inbound:KEY:ack-reaction`, pinning source,
chat, emoji, bot identity and app. The shared [reaction CLI](messages.md#bot-reaction-acknowledgements)
validates the source, adopts an existing app+emoji reaction or records POST intent
before adding it, then verifies the same reaction ID by paginated GET. A failed or
unknown reaction does not block DS, GPT or the final quote; there is no fallback
text acknowledgement, automatic POST retry, removal or progress-reaction sequence.
Inbound acknowledgements have one 10-second budget across configuration, bot
authentication, source/list preflight, POST and GET readback. Each CLI call gets
only the remaining time; process cleanup and local journal writes may add a short
tail. Final-answer sends retain their normal timeout. A preflight deadline ends
without POST; a deadline after POST intent remains unknown and is never replayed.
The reaction flow allows one GET retry for an explicit `network/transport`
error within that budget. A bot authentication GET that uses this allowance
counts toward the authentication retry limit above. The two limits never
stack on the same read. The reaction flow never retries a POST.
Diagnostics record only a fixed phase, error category, elapsed time and read retry
count, never raw CLI stderr. A failed reaction can leave no visible acknowledgement; the answer still
continues, so this budget does not guarantee that the emoji will appear during an
API outage.
`inbound inspect` can perform GET-only inspection of its known shared action.
Interrupted inbound intent with no shared action remains unresolved, without
trying to create an action. Reaction failures never consume the answer's final
request ID.

Only new events carry reaction eligibility. Old received events lacking the new
ack metadata receive no retrospective reaction; under the reaction policy they
may produce only their final answer. Existing ack intents and frozen final plans
remain unchanged. `ack_reaction` is also a presentation preference excluded from
the authority hash; a frozen mode/emoji remains pinned when configuration changes.
