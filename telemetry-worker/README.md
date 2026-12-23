# tz telemetry worker

Takes the usage counts `tz` sends to `https://t.thinkzero.ai` and writes them to Workers Analytics Engine:

- `POST /v1/daily`: one rollup per install per UTC day, from tz 2.5 on (`src/tz/telemetry.py`, `payload`). Dataset `tz_daily`.
- `POST /v1/events`: the opt-in per-hour counts of tz 2.4 and before. Dataset `tz_cli_events`.

Not part of the Python package. `MANIFEST.in` prunes this folder and the release checks fail if it lands in the sdist.

## What it keeps

### /v1/daily

A day is kept only when it has exactly the fields in `docs/TELEMETRY.md` and each has its shape: a 32-hex `id`, a `day` in the last 30 days, fixed labels for `os`, `arch`, `harness` and the size buckets, at most 128 verbs, and `calls` equal to their sum. Otherwise the reply is 422 and nothing is written. A kept day writes one `day` point and one `verb` point per verb, all indexed by the install ID:

| Point | blobs | doubles |
|---|---|---|
| day | `day`, day, tz_version, python, os, arch, harness, harnesses (comma list), agents, fleets, country | calls, ci, wake, mcp |
| verb | `verb`, day, tz_version, verb, harness, os, country | runs, ci |

`country` is the two-letter code Cloudflare gives the request (`request.cf.country`), or `XX`. The IP is never read or stored.

`tz_version` ends in `+src`, `+local`, `+g<sha>` or `+direct` when the copy did not come from PyPI, so our own builds, scratch fleets and Harbor containers are easy to leave out.

`tests/face/test_telemetry.py` runs this file under Node to check that what tz sends is kept and that a changed field is dropped.

### /v1/events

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

Anything else is dropped. A batch holds at most 200 events and 64 KB. The IP is never read or stored, the only header read is `content-length`, and request logs are off in `wrangler.toml`.

## Deploy

Needs Node 18 or newer and the `thinkzero.ai` zone on the same Cloudflare account. If the deploy says Analytics Engine is not set up, turn it on once in the dashboard under Workers & Pages, Analytics Engine, then deploy again.

```sh
cd telemetry-worker
npx wrangler login
npx wrangler deploy
```

`wrangler deploy` makes each dataset on its first write and keeps `t.thinkzero.ai` as the custom domain.

Check it:

```sh
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://t.thinkzero.ai/v1/events -H 'content-type: application/json' --data '{"events":[]}'
```

It prints `204`. `/v1/daily` with `{}` prints `422`.

## Read

Use the Analytics Engine SQL API with an account API token that has Account Analytics Read. Installs a day, from tz 2.5 on:

```sql
SELECT blob2 AS day, blob11 AS country, COUNT(DISTINCT index1) AS installs, SUM(_sample_interval * double1) AS calls
FROM tz_daily
WHERE blob1 = 'day' AND double2 = 0 AND position('+' IN blob3) = 0
  AND timestamp > NOW() - INTERVAL '30' DAY
GROUP BY day, country
ORDER BY day, installs DESC
```

That leaves out CI and every copy not installed from PyPI.

Runs per verb in the last week: `SELECT blob4 AS verb, SUM(_sample_interval * double1) AS runs FROM tz_daily WHERE blob1 = 'verb' AND timestamp > NOW() - INTERVAL '7' DAY GROUP BY verb ORDER BY runs DESC`. Leave CI out with `AND double2 = 0` on either.

The older opt-in counts, runs per verb in the last week:

```sql
SELECT blob2 AS cmd, SUM(_sample_interval * double3) AS runs
FROM tz_cli_events
WHERE timestamp > NOW() - INTERVAL '7' DAY
GROUP BY cmd
ORDER BY runs DESC
```

Installs: `COUNT(DISTINCT index1)`. Failures: add `WHERE double1 != 0` and group by `blob3`.
