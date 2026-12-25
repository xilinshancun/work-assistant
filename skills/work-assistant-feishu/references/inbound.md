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

设置 `group_ack_policy=card` 后，助理在群里立即回复“正在思考”卡片。默认用 `group_final_delivery=patch` 将已核验的卡片原地更新为答案，选 `new_message` 则另发引用回复。话题内的回复和表情跟随原消息，回读答复和每次卡片更新时核对话题。

助理从引用内容和新答复中移除配置的签名。访客提示词要求直接作答，省略来源、项目名、路径、工具和权限。访客卡片默认无备注，可用 `guest_card_note` 添加不含链接的说明。

验收时分别记录监听就绪、收到事件、实际答复方式和最终答复回读结果。收到澄清消息只能确认澄清流程。验收调查结果还要核对问题、依据和结论。
