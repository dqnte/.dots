#!/bin/bash

# ALIASES
alias k=kubectl
alias v="nvim"
alias pe='poetry run python'
alias pr='poetry run'
alias stay="caffeinate -d cmatrix"
alias clr=clear
alias x="xargs "
alias tree="sh ~/.dots/scripts/tree.sh"
alias tt="theme toggle"
alias clock="bash ~/.dots/scripts/clock.sh"
alias dash="python3 ~/.dots/scripts/dash.py"

alias ls="sh ~/.dots/scripts/fancy_ls.sh"
alias g="git"
alias gs="sh ~/.dots/scripts/gs.sh -p"
alias gl="sh ~/.dots/scripts/gl.sh"
alias gb="sh ~/.dots/scripts/gb.sh"
alias ga="sh ~/.dots/scripts/ga.sh"
alias gr="sh ~/.dots/scripts/gr.sh"
alias gc="g commit --no-verify -m "
alias gbk="sh ~/.dots/scripts/gbk.sh"
alias gch="gr | x g checkout"
alias grm="gr | x rm"
alias gcd='cd "$(gr | x dirname)"'
alias m="sh ~/.dots/scripts/m.sh"

alias gpop="sh ~/.dots/scripts/gpop.sh"
alias z="source ~/.dots/scripts/z_ls.sh"
alias zr="source ~/.dots/scripts/zr.sh"
alias zrm="zr | x rm"

alias ff="sh ~/.dots/scripts/ff.sh"
alias fg="git ls-files --others --exclude-standard --modified | fzf | xargs nvim"

alias TODO="v ~/TODO.md"
alias NOTES="v ~/NOTES.md"
alias notes="cd ~/notes"
alias dots="cd ~/.dots"

# docker aliases
alias d="docker"
alias dup="docker-compose up -d --build"
alias ddown="docker-compose down"
alias dfollow="docker ps --format 'table {{.ID}}\t{{.Names}}\t{{.CreatedAt}}\t{{.Ports}}' | tail -n +2 | fzf | awk '{print \$1}' | xargs docker logs --follow"

# claude aliases
alias c=claude
alias ch="c --model haiku"

# ⌥ arrow word movement
bindkey '\e[1;3D' backward-word # ⌥←
bindkey '\e[1;3C' forward-word # ⌥→
