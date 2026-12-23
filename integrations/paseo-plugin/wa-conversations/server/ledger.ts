import { constants } from "node:fs"
import { lstat, open, realpath } from "node:fs/promises"
import path from "node:path"
import { list, type Row } from "../shared/contracts"

function check(value: unknown): asserts value {
  if (!value) throw new Error("无法读取该工作区的群聊记录")
}

async function dayFolder(root: string, cwd: string) {
  check(path.isAbsolute(root) && path.isAbsolute(cwd))
  const day = path.basename(cwd)
  check(/^\d{4}-\d{2}-\d{2}$/.test(day))
  const date = new Date(day + "T00:00:00Z")
  check(Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === day)
  const base = await realpath(root)
  // macOS can spell the same trusted root /var/... or /private/var/...
  check(cwd === path.join(root, day) || cwd === path.join(base, day))
  const folder = path.join(base, day)
  check((await lstat(cwd)).isDirectory() && await realpath(cwd) === folder)
  return folder
}

async function fileText(folder: string, name: string, limit: number) {
  check(path.basename(name) === name)
  const file = path.join(folder, name)
  const before = await lstat(file)
  check(before.isFile() && before.nlink === 1 && before.size <= limit)
  const handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK)
  try {
    const after = await handle.stat()
    check(after.isFile() && after.ino === before.ino && after.dev === before.dev)
    check(after.nlink === 1 && after.size <= limit && await realpath(file) === file)
    return await handle.readFile("utf8")
  } finally {
    await handle.close()
  }
}

async function index(folder: string): Promise<Row[]> {
  const rows = list.output.parse(JSON.parse(await fileText(folder, "index.json", 8 * 1024 * 1024)))
  check(new Set(rows.map(row => row.id)).size === rows.length)
  return rows
}

export class Ledger {
  // Separate panels can stay open for different days. Only IDs returned by
  // list are eligible, and a fresh index must still name the same file.
  private listed = new Map<string, { folder: string, file: string }>()

  constructor(private root: () => Promise<string>) {}

  async list(workspaceCwd: string) {
    const folder = await dayFolder(await this.root(), workspaceCwd)
    const rows = await index(folder)
    for (const row of rows) {
      const previous = this.listed.get(row.id)
      check(!previous || previous.folder === folder)
    }
    for (const [id, entry] of this.listed) {
      if (entry.folder === folder) this.listed.delete(id)
    }
    for (const row of rows) this.listed.set(row.id, { folder, file: row.file })
    return rows
  }

  async read(id: string) {
    const entry = this.listed.get(id)
    check(entry)
    const folder = await dayFolder(await this.root(), entry.folder)
    const row = (await index(folder)).find(item => item.id === id)
    check(row && row.file === entry.file)
    return fileText(folder, row.file, 256 * 1024)
  }

  clear() {
    this.listed.clear()
  }
}
