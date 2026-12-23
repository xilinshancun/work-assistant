const assert = require("node:assert/strict")
const { test } = require("node:test")
const fs = require("node:fs/promises")
const os = require("node:os")
const path = require("node:path")
const contribute = require("../dist/index.server.js").default
const { topics } = require("../dist/client/topics.js")

async function fixture(t) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), "wa-conversations-"))
  t.after(() => fs.rm(root, { recursive: true, force: true }))
  const folder = path.join(root, "2026-06-01")
  await fs.mkdir(folder)
  const row = {
    id: "inbound_" + "a".repeat(32), file: "记录.md", time: "09:15:00",
    title: "合成问题", place: "示例组 · 话题", topic_key: "b".repeat(64),
    asker_class: "群成员", status: "已回复", deep_task: null, escalation: null,
  }
  const index = path.join(folder, "index.json")
  const file = path.join(folder, row.file)
  await fs.writeFile(index, JSON.stringify([row]))
  await fs.writeFile(file, "## 提问\n\n合成问题")
  let configured = root
  let changed
  const rpc = {}
  const cleanup = contribute({
    registerSettings(definition) {
      assert.equal(definition.scope, "host")
      return {
        read: async () => ({ status: "ready", values: { root: configured } }),
        subscribe(callback) { changed = callback; return () => {} },
      }
    },
    handle(contract, handler) {
      rpc[contract.name] = async input => contract.output.parse(await handler(contract.input.parse(input)))
    },
  })
  t.after(cleanup)
  return {
    root, folder, row, index, file,
    list: (workspaceCwd = folder) => rpc["conversations.list"]({ workspaceCwd }),
    read: (id = row.id) => rpc["conversations.read"]({ id }),
    setRoot(value) { configured = value; changed() },
  }
}

test("only listed IDs can open Markdown, and a settings change revokes them", async t => {
  const f = await fixture(t)
  await assert.rejects(f.read())
  assert.deepEqual(await f.list(), [f.row])
  assert.equal(await f.read(), "## 提问\n\n合成问题")
  await assert.rejects(f.read("inbound_" + "c".repeat(32)))
  f.setRoot("")
  await assert.rejects(f.read())
  await assert.rejects(f.list())
})

test("the day must be an actual date directly below the configured root", async t => {
  const f = await fixture(t)
  for (const suffix of ["2026-02-31", "2026-6-1", "nested/2026-06-01", "other"]) {
    const folder = path.join(f.root, suffix)
    await fs.mkdir(folder, { recursive: true })
    await fs.copyFile(f.index, path.join(folder, "index.json"))
    await assert.rejects(f.list(folder))
  }
  await assert.rejects(f.list(f.root))
  const alias = path.join(f.root, "2026-06-02")
  await fs.symlink(f.folder, alias)
  await assert.rejects(f.list(alias))
})

test("reject traversal, absolute paths, non-Markdown and duplicate IDs", async t => {
  const f = await fixture(t)
  for (const file of ["../outside.md", "/outside.md", "tasks/note.md", "a\\b.md", "index.json"]) {
    await fs.writeFile(f.index, JSON.stringify([{ ...f.row, file }]))
    await assert.rejects(f.list())
  }
  await fs.writeFile(f.index, JSON.stringify([f.row, f.row]))
  await assert.rejects(f.list())
})

test("reject linked index and Markdown files, even after listing", async t => {
  const f = await fixture(t)
  await f.list()
  const other = path.join(f.root, "other.md")
  await fs.rename(f.file, other)
  await fs.symlink(other, f.file)
  await assert.rejects(f.read())
  await fs.unlink(f.file)
  await fs.link(other, f.file)
  await assert.rejects(f.read())
  const index = path.join(f.root, "other.json")
  await fs.rename(f.index, index)
  await fs.symlink(index, f.index)
  await assert.rejects(f.list())
})

test("refresh checks index membership again and sees atomic replacements", async t => {
  const f = await fixture(t)
  await f.list()
  await fs.writeFile(f.file + ".new", "## 回复")
  await fs.rename(f.file + ".new", f.file)
  assert.equal(await f.read(), "## 回复")
  await fs.writeFile(f.index, "[]")
  await assert.rejects(f.read())
  assert.deepEqual(await f.list(), [])
})

test("topic order follows newest message and each topic is newest first", () => {
  const rows = [
    { time: "09:00:00", topic_key: "a" },
    { time: "09:05:00", topic_key: "b" },
    { time: "10:00:00", topic_key: "a" },
  ]
  assert.deepEqual(topics(rows), [[rows[2], rows[0]], [rows[1]]])
})

test("every ledger status is accepted and unknown ones are rejected", async t => {
  const f = await fixture(t)
  for (const status of ["处理中", "已回复", "未答出", "结果待确认", "未完成"]) {
    await fs.writeFile(f.index, JSON.stringify([{ ...f.row, status }]))
    assert.equal((await f.list())[0].status, status)
  }
  await fs.writeFile(f.index, JSON.stringify([{ ...f.row, status: "其他" }]))
  await assert.rejects(f.list())
})
