#!/usr/bin/env bash
# Bootstrap CloudKitty pyscripts rating for the infra-labs cluster.
#
# What this does, in order:
#   1. Enables the pyscripts rating module and bumps its priority above
#      hashmap so that if anyone re-enables hashmap by mistake, pyscripts
#      still runs first.
#   2. Uploads tools/usage_reports/scripts/rate.py, deleting any stored
#      script of the same name first. The new script is valid for all past
#      periods, so a reprocess re-rates history with it. The old source is
#      saved to a temporary file and put back if the upload is rejected.
#   3. Disables the hashmap rating module and deletes any leftover hashmap
#      services, fields, groups, and mappings so two rate cards do not
#      coexist.
#
# Why pyscripts and not hashmap: see the header of rate.py.
#
# Idempotent. Safe to re-run after editing rate.py to push a new version.
#
# Prerequisites:
#   - openstack CLI with admin scope and the rating service catalog entry
#   - python-cloudkittyclient installed in the same venv as the openstack
#     CLI (otherwise `openstack rating ...` subcommands are missing)
#   - jq 1.6+, curl 7.76+, python3
#   - network access to the internal rating endpoint

set -euo pipefail
# xtrace (bash -x, inherited SHELLOPTS) would print the token and both scripts.
set +x

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RATE_PY="${SCRIPT_DIR}/rate.py"
SCRIPT_NAME="${SCRIPT_NAME:-infra-labs-rate}"
PRIORITY="${PRIORITY:-10}"
# Same date CloudKitty's own migration gave to scripts that predate start dates.
SCRIPT_START="2014-01-01T00:00:00"

log() { printf '[setup_pyscript] %s\n' "$*"; }

command -v openstack >/dev/null || { log "ERROR: openstack CLI is required"; exit 1; }
command -v jq        >/dev/null || { log "ERROR: jq is required"; exit 1; }
command -v curl      >/dev/null || { log "ERROR: curl is required"; exit 1; }
command -v python3   >/dev/null || { log "ERROR: python3 is required"; exit 1; }
[[ -f "$RATE_PY" && -r "$RATE_PY" && -s "$RATE_PY" ]] \
  || { log "ERROR: rate.py is missing, unreadable or empty: $RATE_PY"; exit 1; }

# CloudKitty stores a broken script without complaint and fails only when rating.
python3 -I -c 'import sys; compile(open(sys.argv[1], "rb").read(), sys.argv[1], "exec")' \
  "$RATE_PY" || { log "ERROR: rate.py does not compile; nothing was changed"; exit 1; }
payload="$(jq -n --arg name "$SCRIPT_NAME" --arg start "$SCRIPT_START" \
  --rawfile data "$RATE_PY" '{name: $name, start: $start, data: $data}')" \
  || { log "ERROR: rate.py could not be encoded as JSON; nothing was changed"; exit 1; }

if ! openstack rating module list >/dev/null 2>&1; then
  log "ERROR: 'openstack rating' subcommands not available"
  log "       install python-cloudkittyclient into the active venv and retry"
  exit 1
fi

log "enabling pyscripts module"
openstack rating module enable pyscripts >/dev/null

log "setting pyscripts priority=${PRIORITY}"
openstack rating module set priority pyscripts "${PRIORITY}" >/dev/null

# We always delete + recreate rather than `pyscript update`: once a script
# has started running, cloudkitty rejects updates with HTTP 400 "You are
# allowed to update only the attribute [end] as this rule is already
# running". Delete is unconditional; create is a clean slate.
#
# A period is rated only by scripts whose start is at or before it, and start
# defaults to when the CloudKitty API process started, so without a past start
# a reprocess of older periods stores them at $0. The API accepts a past start
# only with `?force=true`, which `openstack rating pyscript create` cannot
# send, hence curl.

token="$(openstack token issue -f value -c id)"
rating_url="$(openstack endpoint list --service rating --interface internal \
  -f value -c URL)"
scripts_url="${rating_url%/}/v1/rating/module_config/pyscripts/scripts/"

# The header goes through a file descriptor to keep the token out of `ps`.
# -q must come first: a ~/.curlrc with verbose or trace would print the header.
rating_api() {
  curl -q -sS --fail-with-body --max-time 60 \
    -H @<(printf 'X-Auth-Token: %s\n' "$token") "$@"
}

# Prints "<script_id> <start>" of the stored script, or nothing if there is none.
# jq errors can quote the response, so they are dropped.
stored_script() {
  rating_api "${scripts_url}?no_data=true" \
    | jq -r --arg n "$SCRIPT_NAME" \
        'first(.scripts[] | select(.name == $n) | "\(.script_id) \(.start)")' 2>/dev/null
}

# Listing through the same endpoint and token proves both work before the
# delete below.
existing="$(stored_script)" \
  || { log "ERROR: could not list the stored pyscripts; none was deleted"; exit 1; }
existing_id="${existing%% *}"

saved_copy=""
if [[ -n "$existing_id" ]]; then
  copy="$(mktemp "${TMPDIR:-/tmp}/setup_pyscript.XXXXXX")" \
    || { log "ERROR: could not create a file for the stored pyscript; none was deleted"; exit 1; }
  if ! rating_api "${scripts_url}${existing_id}" \
        | jq -j '.data | strings' 2>/dev/null >"$copy" \
    || [[ ! -s "$copy" ]]; then
    rm -f "$copy"
    log "ERROR: could not save the source of the stored pyscript; none was deleted"
    exit 1
  fi
  saved_copy="$copy"
  trap '[[ -z "$saved_copy" ]] || log "the source of the previous script is kept in ${saved_copy}"' EXIT

  log "deleting existing pyscript ${SCRIPT_NAME} (${existing_id})"
  openstack rating pyscript delete "$existing_id" >/dev/null \
    || { log "ERROR: delete failed or its result is unclear; re-run this script"; exit 1; }
fi

log "creating pyscript ${SCRIPT_NAME} (valid from ${SCRIPT_START})"
if ! response="$(rating_api -w '\n%{http_code}' \
      -H 'Content-Type: application/json' --data-binary @- \
      "${scripts_url}?force=true" <<<"$payload")" \
  || ! jq -e '.script_id | strings | length > 0' <<<"${response%$'\n'*}" >/dev/null 2>&1; then
  # The body is not logged: an error page may echo the request headers.
  log "ERROR: create failed or its result is unclear (HTTP ${response##*$'\n'})"
  # A request that timed out may still have been stored.
  problem=""
  if ! stored="$(stored_script)"; then
    problem="listing the stored scripts failed too, so the state is unknown"
  elif [[ -z "$stored" ]]; then
    problem="there is now no active rating script and new periods rate at \$0"
    if [[ -n "$saved_copy" ]]; then
      # The CLI prints the source, and an API validation error can quote it.
      if openstack rating pyscript create "$SCRIPT_NAME" "$saved_copy" >/dev/null 2>&1; then
        problem="the previous script was restored, but with a new start date:
       do not reprocess earlier periods until the upload succeeds"
      else
        problem="restoring the previous script failed too;
       there may be no active rating script, and new periods then rate at \$0"
      fi
    fi
  elif [[ "${stored%% *}" == "$existing_id" || "${stored#* }" != "$SCRIPT_START"* ]]; then
    problem="the stored script is not the new one (id and start: ${stored})"
  fi
  if [[ -n "$problem" ]]; then
    log "       ${problem};"
    log "       fix the cause and re-run this script"
    exit 1
  fi
  log "       but the new script is stored (id and start: ${stored}); continuing"
fi

log "disabling hashmap module"
openstack rating module disable hashmap >/dev/null || true

# Delete every hashmap mapping. `openstack rating hashmap mapping list`
# rejects calls without a filter ("must provide field_id, service_id or
# group_id"), so enumerate from each parent type. Mappings double-listed
# across iterations are tolerated -- the second delete just 404s and the
# pipe to `2>/dev/null` swallows the noise.
delete_mapping() {
  local mid="$1" tag="$2"
  [[ -z "$mid" ]] && return 0
  if openstack rating hashmap mapping delete "$mid" 2>/dev/null; then
    log "  deleted mapping $mid ($tag)"
  fi
}

log "deleting hashmap mappings (by group)"
openstack rating hashmap group list -f json 2>/dev/null \
  | jq -r '.[] | .["Group ID"]' \
  | while read -r gid; do
      [[ -z "$gid" ]] && continue
      openstack rating hashmap mapping list --group-id "$gid" -f json 2>/dev/null \
        | jq -r '.[] | .["Mapping ID"]' \
        | while read -r mid; do delete_mapping "$mid" "group=$gid"; done
    done

log "deleting hashmap mappings (by field) + fields"
openstack rating hashmap service list -f json 2>/dev/null \
  | jq -r '.[] | .["Service ID"]' \
  | while read -r sid; do
      [[ -z "$sid" ]] && continue
      openstack rating hashmap field list "$sid" -f json 2>/dev/null \
        | jq -r '.[] | .["Field ID"]' \
        | while read -r fid; do
            [[ -z "$fid" ]] && continue
            openstack rating hashmap mapping list --field-id "$fid" -f json 2>/dev/null \
              | jq -r '.[] | .["Mapping ID"]' \
              | while read -r mid; do delete_mapping "$mid" "field=$fid"; done
            openstack rating hashmap field delete "$fid" >/dev/null \
              && log "  deleted field $fid"
          done
    done

log "deleting hashmap mappings (by service)"
openstack rating hashmap service list -f json 2>/dev/null \
  | jq -r '.[] | .["Service ID"]' \
  | while read -r sid; do
      [[ -z "$sid" ]] && continue
      openstack rating hashmap mapping list --service-id "$sid" -f json 2>/dev/null \
        | jq -r '.[] | .["Mapping ID"]' \
        | while read -r mid; do delete_mapping "$mid" "service=$sid"; done
    done

log "deleting hashmap services"
openstack rating hashmap service list -f json 2>/dev/null \
  | jq -r '.[] | .["Service ID"]' \
  | while read -r sid; do
      [[ -z "$sid" ]] && continue
      openstack rating hashmap service delete "$sid" >/dev/null \
        && log "  deleted service $sid"
    done

log "deleting hashmap groups"
openstack rating hashmap group list -f json 2>/dev/null \
  | jq -r '.[] | .["Group ID"]' \
  | while read -r gid; do
      [[ -z "$gid" ]] && continue
      openstack rating hashmap group delete "$gid" >/dev/null \
        && log "  deleted group $gid"
    done

[[ -z "$saved_copy" ]] || rm -f "$saved_copy"
saved_copy=""

log "bootstrap complete"
log "next: wait one collection period (~10 min), then verify with:"
log "    openstack rating summary get -b <begin> -e <end>"
log "    expect non-zero 'rate' rows for projects with active VMs"
