import type { Row } from "../shared/contracts"

// Map insertion order puts the topic with the newest message first.
export function topics(rows: Row[]) {
  const groups = new Map<string, Row[]>()
  for (const row of [...rows].sort((a, b) => b.time.localeCompare(a.time))) {
    const group = groups.get(row.topic_key)
    if (group) group.push(row)
    else groups.set(row.topic_key, [row])
  }
  return Array.from(groups.values())
}
