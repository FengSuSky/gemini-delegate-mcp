#!/usr/bin/env bash
# Test double for the Claude Code CLI (`claude -p --output-format stream-json`).
#
# The role under test is selected through --model, so tests can point a role at a
# canned behaviour via config.json role_overrides:
#   stub / sonnet   succeed after ${STUB_SLEEP:-1}s, echoing the brief as the result
#   stub-fail       emit an is_error result event and exit 1
#   stub-hang       spawn a grandchild then sleep, to exercise timeout/cancel kills
#   stub-denied     succeed with permission_denials in the result event
#
# Flags mirror the server: -p, --model, --effort, --permission-mode,
# --permission-prompts, --output-format, --verbose,
# --exclude-dynamic-system-prompt-sections, --append-system-prompt, --session-id,
# --resume, --disable-slash-commands, --strict-mcp-config, --max-budget-usd,
# --allowedTools; plus --version and --help for --check-config.
#
#   STUB_SLEEP    seconds the coder model works before writing its result
#   STUB_OUTCOME  when set, the result ends with "STATUS: <value>"
#   STUB_EVENTS   "0" writes no event stream / result (exercises the log fallback)
#   STUB_RECORD_DIR  where to record <session>.args and <session>.grandchild.pid
set -euo pipefail

model=""
effort=""
permission_mode=""
allowed_tools=""
resume=""
session=""
no_skills="0"
strict_mcp="0"
budget="<unset>"
system_prompt=""
show_help="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -v|--version) echo "stub-claude 0.0.0 (test double)"; exit 0 ;;
    -h|--help) show_help="1"; shift 1 ;;
    -p|--print) shift 1 ;;
    --model) model="$2"; shift 2 ;;
    --effort) effort="$2"; shift 2 ;;
    --permission-mode) permission_mode="$2"; shift 2 ;;
    --permission-prompts) shift 2 ;;
    --output-format) shift 2 ;;
    --verbose) shift 1 ;;
    --exclude-dynamic-system-prompt-sections) shift 1 ;;
    --append-system-prompt) system_prompt="$2"; shift 2 ;;
    --session-id) session="$2"; shift 2 ;;
    -r|--resume) resume="$2"; shift 2 ;;
    --disable-slash-commands) no_skills="1"; shift 1 ;;
    --strict-mcp-config) strict_mcp="1"; shift 1 ;;
    --max-budget-usd) budget="$2"; shift 2 ;;
    --allowedTools|--allowed-tools) allowed_tools="$2"; shift 2 ;;
    *) echo "stub_claude.sh: unexpected argument '$1'" >&2; exit 2 ;;
  esac
done

if [[ "$show_help" == "1" ]]; then
  for flag in -p --model --effort --permission-mode --permission-prompts --output-format \
    --verbose --exclude-dynamic-system-prompt-sections --append-system-prompt --session-id \
    --resume --disable-slash-commands --strict-mcp-config --max-budget-usd --allowedTools; do
    printf '  %s\n' "$flag"
  done
  exit 0
fi

sid="${resume:-${session:-no-session}}"
record="${STUB_RECORD_DIR:-${TMPDIR:-/tmp}}"
mkdir -p "$record"

brief="$(cat)"
printf 'model=%s\neffort=%s\npermission_mode=%s\nallowed_tools=%s\nresume=%s\nsession_id=%s\nno_skills=%s\nstrict_mcp=%s\nmax_budget_usd=%s\ncwd=%s\nstdin_bytes=%s\nsystem_prompt_has_needs_input=%s\n' \
  "$model" "${effort:-<unset>}" "${permission_mode:-<unset>}" "${allowed_tools:-<unset>}" \
  "${resume:-}" "${session:-}" "$no_skills" "$strict_mcp" "$budget" "$(pwd)" "${#brief}" \
  "$([[ "$system_prompt" == *needs_input* ]] && echo 1 || echo 0)" > "${record}/${sid}.args"

case "$model" in
  stub-hang)
    sleep 3007 &
    echo $! > "${record}/${sid}.grandchild.pid"
    sleep 600
    ;;
esac

if [[ "${STUB_EVENTS:-1}" != "0" ]]; then
  printf '%s\n' \
    '{"type":"system","subtype":"init","session_id":"stub-session-123","tools":["Read","Edit","Bash"]}' \
    '{"type":"assistant","message":{"id":"msg_1","type":"message","role":"assistant","content":[{"type":"text","text":"Reading the code before   changing\nanything."}]}}' \
    '{"type":"assistant","message":{"id":"msg_2","type":"message","role":"assistant","content":[{"type":"tool_use","id":"toolu_1","name":"Read","input":{"file_path":"server.py"}}]}}' \
    '{"type":"user","message":{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","content":"...the file, with the word \"assistant\" in it...","is_error":false}]}}' \
    '{"type":"assistant","message":{"id":"msg_3","type":"message","role":"assistant","content":[{"type":"text","text":"Now the change itself."},{"type":"tool_use","id":"toolu_4","name":"Edit","input":{"file_path":"server.py","old_string":"a","new_string":"b"}}]}}'
  # A line still being written would be cut short; the parser must ignore it.
  printf '%s' '{"type":"assistant","message":{"role":"assistant","content":[{"type":"tool_use","id":"toolu_5","name":"Bash","input":{"command":"npm'
fi

sleep "${STUB_SLEEP:-1}"

if [[ "${STUB_EVENTS:-1}" == "0" ]]; then
  exit 0
fi

result_line="$(BRIEF="$brief" SID="$sid" OUTCOME="${STUB_OUTCOME:-}" MODEL="$model" python3 - <<'PY'
import json, os
brief = os.environ["BRIEF"]
outcome = os.environ.get("OUTCOME", "")
denied = os.environ.get("MODEL") == "stub-denied"
if os.environ.get("MODEL") == "stub-fail":
    event = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "num_turns": 1,
        "duration_ms": 50,
        "total_cost_usd": 0,
        "session_id": os.environ["SID"],
        "permission_denials": [],
        "result": "stub failure: quota or API error: 429",
    }
else:
    text = brief
    if outcome:
        text += "\n\nSTATUS: " + outcome
    event = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 3,
        "duration_ms": 1200,
        "total_cost_usd": 0,
        "session_id": os.environ["SID"],
        "permission_denials": (
            [{"tool_name": "Bash", "tool_input": {"command": "git push"}}] if denied else []
        ),
        "result": text,
    }
print(json.dumps(event))
PY
)"
printf '\n%s\n' "$result_line"

if [[ "$model" == "stub-fail" ]]; then
  exit 1
fi
exit 0
