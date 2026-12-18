# deploy/ - sample collector and viewer stack

A sample, not a product. It is not packaged in the `createx-observe` wheel and
there is no CLI for it. A coding agent (or a person) copies it into a project
and merges it into the project's existing compose file. `AGENTS.md` is the
step-by-step for that.

## Quick start

```bash
./scripts/init-env.sh --viewers phoenix,langfuse
docker compose --profile phoenix --profile langfuse up -d
```

The script copies `.env.example` to `.env` (mode 600), fills every empty secret
with a random value, sets `COLLECTOR_UID/GID`, creates `./data`, and writes the
UI URLs, usernames and passwords to `deploy/.credentials` (mode 600, git-ignored).
It prints only that path, never a password: do not `cat` the file into a log or
transcript. It never changes a value that is already set, so it is safe to run
again; if `.env` already exists, keys that `.env.example` gained since are
appended (with their comments) and empty secrets are filled. `--viewers` sets `COLLECTOR_VIEWER_1..3`; without it those lines
stay as they are. Verified end to end on 2026-12-16.

| | Phoenix | Langfuse | Sentry |
|---|---|---|---|
| Automatic | Admin login, admin bearer token | Org, project, keys, first user, login | Nothing |
| Manual | Nothing | Nothing | Create the SaaS project; copy the DSN key and OTLP endpoint into `.env` |
| UI login | `admin@localhost` / `PHOENIX_ADMIN_PASSWORD` (no forced reset when set) | `LANGFUSE_INIT_USER_EMAIL` / `LANGFUSE_INIT_USER_PASSWORD` | Your Sentry account |
| Ingestion auth | `Authorization: Bearer $PHOENIX_ADMIN_SECRET` (or `PHOENIX_API_KEY`) | `Authorization: Bearer $LANGFUSE_INIT_PROJECT_SECRET_KEY` plus a `langfuse-project-id: $LANGFUSE_INIT_PROJECT_ID` header | DSN public key |

Notes:

- The collector OTLP receiver (ports 4317 and 4318) has no auth. It is bound to
  `127.0.0.1` only. The collector adds each viewer's credential when it exports.
- Initial credentials apply on first start with empty volumes only. Phoenix
  applies `PHOENIX_ADMIN_PASSWORD` only while the admin still has the default
  password. Langfuse reads `LANGFUSE_INIT_*` only on an empty database. To
  change them later, run `docker compose down -v` (this deletes all data).
- If `PHOENIX_ADMIN_PASSWORD` is empty, Phoenix uses `admin` and forces a reset
  at first login.

## What is here

| Path | Purpose |
|---|---|
| `compose.yaml` | OTel Collector (always on) plus optional Phoenix and Langfuse behind compose profiles |
| `collector/base.yaml` | OTLP in (gRPC 4317, HTTP 4318), memory limiter, batch, `debug` + `file` exporters, health check |
| `collector/viewers/{phoenix,langfuse,sentry}.yaml` | One fragment per viewer: its own exporter and its own `traces/<viewer>` pipeline |
| `collector/viewers/none.yaml` | Empty placeholder for an unused slot |
| `.env.example` | Every variable the stack reads |
| `scripts/init-env.sh` | Creates or upgrades `.env`, generates every empty secret, writes `.credentials` |
| `.gitignore` | Ignores `.env`, `.credentials`, `data/` |

## Two independent choices

1. Which viewer services run: compose **profiles** (`phoenix`, `langfuse`).
   Sentry is SaaS, so it has no service, only a collector fragment.
2. Which viewers the collector exports to: `COLLECTOR_VIEWER_1..3` in `.env`.

Any subset is valid, including none. They are separate on purpose: you can
export to Sentry without running anything locally, or run Phoenix while the
collector only writes the local file.

```bash
./scripts/init-env.sh           # creates .env and fills the secrets
docker compose up -d                                   # collector only
docker compose --profile phoenix up -d                 # + Phoenix
docker compose --profile phoenix --profile langfuse up -d
```

## Collector memory and queues

`memory_limiter` is 400 MiB with a 100 MiB spike margin, so it refuses data at
300 MiB. It measures the whole process, so a refusal applies to every pipeline,
including the evidence file (clients get a retryable error; nothing is dropped
by the collector). The sizing keeps a dead viewer from reaching it:

| Setting | Value |
|---|---|
| `batch` | `send_batch_size` 256, `send_batch_max_size` 512 spans |
| Per-viewer `sending_queue` | `sizer: bytes`, 32 MiB, persistent (`file_storage`, `/data/queue`), retry up to 60 s |
| Worst case | 3 viewers x 32 MiB x ~2.5 (in-memory overhead) = 240 MiB + ~50 MiB baseline = ~290 MiB < 300 MiB |

A full queue drops only that viewer's batches (logged); the file exporter and
other viewers keep receiving. With the persistent queue the data waits on disk,
so a restarted collector or viewer gets it later (verified: Phoenix stopped, then
started, delivered the queued span). The queue directory lives in the `./data`
mount and is created by the `COLLECTOR_UID` user.

## How fragment selection works

The collector merges several `--config` files: maps are merged, lists are
replaced. `compose.yaml` passes `base.yaml` plus three slots,
`viewers/${COLLECTOR_VIEWER_N:-none}.yaml`. Because each fragment adds its own
uniquely named exporter and pipeline (`otlphttp/phoenix`, `traces/phoenix`),
fragments never collide, and the same viewer in two slots merges to one copy.
A viewer that is not selected has no exporter at all, so nothing retries
against a service that is not running.

Limits: three slots; unknown names fail at start (the file does not exist).
Adding a fourth viewer means a new fragment and one more slot line.

## Notes

- All published ports are bound to `127.0.0.1`. Host ports can be overridden
  in `.env` (`OTLP_GRPC_PORT` and friends) when they conflict.
- `.env` is git-ignored. Secrets are never written into `compose.yaml` or the
  collector files; the collector reads them as `${env:NAME}`.
- Variables for a viewer you do not use can stay empty. Missing secrets fail
  fast per service, not in compose: `${VAR:?msg}` was tried and cannot be used,
  because compose interpolates every service, including ones whose profile is
  off, so one missing Langfuse secret would break a Phoenix-only start. Instead
  each service refuses to start with an empty secret: Redis, ClickHouse and the
  Langfuse web and worker through a small entrypoint check that names the
  variable; Postgres, Phoenix (`PHOENIX_SECRET`) and RustFS natively. Redis gets
  its password from the environment (config on stdin, `REDISCLI_AUTH` for the
  healthcheck), not on the command line. Run `scripts/init-env.sh` first. Two
  gaps: the collector image has no shell, so an empty viewer credential there
  shows up as 401s in its log; an empty `PHOENIX_ADMIN_PASSWORD` makes Phoenix
  use the default `admin` password (local only).
- The collector image has no shell, so `otel-collector-health` (busybox)
  probes the `health_check` extension on port 13133.
- The collector runs as `COLLECTOR_UID:COLLECTOR_GID` (default 1000) so it can
  write `./data/traces.jsonl`. Set them to `id -u` / `id -g` if yours differ.
- `./data/traces.jsonl` is raw evidence of what left the app; it is rotated at
  50 MB x 3. It contains whatever the capture mode allowed, unencrypted, as does
  the persistent exporter queue in `./data/queue`. Delete or rotate `./data`
  per your retention policy; do not commit it.
- The collector holds a viewer credential. By default that is
  `PHOENIX_ADMIN_SECRET`, the admin bearer token. Outside local use create a
  scoped Phoenix system API key and set `PHOENIX_API_KEY` in `.env`; it takes
  precedence.
- Langfuse authenticates ingestion with the project secret key as a Bearer token
  (not Basic); that is fine here because the UI has its own login.
- Blob store: Langfuse stores event uploads in RustFS (`rustfs/rustfs:1.0.7`,
  S3-compatible, Rust), with a one-shot `curlimages/curl` container creating the
  bucket (SigV4 through curl; the secret is not on its command line). Langfuse media upload and batch export (`LANGFUSE_S3_MEDIA_UPLOAD_*`,
  `LANGFUSE_S3_BATCH_EXPORT_*`) are not configured, so those features are off.
  No RustFS port is published. Upgrading from the MinIO version: the new secret is
  `LANGFUSE_S3_SECRET_KEY` (the old `LANGFUSE_MINIO_PASSWORD` is unused), and the
  bucket starts empty, so `down -v` for a clean Langfuse.
- Collector 0.167 logs a deprecation warning for the `batch` processor. It
  still works; migrating to exporter-level batching is future work.
- Sentry: synthetic data only. The fragment needs the OTLP traces endpoint and
  public key from the Sentry project's client keys.
- Demo credentials: every secret in `.env` is generated by `scripts/init-env.sh` and the
  `LANGFUSE_INIT_*` values (org, project, keys, first user) are demo values.
  Change all of them, and do not reuse them, for anything but local use.

## Blob storage: RustFS vs MinIO

Langfuse needs an S3 bucket for event uploads. We use RustFS. We measured it
against MinIO for this use case (local demo, 5,000 small objects).

Why not MinIO:

- The `minio/minio` image is gone from Docker Hub, and `quay.io/minio/minio`
  needs auth. The upstream repo says "no longer maintained" (last tag
  `RELEASE.2025-10-15T17-29-55Z`).
- The only realistic pin is Chainguard's build, which publishes only `:latest`.
  Pin it by digest, and expect to bump it by hand.
- MinIO is AGPLv3. RustFS is Apache-2.0.

Measured on one host (8 CPU, Docker 29.4). Two runs each, fresh volume per run.
MinIO is `cgr.dev/chainguard/minio@sha256:28f164c0...` (`RELEASE.2026-12-14`).
Load is 5,000 PUTs of ~0.8 KB JSON, then 1,000 GETs, curl SigV4, 8 parallel.
`docker stats` samples were taken about twice a second. The client (one curl
process per request) is a large part of the load, so throughput is indicative.

| Metric | RustFS 1.0.7 run 1 / run 2 | MinIO run 1 / run 2 |
|---|---|---|
| Image, compressed / unpacked | 139 MB / 359 MB | 64 MB / 170 MB |
| Time to healthy | 0.31 s / 0.26 s | 0.54 s / 0.53 s |
| Idle memory (60 s) | 28.5 / 27.7 MiB | 56.5 / 58.5 MiB |
| Idle CPU | 0.08 / 0.06 % | 0.02 / 0.02 % |
| PUT 5,000 objects | 17.3 s (289/s) / 16.8 s (298/s) | 11.8 s (422/s) / 11.9 s (421/s) |
| GET 1,000 objects | 2.13 s (468/s) / 2.13 s (469/s) | 2.35 s (426/s) / 2.12 s (473/s) |
| Peak memory under load | 68.5 / 66.5 MiB | 198.5 / 201.8 MiB |
| CPU under load, mean / peak | 64 / 74 % ; 63 / 74 % | 82 / 96 % ; 82 / 98 % |
| Volume size after upload | 40.3 MB / 40.3 MB | 40.2 MB / 40.2 MB |
| Memory 60 s after load | 74.8 / 72.3 MiB | 197.9 / 201.1 MiB |

Reading it:

- RustFS uses about one third of the memory under load. MinIO does not give
  it back after load.
- MinIO is about 45 % faster on PUT and has an image less than half the size.
  Neither matters for a demo that writes a few objects per trace.
- Disk use is the same. All requests returned 200.
- Langfuse only uses PutObject, GetObject, ListObjectsV2 (and path-style
  addressing). RustFS lists all of these as supported, with presigned GET/PUT.
  The end-to-end check (span in, observation and object out) passes.
- RustFS maturity: stable `1.0.x` line since 2026-11 (`1.0.7`, 2026-11-26); its
  README tracks S3 compatibility in a matrix and says it does not claim full
  coverage. Single-node single-drive mode is "standalone local" only.
  Expect more churn than MinIO had.

## Headless setup (no UI clicks)

Both viewers get a working credential from `.env` alone. Verified end to end on
2026-12-16 (see `docs/verification-notes.md`).

- **Langfuse** reads `LANGFUSE_INIT_*` on first start with an empty database and
  creates the org, project, project keys and first user. Names checked against
  `langfuse/langfuse:4.99.0`: `LANGFUSE_INIT_ORG_ID`, `_ORG_NAME`,
  `_PROJECT_ID`, `_PROJECT_NAME`, `_PROJECT_PUBLIC_KEY`, `_PROJECT_SECRET_KEY`,
  `_USER_EMAIL`, `_USER_NAME`, `_USER_PASSWORD`. The collector authenticates with
  the same `LANGFUSE_INIT_PROJECT_SECRET_KEY` and `LANGFUSE_INIT_PROJECT_ID`.
  The values are read once: changing them later does not touch an existing
  database (use `down -v` to start over).
- **Phoenix** supports `PHOENIX_ADMIN_SECRET` (checked in
  `arizephoenix/phoenix:version-23.0.0`): a secret usable as a bearer token that
  authenticates as the first (admin) user. It needs `PHOENIX_SECRET` set and must
  differ from it, be at least 32 characters and contain a digit and a lowercase
  letter. This is a pure-env solution, so no bootstrap script is needed. The
  collector sends it as `Authorization: Bearer`, unless you set `PHOENIX_API_KEY`
  to a scoped system API key, which then takes precedence. The admin secret is
  powerful: prefer a scoped key for anything shared. The UI login is the
  default admin `admin@localhost`. `PHOENIX_DEFAULT_ADMIN_INITIAL_PASSWORD`
  (compose maps `PHOENIX_ADMIN_PASSWORD` to it) sets its password; because it is
  not `admin`, login succeeds with no forced reset (checked in the image,
  `phoenix/db/facilitator.py` and `phoenix/server/api/routers/auth.py`).

What the viewers do with a span (V-01, V-09) is in `docs/verification-notes.md`.
Two behaviours are handled in the Langfuse fragment: Langfuse does not read
`createx.cost.amount`, so the fragment copies it to
`langfuse.observation.cost_details` (a `transform` processor in the Langfuse
pipeline only; other pipelines and `traces.jsonl` are untouched; allowed by
ADR-010 as a lossless viewer-specific mapping). Langfuse 4.x
runs in `events_only` mode, where `/api/public/traces` is disabled; read
back with `/api/public/v2/observations?traceId=...`.

Smoke test: `uv run --extra openai python examples/smoke_trace.py http://localhost:4318`
sends one trace through a local Ollama (`llama3:8b`) and prints the trace id.

## To explore: shared versus dedicated databases

Open question, deliberately not decided here. This sample gives each viewer its
own dedicated services (Langfuse: Postgres, ClickHouse, Redis, RustFS; Phoenix:
its own SQLite volume). A project that already runs Postgres or Redis may want
to reuse them. Considerations to weigh:

- **Version compatibility.** Langfuse pins a Postgres and Redis major it is
  tested against; Phoenix supports SQLite or Postgres. A project's existing
  versions may be older, newer, or configured differently (extensions,
  `maxmemory-policy`: Langfuse wants `noeviction`, a cache wants eviction).
- **Isolation.** Observability load (ingest bursts, retention jobs) sharing a
  database with the application risks the app. A separate database or schema on
  the same server is a middle ground; a separate server is the strongest.
- **Blast radius and credentials.** Reuse means the viewer holds credentials to
  a server the app depends on. Dedicated instances keep a leak contained.
- **Data sensitivity.** Traces can hold prompt content (depending on capture
  mode). Mixing them into the application database changes backup, retention
  and access policy.
- **Operational cost.** Dedicated instances are four to five extra containers
  for Langfuse alone; reuse saves memory but couples upgrades.
- **ClickHouse and RustFS** have no equivalent in most projects, so they stay
  dedicated either way.
- **Phoenix on Postgres** is possible and would be the natural reuse candidate;
  SQLite is simpler and sufficient for local volume.

To explore: whether any of this is worth the coupling for a local/dev viewer
stack, or whether "always dedicated" is the right default and reuse is only for
shared environments.

## Image pins

Checked against the registries on 2026-12-16: collector `0.167.0`, Phoenix
`version-23.0.0`, Langfuse web/worker `4.99.0`, ClickHouse `26.3.62.3`,
Postgres `17.12-alpine`, Redis `7.4.12-alpine`, busybox `1.37.0`, RustFS
`1.0.7` (`1.0.x` stable tags; preview tags avoided), curl `8.23.0`.
