#!/bin/bash
# Give the workspace's group the rights each file's owner has, so that the users of the image that share the
# group (Dockerfile: claude-runner) can edit each other's files. New files get them from the process umask and the
# folders' set-group-id bit. Safe to run again.
#
#   docker exec -i -u 0 nous-agent bash -s < scripts/ops/share_workspace.sh
#
# Arguments, both optional: the folder and the group. A file or folder that is open to its owner only stays so. The
# application's own folders (attachments, goals, browser-task) stay readable and are written by the application only;
# the job folder is written by its group only; an entry at the top is renamed or removed by its owner only.
set -euo pipefail

workspace="${1:-/tmp/nous-workspace}"
group="${2:-claude-runner}"
workspace="${workspace%/}"
jobs="$workspace/claude-jobs"
own=("$workspace/attachments" "$workspace/goals" "$workspace/browser-task")

[ -d "$workspace" ] && [ ! -L "$workspace" ] || { echo "not a folder: $workspace" >&2; exit 1; }
for folder in "$jobs" "${own[@]}"; do
  [ ! -L "$folder" ] || { echo "a link, not a folder: $folder" >&2; exit 1; }
done

# Made here if missing: a new folder at the top would pass the shared group on.
mkdir -p "${own[@]}"
linked="$(find "${own[@]}" -xdev \( -type l -o -type f -links +1 \) -print)"
[ -z "$linked" ] || { printf 'links in the application'"'"'s own folders, look at them first:\n%s\n' "$linked" >&2; exit 1; }

chown "$(id -u)" "$workspace"
chmod +t "$workspace"
for path in "$jobs" "$jobs/runner.sh"; do
  if [ -e "$path" ] && [ ! -L "$path" ]; then chmod o-w "$path"; fi
done
find "${own[@]}" -xdev -exec chown "$(id -u):$(id -g)" {} + -exec chmod go-w,g-s {} +

# Claude Code's own settings folder belongs to the job user alone.
if [ -d "$jobs/.claude-home" ] && [ ! -L "$jobs/.claude-home" ]; then chmod 0700 "$jobs/.claude-home"; fi

private=(! -path "$workspace" ! -type l ! -perm /077)
find "$workspace" -xdev \( "${private[@]}" \) -prune -o -path "$jobs/runner.sh" -prune -o \
  \( -path "${own[0]}" -o -path "${own[1]}" -o -path "${own[2]}" \) -prune -o \
  \( -type d -exec chgrp "$group" {} + -exec chmod g=u,g+s {} + \) -o \
  \( -type f -exec chgrp "$group" {} + -exec chmod g=u {} + \)

echo "shared with $group; open to their owner only, left as they are: $(find "$workspace" -xdev \( "${private[@]}" \) -prune -print | wc -l)"
