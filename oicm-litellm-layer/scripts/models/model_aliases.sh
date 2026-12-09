#!/usr/bin/env bash
# List, add, or remove global aliases for a registered LiteLLM model group.
#
# Targets are registered model_name values, not litellm_params.model upstream
# IDs or deployment UUIDs. These are router aliases, not key/team aliases.
# Existing aliases are preserved. Writes require a DB-backed alias map and a
# proxy-admin key; config-owned maps are rejected. No live changes without
# --apply; --dry-run is accepted explicitly and is also the default.
#
# The Admin API replaces model_group_alias as a whole, and /router/settings
# reads a config row through a cache whose cross-worker invalidation is
# debounced, jittered, and rate limited. Composing a whole-map write from a
# stale base silently deletes whatever another writer just added, and the write
# still reports success. Writers are therefore serialized with a lock file, and
# the base map must read the same twice, a settle interval apart, before use.
#
# Requires: bash >=4, curl, jq >=1.6, flock (optional; skips serialization)
# Environment: PROXY_BASE_URL (default https://litellm.ecouncil.ae),
# LITELLM_API_KEY. TLS verification is enabled; GATEWAY_INSECURE_TLS=1 opts out.
# LITELLM_SETTLE_SECONDS (default 2) sets the base-read settle interval.
#
# Usage:
#   ./model_aliases.sh list
#   ./model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.6-35B-A3B-FP8
#   ./model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.6-35B-A3B-FP8 --dry-run
#   ./model_aliases.sh add Qwen3.6-35B-A3B-FP8 Qwen/Qwen3.6-35B-A3B-FP8 --apply
#   ./model_aliases.sh add short registered-model --hidden --apply
#   ./model_aliases.sh add short other-registered-model --retarget --apply
#   ./model_aliases.sh remove short --apply
#
# --retarget is required to change where an existing alias points. Without it a
# conflicting target is refused, because the change silently moves every caller
# of that name onto different weights.

set -euo pipefail

PROXY_BASE_URL="${PROXY_BASE_URL:-https://litellm.ecouncil.ae}"
PROXY_BASE_URL="${PROXY_BASE_URL%/}"
LITELLM_VERIFY_DELAY_SECONDS="${LITELLM_VERIFY_DELAY_SECONDS:-2}"
LITELLM_VERIFY_ATTEMPTS="${LITELLM_VERIFY_ATTEMPTS:-10}"
LITELLM_SETTLE_SECONDS="${LITELLM_SETTLE_SECONDS:-2}"
ALIAS_LOCK_FILE="${ALIAS_LOCK_FILE:-${TMPDIR:-/tmp}/model-aliases.$(id -u).lock}"
ALIAS_LOCK_TIMEOUT_SECONDS="${ALIAS_LOCK_TIMEOUT_SECONDS:-120}"
TMP_FILES=()
validate_verification_settings() {
  if ! [[ "$LITELLM_VERIFY_DELAY_SECONDS" =~ ^[0-9]+([.][0-9]+)?$ ]] || ! jq -en "$LITELLM_VERIFY_DELAY_SECONDS | isfinite and . >= 0" >/dev/null; then
    echo 'ERROR: LITELLM_VERIFY_DELAY_SECONDS must be a finite non-negative number' >&2
    return 1
  fi
  if ! [[ "$LITELLM_VERIFY_ATTEMPTS" =~ ^[1-9][0-9]*$ ]]; then
    echo 'ERROR: LITELLM_VERIFY_ATTEMPTS must be a positive integer' >&2
    return 1
  fi
  if ! [[ "$LITELLM_SETTLE_SECONDS" =~ ^[0-9]+([.][0-9]+)?$ ]] || ! jq -en "$LITELLM_SETTLE_SECONDS | isfinite and . >= 0" >/dev/null; then
    echo 'ERROR: LITELLM_SETTLE_SECONDS must be a finite non-negative number' >&2
    return 1
  fi
  if ! [[ "$ALIAS_LOCK_TIMEOUT_SECONDS" =~ ^[1-9][0-9]*$ ]]; then
    echo 'ERROR: ALIAS_LOCK_TIMEOUT_SECONDS must be a positive integer' >&2
    return 1
  fi
}
cleanup() {
  if (( ${#TMP_FILES[@]} > 0 )); then rm -f -- "${TMP_FILES[@]}"; fi
}
trap cleanup EXIT
CURL_BIN="$(command -v curl || true)"
if [[ -x /usr/bin/curl ]]; then CURL_BIN=/usr/bin/curl; fi
JQ_BIN="$(type -P jq || true)"
if [[ -z "$CURL_BIN" || -z "$JQ_BIN" ]]; then
  echo 'ERROR: curl and jq are required' >&2
  exit 1
fi
CURL=("$CURL_BIN" -sS --connect-timeout "${GATEWAY_CONNECT_TIMEOUT_SECONDS:-10}" --max-time "${GATEWAY_TIMEOUT_SECONDS:-30}")
case "${GATEWAY_INSECURE_TLS:-}" in
  1|true|TRUE|yes|YES) CURL+=(-k) ;;
esac
CURL+=(-H "Authorization: Bearer ${LITELLM_API_KEY:-}" -H "Content-Type: application/json")
CURL+=(--noproxy "${NO_PROXY:-${no_proxy:-*}}")

usage() { sed -n 's/^# \{0,1\}//p' "$0" | sed '1{/^!/d;}'; exit "${1:-0}"; }
jq() { "$JQ_BIN" "$@"; }
die() { echo "ERROR: $*" >&2; return 1; }

http() {
  local method="$1" path="$2" body="${3:-}" out code curl_status
  local request_file=""
  if [[ -n "$body" ]]; then
    request_file=$(mktemp "${TMPDIR:-/tmp}/model-aliases.XXXXXX")
    TMP_FILES+=("$request_file")
    printf '%s' "$body" >"$request_file"
    body="@$request_file"
  else
    body="@/dev/null"
  fi
  set +e
  out=$("${CURL[@]}" -X "$method" "$PROXY_BASE_URL$path" -d "$body" -w $'\n%{http_code}')
  curl_status=$?
  set -e
  if (( curl_status != 0 )); then
    die "$method $path failed: curl exit $curl_status"
    return 1
  fi
  code="${out##*$'\n'}"
  out="${out%$'\n'*}"
  if [[ "$code" != 2* ]]; then
    die "$method $path -> HTTP $code: ${out:0:1000}"
    return 1
  fi
  printf '%s' "$out"
}

read_aliases() {
  http GET /router/settings \
    | jq -ce '(.current_values.model_group_alias // {}) | if type == "object" then . else error("alias map is not an object") end'
}

# /router/settings is answered by whichever worker takes the request, and each
# worker serves a cached LiteLLM_Config row. Two reads can therefore both land
# on the same stale worker and agree on a map that is missing live aliases.
# Rebuild the same map independently from two reads that come from the router
# itself, and require the two views to agree before trusting either.
read_aliases_from_router() {
  local registered expanded
  registered=$(http GET "/v2/model/info?size=1000" \
    | jq -ce '[.data[]? | select(type == "object" and (.model_info.id | type == "string")) | {key: .model_info.id, value: .model_name}] | from_entries') || return 1
  expanded=$(http GET /model/info \
    | jq -ce '[.data[]? | select(type == "object" and (.model_name | type == "string") and (.model_info.id | type == "string")) | {name: .model_name, id: .model_info.id}]') || return 1
  jq -ce --argjson registered "$registered" '
    [ .[]
      | select($registered[.id] != null and $registered[.id] != .name)
      | {key: .name, value: $registered[.id]}
    ] | from_entries' <<<"$expanded"
}

# A whole-map write composed from a stale base deletes entries that are live,
# and the write itself succeeds, so nothing downstream notices. Require the
# cached view to settle and the fresh router view to agree with it.
read_aliases_settled() {
  local attempts=0 previous="" current="" live
  while (( attempts < LITELLM_VERIFY_ATTEMPTS )); do
    attempts=$((attempts + 1))
    current=$(read_aliases) || return 1
    live=$(read_aliases_from_router) || return 1
    if [[ -n "$previous" ]] \
      && jq -ne --argjson a "$previous" --argjson b "$current" '$a == $b' >/dev/null \
      && jq -ne --argjson c "$current" --argjson d "$live" '
        def target: if (. | type) == "object" then .model else . end;
        ($d | to_entries | map({key: .key, value: (.value | target)})) as $l
        | ($c | to_entries | map({key: .key, value: (.value | target)})) as $m
        | ($l - $m) == []' >/dev/null; then
      printf '%s' "$current"
      return 0
    fi
    previous="$current"
    if (( attempts < LITELLM_VERIFY_ATTEMPTS )); then sleep "$LITELLM_SETTLE_SECONDS"; fi
  done
  die "alias map kept changing across $attempts read(s); another writer or a config reload is in flight, retry once it is quiet"
  return 1
}

take_write_lock() {
  if ! command -v flock >/dev/null 2>&1; then
    return 0
  fi
  exec 9>"$ALIAS_LOCK_FILE" || return 1
  if ! flock -w "$ALIAS_LOCK_TIMEOUT_SECONDS" 9; then
    die "another model_aliases.sh write held $ALIAS_LOCK_FILE for over ${ALIAS_LOCK_TIMEOUT_SECONDS}s"
    return 1
  fi
}

verify_no_change() {
  local expected="$1" alias="$2" attempts=0
  VERIFIED_NO_CHANGE=false
  while (( attempts < LITELLM_VERIFY_ATTEMPTS )); do
    attempts=$((attempts + 1))
    current=$(read_aliases) || return 1
    if jq -e --argjson expected "$expected" '. == $expected' <<<"$current" >/dev/null; then
      VERIFIED_NO_CHANGE=true
      echo "No change: alias '$alias' is already in its requested state after $attempts read(s)"
      return 0
    fi
    if (( attempts < LITELLM_VERIFY_ATTEMPTS )); then sleep "$LITELLM_VERIFY_DELAY_SECONDS"; fi
  done
  return 0
}

list_aliases() {
  read_aliases | jq .
}

edit_aliases() {
  local operation="$1" alias="$2" target="${3:-}" hidden="${4:-false}" apply="${5:-false}"
  local settings current registered existing_target=""
  RETARGETED_FROM=""
  if [[ -z "$alias" || "$alias" =~ ^[[:space:]] || "$alias" =~ [[:space:]]$ ]]; then
    die "alias must be nonempty with no leading/trailing whitespace"
    return 1
  fi

  settings=$(http GET /router/settings) || return 1
  if [[ $(jq -r '.source.model_group_alias // ""' <<<"$settings") == config ]]; then
    die "model_group_alias is owned by config.yaml; edit the gateway config"
    return 1
  fi
  current=$(read_aliases_settled) || return 1

  registered=$(http GET /v2/model/info?size=1000 \
    | jq -ce '[.data[]? | select(type == "object" and (.model_name | type == "string")) | .model_name] | unique') || return 1
  if jq -e --arg alias "$alias" 'any(.[]; . == $alias)' <<<"$registered" >/dev/null; then
    echo "NOTE: '$alias' is also a registered model name. The alias takes precedence:" >&2
    echo "      requests for it now go to the alias target, and the deployment keeps existing" >&2
    echo "      but is reachable only by its model id. This is how a name is retired ahead" >&2
    echo "      of removing its weights. Remove the alias to restore the deployment name." >&2
  fi

  if [[ "$operation" == add ]]; then
    if [[ "$target" == "$alias" ]]; then
      die "alias and target must differ"
      return 1
    fi
    if ! jq -e --arg target "$target" 'any(.[]; . == $target)' <<<"$registered" >/dev/null; then
      die "target '$target' is not a registered model; use a model_name from /v2/model/info"
      return 1
    fi
    if jq -e --arg target "$target" '(.[$target] | type) == "string" or (.[$target].model | type) == "string"' <<<"$current" >/dev/null; then
      die "target '$target' is itself an alias; use the underlying registered model"
      return 1
    fi
    existing_target=$(jq -r --arg alias "$alias" '
      if .[$alias] == null then empty
      elif .[$alias] | type == "string" then .[$alias]
      elif .[$alias].model | type == "string" then .[$alias].model
      else error("existing alias is malformed; repair it through the Admin API explicitly") end' <<<"$current") || return 1
  fi

  if [[ "$operation" == add && -n "$existing_target" && "$existing_target" != "$target" ]]; then
    RETARGETED_FROM="$existing_target"
  fi
  if [[ "$operation" == add && -n "$existing_target" && "$existing_target" != "$target" ]]; then
    if [[ "$RETARGET_CONFIRMED" != true ]]; then
      die "alias '$alias' already targets '$existing_target', not '$target'. Retargeting changes what every caller of '$alias' reaches, with no way to tell which requests wanted the old target. Re-run with --retarget to confirm, or remove then add to accept a gap in between."
      return 1
    fi
  fi
  if [[ "$operation" == add && "$existing_target" == "$target" ]]; then
    if [[ "$hidden" == false ]] || jq -e --arg alias "$alias" --arg target "$target" \
      '.[$alias] == {model: $target, hidden: true}' <<<"$current" >/dev/null; then
      verify_no_change "$current" "$alias" || return 1
      [[ "$VERIFIED_NO_CHANGE" == false ]] || return 0
    fi
  fi

  if [[ "$operation" == remove ]]; then
    if ! jq -e --arg alias "$alias" 'has($alias)' <<<"$current" >/dev/null; then
      verify_no_change "$current" "$alias" || return 1
      [[ "$VERIFIED_NO_CHANGE" == false ]] || return 0
    fi
    current=$(jq -ce --arg alias "$alias" 'del(.[$alias])' <<<"$current")
  elif [[ "$hidden" == true ]]; then
    current=$(jq -ce --arg alias "$alias" --arg target "$target" '
      .[$alias] = {model: $target, hidden: true}' <<<"$current")
  else
    current=$(jq -ce --arg alias "$alias" --arg target "$target" '.[$alias] = $target' <<<"$current")
  fi

  local body
  if ! body=$(jq -cn --argjson aliases "$current" '{router_settings: {model_group_alias: $aliases}}'); then
    die "failed to build the alias update payload"
    return 1
  fi
  if [[ "$apply" != true ]]; then
    echo "DRY-RUN; re-run with --apply to write:"
    jq . <<<"$body"
    return 0
  fi

  if [[ -n "$RETARGETED_FROM" ]]; then
    echo "Retargeted '$alias': '$RETARGETED_FROM' -> '$target'"
  fi

  http POST /config/update "$body" >/dev/null || return 1
  local persisted attempts=0
  while (( attempts < LITELLM_VERIFY_ATTEMPTS )); do
    attempts=$((attempts + 1))
    persisted=$(read_aliases) || return 1
    if jq -e --argjson expected "$current" '. == $expected' <<<"$persisted" >/dev/null; then
      echo "Applied and verified alias '$alias' after $attempts read(s):"
      jq . <<<"$persisted"
      return 0
    fi
    if (( attempts < LITELLM_VERIFY_ATTEMPTS )); then sleep "$LITELLM_VERIFY_DELAY_SECONDS"; fi
  done
  die "gateway returned a different alias map during verification after $attempts reads with ${LITELLM_VERIFY_DELAY_SECONDS}s delays; inspect /router/settings before retrying"
  return 1
}

main() {
  if (( $# == 0 )); then usage 1; fi
  case "${1:-}" in -h|--help) usage 0 ;; esac
  if ! command -v curl >/dev/null || ! command -v jq >/dev/null; then
    die "curl and jq are required"
    return 1
  fi
  if [[ ! "${GATEWAY_TIMEOUT_SECONDS:-30}" =~ ^[0-9]+([.][0-9]+)?$ || ! "${GATEWAY_CONNECT_TIMEOUT_SECONDS:-10}" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    die "timeout settings must be non-negative numbers"
    return 1
  fi
  if [[ -z "${LITELLM_API_KEY:-}" ]]; then
    die "set LITELLM_API_KEY to a proxy-admin key"
    return 1
  fi
  validate_verification_settings || return 1

  local operation="$1" apply=false hidden=false retarget=false positional=()
  shift
  while (( $# > 0 )); do
    case "$1" in
      --apply) apply=true ;;
      --dry-run) apply=false ;;
      --retarget) retarget=true ;;
      --hidden) hidden=true ;;
      -h|--help) usage 0 ;;
      --) die "unexpected argument '$1'" ;;
      -*) die "unknown option '$1'" ;;
      *) positional+=("$1") ;;
    esac
    shift
  done
  case "$operation" in
    list) (( ${#positional[@]} == 0 )) || { usage 1; }; list_aliases ;;
    add)
      (( ${#positional[@]} == 2 )) || { echo "Usage: $0 add <alias> <registered-model-name> [--hidden] [--retarget] [--apply] [--dry-run]" >&2; return 1; }
      RETARGET_CONFIRMED="$retarget"
      take_write_lock || return 1
      edit_aliases add "${positional[0]}" "${positional[1]}" "$hidden" "$apply"
      ;;
    remove)
      (( ${#positional[@]} == 1 )) || { echo "Usage: $0 remove <alias> [--apply] [--dry-run]" >&2; return 1; }
      [[ "$hidden" == false ]] || die "--hidden is only valid for add"
      [[ "$retarget" == false ]] || die "--retarget is only valid for add"
      take_write_lock || return 1
      edit_aliases remove "${positional[0]}" "" false "$apply"
      ;;
    *) die "unknown command '$operation'; expected list, add, or remove" ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
