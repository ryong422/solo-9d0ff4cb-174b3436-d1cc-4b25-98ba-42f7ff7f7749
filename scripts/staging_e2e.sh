#!/usr/bin/env bash
# End-to-end staging/hotfix flow against a real uvicorn process.
#
#   1. publish an "old" and a "new" package
#   2. initialize staging from the old ZIP (flat files only)
#   3. save hotfixes while the upgrade is prepared
#   4. apply the delta, confirm untouched hotfixes survive
#   5. hit a conflict, confirm nothing changes
#   6. restart the server and confirm the new version is still active
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${PORT:-8766}"
DATA="$(mktemp -d /tmp/ci-staging-e2e-XXXXXX)"
export PYTHONPATH="$ROOT/.pylibs:$ROOT"
export CI_PACKAGER_DATA_DIR="$DATA"
BASE="http://127.0.0.1:$PORT"
PID=""
PY="${PYTHON:-python3}"

cleanup() {
  [ -n "$PID" ] && kill "$PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

start_server() {
  "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --no-access-log \
    >"$DATA/server.log" 2>&1 &
  PID=$!
  for _ in $(seq 1 100); do
    if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 0.1
  done
  echo "server failed to start"; cat "$DATA/server.log"; exit 1
}

publish() { # dir -> job id
  local dir="$1"
  local args=()
  while IFS= read -r -d '' f; do
    args+=(-F "files=@$f;filename=${f#"$dir"/}")
  done < <(find "$dir" -type f -print0 | sort -z)
  curl -fsS -X POST "$BASE/jobs" "${args[@]}" | jq -r .job_id
}

wait_job() {
  local id="$1"
  for _ in $(seq 1 200); do
    local state
    state=$(curl -fsS "$BASE/jobs/$id" | jq -r .state)
    if [ "$state" = "succeeded" ]; then return 0; fi
    if [ "$state" = "failed" ] || [ "$state" = "interrupted" ]; then
      echo "job $id ended as $state"; exit 1
    fi
    sleep 0.1
  done
  echo "job $id did not settle"; exit 1
}

echo "== data dir: $DATA"
start_server
echo "server pid=$PID"

mkdir -p "$DATA/old/nested" "$DATA/new"
printf 'keep\n' >"$DATA/old/keep.txt"
printf 'old\n' >"$DATA/old/replace.txt"
printf 'gone\n' >"$DATA/old/delete.txt"
printf 'nested\n' >"$DATA/old/nested/ignored.txt"   # skipped: not flat
printf 'keep\n' >"$DATA/new/keep.txt"
printf 'new\n' >"$DATA/new/replace.txt"
printf 'fresh\n' >"$DATA/new/added.txt"

OLD=$(publish "$DATA/old"); wait_job "$OLD"
NEW=$(publish "$DATA/new"); wait_job "$NEW"
echo "old=$OLD new=$NEW"

echo "-- 1) initialize staging from the old ZIP"
curl -fsS -X POST "$BASE/staging/init" -H 'content-type: application/json' \
  -d "{\"job_id\":\"$OLD\"}" | jq -c '{job_id,file_count,names:[.files[].name]}'

echo "-- 2) save hotfixes while preparing the upgrade"
printf 'hotfixed keep\n' >"$DATA/keep.hot"
printf 'ops hotfix\n' >"$DATA/ops.hot"
curl -fsS -X PUT "$BASE/staging/files/keep.txt" \
  -F "file=@$DATA/keep.hot;filename=keep.txt" | jq -c '{job_id,file_count}'
curl -fsS -X PUT "$BASE/staging/files/ops.cfg" \
  -F "file=@$DATA/ops.hot;filename=ops.cfg" | jq -c '{job_id,file_count}'

echo "-- 3) upgrade: only the delta is applied"
curl -fsS -X POST "$BASE/staging/upgrade" -H 'content-type: application/json' \
  -d "{\"old_job_id\":\"$OLD\",\"new_job_id\":\"$NEW\"}" \
  | jq -c '{job_id,file_count,names:[.files[].name]}'
for f in keep.txt replace.txt added.txt ops.cfg; do
  echo -n "  $f: "; curl -fsS "$BASE/staging/files/$f"; echo
done
[ "$(curl -fsS "$BASE/staging/files/keep.txt")" = "hotfixed keep" ] || { echo "hotfix lost"; exit 1; }
[ "$(curl -fsS "$BASE/staging/files/replace.txt")" = "new" ] || { echo "replacement missing"; exit 1; }
[ "$(curl -fsS "$BASE/staging/files/added.txt")" = "fresh" ] || { echo "addition missing"; exit 1; }
[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/staging/files/delete.txt")" = "404" ] || { echo "deletion missing"; exit 1; }

echo "-- 4) re-submitting the same upgrade only reports the current state"
curl -fsS -X POST "$BASE/staging/upgrade" -H 'content-type: application/json' \
  -d "{\"old_job_id\":\"$OLD\",\"new_job_id\":\"$NEW\"}" | jq -c '{job_id,file_count}'

echo "-- 5) conflict: a hotfix blocks a file the next package deletes; nothing changes"
mkdir -p "$DATA/new2"
printf 'keep\n' >"$DATA/new2/keep.txt"
printf 'fresh\n' >"$DATA/new2/added.txt"
printf 'v2\n' >"$DATA/new2/extra.txt"
NEW2=$(publish "$DATA/new2"); wait_job "$NEW2"
BEFORE_STATE=$(curl -fsS "$BASE/staging")
printf 'local replace\n' >"$DATA/local.hot"
curl -fsS -X PUT "$BASE/staging/files/replace.txt" \
  -F "file=@$DATA/local.hot;filename=replace.txt" >/dev/null
CODE=$(curl -sS -o "$DATA/conflict.json" -w '%{http_code}' \
  -X POST "$BASE/staging/upgrade" -H 'content-type: application/json' \
  -d "{\"old_job_id\":\"$NEW\",\"new_job_id\":\"$NEW2\"}")
echo "status=$CODE body=$(jq -c . "$DATA/conflict.json")"
[ "$CODE" = "409" ] || { echo "expected 409"; exit 1; }
[ "$(curl -fsS "$BASE/staging/files/replace.txt")" = "local replace" ] || { echo "conflict mutated staging"; exit 1; }
[ "$(curl -fsS "$BASE/staging" | jq -r .job_id)" = "$NEW" ] || { echo "conflict switched job"; exit 1; }
[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/staging/files/extra.txt")" = "404" ] || { echo "partial upgrade applied"; exit 1; }

echo "-- 6) restart keeps the new version"
BEFORE=$(curl -fsS "$BASE/staging")
kill -9 "$PID"; wait "$PID" 2>/dev/null || true
start_server
echo "server restarted pid=$PID"
AFTER=$(curl -fsS "$BASE/staging")
[ "$(echo "$AFTER" | jq -r .job_id)" = "$NEW" ] || { echo "wrong job after restart"; exit 1; }
[ "$(echo "$BEFORE" | jq -r '.files|map(.sha256)|join(",")')" = \
  "$(echo "$AFTER" | jq -r '.files|map(.sha256)|join(",")')" ] || { echo "file summary changed"; exit 1; }
echo "$AFTER" | jq -c '{job_id,file_count}'

echo "-- 7) docs reachable"
curl -fsS -o /dev/null -w 'docs=%{http_code}\n' "$BASE/docs"
curl -fsS "$BASE/openapi.json" | jq -r '.paths|keys[]' | grep staging

echo "STAGING E2E OK ($DATA)"
