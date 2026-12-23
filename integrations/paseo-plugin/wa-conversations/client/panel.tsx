import { useEffect, useState } from "react"
import { AppState, Pressable, Text, View } from "react-native"
import { type PluginWorkspacePanelProps, useRpc, useWorkspace } from "@getpaseo/plugin/client"
import { Markdown, ScrollView } from "@getpaseo/plugin/client/ui"
import { list, read, type Row } from "../shared/contracts"
import { topics } from "./topics"

export function Panel(props: PluginWorkspacePanelProps) {
  const cwd = useWorkspace(props.workspaceId, workspace => workspace.directory)
  return <Day key={cwd} cwd={cwd} {...props} />
}

function Day({ cwd, theme: { colors }, layout }: PluginWorkspacePanelProps & { cwd: string | null }) {
  const fetchList = useRpc(list)
  const fetchText = useRpc(read)
  const [visible, setVisible] = useState(false)
  const [active, setActive] = useState(AppState?.currentState !== "background")
  const [rows, setRows] = useState<Row[]>()
  const [selected, select] = useState<string>()
  const [markdown, show] = useState<string>()
  const [error, setError] = useState(false)

  useEffect(() => {
    const subscription = AppState?.addEventListener("change", state => setActive(state === "active"))
    return () => subscription?.remove()
  }, [])

  useEffect(() => {
    if (!visible || !active || !cwd) return
    let stopped = false
    let pending = false
    async function refresh(workspaceCwd: string) {
      if (pending) return
      pending = true
      try {
        const next = await fetchList({ workspaceCwd })
        if (stopped) return
        setRows(next)
        const text = selected && next.some(row => row.id === selected)
          ? await fetchText({ id: selected }) : undefined
        if (!stopped) {
          if (selected && text === undefined) select(undefined)
          show(text)
          setError(false)
        }
      } catch {
        if (!stopped) {
          setRows(undefined)
          show(undefined)
          setError(true)
        }
      } finally {
        pending = false
      }
    }
    void refresh(cwd)
    const timer = setInterval(() => void refresh(cwd), 5000)
    return () => {
      stopped = true
      clearInterval(timer)
    }
  }, [visible, active, cwd, selected, fetchList, fetchText])

  const padding = layout.compact ? 12 : 20
  const muted = { color: colors.foregroundMuted, fontSize: 13 }
  return (
    <View style={{ flex: 1, backgroundColor: colors.surface0 }}
      onLayout={({ nativeEvent: { layout } }) => setVisible(layout.width > 0 && layout.height > 0)}>
      <ScrollView key={selected ?? "list"} contentContainerStyle={{ padding, gap: 16 }}>
        {selected && <Pressable accessibilityRole="button" onPress={() => select(undefined)}>
          <Text style={{ color: colors.accent, paddingVertical: 8 }}>‹ 返回当天记录</Text>
        </Pressable>}
        {error ? <Text style={{ color: colors.statusWarning }}>
          无法读取记录。请检查插件设置中的根目录，并打开其下含有 index.json 的日期工作区。
        </Text> : selected ? (
          markdown === undefined ? <Text style={muted}>正在打开记录…</Text> : <Markdown>{markdown}</Markdown>
        ) : !rows ? <Text style={muted}>正在读取当天记录…</Text> :
          !rows.length ? <Text style={muted}>当天还没有问答。</Text> :
          topics(rows).map(group => (
            <View key={group[0].topic_key} style={{ gap: 6 }}>
              {group.length > 1 && <Text style={muted}>同一话题 · {group.length} 条</Text>}
              {group.map(row => (
                <Pressable key={row.id} accessibilityRole="button"
                  onPress={() => { show(undefined); select(row.id) }}
                  style={({ pressed }) => ({ padding: 12, gap: 6, borderRadius: 8,
                    backgroundColor: pressed ? colors.surface2 : colors.surface1 })}>
                  <Text style={{ color: colors.foreground, fontSize: 16, fontWeight: "600" }}>{row.title}</Text>
                  <Text style={muted}>{row.time} · {row.place} · {row.asker_class}</Text>
                  <Text style={{ color: row.status === "已回复" ? colors.statusSuccess :
                    row.status === "处理中" ? colors.accent : colors.statusWarning }}>
                    {row.status}{row.escalation && " · " + row.escalation}
                  </Text>
                </Pressable>
              ))}
            </View>
          ))}
      </ScrollView>
    </View>
  )
}
