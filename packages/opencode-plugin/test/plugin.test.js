// The plugin against a real tz and a real fleet: tests/integrations/test_js_plugins.py runs this in a scratch home
// with this checkout's tz on PATH. Only OpenCode's side of the plugin API is stood in for here.
import assert from "node:assert/strict"
import { execFileSync, spawnSync } from "node:child_process"
import { existsSync, mkdtempSync, realpathSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import plugin from "../index.js"

const PARENTS = { child: "one" }

async function opencode(t, { options = {}, git = true, session = {} } = {}) {
  const directory = realpathSync(mkdtempSync(join(tmpdir(), "tzo")))
  if (git) execFileSync("git", ["init", "-q", directory])
  const hooks = {}
  const sent = []
  const skills = []
  const queue = []
  let wakeReader = () => {}
  const events = {
    [Symbol.asyncIterator]: () => ({
      next: async () => {
        while (!queue.length) await new Promise((done) => (wakeReader = done))
        return { value: queue.shift(), done: false }
      },
      return: async () => ({ done: true }),
    }),
  }
  const on = (domain) => async (name, callback) => void (hooks[`${domain}.${name}`] = callback)
  const close = await plugin.setup({
    location: { directory },
    options,
    session: {
      get: async ({ sessionID }) => ({ parentID: PARENTS[sessionID] }),
      synthetic: async (input) => void sent.push(input),
      hook: on("session"),
      ...session,
    },
    tool: { hook: on("tool") },
    shell: { hook: on("shell") },
    skill: { transform: async (edit) => edit({ add: (skill) => skills.push(skill) }) },
    event: { subscribe: () => events },
  })
  const edit = (sessionID, tool, input) => hooks["tool.execute.before"]({ sessionID, tool, input })
  const step = async (sessionID, first = true) => {
    const messages = []
    await hooks["session.experimental.step"]({ sessionID, first, messages })
    return messages.map((message) => message.text).join("\n")
  }
  const idle = (sessionID) => hooks["session.experimental.idle"]({ sessionID, background: [] })
  const emit = (type, sessionID) => {
    queue.push({ type, data: { sessionID } })
    wakeReader()
  }
  const tz = (session, ...args) =>
    execFileSync("tz", args, { cwd: directory, encoding: "utf8", env: { ...process.env, TZ_SESSION: session, TZ_HARNESS: "codex" } })
  const seat = (session) => tz(session, "me").match(/seat\/(\S+)/)[1]
  t.after(async () => {
    await close()
    spawnSync("tz", ["stop"], { cwd: directory }) // some of these repos never had a daemon
  })
  return { edit, step, idle, emit, tz, seat, sent, skills, hooks, close }
}

const until = async (check) => {
  for (const end = Date.now() + 15_000; Date.now() < end; await new Promise((done) => setTimeout(done, 100))) if (await check()) return
  assert.fail("it did not happen in 15 s")
}

test("a file another session holds is refused by name, until that session is deleted", async (t) => {
  const { edit, emit, seat, tz } = await opencode(t)
  await edit("one", "write", { path: "a.py", content: "x" })
  await edit("one", "edit", { path: "a.py" }) // its own file
  await edit("child", "edit", { path: "a.py" }) // its subagent
  await assert.rejects(edit("two", "write", { path: "a.py" }), new RegExp(`a.py is held by ${seat("one")}\\. Nothing was written[^]*\nYour edit was not made\\. If it is still not made when you finish, tell your user that`))
  await edit("two", "read", { path: "a.py" })
  await assert.rejects(edit("two", "patch", { patchText: "*** Begin Patch\n*** Add File: b.py\n+x\n*** Update File: a.py\n@@\n-x\n+y\n*** End Patch" }), /a.py is held/)
  await edit("three", "write", { path: "b.py" }) // the refused patch claimed nothing
  tz("child", "claim", "c.py") // a subagent's shell has a seat of its own
  await edit("child", "write", { path: "c.py" })
  await assert.rejects(edit("three", "write", { path: "c.py" }), /c.py is held/)
  emit("session.deleted", "one")
  await until(() => edit("two", "write", { path: "a.py" }).then(() => true, () => false))
})

test("a check that gives no answer does not lift a refusal, and a failed join is tried again", async (t) => {
  const bin = mkdtempSync(join(tmpdir(), "tzf"))
  const joins = join(bin, "joined-once")
  // Holds a.py against the session, breaks for its subagent, and fails the first join.
  writeFileSync(
    join(bin, "tz"),
    `#!/bin/sh
case "$1" in
me) [ -e "${joins}" ] && touch "${joins}-twice"; [ -e "${joins}" ] || { touch "${joins}"; exit 1; } ;;
hook) cat > /dev/null; [ "$TZ_SESSION" = child ] && exit 1; echo "tz: a.py is held by bob." >&2; exit 2 ;;
esac
`,
    { mode: 0o755 },
  )
  const { edit } = await opencode(t)
  const path = process.env.PATH
  process.env.PATH = `${bin}:${path}`
  t.after(() => (process.env.PATH = path))
  await assert.rejects(edit("child", "write", { path: "a.py" }), /a.py is held by bob/)
  await assert.rejects(edit("child", "write", { path: "a.py" }), /a.py is held by bob/)
  assert.ok(existsSync(`${joins}-twice`))
})

test("mail starts a turn in an idle session, and a session's own turn stops the wait", async (t) => {
  const { edit, idle, step, tz, seat, sent } = await opencode(t)
  await edit("one", "write", { path: "a.py" })
  await idle("one")
  tz("two", "ask", seat("one"), "is a.py free?")
  await until(() => sent.length)
  assert.equal(sent[0].sessionID, "one")
  assert.match(sent[0].text, /^Agent (\S+), .* not your user, .* is a\.py free\?\n.* the shell tool with the command: tz send \1 "<your answer>" --re m\d+$/)
  assert.equal(await step("one"), "") // the mail is that turn's task
  await idle("one")
  await step("one")
  tz("two", "ask", seat("one"), "and b.py?")
  await new Promise((done) => setTimeout(done, 1500))
  assert.equal(sent.length, 1)
})

test("a turn starts with the brief when it has news, once, and not in a subagent", async (t) => {
  const { edit, step, tz } = await opencode(t)
  assert.equal(await step("one"), "")
  await edit("one", "write", { path: "a.py" })
  tz("two", "me", "plan=rewrite b.py")
  tz("two", "claim", "b.py")
  assert.match(await step("one"), /b\.py/)
  await new Promise((done) => setTimeout(done, 1500)) // the ages in the brief have changed
  assert.equal(await step("one"), "")
  assert.equal(await step("one", false), "")
  assert.equal(await step("child"), "")
})

test("an edit is claimed whatever its tool calls the file, and when OpenCode cannot say whose session it is", async (t) => {
  const { edit } = await opencode(t, { session: { get: undefined } })
  await edit("one", "write", { path: "a.py" })
  for (const input of [{ filePath: "a.py" }, { file_path: "a.py" }]) await assert.rejects(edit("two", "multiedit", input), /a.py is held/)
  await assert.rejects(edit("two", "apply_patch", { patch: "*** Update File: a.py" }), /a.py is held/)
})

test("two sessions do not share the seat of the shell that started OpenCode", async (t) => {
  process.env.TZ_AGENT = "outer"
  t.after(() => delete process.env.TZ_AGENT)
  const { edit } = await opencode(t)
  await edit("one", "write", { path: "a.py" })
  await assert.rejects(edit("two", "write", { path: "a.py" }), /a.py is held/)
})

test("a tz that is too old is named once, and its usage error refuses nothing", async (t) => {
  const warn = t.mock.method(console, "warn", () => {})
  const { edit } = await opencode(t)
  const bin = mkdtempSync(join(tmpdir(), "tzb"))
  writeFileSync(join(bin, "tz"), '#!/bin/sh\n[ "$2" = -h ] && echo "usage: tz wait [--mail]" && exit\necho "usage: tz hook" >&2\nexit 2\n', { mode: 0o755 })
  const { PATH } = process.env
  process.env.PATH = `${bin}:${PATH}`
  t.after(() => (process.env.PATH = PATH))
  await edit("one", "write", { path: "a.py" })
  await edit("two", "write", { path: "a.py" })
  await until(() => warn.mock.callCount())
  assert.equal(warn.mock.callCount(), 1)
  assert.match(warn.mock.calls[0].arguments[0], /the installed tz is older than this plugin needs/)
})

test("a folder outside git is left alone, and closing the plugin frees its files", async (t) => {
  const alone = await opencode(t, { git: false })
  await alone.edit("one", "write", { path: "a.py" })
  await alone.edit("two", "write", { path: "a.py" })
  const { edit, close, tz } = await opencode(t)
  await edit("one", "write", { path: "a.py" })
  await close()
  assert.match(tz("two", "claim", "a.py"), /ok claim/)
})

test("a session's shell does not answer to the agent that started OpenCode", async (t) => {
  const { hooks, skills } = await opencode(t, { options: { fleet: "shared" } })
  const env = { TZ_SESSION: "outer", CLAUDE_CODE_SESSION_ID: "outer", PATH: "/bin" }
  await hooks["shell.create.before"]({ env })
  assert.deepEqual({ ...env, PATH: undefined }, {
    TZ_SESSION: undefined, CLAUDE_CODE_SESSION_ID: undefined, CURSOR_CONVERSATION_ID: undefined, HERMES_SESSION_ID: undefined,
    TZ_AGENT: undefined, TZ_SEAT_FILE: undefined, TZ_TICKET_FILE: undefined, TZ_JOIN_CODE: undefined,
    TZ_HARNESS: "opencode", TZ_FLEET: "shared", PATH: undefined,
  })
  assert.equal(skills[0].id, "tz")
  assert.ok(skills[0].description && skills[0].content.includes("# tz"))
})
