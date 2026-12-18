#!/bin/zsh
# confine.sh: run a command so it can write files only where it is told to (macOS, sandbox-exec).
#
#   confine.sh [--rw DIR]... [--state DIR]... [--board DIR] [--hide PATH]... [--hide-secrets] [--no-ssh]
#              -- command [args...]
#
# --rw DIR     a folder the command may change (the task's folder). If it is a git worktree, the
#              repository's own .git folder is added, so `git add` and `git commit` work.
# --state DIR  a folder the program keeps its own data in (sessions, caches).
# --board DIR the board's folder: only board.db and runs/ become writable there, never agents.json,
# checks/ or approvals/.
# --hide PATH  a file or folder the command may not read at all.
# --hide-secrets  the usual places for keys and tokens: ~/.ssh, ~/.aws, ~/.gnupg, ~/.kube, ~/.config/gh,
#              ~/.docker/config.json, ~/.netrc, ~/.npmrc, ~/.git-credentials, and every file named .env or .env.*
# --allow-writes  do not limit writing at all: for a program that has its own write limits (Codex, Claude Code)
#              and only needs --hide, --hide-secrets or --no-ssh here.
# --no-ssh     no outgoing connection to port 22, so no git push or pull over SSH.
# Temporary folders are always writable. Everything else on the disk is read-only for the command
# and for every program it starts. Reading is limited only by --hide and --hide-secrets. The login keychain stays readable.
emulate -L zsh
set -e
typeset -a allow hide
extra=""
writes=0
folder() {  # a folder name goes into the sandbox rules as text, so one that could end that text is refused
  local d=${1/#\~/$HOME}; d=${d:A}
  if [[ $d == *[\"\\$'\n']* ]]; then print -u2 "confine.sh: folder names with a quote, backslash or line break are refused: $1"; exit 64; fi
  print -r -- $d
}
while (( $# )); do
  case $1 in
    --rw) d=$(folder $2); allow+=("(subpath \"$d\")")
          g=$(git -C "$d" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) && allow+=("(subpath \"$(folder $g)\")")
          shift 2 ;;
    --state) allow+=("(subpath \"$(folder $2)\")"); shift 2 ;;
    --board) b=$(folder $2); allow+=("(literal \"$b/board.db\")" "(literal \"$b/board.db-wal\")" "(literal \"$b/board.db-shm\")" "(literal \"$b/board.db-journal\")" "(subpath \"$b/runs\")"); shift 2 ;;
    --hide) hide+=("(subpath \"$(folder $2)\")"); shift 2 ;;
    --hide-secrets)
      for d in .ssh .aws .gnupg .kube .config/gh .docker/config.json .netrc .npmrc .git-credentials; do hide+=("(subpath \"$(folder ~/$d)\")"); done
      hide+=('(regex #"/\.env(\.[^/]*)?$")'); shift ;;
    --allow-writes) writes=1; shift ;;
    --no-ssh) extra+=$'\n(deny network-outbound (remote tcp "*:22"))'; shift ;;
    --) shift; break ;;
    *) print -u2 "confine.sh: unknown option $1"; exit 64 ;;
  esac
done
(( $# )) || { print -u2 "confine.sh: no command after --"; exit 64 }
profile="(version 1)
(allow default)"
(( writes )) || profile+="
(deny file-write*)
(allow file-write* (subpath \"/dev\") (subpath \"/private/tmp\") (subpath \"/private/var/folders\") (subpath \"/private/var/tmp\")
  $allow)"
(( $#hide )) && profile+=$'\n'"(deny file-read* $hide)"
profile+=$extra
exec /usr/bin/sandbox-exec -p "$profile" "$@"
