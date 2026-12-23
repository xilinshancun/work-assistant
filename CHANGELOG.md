# Changelog

This file records reviewable source changes. A version heading is not evidence of
a PyPI upload, Git tag or GitHub release. Only the explicitly dispatched release
workflow can publish; normal test CI never uploads to a registry.

## Unreleased

- Forward guest questions that need an owner decision by DM and mention the
  owner in the group answer. The DM provides a separate notification because
  notification on a PATCH-added mention remains unverified. Items are plain
  model text. Only `owner_open_id` selects the owner for
  both channels. `owner_escalation` defaults to true and
  `owner_escalation_max_per_hour` defaults to six across all chats.

- Move the standalone `technical-writing` and `performance-optimization` skills
  to [ai-native-playbook](https://github.com/xilinshancun/ai-native-playbook),
  which keeps their history. Agents in this repository still follow them for
  documentation and performance tasks. Source distributions no longer include
  them.

- Publish the Feishu agent skill with message, daily delivery and inbound
  instructions. Its offline helper prepares a card for an acknowledged report
  and fixed document using the operator's own bindings.
- Answer @mentions from any member or bot in approved Feishu groups when
  guest access is enabled. The owner keeps quick answers and Paseo deep analysis.
  Claude Code answers guests using read-only access to one project under macOS
  `sandbox-exec`. Only the owner can ask by direct message.
- Set `group_scope=all` to answer mentions in every group the bot joins.
  If guests are enabled, members and bots in all those groups can ask.
- Save accepted group exchanges and owner DMs as private daily Markdown
  records and a topic index, including unresolved delivery. Preview migration
  with `inbound ledger rebuild` and apply it with `--apply`. Change
  `group_history_dir` in the same restart as this upgrade.
- Use one Paseo workspace per day with owner deep tasks in separate task
  folders. Existing agents keep their original worktrees. Set `inbound.host`
  to `none` for the local ledger without a deep-task host.
- Route the owner's group mentions straight to Paseo with `group_routing=direct`.
- Group daily workspaces in a Paseo project with `paseo_project_id`
  and label conversations with `group_names`.
- Allow additional trusted Paseo provider aliases with `gpt_provider_aliases`.
- Stop and clean up an identified guest run with `inbound resolve --guest`
  without sending another reply.
- Accept the selected child message or the topic root as the `parent_id`
  when verifying `messages send --reply-to` in an existing topic.
- Raise the event line limit from 64 KiB to 1 MiB. Skip oversized lines
  and keep listening.
- Accept image messages and images in posts. Flag unreadable images in replies.
- Mention the asker in group and topic replies. Set `group_mention_back=false`
  to omit mentions of human askers. Bot text replies always mention the bot.
- Send bot askers one new quoted text reply with a mention. Bots subscribed
  to mentions miss card updates. People still get an updated card. The
  consecutive bot limit stops reply loops before another mention is sent.
  Set `group_ack_policy=none` to skip the initial reaction.
- Verify text mentions by matching each GET key to its expected open ID.
- Default `group_ack_policy` to `card`. Set it to `thread` to keep the previous
  topic acknowledgement. Group answers to people always use cards.
- Show a progress card by default in owner DMs. Set `p2p_ack_policy=text`
  to keep separate text acknowledgements for deep tasks.
- Replace the verified progress card with the answer by default. Choose
  `group_final_delivery=new_message` for a separate group reply.
- Retry only the final and “已回复” PATCH preflights when the journal proves
  the update never started. Progress ticks keep their original schedule.
- Retry proven-unsent group replies, including bot text, and owner DMs
  after 2, 5 and 10 seconds. An uncertain write is never repeated.
- Limit each sender to half the hourly forwarding cap, rounded down with
  a minimum of one when forwarding is enabled. The global cap still applies.
- Retry bot CLI authentication reads after 1 and 3 seconds and reuse successful
  checks in the same process for 10 minutes. Authentication stays before
  the write intent even if the cache expires.
- Cap Paseo tool-log reads at the shorter of `thinking_tick_timeout_s` and
  the CLI timeout.
- Let in-flight events finish or resolve them before upgrading or rolling
  back. Add `timezone` when deploying support for it. Before rolling back to
  `13fe2ae` or earlier, remove `owner_escalation` and
  `owner_escalation_max_per_hour`. For `2960f08` or earlier, also remove
  `timezone`.
- Show recent steps and elapsed time on progress cards. Long tasks switch to
  less frequent updates.
- Accept deep answers up to 20,000 characters and flag shortened replies.
- Tell people how to correct empty, oversized or unsupported messages.
- Include quoted cards in follow-up context.
- Give models the message time, chat type and asker role. Set `timezone` for
  prompts, group history filenames and headers, and Paseo workspace names.
  The settings hash excludes this key so pending work can continue.
- Keep internal agent and event IDs out of group failure messages.
- Keep replies and reactions in the original Feishu topic. Verify the topic
  on replies and every card update.
- Strip configured signature lines and dash-prefixed sign-offs from quoted
  context and new replies.
- Ask the guest model to answer directly without naming sources, projects,
  file paths, tools or access limits.
- Omit the guest card note by default. Set `guest_card_note` to add a short
  note without HTTP or HTTPS links.
- Limit consecutive bot requests separately in each group chat and topic
  to prevent reply loops.
- Verify Markdown card readback across split text runs. Recover an original send
  after a recorded pre-send authentication failure with an explicit reason.
  The Lark CLI also inherits standard network proxy settings.
- Render imported table rows with column labels. Preserve historical document
  mentions and support inspecting and adopting bounded manual additions before
  retrying an interrupted, unstarted daily section.

## [0.1.0a1] - 2026-10-30

Alpha baseline; interfaces, local state formats and provider compatibility may
change. Back up private state before upgrading; do not assume automatic migration
or production support.

### Available in source

- Opt-in `--routing direct` for an explicitly selected Claude Code or Codex
  executor, without classification/planning calls. Default automatic routing,
  execution authorization and unknown-outcome handling remain in effect.
- Mode-aware route caching and doctor guidance, plus a synthetic first-task
  practice project with an intentional documentation/implementation mismatch.
- Local project/task records, explicit read/write grants, two-stage provider
  routing and subprocess execution through installed CLIs.
- Durable evidence/claim history, immutable report artifacts and a deterministic
  synthetic offline demo.
- Explicit Feishu document/card publication with durable effect checkpoints,
  unknown-outcome inspection, native timeline sections and opt-in message/intake
  adapters. Availability in source does not enable a service or grant sending
  authority.

### Packaging and community

- Installed `wa evaluate` and `wa example` commands: offline self-evaluation and
  a bundled synthetic practice project, without retaining a source checkout.
- A version-pinned Alpha installation path, a self-contained PyPI description,
  and a manual Trusted Publishing workflow that uploads the validated artifacts.
- Bilingual README fact tables and a claim-to-code/test evidence map, with an
  optional `llms.txt` documentation index and explicit verification boundaries.
- A credential-free evaluator for deterministic demos, provider-free diagnosis,
  local reporting and publication preview, with a machine-readable receipt.
- Chinese/English entry guides, an actual synthetic demo screenshot, layered
  capability/recovery documentation and an evidence-based positioning roadmap.
- Provider readiness and workflow-specific doctor guidance; unresolved asks
  expose read-only inspection steps for the original task instead of replaying it.
- Installable `local-work-assistant` wheel and sdist with the `wa` console entry
  point; the installed runtime has no third-party dependencies.
- Complete synthetic daily-bundle source fixtures, contribution/release guidance
  and packaging smoke script in the sdist.
- SPDX MIT metadata, project links, explicit alpha status and macOS/Linux platform
  scope. Native Windows is unsupported; WSL2 is unverified.
- Python 3.9/3.12 macOS/Linux CI, artifact installation outside the source checkout,
  issue forms and a lightweight pull-request template.

### Verification limits

- Offline fixtures do not validate real model subscriptions, Feishu identities,
  tenant permissions, external delivery or visible card rendering.
- Packaging tools may need an index connection during build preparation. The
  application demo requires no credentials or external connection.
