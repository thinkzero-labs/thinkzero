// tz for OpenCode: claim a file before each edit, show the brief when it changes, wake an idle session on mail.
import { readFileSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { createSeats, editedFiles, identity, OUTER_SEAT } from "./tz.js"

const EDIT_TOOLS = new Set(["write", "edit", "patch", "multiedit", "apply_patch"])
// Ids of an agent whose shell started OpenCode's server. A session's own shell must not answer to them: OpenCode puts
// OPENCODE_SESSION_ID there, and tz reads it.
const OUTER_IDS = ["TZ_SESSION", "CLAUDE_CODE_SESSION_ID", "CURSOR_CONVERSATION_ID", "HERMES_SESSION_ID", ...OUTER_SEAT]
const SKILL = fileURLToPath(new URL("skills/tz/SKILL.md", import.meta.url))

async function setup(ctx) {
  const cwd = ctx.location.directory
  const fleet = String(ctx.options?.fleet ?? "").trim()
  const seats = createSeats({
    harness: "opencode",
    shellTool: "shell",
    fleet,
    wake: ctx.options?.wake !== false,
    deliver: (sessionID, text) => ctx.session.synthetic({ sessionID, text, description: "tz mail" }),
  })

  const roots = new Map() // session id -> the session a person talks to. A subagent has an id of its own
  const rootOf = async (id) => {
    if (!roots.has(id)) {
      let parent
      try {
        parent = (await ctx.session.get({ sessionID: id })).parentID
      } catch {} // unknown: it is a session of its own
      roots.set(id, parent && parent !== id ? await rootOf(parent) : id)
    }
    return roots.get(id)
  }

  await ctx.tool.hook("execute.before", async ({ tool, input, sessionID }) => {
    if (!EDIT_TOOLS.has(tool) || typeof input !== "object" || input === null) return
    const claim = async () => seats.claim(await rootOf(sessionID), cwd, editedFiles(input), sessionID)
    const refusal = await claim().catch((error) => console.warn(`thinkzero: the edit was not claimed: ${error}`))
    if (refusal) throw new Error(refusal) // a throw is how a hook refuses, so nothing else here may
  })

  await ctx.session.hook("experimental.step", async ({ first, sessionID, messages }) => {
    if (!first || (await rootOf(sessionID)) !== sessionID) return
    for (const text of await seats.turn(sessionID, cwd)) messages.push({ text, description: "tz" })
  })

  await ctx.session.hook("experimental.idle", async ({ sessionID }) => {
    if ((await rootOf(sessionID)) === sessionID) void seats.rest(sessionID)
  })

  await ctx.shell.hook("create.before", ({ env }) => {
    const { TZ_SESSION, ...ours } = identity("opencode", "", fleet)
    for (const name of OUTER_IDS) env[name] = undefined
    Object.assign(env, ours)
  })

  await ctx.skill.transform((skills) => {
    const [, head, content] = readFileSync(SKILL, "utf8").match(/^---\n([\s\S]*?)\n---\n([\s\S]*)$/)
    skills.add({ id: "tz", name: "tz", description: head.match(/^description: *(.*)$/m)[1], path: SKILL, content })
  })

  const ended = new AbortController()
  void (async () => {
    for await (const { type, data } of ctx.event.subscribe({ types: ["session.deleted", "session.archived"], signal: ended.signal })) {
      if (type === "server.connected") continue
      roots.delete(data.sessionID)
      await seats.leave(data.sessionID, type.slice(8))
    }
  })().catch(() => {}) // the stream closes with the server

  return async () => {
    ended.abort()
    await seats.close()
  }
}

export default { id: "thinkzero", setup }
