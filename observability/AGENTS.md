# Instructions for a coding agent: add observability services to a project

Goal: add the OTel Collector (and optionally Phoenix and/or Langfuse) to the
project's compose setup. Do not replace the project's compose file.

Quick start for the sample as is (from `deploy/`):

```bash
./scripts/init-env.sh --viewers phoenix,langfuse
docker compose --profile phoenix --profile langfuse up -d
```

`init-env.sh` generates every empty secret and writes the UI logins to
`deploy/.credentials` (mode 600, git-ignored); it prints only the path. **Never
`cat` or print `.credentials` or `.env` into a transcript or a commit**: tell the
human where the file is. It never overwrites a set value, and on an existing
`.env` it appends keys that `.env.example` gained and fills empty secrets. Use it instead of generating secrets by hand; when you
merge into a project, copy the script too, or fill the same variables yourself.

| | Phoenix | Langfuse | Sentry |
|---|---|---|---|
| Automatic | Admin login and bearer token | Org, project, keys, user, login | Nothing |
| Manual | Nothing | Nothing | SaaS project; DSN key and OTLP endpoint in `.env` |
| UI auth | `admin@localhost` / `PHOENIX_ADMIN_PASSWORD` | `LANGFUSE_INIT_USER_EMAIL` / `_PASSWORD` | Sentry account |
| Ingestion auth | Bearer `PHOENIX_ADMIN_SECRET` (scoped `PHOENIX_API_KEY` outside local) | Bearer project secret key + `langfuse-project-id` header | DSN public key |

The collector OTLP receiver has no auth and is bound to `127.0.0.1`. Initial
credentials apply only on first start with empty volumes (`down -v` resets).

1. **Find the existing compose file** (`compose.yaml`, `docker-compose.yml`, or
   an override). Read it first. Note its service names, networks, volumes, ports
   in use, and how it loads `.env`.
2. **Merge, do not overwrite.** Copy `deploy/collector/` into the project
   (e.g. `observability/collector/`) and add the services you need from
   `deploy/compose.yaml` into the existing file's `services:` and `volumes:`.
   If the project already has a collector, stop and ask.
3. **Pick services** with compose profiles; any subset is valid:
   - collector + `otel-collector-health`: always.
   - `phoenix`: Phoenix service.
   - `langfuse`: `langfuse-*` services (seven, including `langfuse-rustfs` and its one-shot curl-based bucket-creation `langfuse-rustfs-init`).
   - Sentry is SaaS: **fragment only**, no service. Copy
     `collector/viewers/sentry.yaml` and set the Sentry variables.
   Copy only what was asked for. Drop the `x-collector-config` anchor
   only if you inline the command.
4. **Rename on conflict.** If a service name, host port or volume already
   exists, rename ours or change the host port via the `*_PORT` variables.
   Keep every published port bound to `127.0.0.1`.
5. **Network.** Put the collector on a network the app can reach, or point the app
   at `http://localhost:4318` when the app runs on the host. Viewer services
   only need to be reachable from the collector.
6. **Env handling.** Append the needed variables from `deploy/.env.example` to
   the project's `.env.example`. Never create or print real secrets in files that
   are committed. Check `.env`, `.credentials` and `deploy/data/` (or wherever you mount
   `./data`) are in `.gitignore`. Run or copy `scripts/init-env.sh` to
   generate the secrets (or tell the human to use `openssl rand -hex 32`). No credential needs a viewer UI: Langfuse
   gets its project and keys from `LANGFUSE_INIT_*`, Phoenix accepts
   `PHOENIX_ADMIN_SECRET` as a bearer token and
   `PHOENIX_ADMIN_PASSWORD` sets the UI password (see "Headless setup" in
   `deploy/README.md`). The `LANGFUSE_INIT_*` values are demo values: tell the
   human to change them outside local use.
7. **Select viewers** with `COLLECTOR_VIEWER_1..3` (`phoenix|langfuse|sentry|none`).
   The services running and the viewers exported to are independent settings.
8. **Pins.** Keep the pinned image tags. Do not change them to `latest`.
   Do not use `${VAR:?}` for secrets in a merged compose file with profiles: it
   breaks starts where the profile is off. The sample's per-service entrypoint
   checks are the fail-fast mechanism; keep them.
9. **Validate before claiming success:**
   ```bash
   docker run --rm -v "$PWD/<collector-dir>:/etc/otelcol:ro" \
     -e PHOENIX_API_KEY=x -e LANGFUSE_SECRET_KEY=x -e LANGFUSE_PROJECT_ID=x \
     -e SENTRY_OTLP_TRACES_ENDPOINT=https://x -e SENTRY_PUBLIC_KEY=x \
     otel/opentelemetry-collector-contrib:0.167.0 validate \
     --config=/etc/otelcol/base.yaml --config=/etc/otelcol/viewers/<viewer>.yaml
   docker compose config --services   # with the intended --profile flags
   ```
   Then `docker compose up -d`, check `otel-collector-health` is healthy, and send
   one test span.
10. **App side.** Install `createx-observe` and call `init(...)` pointing at the
    collector OTLP endpoint. See `docs/integration-guide.md`.

Do not: bind ports to `0.0.0.0`, put keys in compose or collector files, commit
`.env`, `.credentials` or trace files, or decide the shared-versus-dedicated database question
(see "To explore" in `deploy/README.md`); list it for the human.
