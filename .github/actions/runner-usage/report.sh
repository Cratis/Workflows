#!/usr/bin/env bash
# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
#
# Reports what the job used of its runner: peak memory against the limit, how long the job stalled waiting for memory,
# and CPU time.
# Reads the container's own cgroup (v2) files and nothing else. Never fails the job.
set -uo pipefail

cgroup="${RUNNER_USAGE_CGROUP:-/sys/fs/cgroup}"
sizes="${RUNNER_USAGE_SIZES:-2,4,6,10}"
annotate="${RUNNER_USAGE_ANNOTATE:-true}"
output="${GITHUB_OUTPUT:-/dev/null}"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

field() { # field <file> <name>: the value of a "name value" line, or 0.
    awk -v name="$2" '$1 == name { print $2; found = 1 } END { if (!found) print 0 }' "$cgroup/$1" 2>/dev/null || echo 0
}

gib() { awk -v bytes="$1" 'BEGIN { printf "%.1f", bytes / 1073741824 }'; }

if [[ ! -r "$cgroup/memory.peak" ]]; then
    echo "Runner usage: no cgroup v2 memory accounting here, nothing to report."
    printf 'peak-bytes=\nlimit-bytes=\nlimit-hits=\nstalled-seconds=\n' >> "$output"
    exit 0
fi

peak="$(tr -d '[:space:]' < "$cgroup/memory.peak")"
limit="$(tr -d '[:space:]' < "$cgroup/memory.max" 2>/dev/null || echo max)"
hits="$(field memory.events max)"
kills="$(field memory.events oom_kill)"
cpu_seconds="$(awk -v usec="$(field cpu.stat usage_usec)" 'BEGIN { printf "%.0f", usec / 1000000 }')"
throttled="$(field cpu.stat nr_throttled)"

# Pressure stall information: the time tasks waited for memory. "some" is at least one task waiting, "full" is every task
# waiting at once, which is time the job made no progress at all. Absent on kernels without it.
stall() { # stall <some|full>: whole seconds, or empty without pressure accounting.
    [[ -r "$cgroup/memory.pressure" ]] || return 0
    awk -v kind="$1" '$1 == kind { for (i = 2; i <= NF; i++) if ($i ~ /^total=/) { sub(/^total=/, "", $i); printf "%.0f", $i / 1000000 } }' "$cgroup/memory.pressure" 2>/dev/null
}
stalled="$(stall some)"
stalled_fully="$(stall full)"

[[ "$peak" =~ ^[0-9]+$ ]] || peak=0
[[ "$limit" =~ ^[0-9]+$ ]] || limit=""

printf 'peak-bytes=%s\nlimit-bytes=%s\nlimit-hits=%s\nstalled-seconds=%s\n' "$peak" "$limit" "$hits" "$stalled" >> "$output"

if [[ -z "$limit" ]]; then
    line="Runner usage: memory peak $(gib "$peak") GiB (no limit), CPU ${cpu_seconds}s."
    echo "$line"
    echo "$line" >> "$summary"
    exit 0
fi

percent="$(awk -v peak="$peak" -v limit="$limit" 'BEGIN { printf "%.0f", 100 * peak / limit }')"
waited="not measured here"
[[ -n "$stalled" ]] && waited="${stalled}s (${stalled_fully:-0}s with every task waiting)"
line="Runner usage: memory peak $(gib "$peak") of $(gib "$limit") GiB (${percent}%), limit hit ${hits} times, killed ${kills} times, waited for memory ${waited}; CPU ${cpu_seconds}s, throttled ${throttled} times."
echo "$line"
echo "$line" >> "$summary"

[[ "$annotate" == true ]] || exit 0

# The peak counts page cache, which the kernel gives back for nothing: a job that writes many files reaches its limit
# without being short of memory. What costs time is waiting for memory, so that is what the warning is raised on.
if (( kills > 0 || ${stalled:-0} >= 30 )); then
    echo "::warning::This job was short of memory on its $(gib "$limit") GiB runner: it waited ${stalled:-0}s for memory and was killed ${kills} times. Move it up a runner size."
    exit 0
fi

# A quarter of the size stays free above the peak.
fits="$(awk -v peak="$peak" -v limit="$limit" -v sizes="$sizes" 'BEGIN {
    count = split(sizes, list, ",")
    for (i = 1; i <= count; i++) {
        bytes = list[i] * 1073741824
        if (bytes < limit && peak <= 0.75 * bytes) { print list[i]; exit }
    }
}')"
if [[ -n "$fits" ]]; then
    echo "::notice::This job peaked at $(gib "$peak") GiB on a $(gib "$limit") GiB runner. It fits a ${fits} GiB runner, with a quarter of that free."
fi
exit 0
