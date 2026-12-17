#!/usr/bin/env bash
# Create deploy/.env from .env.example and fill every EMPTY secret.
# Idempotent: a non-empty value is never changed. Comments are kept. If .env
# already exists, keys that .env.example has gained since are appended (with
# their comments). UI logins go to deploy/.credentials (mode 600), never to
# stdout; only the path is printed.
#
#   ./scripts/init-env.sh [--viewers phoenix,langfuse,sentry] [--env FILE]
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
env_file="$here/.env"
viewers=""

while [ $# -gt 0 ]; do
  case "$1" in
    --viewers) viewers="${2:-}"; shift 2 ;;
    --viewers=*) viewers="${1#*=}"; shift ;;
    --env) env_file="${2:-}"; shift 2 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

rand_hex() { # $1 = number of hex chars
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex $(( ($1 + 1) / 2 )) | cut -c1-"$1"
  else
    od -An -N$(( ($1 + 1) / 2 )) -tx1 /dev/urandom | tr -d ' \n' | cut -c1-"$1"
  fi
}

# New file: umask keeps it private from the first byte.
if [ ! -f "$env_file" ]; then
  ( umask 077; cp "$here/.env.example" "$env_file" )
fi
chmod 600 "$env_file"

# Upgrade: append keys present in .env.example but missing from .env, each with
# the comment block directly above it. Set values are never touched.
added=$(mktemp)
awk -v envf="$env_file" '
  BEGIN { while ((getline l < envf) > 0) if (match(l, /^[A-Za-z_][A-Za-z0-9_]*=/)) have[substr(l, 1, RLENGTH - 1)] = 1 }
  /^#/ { buf = buf $0 "\n"; next }
  /^[A-Za-z_][A-Za-z0-9_]*=/ {
    k = $0; sub(/=.*/, "", k)
    if (!(k in have)) { printf "%s%s\n", buf, $0 }
    buf = ""; next
  }
  { buf = "" }
' "$here/.env.example" > "$added"
if [ -s "$added" ]; then
  # keep .env newline-terminated before appending
  [ -z "$(tail -c1 "$env_file")" ] || echo >> "$env_file"
  { echo; echo "# --- added by init-env.sh (new in .env.example) ---"; cat "$added"; } >> "$env_file"
  echo "Appended new keys to $env_file: $(grep -E '^[A-Za-z_]+=' "$added" | cut -d= -f1 | tr '\n' ' ')"
fi
rm -f "$added"

get() { # value of KEY (text after the first '=', comments stripped, trimmed)
  { grep -E "^$1=" "$env_file" || true; } | head -n1 | sed -E "s/^[^=]*=//; s/[[:space:]]+#.*\$//; s/^[[:space:]]+//; s/[[:space:]]+\$//"
}
has() { grep -qE "^$1=" "$env_file"; }

set_val() { # replace the value in place, keep the trailing comment
  local key=$1 val=$2 tmp
  tmp=$(mktemp)
  awk -v k="$key" -v v="$val" '
    index($0, k "=") == 1 && !done {
      rest = substr($0, length(k) + 2)
      c = ""
      if (match(rest, /[ \t]+#.*$/)) c = substr(rest, RSTART)
      print k "=" v c; done = 1; next
    }
    { print }' "$env_file" > "$tmp"
  cat "$tmp" > "$env_file"; rm -f "$tmp"
}

fill() { # fill KEY with value if the key exists and is empty
  has "$1" || return 0
  [ -n "$(get "$1")" ] || set_val "$1" "$2"
}

# --- viewer selection ---
if [ -n "$viewers" ]; then
  i=1
  for v in $(echo "$viewers" | tr ',' ' '); do
    case "$v" in phoenix|langfuse|sentry|none) ;; *) echo "bad viewer: $v" >&2; exit 2 ;; esac
    [ "$i" -le 3 ] || { echo "at most 3 viewers" >&2; exit 2; }
    set_val "COLLECTOR_VIEWER_$i" "$v"; i=$((i + 1))
  done
  while [ "$i" -le 3 ]; do set_val "COLLECTOR_VIEWER_$i" none; i=$((i + 1)); done
fi

# --- secrets ---
# Phoenix admin secret: >= 32 chars, has a digit and a lowercase letter, differs from PHOENIX_SECRET.
fill PHOENIX_SECRET "$(rand_hex 64)"
fill PHOENIX_ADMIN_SECRET "a1$(rand_hex 62)"
fill PHOENIX_ADMIN_PASSWORD "$(rand_hex 24)"

fill LANGFUSE_POSTGRES_PASSWORD "$(rand_hex 32)"
fill LANGFUSE_CLICKHOUSE_PASSWORD "$(rand_hex 32)"
fill LANGFUSE_REDIS_PASSWORD "$(rand_hex 32)"
fill LANGFUSE_S3_SECRET_KEY "$(rand_hex 32)"
fill LANGFUSE_SALT "$(rand_hex 32)"
fill LANGFUSE_ENCRYPTION_KEY "$(rand_hex 64)"
fill LANGFUSE_NEXTAUTH_SECRET "$(rand_hex 64)"
fill LANGFUSE_INIT_PROJECT_SECRET_KEY "sk-lf-$(rand_hex 32)"
fill LANGFUSE_INIT_USER_PASSWORD "$(rand_hex 24)"

# Host user for the collector's ./data bind mount.
if ! grep -qE '^COLLECTOR_UID=' "$env_file"; then
  printf 'COLLECTOR_UID=%s\nCOLLECTOR_GID=%s\n' "$(id -u)" "$(id -g)" >> "$env_file"
fi

chmod 600 "$env_file"

# Create ./data as this user; otherwise Docker creates it as root and the
# collector (running as COLLECTOR_UID) cannot write traces.jsonl.
mkdir -p "$here/data"

# --- credentials file (secrets go here, never to stdout) ---
cred_file="$here/.credentials"
(
  umask 077
  {
    echo "# UI logins written by init-env.sh. Mode 600. Do not print, paste or commit."
    for n in 1 2 3; do
      case "$(get "COLLECTOR_VIEWER_$n")" in
        phoenix)
          echo
          echo "Phoenix   url=http://localhost:$(p=$(get PHOENIX_PORT); echo "${p:-6006}")"
          echo "          username=admin@localhost"
          echo "          password=$(get PHOENIX_ADMIN_PASSWORD)"
          ;;
        langfuse)
          echo
          echo "Langfuse  url=http://localhost:$(p=$(get LANGFUSE_PORT); echo "${p:-3000}")"
          echo "          username=$(get LANGFUSE_INIT_USER_EMAIL)"
          echo "          password=$(get LANGFUSE_INIT_USER_PASSWORD)"
          ;;
      esac
    done
  } > "$cred_file.tmp"
  mv "$cred_file.tmp" "$cred_file"
)
chmod 600 "$cred_file"

# --- summary (no secrets) ---
echo "Wrote $env_file (mode 600). Existing values were left unchanged."
echo "UI logins (URLs, usernames, passwords): $cred_file (mode 600). Do not print it."
for n in 1 2 3; do
  [ "$(get "COLLECTOR_VIEWER_$n")" = sentry ] && \
    echo "Sentry is manual: set SENTRY_OTLP_TRACES_ENDPOINT and SENTRY_PUBLIC_KEY in $env_file"
done
echo "Start: docker compose --profile phoenix --profile langfuse up -d  (only the profiles you use)"
echo "Note: initial credentials apply on first start with empty volumes."
