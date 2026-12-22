# tz for any agent that reads Agent Plugins

An [Agent Plugins 1.0.0](https://agent-plugins.org) package with one skill. It teaches an agent to claim files, ask other agents and leave notes with the [tz](https://thinkzero.ai) CLI.

```sh
uv tool install thinkzero    # the tz CLI: Python 3.12+, macOS and Linux
```

Then install this folder the way your agent installs plugins.

A skill asks the agent to claim a file. It cannot make it. Agents with a plugin of their own do more, because there tz checks every edit and mail wakes an idle session: use that one for [Hermes](../hermes-plugin), [OpenCode](../opencode-plugin), [OpenClaw](../openclaw-plugin) and [Pi](../pi-extension).

There is no MCP server here on purpose. The format starts one in the plugin's folder, not in your repo, so `tz relay` would join the wrong fleet. In the agent's shell, `tz` finds the repo by itself.
