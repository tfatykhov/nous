#!/bin/bash
# Give the workspace's group the rights each file's owner has, so that the users of the image that share the
# group (Dockerfile: claude-runner) can edit each other's files. New files get them from the process umask and the
# folders' set-group-id bit. Safe to run again.
#
#   docker exec -i -u 0 nous-agent bash -s < scripts/ops/share_workspace.sh
#
# Arguments, both optional: the folder and the group. A file or folder that is open to its owner only stays so.
set -euo pipefail

workspace="${1:-/tmp/nous-workspace}"
group="${2:-claude-runner}"
jobs="$workspace/claude-jobs"

[ -d "$workspace" ] && [ ! -L "$workspace" ] || { echo "not a folder: $workspace" >&2; exit 1; }
[ ! -L "$jobs" ] || { echo "a link, not a folder: $jobs" >&2; exit 1; }

# Claude Code's own settings folder belongs to the job user alone.
if [ -d "$jobs/.claude-home" ] && [ ! -L "$jobs/.claude-home" ]; then chmod 0700 "$jobs/.claude-home"; fi

private=(! -path "$workspace" ! -type l ! -perm /077)
find "$workspace" -xdev \( "${private[@]}" \) -prune -o -path "$jobs/runner.sh" -prune -o \
  \( -type d -exec chgrp "$group" {} + -exec chmod g=u,g+s {} + \) -o \
  \( -type f -exec chgrp "$group" {} + -exec chmod g=u {} + \)

echo "shared with $group; open to their owner only, left as they are: $(find "$workspace" -xdev \( "${private[@]}" \) -prune -print | wc -l)"
