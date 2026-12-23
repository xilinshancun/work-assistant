# 群聊记录

在 Paseo 的日期工作区打开「群聊记录」，就能按话题查找当天的群聊和本人私聊。访客问答没有 agent 标签页，点开一行就能读到提问、引用、答复和送达状态。本人深度任务还会在同一工作区打开 agent 标签页。当天有第一条记录后，监听会在后台自动建立这个工作区，每天一个，访客提问也算。如果 Paseo 当天一直连不上，或者要看以前没有工作区的日期，请在 Paseo 里手动打开对应的日期目录。

## 安装和设置

先按[入站指南](../../../docs/inbound.md)启用每日记录。插件运行在 Paseo 宿主机上。安装前请确认，能连接这台宿主机的所有用户都有权查看这些私聊和群聊。插件从自己的设置读取根目录，无需 Work Assistant 的配置文件或数据库。

1. 在宿主机的 **Settings → Plugins** 打开 **Enable plugins**。在仓库根目录执行以下命令，确认列表中的 `wa-conversations` 状态为 `running`。

   ```sh
   paseo plugin install "$PWD/integrations/paseo-plugin/wa-conversations"
   paseo plugin ls
   ```

2. 从插件菜单打开设置，在「记录根目录」填写宿主机上 `inbound.group_history_dir` 对应的绝对路径，点击「保存」。未设置该项时填 `<state_dir>/inbound-history` 的绝对路径。
3. 以虚构目录 `/srv/wa-history/2026-06-01/index.json` 为例，设置填 `/srv/wa-history`。打开 **2026-06-01 · 群聊记录** 工作区，从工作区新增标签页的菜单选择 **群聊记录**。最近有消息的话题排在前面，话题内最新的提问排在前面。面板可见时每 5 秒刷新一次。
4. 点一条记录查看 Markdown，点「返回当天记录」回到列表。「未答出」表示提问者只收到了处理失败的提示。「结果待确认」表示尚未确认送达，看到答复正文也不能据此重发。

修改插件源码后，在宿主机执行 `paseo plugin reload wa-conversations`。如果面板提示无法读取，先核对当前工作区是不是根目录的直接日期子目录，再检查当天的 `index.json`。插件只打开索引中列出的同目录 Markdown 文件，拒绝链接和越界路径。旧日期可以按入站指南重建后手动打开。

## 单独打开文件

Paseo 0.15.1 可从 **Files** 打开多个 Markdown 标签页。此版本的插件只能在面板内显示所选记录。Paseo 0.19 及以上版本可用 `workspaceLayout.open` 实现逐条打开文件标签页，本插件尚未使用该接口。

## 离线检查

Paseo 安装插件时从 TypeScript 源码构建。在插件目录准备好开发依赖后，用 Node.js 22.12 及以上版本运行 `npm run typecheck` 和 `npm test`。测试命令先构建本地测试包，再用临时目录验证读取范围、文件更新和话题顺序。运行这些检查无需启动 Paseo 或接入飞书。
