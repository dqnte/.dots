#!/bin/sh

# claude status line hook, saves claude's status for scripts/dash.py
# claude pipes its status json in on stdin after every reply. this keeps
#   the latest one that carries rate_limits, for the plan limits
#   the latest one of each session, in sessions/<session id>.json, for the
#   agent rows (context used, lines changed)
# and prints nothing, so no status line is shown. a session's file goes once
# it has had no reply for a week

dir=$HOME/.cache/dots
input=$(cat)

case $input in
    *'"rate_limits"'*)
        mkdir -p "$dir"
        printf '%s' "$input" > "$dir/claude-usage.json.$$" &&
            mv "$dir/claude-usage.json.$$" "$dir/claude-usage.json"
        ;;
esac

# only ids made of hex and dashes, so the id can't reach outside the folder
id=$(printf '%s' "$input" | sed -n 's/.*"session_id" *: *"\([0-9A-Fa-f-]\{1,64\}\)".*/\1/p' | head -n 1)
if [ -n "$id" ]; then
    mkdir -p "$dir/sessions"
    printf '%s' "$input" > "$dir/sessions/$id.json.$$" &&
        mv "$dir/sessions/$id.json.$$" "$dir/sessions/$id.json"
    find "$dir/sessions" -type f -name '*.json' -mtime +7 -exec rm -f {} + 2>/dev/null
fi
