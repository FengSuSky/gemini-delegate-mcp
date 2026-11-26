#!/usr/bin/env bash
# Test double for run_delegate.sh: same command line, canned behaviour.
#
#   --role coder      succeed after ${STUB_SLEEP:-1}s with a Claude-Code-shaped result
#   --role fail       write a run_delegate.sh failure report and exit 1
#   --role hang       spawn a grandchild and sleep, to exercise the timeout kill
#   --resolve-only    answer with a fixed target
set -euo pipefail

role=""
brief=""
out=""
fallback=""
test_cmd=""
resume=""
keep="0"
resolve=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --role) role="$2"; shift 2 ;;
    --dir) shift 2 ;;
    --brief) brief="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    --timeout) shift 2 ;;
    --resume) resume="$2"; shift 2 ;;
    --keep-session) keep="1"; shift 1 ;;
    --fallback) fallback="$2"; shift 2 ;;
    --test-cmd) test_cmd="$2"; shift 2 ;;
    --resolve-only) resolve="1"; shift 1 ;;
    *) echo "stub_delegate.sh: unexpected argument '$*'" >&2; exit 2 ;;
  esac
done

if [[ -n "$resolve" ]]; then
  printf '{"target":"%s","harness":"stub","model":"stub-model","mode":"default","base_url":"","api_key_env":""}\n' "$role"
  exit 0
fi

printf 'role=%s\nfallback=%s\ntest_cmd=%s\nresume=%s\nkeep=%s\nbrief_bytes=%s\n' \
  "$role" "${fallback:-<unset>}" "${test_cmd:-<unset>}" "${resume:-}" "$keep" "$(wc -c < "$brief" | tr -d ' ')" \
  > "$(dirname "$out")/stub-args.txt"
echo "stub delegate stderr noise" >&2

case "$role" in
  fail)
    cat > "$out" <<'JSON'
{"status":"failed","target":"fail","attempts":[{"target":"fail","harness":"stub","model":"stub-model","exit_code":1,"reason":"quota or API error: 429"}],"next":"Every channel failed. Fix the channel and rerun the same command to retry."}
JSON
    exit 1
    ;;
  hang)
    sleep 3007 &
    sleep 600
    ;;
esac

sleep "${STUB_SLEEP:-1}"
printf '{"type":"result","subtype":"success","is_error":false,"num_turns":3,"duration_ms":1200,"total_cost_usd":0,"session_id":"stub-session-123","permission_denials":[],"result":"%s"}\n' \
  "$(python3 -c 'import json, sys; print(json.dumps(sys.stdin.read())[1:-1], end="")' < "$brief")" > "$out"
