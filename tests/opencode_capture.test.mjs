import assert from "node:assert/strict"
import { execFileSync } from "node:child_process"
import { mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync, existsSync, symlinkSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { setImmediate } from "node:timers/promises"
import { test } from "node:test"
import plugin from "../plugin/opencode/server.mjs"

const session = n => `ses_${"a".repeat(12)}${String(n).padStart(14, "0")}`
const inbox = n => `msg_${"b".repeat(12)}${String(n).padStart(14, "0")}`
const prompt = (sessionID, inboxID, text) => ({
  type: "session.inbox.enqueued",
  data: { sessionID, inboxID, item: { type: "user", payload: { text, files: [{ path: "not-captured" }] } } },
})

test("local capture is opt-in, scoped, text-only and deduplicated", async () => {
  const root = realpathSync(mkdtempSync(join(tmpdir(), "menso-opencode-test-")))
  const previousHome = process.env.HOME
  process.env.HOME = root
  const project = join(root, "project")
  const other = join(root, "other")
  const configDir = join(root, ".config/menso")
  const config = join(configDir, "opencode-capture.json")
  const db = join(root, "capture.sqlite3")
  const injected = join(root, "injected.sqlite3")
  for (const dir of [project, other, configDir]) mkdirSync(dir, { recursive: true })
  const included = prompt(session(1), inbox(1), "  Fictional first message\n")
  included.data.item.payload.database = injected
  const foreign = { ...prompt(session(3), inbox(3), "foreign"), location: { directory: project } }
  const notUser = prompt(session(1), inbox(4), "synthetic")
  notUser.data.item.type = "synthetic"
  const subscriptions = []
  const lookups = []
  const diagnostics = []
  const warn = console.warn
  const authorize = database => writeFileSync(config, JSON.stringify({
    [project]: { database, project: "fixture" },
  }), { mode: 0o600 })
  const ctx = {
    location: { directory: project, project: { id: "global" } },
    command: { async transform() { return { async dispose() {} } } },
    session: {
      async get({ sessionID }) {
        lookups.push(sessionID)
        if (sessionID === session(5)) throw new Error("do not echo")
        return {
          id: sessionID,
          projectID: "global",
          location: { directory: sessionID === session(3) ? other : project },
        }
      },
    },
    event: {
      async *subscribe({ types, signal }) {
        subscriptions.push(signal)
        assert.deepEqual(types, ["session.inbox.enqueued"])
        try {
          yield included
          yield included
          yield prompt(session(2), inbox(2), "Fictional second message")
          yield foreign
          yield notUser
          yield prompt("bad-session", inbox(5), "invalid")
          yield prompt(session(1) + "\n", inbox(5), "invalid")
          yield prompt(session(1), "bad-inbox", "invalid")
          yield prompt(session(5), inbox(6), "unconfirmed")
          authorize(configDir) // SQLite cannot open a directory as a database.
          yield prompt(session(1), inbox(7), "Fictional failing message")
          rmSync(config)
          yield prompt(session(1), inbox(8), "Fictional revoked message")
          finished = true
          if (!signal.aborted) await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }))
        } finally {
          disposed = true
        }
      },
    },
  }
  let finished = false
  let disposed = false
  let cleanup
  try {
    console.warn = (...args) => diagnostics.push(args)
    await plugin.setup(ctx)
    assert.deepEqual(subscriptions, [])
    assert.equal(existsSync(db), false)
    assert.deepEqual(diagnostics, [])
    writeFileSync(config, "{", { mode: 0o600 })
    await plugin.setup(ctx)
    assert.deepEqual(subscriptions, [])
    assert.equal(existsSync(db), false)
    assert.deepEqual(diagnostics.splice(0), [["MenSo: OpenCode prompt capture setup failed."]])
    rmSync(config)
    const repoConfig = join(project, "opencode-capture.json")
    writeFileSync(repoConfig, JSON.stringify({ [project]: { database: db, project: "fixture" } }), { mode: 0o600 })
    symlinkSync(repoConfig, config)
    await plugin.setup(ctx)
    assert.deepEqual(subscriptions, [])
    assert.equal(existsSync(db), false)
    rmSync(config)
    authorize(db)
    cleanup = await plugin.setup(ctx)
    const deadline = Date.now() + 5000
    while (!finished && Date.now() < deadline) await setImmediate()
    assert.equal(finished, true)
    assert.deepEqual(lookups, [session(1), session(1), session(2), session(3), session(5), session(1), session(1)])
    assert.deepEqual(diagnostics, [["MenSo: OpenCode prompt capture failed."]])
    assert.equal(existsSync(injected), false)
    const rows = execFileSync(".venv/bin/python", ["-c", `
import json, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    print(json.dumps(db.execute("SELECT session_id, message_id, content FROM user_prompts ORDER BY id").fetchall()))
`, db], { encoding: "utf8" })
    assert.deepEqual(JSON.parse(rows), [
      [session(1), inbox(1), "  Fictional first message\n"],
      [session(2), inbox(2), "Fictional second message"],
    ])
    await cleanup()
    await setImmediate()
    assert.equal(subscriptions[0].aborted, true)
    assert.equal(disposed, true)
  } finally {
    console.warn = warn
    await cleanup?.()
    if (previousHome === undefined) delete process.env.HOME
    else process.env.HOME = previousHome
    rmSync(root, { force: true, recursive: true })
  }
})
