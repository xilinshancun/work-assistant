# 本人私聊与群内 @

先核对可信配置中的应用、本人、允许的群、项目和共享状态目录。确认应用已开通长连接与消息事件，用户已配置本机 Lark CLI 和 Paseo。配置项和示例见[入站指南](https://github.com/xilinshancun/work-assistant/blob/main/docs/inbound.md)。

- **本人**可私聊或在允许的群和话题里 @ 助理，获得快答、澄清或 Paseo 深度分析。助理忽略其他人的私聊。
- **访客问答**默认关闭。确认全群可查看项目答复后再启用 `guest_enabled`。其他成员和机器人即可在群里 @ 助理。Claude Code 在 macOS `sandbox-exec` 沙箱中只读查询指定项目。群聊和各话题分别限制机器人连续提问，防止循环回复。
- 支持**图片消息和富文本中的图片**。群内仍须 @ 助理。若有图片未能读取，答复会提示。

```sh
python3 -m work_assistant.inbound status --config "$WA_CONFIG"
python3 -m work_assistant.inbound inspect "$EVENT_ID" --config "$WA_CONFIG"
```

用户要求启动监听且已完成配置时，运行 `python3 -m work_assistant.inbound run --config "$WA_CONFIG"`。复用同一实例与状态目录。仅在前台监听停止后执行 `inspect`。入站答复不授予对外投递日报的权限。

默认在本人私聊和群里发送进度卡，显示耗时和最近步骤，再原地更新为答案。群内卡片引用原消息并 @ 提问人，话题内提问就在话题内答复。回读时核对提问人和话题。助理不会 @ 机器人。设 `group_mention_back=false` 可关闭自动 @ 提问人。

群内另发引用答复用 `group_final_delivery=new_message`。保留群内主聊天位置用默认的 `group_ack_policy=card`，选 `thread` 会为主聊天中的深度任务开启话题。私聊如需单独的文字回执，设 `p2p_ack_policy=text`。

可引用答案卡继续提问。问题为空、超过 8000 字或消息类型不支持时，助理只向通过接收范围、群内 @ 和频率检查的真人提问者发送修改提示。机器人不会收到提示。长答截断时卡片会注明。

助理从引用内容和新答复中移除配置的签名。访客提示词要求直接作答，省略来源、项目名、路径、工具和权限。访客卡片默认无备注，可用 `guest_card_note` 添加不含链接的说明。

验收时分别记录监听就绪、收到事件、实际答复方式和最终答复回读结果。收到澄清消息只能确认澄清流程。验收调查结果还要核对问题、依据和结论。
