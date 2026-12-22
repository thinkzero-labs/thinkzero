// tz for OpenClaw: claim a file before each edit, show the brief when it changes, wake an idle session on mail.
import { randomUUID } from "node:crypto"
import { createSeats, editedFiles, identity, OUTER_SEAT } from "./tz.js"

const EDIT_TOOLS = ["write", "edit", "apply_patch"]

function register(api) {
  const fleet = String(api.pluginConfig?.fleet ?? "").trim()
  const { system, agent, config } = api.runtime
  const parents = new Map() // a subagent's session key -> its parent's
  const known = new Map() // session key -> { agentId, workspaceDir, target, runId, news }
  const seatId = (key) => `openclaw-${key}`

  const seats = createSeats({
    harness: "openclaw",
    shellTool: "exec",
    fleet,
    wake: api.pluginConfig?.wake !== false,
    warn: (text) => api.logger.warn(text),
    deliver: async (id, text) => {
      const sessionKey = id.slice(seatId("").length)
      const { agentId, target } = known.get(sessionKey)
      // Internal: the mail and the agent's answer to it stay out of the person's chat, and are in the transcript.
      const receipt = system.enqueueSessionEvent(text, {
        agentId,
        sessionKey,
        expectedTarget: await target,
        presentation: "internal",
        idempotencyKey: randomUUID(),
      })
      const accepted = await receipt.accepted
      if (!accepted.ok) throw new Error(accepted.error)
    },
  })

  const rootOf = (key) => (parents.has(key) ? rootOf(parents.get(key)) : key)

  /** What is known of the session a hook ran for. The tool hook has no folder, so it uses the one the turn began in. */
  const seen = (ctx) => {
    const now = known.get(ctx.sessionKey) ?? {}
    now.agentId = ctx.agentId ?? now.agentId
    now.workspaceDir = ctx.workspaceDir ?? now.workspaceDir ?? agent.resolveAgentWorkspaceDir(config.current(), now.agentId)
    known.set(ctx.sessionKey, now)
    return now
  }

  const over = async (key, reason) => {
    parents.delete(key)
    known.delete(key)
    await seats.leave(seatId(key), reason)
  }

  /** A failed hook must not stop a tool or a turn. */
  const on = (name, callback, options) =>
    api.on(
      name,
      async (event, ctx) => {
        try {
          return await callback(event, ctx)
        } catch (error) {
          api.logger.warn(`thinkzero: ${name}: ${error}`)
        }
      },
      options,
    )

  on(
    "before_tool_call",
    async ({ toolName, params }, ctx) => {
      if (!ctx.sessionKey || !EDIT_TOOLS.includes(toolName)) return
      const refusal = await seats.claim(seatId(rootOf(ctx.sessionKey)), seen(ctx).workspaceDir, editedFiles(params))
      if (refusal) return { block: true, blockReason: refusal }
    },
    { matcher: EDIT_TOOLS },
  )

  on("before_prompt_build", async (_event, ctx) => {
    if (!ctx.sessionKey || parents.has(ctx.sessionKey)) return
    const session = seen(ctx)
    if (!ctx.runId || session.runId !== ctx.runId) {
      session.runId = ctx.runId
      session.news = seats.turn(seatId(ctx.sessionKey), session.workspaceDir)
    }
    const news = await session.news // a retry builds the same run's prompt again
    if (news.length) return { prependContext: news.join("\n\n") }
  })

  on("agent_end", async (_event, ctx) => {
    const key = ctx.sessionKey
    if (!key || parents.has(key)) return
    if (key.includes(":cron:")) return over(key, "finished") // a scheduled run is one turn
    const session = seen(ctx)
    session.target = system.captureSessionEventTarget(session.agentId, key)
    session.target.catch(() => {}) // reported when mail comes and cannot be delivered
    void seats.rest(seatId(key))
  })

  on("subagent_spawned", ({ childSessionKey }, { requesterSessionKey }) => {
    if (requesterSessionKey && requesterSessionKey !== childSessionKey) parents.set(childSessionKey, requesterSessionKey)
  })
  on("subagent_ended", ({ targetSessionKey: key }) => {
    parents.delete(key)
    known.delete(key)
  })

  on("session_end", async ({ reason, sessionKey }, ctx) => {
    const key = sessionKey ?? ctx.sessionKey
    if (key && reason !== "compaction") await over(key, reason ?? "ended")
  })
  on("gateway_stop", () => seats.close())

  on("resolve_exec_env", (_event, ctx) => {
    if (!ctx.sessionKey) return
    const outer = OUTER_SEAT.filter((name) => process.env[name]).map((name) => [name, ""]) // it can set a variable, not drop one
    return { ...Object.fromEntries(outer), ...identity("openclaw", seatId(rootOf(ctx.sessionKey)), fleet) }
  })
}

export default { id: "thinkzero", name: "thinkzero", description: "Keep agents that share a repo in sync", register }
