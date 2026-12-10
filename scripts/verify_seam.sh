#!/usr/bin/env bash
# Guard an implement-loop verify against uncommitted checkout dirt and live data credentials.

set -euo pipefail

usage() {
  echo "usage: bash <plugin>/scripts/verify_seam.sh --repo <path> --path <git-pathspec> [--path <git-pathspec> ...] --run <command>" >&2
  exit 64
}

repo=""
run=""
paths=()

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo)
      [ "$#" -ge 2 ] || usage
      repo="$2"
      shift 2
      ;;
    --path)
      [ "$#" -ge 2 ] || usage
      paths+=("$2")
      shift 2
      ;;
    --run)
      [ "$#" -eq 2 ] || usage
      run="$2"
      shift 2
      ;;
    *) usage ;;
  esac
done

[ -n "$repo" ] && [ -n "$run" ] && [ "${#paths[@]}" -gt 0 ] || usage
git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 || {
  echo "verify_seam.sh: refusing non-git repo: $repo" >&2
  exit 65
}

# Names whose presence means this shell can reach a client's LIVE data or live surfaces. A verify
# must run against the throwaway seam, so holding any of these while one runs is refused outright.
#
# THIS LIST IS AN ALLOWLIST BY OMISSION. Any name a repo resolves from the environment that nobody
# remembered to add here defeats the guard silently: the verify reports green while its writes land
# on production. When the target repo picks up a new credential-shaped environment name (a database
# URL, a token, a key, a secret), add it here.
live_credentials=(
  # Generic, resolved by more than one repo
  DATABASE_URL
  SERVICE_ROLE
  POSTGREST_TOKEN
  POSTGREST_URL
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHAT_ID

  # Supabase, in every spelling repos commonly use. The anon keys are here too: RLS
  # narrows what they read, it does not make them the scratch cluster.
  NEXT_PUBLIC_SUPABASE_ANON_KEY
  NEXT_PUBLIC_SUPABASE_URL
  SUPABASE_ACCESS_TOKEN
  SUPABASE_ANON_KEY
  SUPABASE_APIKEY
  SUPABASE_SECRET_KEY
  SUPABASE_SERVICE_KEY
  SUPABASE_SERVICE_ROLE_KEY
  SUPABASE_URL
)

for name in "${live_credentials[@]}"; do
  if [ -n "${!name:-}" ]; then
    echo "verify_seam.sh: refusing live credential environment: $name is set" >&2
    exit 66
  fi
done

dirty="$(git -C "$repo" status --porcelain --untracked-files=all -- "${paths[@]}")"
if [ -n "$dirty" ]; then
  echo "verify_seam.sh: refusing uncommitted verify inputs in claimed territory:" >&2
  echo "$dirty" >&2
  exit 67
fi

cd "$repo"
exec bash -c "$run"
