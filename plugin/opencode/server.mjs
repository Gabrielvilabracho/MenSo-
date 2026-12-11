import { spawn } from "node:child_process"
import { fileURLToPath } from "node:url"

const root = new URL("../../", import.meta.url)
const python = fileURLToPath(new URL(".venv/bin/python", root))
const bridge = fileURLToPath(new URL("bridge.py", import.meta.url))
const inboxEvent = "session.inbox.enqueued"
const sessionIDPattern = /^ses_[0-9a-f]{12}[0-9A-Za-z]{14}(?![\s\S])/
const inboxIDPattern = /^msg_[0-9a-f]{12}[0-9A-Za-z]{14}(?![\s\S])/

function runBridge(mode, payload, signal) {
  return new Promise(resolve => {
    const wantsReceipt = mode === "close"
    const child = spawn(python, ["-I", "-B", bridge, mode], {
      cwd: fileURLToPath(root),
      signal,
      stdio: ["pipe", wantsReceipt ? "pipe" : "ignore", "ignore"],
    })
    let output = ""
    child.stdout?.setEncoding("utf8").on("data", chunk => {
      if (output.length <= 1024) output = (output + chunk).slice(0, 1025)
    })
    child.once("error", () => resolve({ code: 1 }))
    child.once("close", code => resolve({ code, output }))
    child.stdin.on("error", () => resolve({ code: 1 }))
    child.stdin.end(JSON.stringify(payload))
  })
}

async function ownsSession(ctx, sessionID) {
  const { location } = ctx
  try {
    const session = await ctx.session.get({ sessionID })
    return session?.id === sessionID && session.projectID === location.project.id &&
      session.location?.directory === location.directory && session.location?.workspaceID === location.workspaceID
  } catch {
    return false
  }
}

function closeReceipt(output, sessionID) {
  try {
    const receipt = JSON.parse(output)
    if (receipt.session_id === sessionID &&
        typeof receipt.ended_at === "string" && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/.test(receipt.ended_at)) {
      return receipt.ended_at
    }
  } catch {
    // A malformed receipt never confirms a close.
  }
}

export default {
  id: "menso-opencode-capture",
  async setup(ctx) {
    const location = ctx.location
    // Authorize exact runtime roots, not arbitrary descendants of a project.
    if (!location?.directory || !location.project?.id ||
        (location.project.id !== "global" && location.project.directory !== location.directory)) return

    const abort = new AbortController()
    const { signal } = abort
    const directory = location.directory
    const closeCommand = await ctx.command.transform(editor => editor.add({
      name: "menso-close",
      description: "Explicitly close this MenSo session without changing its summary.",
      async execute({ sessionID, prompt }) {
        if (typeof prompt?.text !== "string" || prompt.text.trim() ||
            prompt.files?.length || prompt.agents?.length || prompt.skills?.length) {
          throw new Error("/menso-close takes no arguments or attachments.")
        }
        if (signal.aborted || typeof sessionID !== "string" || !sessionIDPattern.test(sessionID) ||
            !await ownsSession(ctx, sessionID) || signal.aborted) {
          throw new Error("The session is not available for this MenSo project.")
        }
        const { code, output } = await runBridge("close", { directory, sessionID }, signal)
        if (code === 2) throw new Error("MenSo session closure is not authorized for this project.")
        if (code === 3) throw new Error("The session is not available for this MenSo project.")
        const endedAt = code === 0 && closeReceipt(output, sessionID)
        if (!endedAt) throw new Error("MenSo could not confirm the session closure.")
        const message = `MenSo session closed at ${endedAt} UTC.`
        try {
          await ctx.session.synthetic({ sessionID, text: message, description: message, resume: false })
        } catch {
          // SQLite has already committed; notice delivery cannot turn this into a failed close.
          console.warn(`${message} OpenCode could not post the confirmation notice.`)
        }
      },
    }))
    const cleanup = async () => {
      abort.abort()
      await closeCommand.dispose()
    }
    const { code: setupCode } = await runBridge("check", { directory }, signal)
    if (setupCode !== 0) {
      if (setupCode !== 2) console.warn("MenSo: OpenCode prompt capture setup failed.")
      return cleanup
    }

    void (async () => {
      try {
        for await (const event of ctx.event.subscribe({ types: [inboxEvent], signal })) {
          if (signal.aborted) break
          const data = event?.data
          const text = data?.item?.payload?.text
          if (event?.type !== inboxEvent || data?.item?.type !== "user" ||
              typeof data.sessionID !== "string" || !sessionIDPattern.test(data.sessionID) ||
              typeof data.inboxID !== "string" || !inboxIDPattern.test(data.inboxID) ||
              typeof text !== "string" || !text.trim()) continue
          if (event.location && event.location.directory !== directory) continue

          if (!await ownsSession(ctx, data.sessionID) || signal.aborted) continue

          const { code } = await runBridge("record", {
            directory, sessionID: data.sessionID, inboxID: data.inboxID, text,
          }, signal)
          if (!signal.aborted && code !== 0 && code !== 2) {
            console.warn("MenSo: OpenCode prompt capture failed.")
          }
        }
      } catch {
        if (!signal.aborted) console.warn("MenSo: OpenCode prompt subscription ended with an error.")
      }
    })()
    return cleanup
  },
}
