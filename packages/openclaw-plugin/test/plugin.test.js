// The plugin against a real tz and a real fleet: tests/integrations/test_js_plugins.py runs this in a scratch home with
// this checkout's tz on PATH. Only OpenClaw's side of the plugin API is stood in for here.
import assert from "node:assert/strict"
import { execFileSync, spawnSync } from "node:child_process"
import { mkdtempSync, readFileSync, realpathSync } from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import test from "node:test"
import plugin from "../index.js"

const quoted = (path) => (path.includes(" ") ? `'${path}'` : path)
const folder = () => realpathSync(mkdtempSync(join(tmpdir(), "tzc")))

function openclaw(t) {
  const repo = folder()
  execFileSync("git", ["init", "-q", repo])
  const workspace = folder() // each OpenClaw agent has one of its own, and works on repos outside it
  const hooks = {}
  const sent = []
  const target = Object.freeze({})
  plugin.register({
    pluginConfig: {},
    logger: { warn: (text) => assert.fail(text) },
    runtime: {
      config: { current: () => ({}) },
      agent: { resolveAgentWorkspaceDir: () => workspace },
      system: {
        captureSessionEventTarget: async () => target,
        enqueueSessionEvent: (text, options) => {
          sent.push({ text, ...options })
          return { accepted: Promise.resolve({ ok: true }) }
        },
      },
    },
    on: (name, callback) => void (hooks[name] = callback),
  })
  t.after(async () => {
    await hooks.gateway_stop({}, {})
    spawnSync("tz", ["stop"], { cwd: repo })
  })
  const context = (name) => ({ agentId: "main", sessionKey: `agent:main:${name}` })
  const edit = (name, params) => hooks.before_tool_call({ toolName: "edit", params }, context(name))
  const tz = (session, ...args) =>
    execFileSync("tz", args, { cwd: repo, encoding: "utf8", env: { ...process.env, TZ_HARNESS: "codex", TZ_SESSION: session } })
  const seat = (session) => tz(session, "me").match(/seat\/(\S+)/)[1]
  return { hooks, sent, target, repo, workspace, context, edit, tz, seat }
}

const until = async (check) => {
  for (const end = Date.now() + 15_000; Date.now() < end; await new Promise((done) => setTimeout(done, 100))) if (await check()) return
  assert.fail("it did not happen in 15 s")
}

test("sessions with workspaces of their own meet in the repo they both edit", async (t) => {
  const { hooks, repo, context, edit, tz, seat } = openclaw(t)
  const file = join(repo, "a.py")
  assert.equal(await edit("one", { path: file }), undefined)
  const { block, blockReason } = await edit("two", { file_path: file })
  assert.equal(block, true)
  assert.ok(blockReason.endsWith(`: cd ${quoted(repo)} && tz ...\nYour edit was not made. If it is still not made when you finish, tell your user that, and who holds the file.`))
  assert.ok(blockReason.includes(`Ask them: cd ${quoted(repo)} && tz ask `) && blockReason.includes(`Or wait: cd ${quoted(repo)} && tz wait --scope a.py\n`))
  assert.match(blockReason, new RegExp(`a.py is held by ${seat("openclaw-agent:main:one")}\\. Nothing was written`))
  assert.equal(await hooks.before_tool_call({ toolName: "read", params: { path: file } }, context("two")), undefined)
  assert.equal(await edit("one", { path: join(repo, "tz ask log.md") }), undefined) // only the two commands get the cd, not a name that reads like one
  const named = (await edit("two", { path: join(repo, "tz ask log.md") })).blockReason
  assert.ok(named.startsWith("tz: tz ask log.md is held by ") && named.includes(`Or wait: cd ${quoted(repo)} && tz wait --scope 'tz ask log.md'\n`), named)
  const odd = { path: join(repo, "new\nline", "c.py") }
  assert.equal(await edit("one", odd), undefined)
  assert.equal((await edit("two", odd)).block, true)
  const input = `*** Begin Patch\n*** Add File: ${join(repo, "b.py")}\n+x\n*** Update File: ${file}\n@@\n-x\n+y\n*** End Patch`
  assert.equal((await edit("two", { input })).block, true)
  assert.match(tz("other", "claim", "b.py"), /ok claim/) // the refused patch claimed nothing

  hooks.subagent_spawned({ childSessionKey: "agent:main:sub" }, { requesterSessionKey: "agent:main:one" })
  assert.equal(await edit("sub", { path: file }), undefined)
  assert.deepEqual(hooks.resolve_exec_env && (await hooks.resolve_exec_env({}, context("sub"))), {
    TZ_SESSION: "openclaw-agent:main:one",
    TZ_HARNESS: "openclaw",
  })

  await hooks.session_end({ reason: "compaction" }, context("one"))
  assert.equal((await edit("two", { path: file })).block, true)
  await hooks.session_end({ reason: "reset" }, context("one"))
  assert.equal(await edit("two", { path: file }), undefined)
})

test("a file in the agent's own folder is nobody else's business", async (t) => {
  const { edit } = openclaw(t)
  assert.equal(await edit("one", { path: "notes.md" }), undefined)
  assert.equal(await edit("two", { path: "notes.md" }), undefined)
})

test("mail starts a turn in an idle session, and the next turn has the news", async (t) => {
  const { hooks, sent, target, repo, context, edit, tz, seat } = openclaw(t)
  await edit("one", { path: join(repo, "a.py") })
  await hooks.agent_end({}, context("one"))
  tz("other", "ask", seat("openclaw-agent:main:one"), "is a.py free?")
  await until(() => sent.length)
  assert.match(sent[0].text, /^Agent (\S+), .* not your user, .* is a\.py free\?\n.* the exec tool with the command: cd .+ && tz send \1 "<your answer>" --re m\d+$/)
  assert.ok(sent[0].text.includes(`command: cd ${quoted(repo)} && tz`)) // its shell starts in the workspace, which is another fleet
  assert.equal(sent[0].sessionKey, "agent:main:one")
  assert.equal(sent[0].expectedTarget, target)
  assert.equal(sent[0].presentation, "internal")
  tz("other", "claim", "b.py")
  const run = (runId) => hooks.before_prompt_build({}, { ...context("one"), runId })
  assert.equal(await run("r1"), undefined) // the mail is that turn's task
  await hooks.agent_end({}, context("one"))
  const next = await run("r2")
  assert.match(next.prependContext, /b\.py/)
  assert.ok(next.prependContext.endsWith(`: cd ${quoted(repo)} && tz ...`))
  assert.deepEqual(await run("r2"), next) // a retry of the run gets the same prompt
  assert.equal(await run("r3"), undefined)
})

test("a scheduled run leaves when it ends", async (t) => {
  const { hooks, repo, context, edit, tz } = openclaw(t)
  await edit("cron:nightly", { path: join(repo, "a.py") })
  await hooks.agent_end({}, context("cron:nightly"))
  assert.match(tz("other", "claim", "a.py"), /ok claim/)
})

test("the package lists what it needs", () => {
  const read = (name) => JSON.parse(readFileSync(new URL(`../${name}`, import.meta.url)))
  assert.equal(read("openclaw.plugin.json").id, plugin.id)
  assert.ok(["index.js", "tz.js", "openclaw.plugin.json", "skills"].every((name) => read("package.json").files.includes(name)))
})
