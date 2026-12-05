#!/usr/bin/env bash
# Test double for run_delegate.sh: same command line, canned behaviour.
#
#   --role coder      succeed after ${STUB_SLEEP:-1}s with a Claude-Code-shaped result
#   --role fail       write a run_delegate.sh failure report and exit 1
#   --role hang       spawn a grandchild (its pid in <out>.grandchild.pid) and sleep, to exercise the
#                     timeout and cancel kills
#   --resolve-only    answer with a fixed target
#   --worktree [--worktree-name <n>]  pretend to create a worktree: log "[DELEGATE] worktree: <path>"
#                     to stderr and record worktree_path in the result JSON
#   --help            print the flags run_delegate.sh accepts and exit (check_config probes this)
#
#   STUB_SLEEP    seconds the coder role works before writing its result
#   STUB_OUTCOME  when set, the result ends with "STATUS: <value>" (try "Partial" or "**blocked**")
#   STUB_EVENTS   "0" writes no event stream (the claude harness streams one, agy does not)
#   STUB_OMIT_FLAGS  space- or comma-separated flags --help must leave out, to test compatibility checks
set -euo pipefail

role=""
brief=""
out=""
fallback=""
test_cmd=""
resume=""
session_id=""
keep="0"
no_skills="0"
strict_mcp="0"
worktree=""
worktree_name=""
resolve=""
show_help="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) show_help="1"; shift 1 ;;
    --role) role="$2"; shift 2 ;;
    --dir) shift 2 ;;
    --brief) brief="$2"; shift 2 ;;
    --out) out="$2"; shift 2 ;;
    --timeout) shift 2 ;;
    --resume) resume="$2"; keep="1"; shift 2 ;;
    --keep-session) keep="1"; shift 1 ;;
    --session-id) session_id="$2"; keep="1"; shift 2 ;;
    --no-skills) no_skills="1"; shift 1 ;;
    --strict-mcp) strict_mcp="1"; shift 1 ;;
    --worktree) worktree="1"; shift 1 ;;
    --worktree-name) worktree_name="$2"; shift 2 ;;
    --fallback) fallback="$2"; shift 2 ;;
    --test-cmd) test_cmd="$2"; shift 2 ;;
    --resolve-only) resolve="1"; shift 1 ;;
    *) echo "stub_delegate.sh: unexpected argument '$*'" >&2; exit 2 ;;
  esac
done

if [[ "$show_help" == "1" ]]; then
  omitted=" ${STUB_OMIT_FLAGS:-} "
  omitted="${omitted//,/ }"
  for flag in --role --dir --brief --out --resolve-only --test-cmd --fallback --timeout \
    --session-id --resume --keep-session --no-skills --strict-mcp --worktree --worktree-name; do
    if [[ "$omitted" != *" $flag "* ]]; then
      printf '  %s\n' "$flag"
    fi
  done
  exit 0
fi

if [[ -n "$resolve" ]]; then
  printf '{"target":"%s","harness":"stub","model":"stub-model","mode":"default","base_url":"","api_key_env":""}\n' "$role"
  exit 0
fi

task_dir="$(dirname "$out")"
printf 'role=%s\nfallback=%s\ntest_cmd=%s\nresume=%s\nsession_id=%s\nkeep=%s\nno_skills=%s\nstrict_mcp=%s\nworktree=%s\nworktree_name=%s\nbrief_bytes=%s\n' \
  "$role" "${fallback:-<unset>}" "${test_cmd:-<unset>}" "${resume:-}" "${session_id:-}" "$keep" "$no_skills" "$strict_mcp" \
  "${worktree:-<unset>}" "${worktree_name:-<unset>}" \
  "$(wc -c < "$brief" | tr -d ' ')" > "${task_dir}/stub-args.txt"
echo "stub delegate stderr noise" >&2

# Mimic run_delegate.sh's worktree handling: log the path early (runner.log picks it up
# mid-run) and record worktree_path in the result JSON.
wt_extra=""
if [[ "$worktree" == "1" ]]; then
  wt_path="${task_dir}/.trees/${worktree_name:-auto}"
  echo "[DELEGATE] worktree: $wt_path" >&2
  wt_extra=",\"worktree_path\":\"${wt_path}\""
fi

case "$role" in
  fail)
    cat > "$out" <<'JSON'
{"status":"failed","target":"fail","attempts":[{"target":"fail","harness":"stub","model":"stub-model","exit_code":1,"reason":"quota or API error: 429"}],"next":"Every channel failed. Fix the channel and rerun the same command to retry."}
JSON
    exit 1
    ;;
  hang)
    sleep 3007 &
    echo $! > "${out}.grandchild.pid"  # what a timeout or cancel must take down with the rest
    sleep 600
    ;;
esac

# The claude harness streams its tool calls next to the result file. The last line is cut short
# on purpose, the way one still being written would be.
if [[ "${STUB_EVENTS:-1}" != "0" ]]; then
  cat > "${out}.events.jsonl" <<'JSON'
{"type":"system","subtype":"init","session_id":"stub-session-123","tools":["Read","Edit","Bash"]}
{"type":"assistant","message":{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"text","text":"Reading the code before   changing\nanything."}]}}
{"type":"assistant","message":{"id":"msg_2","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_1","name":"Read","input":{"file_path":"server.py"}}]}}
{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","content":"...the file, with the word \"assistant\" in it...","is_error":false}]}}
{"type":"assistant","message":{"id":"msg_3","type":"message","role":"assistant","content":[{"type":"text","text":"Now the change itself."},{"type":"tool_use","id":"toolu_4","name":"Edit","input":{"file_path":"server.py","old_string":"a","new_string":"b"}}]}}
JSON
  printf '%s' '{"type":"assistant","message":{"role":"assistant","content":[{"type":"tool_use","id":"toolu_5","name":"Bash","input":{"command":"npm' >> "${out}.events.jsonl"
fi

sleep "${STUB_SLEEP:-1}"
result="$(python3 -c 'import json, sys; print(json.dumps(sys.stdin.read())[1:-1], end="")' < "$brief")"
if [[ -n "${STUB_OUTCOME:-}" ]]; then
  result="${result}\\n\\nSTATUS: ${STUB_OUTCOME}"
fi
printf '{"type":"result","subtype":"success","is_error":false,"num_turns":3,"duration_ms":1200,"total_cost_usd":0,"session_id":"%s","permission_denials":[],"result":"%s"%s}\n' \
  "${session_id:-${resume:-stub-session-123}}" "$result" "$wt_extra" > "$out"
