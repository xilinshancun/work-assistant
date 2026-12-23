import { defineRpc, defineSettings } from "@getpaseo/plugin"
import { z } from "zod"

export const preferences = defineSettings({
  id: "ledger",
  scope: "host",
  version: 1,
  schema: z.object({ root: z.string().trim().default("") }),
})

const id = z.string().regex(/^inbound_[a-f0-9]{32}$/)
export const rowSchema = z.object({
  id,
  file: z.string().regex(/^[^./\\\x00-\x1f][^/\\\x00-\x1f]*\.md$/u),
  time: z.string().regex(/^\d\d:\d\d:\d\d$/),
  place: z.string(),
  topic_key: z.string().regex(/^[a-f0-9]{64}$/),
  asker_class: z.enum(["本人", "群成员", "机器人"]),
  status: z.enum(["处理中", "已回复", "未答出", "结果待确认", "未完成"]),
  title: z.string(),
  deep_task: z.object({ id: z.string(), title: z.string() }).nullable(),
  escalation: z.string().nullable(),
})

export type Row = z.infer<typeof rowSchema>

export const list = defineRpc({
  name: "conversations.list",
  input: z.object({ workspaceCwd: z.string() }).strict(),
  output: z.array(rowSchema),
})

export const read = defineRpc({
  name: "conversations.read",
  input: z.object({ id }).strict(),
  output: z.string(),
})
