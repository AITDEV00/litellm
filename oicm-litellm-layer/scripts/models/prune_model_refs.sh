#!/usr/bin/env bash
# Remove specific model ids from organization, team, and API-key model access
# lists, but only from objects that have not actually used those models.
#
# This is the deliberate counterpart to remove_dangling_model_refs.sh. That
# script removes references to models that are no longer registered at all.
# This one removes references to models that are still registered but are being
# retired, and it decides per object from spend data rather than from the
# registry. Use it after an alias is in place, so a request that still asks for
# the retired name keeps working and simply lands on the target.
#
# DRY RUN by default. Pass --apply to write changes.
#
# An object counts as active when it recorded any spend against one of the
# retired model_groups inside --since. Everything else is pruned.
#
# Removing the last entry from an access list would leave it empty, and an empty
# list means "all models are allowed", which is the opposite of restricting. Such
# an object is rewritten to ["no-default-models"] instead, which LiteLLM treats
# as "no models". Objects that would be emptied are reported unless --allow-empty
# is passed, because blocking a caller entirely is a policy decision.
#
# Requires: bash >=4, curl, jq >=1.6
# Environment: PROXY_BASE_URL, LITELLM_API_KEY (proxy-admin key).
#
# Usage:
#   export PROXY_BASE_URL="https://litellm.ecouncil.ae"
#   export LITELLM_API_KEY="sk-..."
#   ./prune_model_refs.sh --model zai-org/GLM-5.3-Flash
#   ./prune_model_refs.sh --model a --model b --since 14 --apply
#   ./prune_model_refs.sh --model a --only keys --apply
#   ./prune_model_refs.sh --model a --allow-empty --apply
#
#   --model NAME    model group to prune; repeatable, required
#   --since DAYS    activity window in days (default 14)
#   --only SCOPE    all|orgs|teams|keys (default all)
#   --apply         write changes (default dry-run)
#   --dry-run       explicitly do nothing, as well as being the default
#   --allow-empty   also rewrite objects whose list would become empty
#   --spend-json F  read spend rows from a file instead of querying psql
#   --spend-cmd C   shell command that prints "id<TAB>model_group" spend rows

set -euo pipefail

PROXY_BASE_URL="${PROXY_BASE_URL:-}"
SINCE_DAYS=14
ONLY=all
APPLY=0
ALLOW_EMPTY=0
MODELS=()
SPEND_JSON=""
SPEND_CMD=""

usage() { sed -n 's/^# \{0,1\}//p' "$0" | sed '1{/^!/d;}'; exit "${1:-0}"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) MODELS+=("${2:?model name required}"); shift 2 ;;
    --since) SINCE_DAYS="${2:?day count required}"; shift 2 ;;
    --only) ONLY="${2:?scope required: all|orgs|teams|keys}"; shift 2 ;;
    --apply) APPLY=1; shift ;;
    --dry-run) APPLY=0; shift ;;
    --allow-empty) ALLOW_EMPTY=1; shift ;;
    --spend-json) SPEND_JSON="${2:?path required}"; shift 2 ;;
    --spend-cmd) SPEND_CMD="${2:?command required}"; shift 2 ;;
    -h|--help) usage 0 ;;
    *) echo "unknown arg: $1" >&2; usage 1 ;;
  esac
done

[[ ${#MODELS[@]} -gt 0 ]] || { echo "ERROR: pass at least one --model" >&2; exit 1; }
case "$ONLY" in all|orgs|teams|keys) ;; *) echo "ERROR: invalid --only: $ONLY" >&2; exit 1 ;; esac
[[ "$SINCE_DAYS" =~ ^[1-9][0-9]*$ ]] || { echo "ERROR: --since must be a positive integer" >&2; exit 1; }
: "${PROXY_BASE_URL:?set PROXY_BASE_URL}"
: "${LITELLM_API_KEY:?set LITELLM_API_KEY}"
PROXY_BASE_URL="${PROXY_BASE_URL%/}"

command -v curl >/dev/null && command -v jq >/dev/null || { echo "curl and jq are required" >&2; exit 1; }

CURL=(curl -sS --connect-timeout "${GATEWAY_CONNECT_TIMEOUT_SECONDS:-10}" --max-time "${GATEWAY_TIMEOUT_SECONDS:-30}")
case "${GATEWAY_INSECURE_TLS:-}" in 1|true|TRUE|yes|YES) CURL+=(-k) ;; esac
CURL+=(-H "Authorization: Bearer $LITELLM_API_KEY" -H "Content-Type: application/json")
CURL+=(--noproxy "${NO_PROXY:-${no_proxy:-*}}")

MODELS_JSON=$(printf '%s\n' "${MODELS[@]}" | jq -R . | jq -sc 'unique')

http() {
  local method="$1" path="$2" body="${3:-}" out code
  if [[ -n "$body" ]]; then
    out=$("${CURL[@]}" -X "$method" "$PROXY_BASE_URL$path" -d "$body" -w $'\n%{http_code}')
  else
    out=$("${CURL[@]}" -X "$method" "$PROXY_BASE_URL$path" -w $'\n%{http_code}')
  fi
  code="${out##*$'\n'}"
  out="${out%$'\n'*}"
  if [[ "$code" != 2* ]]; then
    echo "ERROR: $method $path -> HTTP $code: ${out:0:300}" >&2
    return 1
  fi
  printf '%s' "$out"
}

fetch_keys() {
  local page=1 total_pages=1 chunk
  local accum
  accum=$(mktemp "${TMPDIR:-/tmp}/prune-keys.XXXXXX")
  echo '[]' >"$accum"
  while (( page <= total_pages )); do
    chunk=$(http GET "/key/list?page=$page&size=100&return_full_object=true") || { rm -f "$accum"; return 1; }
    total_pages=$(jq '.total_pages // 1' <<<"$chunk")
    # Accumulate through a file rather than --argjson: a full page of key
    # objects is far past the per-argument limit, and one overflowed exec would
    # silently truncate the scan to whatever fitted.
    jq -c --slurpfile acc "$accum" '$acc[0] + (.keys // [])' <<<"$chunk" >"$accum.next"
    mv "$accum.next" "$accum"
    page=$(( page + 1 ))
  done
  cat "$accum"
  rm -f "$accum"
}

# Activity comes from spend rows, keyed per level:
#   key  -> api_key
#   team -> team_id
#   org  -> organization_id
# Only rows for the requested model groups count, so an object that used other
# models but never the retired ones is still pruned.
load_spend_rows() {
  if [[ -n "$SPEND_JSON" ]]; then
    jq -c '.[]' "$SPEND_JSON"
    return 0
  fi
  if [[ -n "$SPEND_CMD" ]]; then
    bash -c "$SPEND_CMD"
    return 0
  fi
  local query rows model_list
  model_list=$(printf "'%s'," "${MODELS[@]}")
  model_list="${model_list%,}"
  # DISTINCT keeps this to one row per (key, team, org, model) instead of one
  # per request. The table has over a million rows, so streaming raw rows would
  # mean tens of megabytes for a result whose distinct values are a few thousand.
  query="SELECT DISTINCT api_key, team_id, organization_id, model_group
           FROM \"LiteLLM_SpendLogs\"
          WHERE \"startTime\" > now() - interval '${SINCE_DAYS} days'
            AND model_group IN (${model_list});"
  rows=$(kubectl -n "${SPEND_NAMESPACE:-adeo-litellm}" exec "${SPEND_POD:-adeo-litellm-postgres-1}" -- \
           psql -U "${SPEND_USER:-postgres}" -d "${SPEND_DB:-litellm}" -tAF $'\t' -c "$query" </dev/null 2>/dev/null) || {
    echo "ERROR: could not read spend rows. Pass --spend-json or --spend-cmd, or set SPEND_POD." >&2
    return 1
  }
  while IFS=$'\t' read -r api_key team_id org_id model; do
    [[ -z "${api_key}${team_id}${org_id}" ]] && continue
    jq -cn --arg k "$api_key" --arg t "$team_id" --arg o "$org_id" --arg m "$model" \
      '{api_key: $k, team_id: (if $t == "" then null else $t end), organization_id: (if $o == "" then null else $o end), model_group: $m}'
  done <<<"$rows"
}

echo "=== model reference prune ==="
echo "proxy:    $PROXY_BASE_URL"
echo "models:   $(jq -r 'join(", ")' <<<"$MODELS_JSON")"
echo "window:   $SINCE_DAYS day(s) of spend decides active vs idle"
echo "scope:    $ONLY"
echo "mode:     $([[ $APPLY == 1 ]] && echo APPLY || echo DRY-RUN)"
echo

SPEND_ROWS=$(load_spend_rows) || { echo "ERROR: could not load spend rows; refusing to guess who is idle" >&2; exit 1; }
if [[ -z "$SPEND_ROWS" ]]; then
  echo "WARNING: no spend rows found for these models in the last $SINCE_DAYS day(s)." >&2
  echo "         Every referencing object will be treated as idle. Check the window" >&2
  echo "         and the model names before applying." >&2
fi

WORKDIR=$(mktemp -d "${TMPDIR:-/tmp}/prune-refs.XXXXXX")
trap 'rm -rf "$WORKDIR"' EXIT
MODELS_FILE="$WORKDIR/models.json"
printf '%s' "$MODELS_JSON" >"$MODELS_FILE"
ACTIVE_KEYS_FILE="$WORKDIR/active_keys.json"
ACTIVE_TEAMS_FILE="$WORKDIR/active_teams.json"
ACTIVE_ORGS_FILE="$WORKDIR/active_orgs.json"
jq -s '[.[].api_key | select(. != null and . != "")] | unique' <<<"$SPEND_ROWS" >"$ACTIVE_KEYS_FILE"
jq -s '[.[].team_id | select(. != null and . != "")] | unique' <<<"$SPEND_ROWS" >"$ACTIVE_TEAMS_FILE"
jq -s '[.[].organization_id | select(. != null and . != "")] | unique' <<<"$SPEND_ROWS" >"$ACTIVE_ORGS_FILE"

ORGS_FILE="$WORKDIR/orgs.json"; TEAMS_FILE="$WORKDIR/teams.json"; KEYS_FILE="$WORKDIR/keys.json"
echo '[]' >"$ORGS_FILE"; echo '[]' >"$TEAMS_FILE"; echo '[]' >"$KEYS_FILE"
[[ "$ONLY" == all || "$ONLY" == orgs ]] && http GET /organization/list >"$ORGS_FILE" || true
[[ "$ONLY" == all || "$ONLY" == teams ]] && http GET /team/list >"$TEAMS_FILE" || true
[[ "$ONLY" == all || "$ONLY" == keys ]] && fetch_keys >"$KEYS_FILE" || true

# One plan per object that references a retired model and did not use it.
# $A holds the ids that recorded spend inside the window, so an object absent
# from $A has not used these models and its references are safe to drop.
# The inner selects bind an explicit name, because `index(.)` inside a nested
# select would compare against the outer item rather than the model string.
JQ_PLAN='
  def plan($level; $idfield; $namefield):
    .[]
    | .[$idfield] as $id
    | (.models // []) as $ms
    | ([ $ms[] | . as $m | select($M | index($m)) ]) as $hits
    | select(($hits | length) > 0)
    | select(($A | index($id)) == null)
    | ([ $ms[] | . as $m | select(($M | index($m)) | not) ]) as $remain
    | { level: $level,
        id: $id,
        name: (.[$namefield] // $id),
        removed: $hits,
        new_models: (if ($remain | length) == 0 then ["no-default-models"] else $remain end),
        would_empty: (($remain | length) == 0) };
  plan($level; $idfield; $namefield)
'

plan_for() {
  local level="$1" source_file="$2" idfield="$3" namefield="$4" active_file="$5"
  jq -c --slurpfile Mf "$MODELS_FILE" --slurpfile Af "$active_file" \
    --arg level "$level" --arg idfield "$idfield" --arg namefield "$namefield" \
    '$Mf[0] as $M | $Af[0] as $A | '"$JQ_PLAN" "$source_file"
}

PLANS=""
PLANS+=$(plan_for orgs "$ORGS_FILE" organization_id organization_alias "$ACTIVE_ORGS_FILE")$'\n'
PLANS+=$(plan_for teams "$TEAMS_FILE" team_id team_alias "$ACTIVE_TEAMS_FILE")$'\n'
PLANS+=$(plan_for keys "$KEYS_FILE" token key_alias "$ACTIVE_KEYS_FILE")$'\n'
PLANS=$(grep . <<<"$PLANS" || true)
COUNT=$(grep -c . <<<"$PLANS" || true)

if [[ -z "$PLANS" ]]; then
  echo "RESULT: nothing to prune. Every object referencing these models was active."
  exit 0
fi

echo "pruning $COUNT object(s) that reference these models but never used them:"
while IFS= read -r p; do
  jq -r '"  [\(.level)] \(.name): drop \(.removed | join(", "))  -> \(.new_models | join(", "))"' <<<"$p"
done <<<"$PLANS"
echo

EMPTY_COUNT=$(grep -c '"would_empty":true' <<<"$PLANS" || true)
if (( EMPTY_COUNT > 0 )); then
  echo "$EMPTY_COUNT object(s) reference ONLY these models. Pruning them sets"
  echo "\"no-default-models\", which blocks all model access for that object."
  if (( ALLOW_EMPTY != 1 )); then
    echo "Refusing to change them without --allow-empty. Re-run with it to accept."
  fi
  echo
fi

if (( APPLY != 1 )); then
  echo "dry-run only. Re-run with --apply to write the changes above."
  exit 0
fi

while IFS= read -r p; do
  [[ -z "$p" ]] && continue
  would_empty=$(jq -r '.would_empty' <<<"$p")
  if [[ "$would_empty" == true && $ALLOW_EMPTY != 1 ]]; then
    jq -r '"skipped [\(.level)] \(.name): would lose all model access"' <<<"$p"
    continue
  fi
  level=$(jq -r '.level' <<<"$p")
  id=$(jq -r '.id' <<<"$p")
  name=$(jq -r '.name' <<<"$p")
  models=$(jq -c '.new_models' <<<"$p")
  case "$level" in
    orgs)  http PATCH /organization/update "{\"organization_id\":\"$id\",\"models\":$models}" >/dev/null ;;
    teams) http POST  /team/update         "{\"team_id\":\"$id\",\"models\":$models}"         >/dev/null ;;
    keys)  http POST  /key/update          "{\"key\":\"$id\",\"models\":$models}"             >/dev/null ;;
  esac
  echo "updated [$level] $name"
done <<<"$PLANS"

echo
echo "=== verification ==="
VERIFY=""
[[ "$ONLY" == all || "$ONLY" == orgs ]] && http GET /organization/list >"$ORGS_FILE" || true
[[ "$ONLY" == all || "$ONLY" == teams ]] && http GET /team/list >"$TEAMS_FILE" || true
[[ "$ONLY" == all || "$ONLY" == keys ]] && fetch_keys >"$KEYS_FILE" || true
VERIFY+=$(plan_for orgs "$ORGS_FILE" organization_id organization_alias "$ACTIVE_ORGS_FILE")$'\n'
VERIFY+=$(plan_for teams "$TEAMS_FILE" team_id team_alias "$ACTIVE_TEAMS_FILE")$'\n'
VERIFY+=$(plan_for keys "$KEYS_FILE" token key_alias "$ACTIVE_KEYS_FILE")$'\n'
VERIFY=$(grep . <<<"$VERIFY" || true)

if [[ -z "$VERIFY" ]]; then
  echo "RESULT: verified. No idle object still references the pruned models."
  exit 0
fi
remaining=$(grep -c . <<<"$VERIFY" || true)
echo "RESULT: $remaining object(s) still reference the pruned models:" >&2
while IFS= read -r p; do [[ -n "$p" ]] && jq -c . <<<"$p" >&2; done <<<"$VERIFY"
exit 1
