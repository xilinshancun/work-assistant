import type { PluginClientContext } from "@getpaseo/plugin/client"
import { Panel } from "./client/panel"
import { Settings } from "./client/settings"

export default function contribute(client: PluginClientContext) {
  const panel = client.addWorkspacePanel({
    id: "conversations", title: "群聊记录", icon: "MessagesSquare",
    locations: ["workspace"], Component: Panel,
  })
  const settings = client.addSettingsScreen({
    id: "ledger", title: "群聊记录", icon: "Folder", Component: Settings,
  })
  return () => {
    panel()
    settings()
  }
}
