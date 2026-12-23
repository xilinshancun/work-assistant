import type { PluginServerContext } from "@getpaseo/plugin/server"
import { Ledger } from "./server/ledger"
import { list, read, preferences } from "./shared/contracts"

export default function contribute(server: PluginServerContext) {
  const settings = server.registerSettings(preferences)
  const ledger = new Ledger(async () => {
    const current = await settings.read()
    if (current.status !== "ready" || !current.values.root) throw new Error("请先设置群聊记录根目录")
    return current.values.root
  })
  const unsubscribe = settings.subscribe(() => ledger.clear())
  server.handle(list, ({ workspaceCwd }) => ledger.list(workspaceCwd))
  server.handle(read, ({ id }) => ledger.read(id))
  return unsubscribe
}
