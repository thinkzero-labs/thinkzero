# Telemetry

tz sends anonymous usage counts once a day. We use them to learn how many installs run tz, which agent tools drive it, and whether people keep using it. Nothing in them says who you are.

## Turn off

Any one of these turns it off:

```sh
export TZ_TELEMETRY=0     # or false, no, off
export DO_NOT_TRACK=1
tz telemetry off          # saved for this install. tz telemetry on turns it back on
```

`tz telemetry off` also deletes the install ID and the counts not yet sent. The env vars win over `tz telemetry on`.

A build with no project key records and sends nothing. `tz telemetry status` says so.

## How it works

1. Each tz command adds one to its verb in a small file in tz's state folder. This takes well under a millisecond and never touches the network.
2. The first command after midnight UTC hands the finished day to a separate process and goes on at once. That process sends one event and exits. It waits at most 5 seconds and prints nothing.
3. If the send fails, the day waits for one more try on the next day. A newer day replaces it.

So an install sends at most one event a day. No command waits on the network, prints anything about it, or changes its exit code. CI runs send too, with `ci` set to true.

The state folder is `$TZ_HOME/.telemetry` when `TZ_HOME` or `TZ_FLEET_HOME` is set, else `~/.local/state/thinkzero/telemetry`.

## What is sent

One event a day to PostHog at `https://us.i.posthog.com`:

```json
{
  "event": "tz_daily",
  "distinct_id": "2404e2165e8e42e5aa8de22fe20e1b42",
  "timestamp": "2026-12-19T12:00:00Z",
  "properties": {
    "day": "2026-12-19",
    "tz_version": "2.4.0",
    "python": "3.12",
    "os": "darwin",
    "arch": "arm64",
    "ci": false,
    "harness": "claude-code",
    "harnesses": ["claude-code"],
    "calls": 4,
    "verbs": {"claim": 3, "send": 1},
    "agents": "2-3",
    "fleets": "1",
    "wake": true,
    "mcp": false,
    "$process_person_profile": false,
    "$geoip_disable": true
  }
}
```

| Field | What it is |
|---|---|
| `distinct_id` | A random ID made once per install. It is not made from you, your machine or your repo |
| `day` | The UTC day the counts are for |
| `tz_version`, `python`, `os`, `arch` | Versions and platform |
| `ci` | True if any call that day ran with `CI` or `GITHUB_ACTIONS` set |
| `harness`, `harnesses` | Which agent tool ran tz most that day, and all it saw: `claude-code`, `codex`, `pi`, `cursor` or `none`. Read from whether known env vars are set, never their values |
| `calls`, `verbs` | How many times each tz verb ran. Never its arguments |
| `agents`, `fleets` | How many different `TZ_AGENT` names and fleets ran that day, as a range: `0`, `1`, `2-3`, `4-9` or `10+`. The names stay on your machine as one-way hashes and are never sent |
| `wake`, `mcp` | Whether wake or the MCP server ran that day |

The last two fields tell PostHog not to build a person profile or look up a location.

## Never sent

Agent, fleet or repo names. File paths, keys, facts or message text. Hostnames or usernames. Error text. Env var values.

PostHog sees the IP address the request comes from, like any web request. The event tells it not to look up a location from it.

## See it

`tz telemetry status` prints whether it is on and why, today's count, and the event as it would be sent.
