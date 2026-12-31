#!/usr/bin/env bash
# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
#
# Reports what the job used of its runner: peak memory against the limit, how often the limit was hit, and CPU time.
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
    printf 'peak-bytes=\nlimit-bytes=\nlimit-hits=\n' >> "$output"
    exit 0
fi

peak="$(tr -d '[:space:]' < "$cgroup/memory.peak")"
limit="$(tr -d '[:space:]' < "$cgroup/memory.max" 2>/dev/null || echo max)"
hits="$(field memory.events max)"
kills="$(field memory.events oom_kill)"
cpu_seconds="$(awk -v usec="$(field cpu.stat usage_usec)" 'BEGIN { printf "%.0f", usec / 1000000 }')"
throttled="$(field cpu.stat nr_throttled)"

[[ "$peak" =~ ^[0-9]+$ ]] || peak=0
[[ "$limit" =~ ^[0-9]+$ ]] || limit=""

printf 'peak-bytes=%s\nlimit-bytes=%s\nlimit-hits=%s\n' "$peak" "$limit" "$hits" >> "$output"

if [[ -z "$limit" ]]; then
    line="Runner usage: memory peak $(gib "$peak") GiB (no limit), CPU ${cpu_seconds}s."
    echo "$line"
    echo "$line" >> "$summary"
    exit 0
fi

percent="$(awk -v peak="$peak" -v limit="$limit" 'BEGIN { printf "%.0f", 100 * peak / limit }')"
line="Runner usage: memory peak $(gib "$peak") of $(gib "$limit") GiB (${percent}%), limit hit ${hits} times, killed ${kills} times; CPU ${cpu_seconds}s, throttled ${throttled} times."
echo "$line"
echo "$line" >> "$summary"

[[ "$annotate" == true ]] || exit 0

# The peak counts page cache, which the kernel gives back under pressure: a job at its limit is slowed before it is killed.
if (( kills > 0 || hits >= 100 )); then
    echo "::warning::This job ran at its runner's memory limit ($(gib "$limit") GiB, hit ${hits} times, killed ${kills} times). It is slower than it needs to be; move it up a runner size."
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
