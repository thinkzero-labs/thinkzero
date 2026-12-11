# tz telemetry worker

Takes the opt-in usage counts `tz` sends to `https://t.thinkzero.ai/v1/events` and writes them to Workers Analytics Engine.

Not part of the Python package. `MANIFEST.in` prunes this folder and the release checks fail if it lands in the sdist.

## What it keeps

One data point per event, only when the event has exactly these fields and each passes its check:

| Field | Check | Stored as |
|---|---|---|
| `id` | 32 hex chars | index 1 |
| `v` | a version like `2.1.1` | blob 1 |
| `cmd` | a lowercase verb | blob 2 |
| `err` | an error class name, or empty | blob 3 |
| `exit` | 0 to 255 | double 1 |
| `hour` | a whole hour, last 30 days | double 2 |
| `n` | how many equal events, 1 to 100000 | double 3 |

Anything else is dropped. A batch holds at most 200 events and 64 KB. The IP and headers are never read or stored, and request logs are off in `wrangler.toml`.

## Deploy

Needs Node 18 or newer and the `thinkzero.ai` zone on the same Cloudflare account. If the deploy says Analytics Engine is not set up, turn it on once in the dashboard under Workers & Pages, Analytics Engine, then deploy again.

```sh
cd telemetry-worker
npx wrangler login
npx wrangler deploy
```

`wrangler deploy` makes the `tz_cli_events` dataset on the first write and adds `t.thinkzero.ai` as a custom domain.

Check it:

```sh
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://t.thinkzero.ai/v1/events -H 'content-type: application/json' --data '{"events":[]}'
```

It prints `204`.

## Read

Use the Analytics Engine SQL API with an account API token that has Account Analytics Read. Runs per verb in the last week:

```sql
SELECT blob2 AS cmd, SUM(_sample_interval * double3) AS runs
FROM tz_cli_events
WHERE timestamp > NOW() - INTERVAL '7' DAY
GROUP BY cmd
ORDER BY runs DESC
```

Installs: `COUNT(DISTINCT index1)`. Failures: add `WHERE double1 != 0` and group by `blob3`.
