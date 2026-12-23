# Work Assistant / 本地工作助理

**让编码 Agent 的工作留下可接续、可核验、可交付的记录。**

Work Assistant 是面向 Codex / Claude Code 使用者的本地优先开发者工作助理。通过一次性 CLI 串起任务、执行、审查、证据、更正和日报；复用你已有的模型 CLI 与登录，需要时再把确定的内容投递到飞书。

[English](README.en.md) · [上手](docs/quickstart.md) · [证据地图](docs/evidence-map.md) · [文档](docs/README.md) · [贡献](CONTRIBUTING.md) · [llms.txt](llms.txt)

[![CI：测试与分发安装](https://github.com/xilinshancun/work-assistant/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/xilinshancun/work-assistant/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

| 项目事实 | 当前范围 |
| --- | --- |
| 状态与版本 | **Alpha 0.1.0a1**；见 [CHANGELOG](CHANGELOG.md)，不承诺稳定 API 或状态迁移 |
| 平台 | Python **3.9+**，macOS / Linux。飞书访客问答仅支持 macOS，需有 `sandbox-exec` 并安装、登录 Claude Code。原生 Windows 不支持，WSL2 未验收 |
| Python 依赖 | 运行时无第三方 Python 包；真实任务仍需要外部模型 CLI |
| 安装与命名 | 从源码 `pip install .`；分发名 `local-work-assistant`、模块 `work_assistant`、命令 `wa` |
| 数据与网络 | journal、证据和报告保存在本地；真实任务会调用你配置的模型服务 |

版本与依赖以 [pyproject.toml](pyproject.toml) 为准，完整验证范围见[能力表](docs/capabilities.md)。

**0.1.0a1 正在准备首次 PyPI 发布，尚未确认上传成功。** 当前可使用下方源码路径；发行版安装方式及升级方法见[安装指南](docs/quickstart.md#安装为-wa-命令)。

## 什么时候用它

- **项目检查与交接**：让一个只读任务留下执行结果、文件依据与待确认项，下一次从原任务记录继续。
- **有来源的工作汇总**：把任务和明确导入的观测整理成日报；数字修订保留更正链，旧报告保持不变。
- **可核对的飞书交付**：先预览，再按授权发送；保存远端 ID 与回读结果，避免把未知结果当成“没发过”。

记录来自本工具创建的任务或显式导入的材料，**不会自动抓取所有 Codex / Claude 聊天历史**。如果主要需求是通用聊天渠道、团队看板或托管 Agent 平台，可参考[同类选择](docs/positioning.md#怎样选择同类项目)。

## 先看一份报告

```sh
git clone https://github.com/xilinshancun/work-assistant.git
cd work-assistant
python3 -m work_assistant demo --output out/demo
```

打开输出 JSON 的 `report_path` 目录中的 **`index.html`**。你会看到任务、数字来源、结论更正和待办；`card-preview.html` 是摘要卡片预览。

获取源码后，这个 demo 完全离线，不需要 pip、模型账号、Paseo 或飞书。所有输入和执行器都是合成 fixture，**不代表真实模型或飞书已接通**。重复执行返回同一份完整 demo。

![Synthetic Lab 离线报告：任务结果、数字来源与更正记录](docs/assets/demo-report.png)

图中执行、独立审查和业务数据均为合成示例。报告还包含 `daily-sync.md`、`evidence.html`、`evidence.json`、`card.json` 和 `document.json`。

## 用到自己的项目

先安装并登录 **Codex 或 Claude Code 中的一种**。下面显式选择 Codex；使用 Claude Code 时，将 `--provider codex` 换成 `--provider claude_code`。在 Work Assistant 仓库内执行，把路径替换为自己的项目：

```sh
python3 -m work_assistant init
python3 -m work_assistant doctor
python3 -m work_assistant project add my-project --workspace /absolute/path/to/project
python3 -m work_assistant ask my-project '只读检查 README 与实现是否一致，列出证据和待确认项' --routing direct --provider codex
```

默认只读，不自动发消息。保存 `ask` 返回的 `task_id`，将下方 `TASK_ID` 换为它，将日期换为实际归档日期：

```sh
python3 -m work_assistant task show TASK_ID
python3 -m work_assistant report my-project --date YYYY-MM-DD
```

`report` 输出的 `data.path` 指向报告目录。日期是归档周期，报告包含当前任务与有效结论，并非只筛选当天事件。完整步骤见[上手指南](docs/quickstart.md)，也支持[安装为 `wa` 命令](docs/quickstart.md#安装为-wa-命令)。

`--routing direct` 使用你明确选择的执行器，不调用分类器或 planner；任务仍经过授权与执行隔离检查。不带此选项时仍走原来的 `auto` 路由，单独指定 `--provider` 不会跳过分类。独立 `--review` 需要另一种执行器。[执行方式](docs/routing.md) · [依赖范围](docs/capabilities.md) · [用合成小项目练习](examples/first-task.md)

## 核心能力与核验入口

| 能力 | 可检查的行为 | 实现与验证 |
| --- | --- | --- |
| 持久任务与交接 | 保留 task/run/session、结果和阻塞；失败后的下一步指向原任务 | [任务入口](work_assistant/assistant.py)、[上手测试](tests/test_onboarding.py) |
| 有来源的结论与更正 | 观测与模型陈述分开；数字核对 value/unit；更正不重写旧快照 | [证据模块](work_assistant/evidence.py)、[报告测试](tests/test_evidence_reports.py) |
| 可区分的完成状态 | `protocol_status`、`goal_status`、独立 review 分开，不把模型陈述当证明 | [执行器编排](work_assistant/runner.py)、[审查回归](tests/test_review_regressions.py) |
| 明确授权 | 默认 read；write 需 intent + grant；模型输出不能新增权限 | [策略](work_assistant/policy.py)、[策略测试](tests/test_policy.py) |
| 可核对的投递 | 发送前保存 intent；保存远端 ID；结果不明不自动重放 | [消息实现](work_assistant/messages.py)、[消息测试](tests/test_messages.py) |
| 可搬走的产物 | 自包含 HTML / Markdown / JSON；无凭证 demo；wheel/sdist 仓库外安装检查 | [demo](work_assistant/demo.py)、[分发检查](scripts/package_smoke.py)、[CI](.github/workflows/test.yml) |

```text
你的项目 → 任务 → 已有编码 CLI → 执行记录 / 证据 / 更正
                                            ↓
                                 本地 HTML / Markdown 日报
                                            ↓ 明确授权
                                   可选飞书文档 / 卡片
```

## 独立评估这个项目

安装后无需保留源码，也可以独立评估；不需要模型、飞书或 Paseo 账号：

```sh
wa evaluate --output evaluation
wa example --output practice-project
```

`evaluate` 使用临时合成配置检查 CLI、两个独立 demo 的一致性、报告产物与无凭证发布预览，输出 JSON 回执。`example` 生成三个合成练习文件，供你主动运行第一个真实任务。两者都要求新的输出目录，不调用模型。源码用户也可用 `python3 -m work_assistant evaluate`；旧的 `python3 scripts/evaluate.py` 入口保留。评估验证本地流程，**不验证真实模型质量、飞书权限或客户端显示**。精确范围见[证据地图](docs/evidence-map.md)。

供 AI 检索的 [llms.txt](llms.txt) 提供精简事实与公开文档索引；与人类读者使用同一套源码和验证证据。

## 边界与常见问题

- **零依赖是否等于不用模型 CLI？** 不是。demo、证据、报告和 dry-run 不需要模型；显式 direct 任务需要已登录的 Codex 或 Claude Code。自动路由另有 planner 依赖。
- **数据是不是全程不出本机？** 本地存储是默认；真实模型和飞书调用仍会离开本机。不要把 local-first 当成离线推理。
- **“不重放”保证到哪里？** 同一配置和共享 journal 内的恢复契约；不是跨机器 exactly-once。复制数据库不能提供跨副本互斥。
- **`verified` 是什么？** 具体检查范围写在回执里。消息回读不证明业务事实正确或对方已读；默认卡片回读不完整核验 URL 和样式。
- **能自动定时或面向所有人聊天吗？** 没有内置调度器。飞书入站默认关闭。开启后只接收本人的私聊和允许群内本人的 @ 消息。访客问答仅支持 macOS，需有 `sandbox-exec` 并安装、登录 Claude Code。单独启用后，其他群成员和机器人可 @ 助理，只读查询 `guest_read_root` 指定的目录。`project_id` 的授权不覆盖该目录。助理默认在群里 @ 提问方。真人收到更新后的卡片，机器人收到新的文字答复。连续提问限制可防止机器人循环回复。

见[能力边界](docs/capabilities.md)、[安全模型](SECURITY.md)和[路线图](docs/positioning.md#下一阶段按什么顺序做)。

## 按需深入

| 你想做什么 | 从这里开始 |
| --- | --- |
| 安装、跑第一个任务、生成日报 | [中文上手](docs/quickstart.md) / [English quickstart](docs/quickstart.en.md) |
| 记录证据、更正结论、理解恢复状态 | [详细操作参考](docs/guide.md) |
| 导入自己已有的日报收集器 | [导入日报](docs/guide.md#导入已有的本地日报)、[合成 bundle](examples/daily-bundle) |
| 配置飞书、发文字或卡片 | [飞书接入](docs/guide.md#飞书预览和真实发布)、[消息命令](docs/messages.md) |
| 给编码 Agent 安装飞书数字分身 skill | [work-assistant-feishu](skills/work-assistant-feishu/SKILL.md)（消息、固定文档日报、本人 @ 和私聊） |
| 让 Agent 按读者任务写作、做"更快且结果不变"的优化，或写设计文档 | [ai-native-playbook](https://github.com/xilinshancun/ai-native-playbook) 中的 technical-writing、performance-optimization、design-doc 等独立 skill |
| 固定文档按日期累积、历史补录 | [Timeline 文档树](docs/timeline-trees.md) |
| 私聊、群内 @、图片提问、进度卡片与访客只读查询 | [可选入站](docs/inbound.md)（默认关闭，需额外依赖与租户验收） |
| 出错或结果不明 | [排障](docs/troubleshooting.md)、[安全模型](SECURITY.md) |

入站监听把群聊和本人私聊按消息日期保存到 `group_history_dir`。在 Paseo 每天的「群聊记录」工作区里，从 Files 打开每次问答的 Markdown 文件。也可以安装[群聊记录插件](integrations/paseo-plugin/wa-conversations/README.md)，按话题浏览当天的问答。设 `inbound.host=none` 可只保留本地记录和无需深度任务的答复。

从当前源码安装 Work Assistant 后，将完整的 `skills/work-assistant-feishu/` 目录复制或链接到你的 Agent 技能目录，例如 `~/.agents/skills/work-assistant-feishu`。如果已有同名定制版，先比对本地绑定和操作要求。重新打开会话后，告诉 Agent 使用哪份私有 Work Assistant 配置。飞书身份、收件人和监听范围由该配置决定。

写作和性能优化 skill 已移到 [ai-native-playbook](https://github.com/xilinshancun/ai-native-playbook)，提交历史一并保留。安装方法见该仓库的 README。

## 一起改进

欢迎先跑 demo，再用一个只读项目任务反馈卡住的步骤。提交 [Bug](https://github.com/xilinshancun/work-assistant/issues/new/choose) 时附版本、平台、脱敏命令和实际结果；不要上传私人 journal、凭证或公司材料。功能建议请说明哪一步工作流程因此变好。

开发、测试和 PR 约定见 [CONTRIBUTING.md](CONTRIBUTING.md)，安全问题见 [SECURITY.md](SECURITY.md)。[MIT License](LICENSE)。
