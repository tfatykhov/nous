#!/bin/bash
# Give the workspace's group the rights each file's owner has, so that the users of the image that share the
# group (Dockerfile: claude-runner) can edit each other's files. New files get them from the process umask and the
# folders' set-group-id bit. Safe to run again.
#
#   docker exec -i -u 0 nous-agent bash -s < scripts/ops/share_workspace.sh
#
# Arguments, all optional: the folder, the group, and the user the agent's commands run as (NOUS_COMMAND_USER). With
# that user it runs only while the application is stopped (which ends the Claude Code jobs too), in a container of
# its own on the same volume:
#
#   docker compose stop nous && docker compose run --rm --no-deps -T -u 0 --entrypoint bash nous \
#     -s -- /tmp/nous-workspace claude-runner nous-shell < scripts/ops/share_workspace.sh
#
# Then the entries at the top belong to it, so that its commands can rename and remove them, and nobody else writes
# the top. Not handed over: the folders the application reads instructions, results or assets from, hidden entries,
# the repositories of the jobs, links, and what is open to its owner only. The old job folders, the archive and the
# clean-up's log and lock go to the jobs' user (the owner of .claude-home), who cleans them up.
#
# A file or folder that is open to its owner only stays so. The application's own folders (attachments, goals,
# browser-task) stay readable and are written by the application only; the job folder is written by its group only; an
# entry at the top is renamed or removed by its owner only.
set -euo pipefail

workspace="${1:-/tmp/nous-workspace}"
group="${2:-claude-runner}"
user="${3:-}"
workspace="${workspace%/}"
jobs="$workspace/claude-jobs"
own=("$workspace/attachments" "$workspace/goals" "$workspace/browser-task")
# The application's too, but written by the group: made here so that no other user makes them first.
kept=(intentions dag-status skills plugins companion-assets heartbeat)
hidden=(.nous-undo .nous-reviews)

[ -d "$workspace" ] && [ ! -L "$workspace" ] || { echo "not a folder: $workspace" >&2; exit 1; }
if [ -n "$user" ]; then
  id -u "$user" > /dev/null
  if grep -qs 'nous\.main' /proc/[0-9]*/cmdline; then
    echo "the application is running here: stop it first and run this in a container of its own (see the top of this script)" >&2
    exit 1
  fi
fi
fixed=("$jobs" "${own[@]}")
[ -z "$user" ] || fixed+=("${kept[@]/#/$workspace/}" "${hidden[@]/#/$workspace/}")
for folder in "${fixed[@]}"; do
  [ ! -L "$folder" ] || { echo "a link, not a folder: $folder" >&2; exit 1; }
done

# Made here if missing: a new folder at the top would pass the shared group on.
mkdir -p "${own[@]}"
linked="$(find "${own[@]}" -xdev \( -type l -o -type f -links +1 \) -print)"
[ -z "$linked" ] || { printf 'links in the application'"'"'s own folders, look at them first:\n%s\n' "$linked" >&2; exit 1; }

if [ -n "$user" ]; then
  (cd "$workspace" && mkdir -p "${kept[@]}" && mkdir -p "${hidden[@]}" && chmod 0700 "${hidden[@]}")
  chmod o-w "$workspace"
fi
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

if [ -n "$user" ]; then
  chown "$(id -u)" "${kept[@]/#/$workspace/}" "${hidden[@]/#/$workspace/}"
  if [ -d "$jobs/.claude-home" ]; then
    find "$jobs" -xdev -mindepth 1 \( -path "$jobs/job-*" -o -path "$jobs/archive" -o -path "$jobs/archive/*" \
      -o -path "$jobs/gc.log" -o -path "$jobs/.gc.lock" \) -user "$(id -u)" ! \( -type f -links +1 \) \
      -exec chown -h "$(stat -c %u "$jobs/.claude-home")" {} +
  fi
  [ ! -d "$jobs" ] || chown "$(id -u)" "$jobs"
  keep=(! -name '.*')
  for folder in "${fixed[@]}"; do keep+=(! -path "$folder"); done
  if [ -f "$jobs/repos.json" ]; then
    while IFS= read -r repo; do
      repo="${repo#*"$workspace/"}"
      keep+=(! -path "$workspace/${repo%%/*}")
    done < <(grep -o '"/[^"]*"' "$jobs/repos.json" | tr -d '"' | grep -F "$workspace/" || true)
  fi
  # A link, a file with a second name and an entry open to its owner only stay as they are.
  find "$workspace" -mindepth 1 -maxdepth 1 "${keep[@]}" -perm /077 \( -type d -o -type f -links 1 \) \
    -exec chown -h "$user" {} +
fi

echo "shared with $group; open to their owner only, left as they are: $(find "$workspace" -xdev \( "${private[@]}" \) -prune -print | wc -l)"
