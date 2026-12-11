import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { test } from "node:test"
import plugin from "../plugin/opencode/server.mjs"

const session = n => `ses_${"a".repeat(12)}${String(n).padStart(14, "0")}`

test("menso-close is a user command scoped to the invoking session", async t => {
  const home = realpathSync(mkdtempSync(join(tmpdir(), "menso-close-test-")))
  const previous = process.env.HOME
  process.env.HOME = home
  const project = join(home, "project")
  const other = join(home, "other")
  const database = join(home, "fixture.sqlite3")
  const configDir = join(home, ".config/menso")
  const config = join(configDir, "opencode-close.json")
  for (const dir of [project, other, configDir]) mkdirSync(dir, { recursive: true })
  const lookups = []
  const confirmations = []
  let noticeUnavailable = false
  let command
  let disposed = false
  let cleanup
  t.after(async () => {
    await cleanup?.()
    if (previous === undefined) delete process.env.HOME
    else process.env.HOME = previous
    rmSync(home, { force: true, recursive: true })
  })
  cleanup = await plugin.setup({
    location: { directory: project, project: { id: "global" } },
    command: {
      async transform(register) {
        register({ add(definition) { command = definition } })
        return { async dispose() { disposed = true } }
      },
    },
    session: {
      async synthetic(input) {
        if (noticeUnavailable) throw new Error("Synthetic notice failure")
        confirmations.push(input)
      },
      async get({ sessionID }) {
        lookups.push(sessionID)
        if (sessionID === session(4)) throw new Error("not available")
        return {
          id: sessionID, projectID: "global", location: { directory: sessionID === session(3) ? other : project },
        }
      },
    },
    event: { subscribe() { assert.fail("Closing permission must not enable capture") } },
  })
  assert.equal(command?.name, "menso-close")
  const invoke = (id, prompt = { text: "" }) => command.execute({ sessionID: id, prompt })
  await assert.rejects(invoke(session(1)), /not authorized/i)
  assert.equal(existsSync(database), false)
  writeFileSync(config, JSON.stringify({ [project]: { database, project: "fixture" } }), { mode: 0o600 })
  execFileSync(".venv/bin/python", ["-B", "-c", `
import sys
from menso import MemoryStore, SessionContext
for sid, summary in zip(sys.argv[2:], ("First handoff", "Second handoff")):
    MemoryStore(sys.argv[1], SessionContext("fixture", sid)).mem_session_summary(summary)
`, database, session(1), session(2)])
  const before = readFileSync(database)
  await assert.rejects(invoke(session(1), { text: session(2) }), /takes no arguments/i)
  await assert.rejects(invoke(session(1), { text: "", files: [{}] }), /takes no arguments/i)
  await assert.rejects(invoke(session(3)), /not available/i)
  await assert.rejects(invoke(session(4)), /not available/i)
  await assert.rejects(invoke(session(5)), /not available/i)
  assert.deepEqual(readFileSync(database), before)
  assert.deepEqual(confirmations, [])
  assert.deepEqual(lookups, [session(1), session(3), session(4), session(5)])
  await invoke(session(1))
  const closed = readFileSync(database)
  await invoke(session(1))
  assert.deepEqual(readFileSync(database), closed)
  const readRows = () => JSON.parse(execFileSync(".venv/bin/python", ["-B", "-c", `
import json, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    print(json.dumps(db.execute("SELECT id, summary, ended_at FROM sessions ORDER BY id").fetchall()))
`, database], { encoding: "utf8" }))
  const [first, second] = readRows()
  assert.deepEqual(first.slice(0, 2), [session(1), "First handoff"])
  assert.ok(first[2])
  const message = `MenSo session closed at ${first[2]} UTC.`
  assert.deepEqual(confirmations, Array(2).fill({
    sessionID: session(1), text: message, description: message, resume: false,
  }))
  assert.deepEqual(second, [session(2), "Second handoff", null])
  noticeUnavailable = true
  const warn = t.mock.method(console, "warn", () => {})
  await invoke(session(2))
  const [stillFirst, nowClosed] = readRows()
  assert.deepEqual(stillFirst, first)
  assert.deepEqual(nowClosed.slice(0, 2), second.slice(0, 2))
  assert.ok(nowClosed[2])
  const warning = `MenSo session closed at ${nowClosed[2]} UTC. OpenCode could not post the confirmation notice.`
  assert.deepEqual(warn.mock.calls.map(call => call.arguments), [[warning]])
  const bothClosed = readFileSync(database)
  await invoke(session(2))
  assert.deepEqual(warn.mock.calls.map(call => call.arguments), [[warning], [warning]])
  assert.deepEqual(readFileSync(database), bothClosed)
  await cleanup()
  cleanup = undefined
  assert.equal(disposed, true)
  assert.deepEqual(readFileSync(database), bothClosed)
})
