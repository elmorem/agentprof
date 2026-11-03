#!/bin/bash
# PostToolUse (Bash) hook: deliver pytest-watchdog notes to the Claude session they belong to.
# The watchdog (started by pytest-guard.sh) writes notes-<claude pid>.txt when it warns about or
# stops a runaway test run; exit 2 shows this hook's stderr to Claude after the command.
state="$HOME/.claude/hooks/state/pytest-watchdog"
compgen -G "$state/notes-*.txt" >/dev/null || exit 0   # fast path: nothing pending anywhere

# This session's Claude Code process: the nearest ancestor named "claude" or a version (2.1.317).
p=$PPID
for _ in 1 2 3 4 5 6 7 8; do
  c=$(ps -o comm= -p "$p" 2>/dev/null); c=${c##*/}
  if [[ "$c" =~ ^([0-9]+\.[0-9]+\.[0-9]+|claude)$ ]]; then
    f="$state/notes-$p.txt"
    [[ -s "$f" ]] || exit 0
    mv "$f" "$f.sending" 2>/dev/null || exit 0
    cat "$f.sending" >&2
    rm -f "$f.sending"
    exit 2
  fi
  p=$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ')
  [[ -z "$p" || "$p" -le 1 ]] && break
done
exit 0
