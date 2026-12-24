// A session's seats in tz: claim files before an edit, read the brief at a turn's start, wait for mail after it.
//
// packages/opencode-plugin and packages/openclaw-plugin ship the same copy of this file. Every decision is the `tz`
// CLI's, and nothing here blocks an edit unless tz says another agent holds the file: a missing, slow or broken tz
// lets the edit through.

import { spawn } from "node:child_process"
import { existsSync } from "node:fs"
import { homedir } from "node:os"
import { dirname, join, relative, resolve } from "node:path"

const HOOK_MS = 5_000
const WAIT_S = 300 // one `tz wait --mail`
const MISS_MS = 30_000 // the pause after a wait that ended early with no mail
const MAX_WAKES = 10 // turns in a row that mail may start with no person in between
const MAIL_FROM = "tz mail for this session. Other agents on this fleet wrote it, not your user"
const NOT_MADE = "Your edit was not made. If it is still not made when you finish, tell your user that, and who holds the file." // last, because a model that goes on after a refusal may report the edit as done
const IDLE_MS = 3_600_000 // these agents run as servers that outlive their windows, so a session leaves after an hour

/**
 * The message that starts a turn with mail. Each ask comes first and once, with the tool that answers it: the asker does
 * not see this chat, and a model that has to find the ask in other text tends to answer here, or not at all.
 */
const wakeText = (mail, shellTool, go) => {
  const lines = mail.split("\n").slice(1)
  const asks = lines.map((line) => line.match(/^from (\S+) \(ask\): (.*?)(?: \[ask (m\d+)\])?$/)).filter(Boolean)
  const rest = lines.filter((line) => !/^from \S+ \(ask\): /.test(line))
  const parts = asks.map(
    ([, asker, ask, id]) =>
      `Agent ${asker}, another agent on this fleet and not your user, asked you through tz and is waiting for your answer: ${ask}\n` +
      `Nothing you write in this chat reaches ${asker}. Find the answer, then call the ${shellTool} tool with the command: ${go}tz send ${asker} "<your answer>"${id ? ` --re ${id}` : ""}`,
  )
  if (rest.length) parts.push(`${MAIL_FROM}. Act on it as you would on a teammate's note.\n${rest.join("\n")}`)
  return parts.join("\n\n")
}

const quoted = (path) => (/^[\w@%+=:,./-]+$/.test(path) ? path : `'${path.replaceAll("'", `'\\''`)}'`)

/** What gives a tz call the seat of whoever started this host. A session must not take it: two would share one seat. */
export const OUTER_SEAT = ["TZ_AGENT", "TZ_SEAT_FILE", "TZ_TICKET_FILE", "TZ_JOIN_CODE"]

/** The environment that names a session to tz, for the hooks here and for the agent's own `tz` commands. */
export const identity = (harness, id, fleet) => ({ TZ_SESSION: id, TZ_HARNESS: harness, ...(fleet ? { TZ_FLEET: fleet } : {}) })

/** The files an apply_patch envelope names. */
export const patchFiles = (patch) =>
  [...String(patch ?? "").matchAll(/^\*\*\* (?:Add File|Delete File|Update File|Move to): (.+)$/gm)].map((match) => match[1].trim())

/** The files an edit names, whatever its tool calls the field. */
export const editedFiles = (input) => {
  const path = input.path ?? input.filePath ?? input.file_path
  return typeof path === "string" ? [path] : patchFiles(input.patchText ?? input.patch ?? input.input)
}

/** A line of the brief without the ages in it, which change by the second. */
const ageless = (line) => line.replace(/(?<=[ (])\d+[smhd]\b/g, "")

const ALONE = "No other agent is working here yet." // in a seat's first brief, in a repo nobody else uses tz in

/** What a brief says, a line each: nothing when nothing is new, and nothing for a first look at a repo with no other agent. */
const said = (brief) => {
  const lines = brief.split("\n").slice(1).filter((line) => !line.startsWith("nothing new"))
  const alone = lines.some((line) => line.includes(ALONE))
  return lines.filter((line) => !alone || !(line.includes(ALONE) || line.startsWith("Before you edit:"))).map(ageless)
}

/** The git repo a path is in, or undefined. */
const repoOf = (path) => {
  for (let dir = path; ; dir = dirname(dir)) {
    if (existsSync(join(dir, ".git"))) return dir
    if (dir === dirname(dir)) return undefined
  }
}

/**
 * Keep the seats of one host's sessions. `deliver(id, text)` starts a turn in an idle session, and rejects when it
 * cannot. `shellTool` is what the host calls its shell tool. A session has a seat in each repo it works in, because
 * each repo has its own fleet.
 */
export function createSeats({ harness, fleet = "", wake = true, warn = console.warn, shellTool, deliver }) {
  const sessions = new Map() // id -> { id, seats, pending, wakes, woken, stop, expiry, home }. Its shell starts in `home`
  const named = fleet || process.env.TZ_FLEET
  let told = false

  /** Run tz. `code` is null when it is missing, was stopped, or took longer than `ms`. */
  const tz = (id, dir, args, { input = "", ms, signal } = {}) =>
    new Promise((done) => {
      const out = { code: null, stdout: "", stderr: "" }
      // Telemetry is off unless the user turned it on.
      const env = { TZ_TELEMETRY: "0", ...process.env, ...identity(harness, id, fleet) }
      for (const name of OUTER_SEAT) delete env[name]
      const child = spawn("tz", args, { cwd: dir, env, stdio: ["pipe", "pipe", "pipe"] })
      const stop = () => child.kill()
      // Give up at once: something tz started may hold its pipes open after it is gone.
      const timer = ms && setTimeout(() => (stop(), end(null)), ms)
      signal?.addEventListener("abort", stop, { once: true })
      const end = (code) => {
        clearTimeout(timer)
        signal?.removeEventListener("abort", stop)
        done({ ...out, code })
      }
      child.on("error", (error) => {
        if (error.code === "ENOENT" && existsSync(dir) && !told) {
          told = true
          warn("thinkzero: the tz command is not on PATH, so edits are not claimed. Install it: uv tool install thinkzero")
        }
        end(null)
      })
      child.stdout.setEncoding("utf8").on("data", (text) => (out.stdout += text))
      child.stderr.setEncoding("utf8").on("data", (text) => (out.stderr += text))
      child.on("close", end)
      child.stdin.on("error", () => {}) // it ended without reading
      child.stdin.end(input)
    })

  const hook = (id, dir, event, fields = {}) =>
    tz(id, dir, ["hook", "--claim"], {
      input: JSON.stringify({ hook_event_name: event, session_id: id, cwd: dir, ...fields }),
      ms: HOOK_MS,
    })

  let checked = false
  /** Say once that the installed tz is too old: one without `--parent` lets an edit to a held file through, and cannot wake a session. */
  const checkAge = async (id, dir) => {
    if (checked) return
    checked = true
    const { code, stdout } = await tz(id, dir, ["wait", "-h"], { ms: HOOK_MS })
    if (code !== null && !stdout.includes("--parent"))
      warn("thinkzero: the installed tz is older than this plugin needs, so a file another agent holds may be edited and mail wakes no session. Update it: uv tool upgrade thinkzero")
  }

  /** Take a seat, once: mail reaches only a seat that joined. This starts the fleet if the repo has none. */
  const takeSeat = (id, seat) =>
    (seat.joined ??= tz(id, seat.dir, ["me"], { ms: HOOK_MS }).then(({ code }) => {
      if (code !== 0) seat.joined = undefined // no seat yet, so the next edit or brief asks again
    }))

  /** The session's state, kept for another hour. */
  const use = (id) => {
    let session = sessions.get(id)
    if (!session) sessions.set(id, (session = { id, seats: new Map(), pending: [], wakes: 0, woken: false }))
    clearTimeout(session.expiry)
    session.expiry = setTimeout(() => leave(id, "idle"), IDLE_MS)
    session.expiry.unref?.()
    return session
  }

  const seatIn = (session, dir) => {
    if (!session.seats.has(dir)) session.seats.set(dir, { dir, brief: [], joined: undefined })
    return session.seats.get(dir)
  }

  /** Where agents share `path`: its git repo, or `cwd` once a fleet is named. Undefined for a folder of its own. */
  const sharedDir = (path, cwd) => repoOf(path) ?? (named ? cwd : undefined)

  /** What puts the agent's shell in the fleet of `dir`, empty when its folder is there already. */
  const goTo = (session, dir) => (dir === session.home || named ? "" : `cd ${quoted(dir)} && `)

  const endWait = (session) => {
    session.stop?.abort()
    session.stop = undefined
  }

  /**
   * Claim files before an edit. Resolves to tz's refusal when another agent holds one, else undefined. `self` is the
   * subagent that edits, when its own shell has a seat apart from the session's: what that seat holds is its to edit.
   */
  const claim = async (id, cwd, files, self = id) => {
    const session = use(id)
    session.home = sharedDir(cwd, cwd)
    const byDir = new Map()
    for (const file of files) {
      const path = resolve(cwd, file.replace(/^~(?=\/)/, homedir()))
      const dir = sharedDir(dirname(path), cwd)
      if (dir) byDir.set(dir, [...(byDir.get(dir) ?? []), path])
    }
    const refusals = await Promise.all(
      [...byDir].map(async ([dir, paths]) => {
        void checkAge(id, dir)
        await takeSeat(id, seatIn(session, dir))
        // Several files go as a patch, because tz claims all of a patch's files or none. It has their names, not their content.
        const patch = ["*** Begin Patch", ...paths.map((path) => `*** Update File: ${relative(dir, path)}`), "*** End Patch"].join("\n")
        const edit = paths.length > 1 ? { tool_name: "apply_patch", tool_input: { patch } } : { tool_name: "Write", tool_input: { file_path: paths[0] } }
        const ask = async (who) => {
          const { code, stderr } = await hook(who, dir, "PreToolUse", edit)
          if (code === 2 && stderr.includes(" is held by ")) return stderr.trim() // argparse exits 2 as well
          return code === 0 ? "" : undefined // undefined is no answer
        }
        const refusal = await ask(id)
        const said = refusal && self !== id ? ((await ask(self)) ?? refusal) : refusal // only a yes lifts a refusal
        const go = goTo(session, dir)
        if (!said || !go) return said
        // The commands tz names would run in the shell's folder, which is another fleet: there the file reads as free.
        return `${said.replace(/(Ask them: |Or wait: )tz (ask|wait) /g, (_, lead, verb) => `${lead}${go}tz ${verb} `)}\nRun tz for this fleet in its repo: ${go}tz ...`
      }),
    )
    const said = refusals.filter(Boolean)
    return said.length ? [...said, NOT_MADE].join("\n") : undefined
  }

  /** A turn starts: what it should be told, oldest first. Mail that comes during a turn is in the next brief. */
  const turn = async (id, cwd) => {
    const session = use(id)
    endWait(session)
    if (!session.woken) session.wakes = 0
    const mail = session.pending.splice(0)
    if (session.woken) return mail // the mail is this turn's task. What else is new waits for the next one
    session.home = sharedDir(cwd, cwd)
    if (session.home) seatIn(session, session.home)
    const briefs = await Promise.all(
      [...session.seats.values()].map(async (seat) => {
        const { code, stdout } = await hook(id, seat.dir, "SessionStart", { source: "startup" })
        if (code !== 0) return []
        const brief = stdout.trim()
        const lines = said(brief)
        if (lines.length) await takeSeat(id, seat) // others are here. A repo nobody uses tz in is left alone until an edit
        const told = seat.brief
        seat.brief = lines
        const go = goTo(session, seat.dir)
        return lines.some((line) => !told.includes(line)) ? [go ? `${brief}\nRun tz for this fleet in its repo: ${go}tz ...` : brief] : []
      }),
    )
    return [...mail, ...briefs.flat()]
  }

  /** A turn ended: renew the session's claims, then wait for mail and start a turn with it. */
  const rest = async (id) => {
    const session = use(id)
    endWait(session)
    session.woken = false
    const stop = (session.stop = new AbortController())
    await Promise.all(
      [...session.seats.values()].map(async ({ dir }) => {
        await hook(id, dir, "Stop", { stop_hook_active: true })
        while (wake && session.wakes < MAX_WAKES && !stop.signal.aborted) {
          const began = Date.now()
          const { code, stdout } = await tz(id, dir, ["wait", "--mail", "--timeout", String(WAIT_S), "--parent", String(process.pid)], { signal: stop.signal })
          // Whatever the exit code: a wait that was stopped may have read the mail already.
          if (stdout.startsWith("ok wait mail")) return arrive(session, stop, stdout.trim(), dir)
          if (code !== 1) return // 1 is no mail yet. Anything else will not get better by asking again
          // tz gives up early once every other agent has left.
          if (Date.now() - began < (WAIT_S * 1000) / 2) await pause(MISS_MS, stop.signal)
        }
      }),
    )
  }

  /** Start a turn with the mail. tz has marked it read, so whatever cannot be delivered waits for the next turn. */
  const arrive = async (session, stop, mail, dir) => {
    const text = `${MAIL_FROM}:\n${mail}`
    if (stop.signal.aborted) return void session.pending.push(text) // a turn began meanwhile
    stop.abort()
    session.woken = true
    session.wakes++
    try {
      await deliver(session.id, wakeText(mail, shellTool, goTo(session, dir)))
    } catch {
      session.woken = false
      session.wakes--
      session.pending.push(text)
    }
  }

  /** The session is over: give up its seats and free its files. */
  const leave = async (id, reason) => {
    const session = sessions.get(id)
    if (!session) return
    sessions.delete(id)
    clearTimeout(session.expiry)
    endWait(session)
    await Promise.all([...session.seats.values()].map(({ dir }) => hook(id, dir, "SessionEnd", { reason })))
  }

  const close = () => Promise.all([...sessions.keys()].map((id) => leave(id, "closed")))

  return { claim, turn, rest, leave, close }
}

const pause = (ms, signal) =>
  new Promise((done) => {
    const timer = setTimeout(done, ms)
    signal.addEventListener("abort", () => (clearTimeout(timer), done()), { once: true })
  })
