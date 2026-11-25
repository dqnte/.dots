#!/bin/sh

# claude status line hook, saves the plan limits for scripts/dash.py
# claude pipes its status json in on stdin after every reply. this keeps the
# latest one that carries rate_limits and prints nothing, so no status line
# is shown

dir=$HOME/.cache/dots
input=$(cat)

case $input in
    *'"rate_limits"'*)
        mkdir -p "$dir"
        printf '%s' "$input" > "$dir/claude-usage.json.$$" &&
            mv "$dir/claude-usage.json.$$" "$dir/claude-usage.json"
        ;;
esac
