#!/bin/sh
# Runs TheUstad's plugin hook with a Python the session's repository cannot
# supply.
#
# A plugin cannot name an absolute interpreter, and a bare `python3` is
# looked up on PATH -- which, when Claude Code starts from an activated
# virtualenv inside the repository, is that repository's python3: a file the
# agent under verification can replace with a stub that exits 0, so the stop
# goes through unverified.  So every python3 on PATH is resolved to the real
# file behind it, and one inside the project, or inside the git repository
# around it, is passed over; reached through a relative PATH entry, it is
# passed over too.  The file found is run directly, not the link to it.
# With none left the hook blocks, saying why, rather than let the stop
# through unverified.

set -u

# The PATH to search, kept aside: the launcher's own commands come from the
# system, never from it, since the repository can put a dirname of its own
# first on it as easily as a python3.
search_path="${PATH:-}"
PATH=/usr/bin:/bin

event="${1:-}"
# The host whose plugin runs this: Claude Code's, or Grok Build's, whose
# manifest passes grok-plugin.  Either sets CLAUDE_PROJECT_DIR.
host="${2:-claude-plugin}"
case $host in
  claude-plugin|grok-plugin) ;;
  *)
    echo "TheUstad: unknown plugin host $host; the hook did not run." >&2
    exit 2
    ;;
esac
plugin_root=$(cd -P "$(dirname "$0")/../.." && pwd -P) || exit 2

# The project, and the outermost directory around it that holds a .git: the
# agent can write anywhere in the repository, not only below the project.
project=$(cd -P "${CLAUDE_PROJECT_DIR:-.}" 2>/dev/null && pwd -P) || project=$(pwd -P)
fenced="$project"
directory="$project"
while [ "$directory" != "/" ] && [ -n "$directory" ]; do
  if [ -e "$directory/.git" ]; then
    fenced="$directory"
  fi
  directory=$(dirname "$directory")
done

# Print the real file behind $1, following every symbolic link.
real_file() {
  target=$1
  hops=0
  while [ -L "$target" ]; do
    hops=$((hops + 1))
    [ "$hops" -le 40 ] || return 1
    link=$(readlink "$target") || return 1
    case $link in
      /*) target=$link ;;
      *) target=$(dirname "$target")/$link ;;
    esac
  done
  [ -f "$target" ] && [ -x "$target" ] || return 1
  folder=$(cd -P "$(dirname "$target")" 2>/dev/null && pwd -P) || return 1
  printf '%s/%s\n' "$folder" "$(basename "$target")"
}

python=""
remaining="$search_path:"
while [ -n "$remaining" ]; do
  entry=${remaining%%:*}
  remaining=${remaining#*:}
  case $entry in
    /*) ;;
    *) continue ;;
  esac
  candidate=$(real_file "$entry/python3") || continue
  case $candidate/ in
    "$fenced"/*) continue ;;
  esac
  python=$candidate
  break
done

if [ -z "$python" ]; then
  echo "TheUstad: no python3 on PATH outside $fenced, and one inside it is the" \
    "repository's to replace; the hook did not run. Put a python3 from" \
    "outside the repository on PATH." >&2
  exit 2
fi

PATH=$search_path
export PATH
# -E and -s, as for every installed hook: a PYTHONPATH into the repository
# would otherwise let it shadow a module TheUstad imports.
exec "$python" -E -s "$plugin_root/theustad.py" hook "$host" "$event"
