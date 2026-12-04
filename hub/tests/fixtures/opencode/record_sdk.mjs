// Drive OpenCode through its official SDK (`@opencode/sdk`) and record every event its
// subscription delivers. Spike for `opencode-is-a-fourth-runner` (OCFR-10). Run by
// `record_sdk.py`, which installs the SDK beside a copy of this file, builds the throwaway
// home, and passes everything through the environment:
//
//   AW_SDK_WS      the workspace directory the session works in
//   AW_SDK_DB      the SDK's database file (inside the throwaway home)
//   AW_SDK_OUT     where to write the raw recording (JSON lines)
//   AW_SDK_PROMPT  the prompt text
//   AW_SDK_MODEL   "<providerID>/<modelID>"
//
// Each line written is {"dir": "send"|"recv"|"poll"|"note", "t": <seconds since the host was
// created>, ...}: "recv" lines carry the SDK-delivered event exactly as the iterator yielded
// it, "send" lines the SDK calls this driver made. Every permission request is answered
// `once`, as the ACP recording's printing scenario did. While a shell the session started is
// running, the driver also pulls `shell.output` every 5 s ("poll" lines), to see whether output
// can be read while it is produced even when no event says so.

import { OpenCode } from "@opencode/sdk"
import fs from "node:fs"

const env = process.env
const out = fs.openSync(env.AW_SDK_OUT, "w")
const t0 = performance.now()
const t = () => Math.round(performance.now() - t0) / 1000
const write = (entry) => fs.writeSync(out, JSON.stringify({ t: t(), ...entry }) + "\n")

const [providerID, modelID] = env.AW_SDK_MODEL.split("/")
const opencode = await OpenCode.create({
  database: { path: env.AW_SDK_DB },
  log: { level: "warn", emit: (e) => console.error("[opencode]", e.message) },
})
write({ dir: "note", note: "host created" })

const abort = new AbortController()
let sessionID = null
let finished = null
const done = new Promise((resolve) => (finished = resolve))

const polls = new Map()
const poll = (shellID) => {
  let cursor = 0
  const tick = async () => {
    const input = { id: shellID, location: { directory: env.AW_SDK_WS }, cursor }
    try {
      const got = await opencode.shell.output(input)
      write({ dir: "poll", input, data: got.data })
      cursor = got.data.cursor ?? cursor
    } catch (e) {
      write({ dir: "poll", input, error: String(e) })
    }
  }
  polls.set(shellID, setInterval(tick, 5000))
}

const reader = (async () => {
  try {
    for await (const event of opencode.events.subscribe({ signal: abort.signal })) {
      write({ dir: "recv", event })
      const data = event.data || {}
      if (event.type === "shell.created" && data.info && !polls.has(data.info.id)) poll(data.info.id)
      if (event.type === "shell.exited" && polls.has(data.id)) clearInterval(polls.get(data.id))
      if (event.type === "permission.asked" && data.sessionID === sessionID) {
        write({ dir: "send", call: "permission.reply", input: { requestID: data.id, decision: "once" } })
        opencode.permission
          .reply({ sessionID, requestID: data.id, decision: "once" })
          .catch((e) => write({ dir: "note", note: `reply failed: ${e}` }))
      }
      if (
        sessionID &&
        data.sessionID === sessionID &&
        (event.type === "session.idle" ||
          event.type === "session.execution.succeeded" ||
          event.type === "session.execution.failed" ||
          event.type === "session.execution.interrupted")
      ) {
        finished(event.type)
      }
    }
  } catch (e) {
    if (!abort.signal.aborted) write({ dir: "note", note: `subscription ended: ${e}` })
  }
})()

const createInput = {
  location: { directory: env.AW_SDK_WS },
  model: { providerID, id: modelID },
}
write({ dir: "send", call: "sessions.create", input: createInput })
const session = await opencode.sessions.create(createInput)
sessionID = session.id
write({ dir: "note", note: "session created", session })

const promptInput = { sessionID, text: env.AW_SDK_PROMPT }
write({ dir: "send", call: "sessions.prompt", input: promptInput })
const admitted = await opencode.sessions.prompt(promptInput)
write({ dir: "note", note: "prompt admitted", result: admitted ?? null })

const timeout = new Promise((resolve) => setTimeout(() => resolve("timeout"), 1_200_000))
const ending = await Promise.race([done, timeout])
write({ dir: "note", note: `ended: ${ending}` })
// Let trailing events (usage, status) arrive before closing.
await new Promise((resolve) => setTimeout(resolve, 3000))
abort.abort()
await opencode.close()
await reader
fs.closeSync(out)
process.exit(0)
