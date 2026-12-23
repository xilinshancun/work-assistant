import { useState } from "react"
import { Text, View } from "react-native"
import { type PluginSurfaceProps, useSettings } from "@getpaseo/plugin/client"
import { SettingsAction, SettingsCard, SettingsInput, SettingsSection } from "@getpaseo/plugin/client/ui"
import { preferences } from "../shared/contracts"

export function Settings({ theme: { colors } }: PluginSurfaceProps) {
  const state = useSettings(preferences)
  const [draft, edit] = useState<string>()
  if (state.status !== "ready") {
    return <Text style={{ color: colors.foreground }}>
      {state.status === "loading" ? "正在读取设置…" : "无法读取设置，请重新加载插件。"}
    </Text>
  }
  const root = (draft ?? state.values.root).trim()
  const invalid = !root.startsWith("/")
  return (
    <View style={{ padding: 16 }}>
      <SettingsSection title="群聊记录">
        <SettingsCard>
          <SettingsInput key={state.revision} label="记录根目录" initialValue={state.values.root}
            hint="填写宿主机上 group_history_dir 的绝对路径，省略日期子目录。"
            onChangeText={edit} error={draft !== undefined && invalid ? "请输入绝对路径" : null} />
          <SettingsAction label="应用到此宿主机" actionLabel="保存" error={state.saveError}
            disabled={invalid || state.saving || root === state.values.root}
            onPress={() => void state.save({ root }, state.revision)} />
        </SettingsCard>
      </SettingsSection>
    </View>
  )
}
