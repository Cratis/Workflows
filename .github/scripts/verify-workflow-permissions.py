#!/usr/bin/env python3
# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Require explicit, read-only workflow tokens unless the caller documents an exception.

Exit codes: 0 ran clean, 1 found violations, 2 could not run.
"""
import argparse
from pathlib import Path
import re
import sys
import tempfile

try:
    import yaml
except ImportError:
    yaml = None

WORKFLOW_SUFFIXES = (".yml", ".yaml")
ALLOWLIST = "workflow-permissions"
WORKFLOW_FILE = re.compile(r"[^/\\\r\n]+\.ya?ml")
JOB_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


class CouldNotRun(Exception):
    pass


def read_yaml(path):
    if path.is_symlink() or not path.is_file():
        raise CouldNotRun(f"{path.name!r}: expected a regular file")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as error:
        # Do not echo the offending YAML; it can include caller data.
        mark = getattr(error, "problem_mark", None)
        location = f" at line {mark.line + 1}" if mark else ""
        raise CouldNotRun(f"{path.name!r}: invalid YAML{location}") from error


def load_allowlist(github_directory, findings):
    paths = [github_directory / f"{ALLOWLIST}{suffix}" for suffix in WORKFLOW_SUFFIXES]
    paths = [path for path in paths if path.exists() or path.is_symlink()]
    if not paths:
        return set()
    if len(paths) > 1:
        findings.append(f"{ALLOWLIST}: keep only one of the .yml and .yaml files")
        return set()
    return parse_allowlist(paths[0], findings)


def parse_allowlist(path, findings):
    entries = read_yaml(path)
    if not isinstance(entries, list):
        findings.append(f"{path.name}: expected a list of exceptions")
        return set()

    allowed = set()
    for index, entry in enumerate(entries, start=1):
        try:
            allowed.update(grants_for(entry))
        except ValueError as error:
            findings.append(f"{path.name} entry {index}: {error}")
    return allowed


def grants_for(entry):
    if not isinstance(entry, dict) or entry.keys() - {"workflow", "jobs", "reason"}:
        raise ValueError("expected workflow, reason, and optional jobs")
    workflow = entry.get("workflow")
    if not isinstance(workflow, str) or not WORKFLOW_FILE.fullmatch(workflow):
        raise ValueError("workflow must be a .yml or .yaml filename")
    reason = entry.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{workflow}: a non-empty reason is required")
    if "jobs" not in entry:
        return {(workflow, None)}
    jobs = entry["jobs"]
    if not valid_job_list(jobs):
        raise ValueError(f"{workflow}: jobs must be a non-empty list of job IDs")
    return {(workflow, job) for job in jobs}


def valid_job_list(jobs):
    return isinstance(jobs, list) and bool(jobs) and all(
        isinstance(job, str) and JOB_ID.fullmatch(job) for job in jobs)


def is_reusable_only(document):
    # PyYAML's YAML 1.1 loader parses an unquoted `on:` as the boolean True.
    triggers = document.get("on", document.get(True))
    if isinstance(triggers, str):
        return triggers == "workflow_call"
    if isinstance(triggers, (dict, list)):
        return bool(triggers) and all(trigger == "workflow_call" for trigger in triggers)
    return False


def permission_findings(location, value, write_allowed):
    if not write_allowed and requests_write(value):
        yield f"{location}: write permissions require an allow-list entry"
    if isinstance(value, dict):
        if not valid_permissions_map(value):
            yield f"{location}: invalid permissions map"
    elif value not in ("read-all", "write-all"):
        yield f"{location}: permissions must be a map, read-all, or write-all"


def requests_write(value):
    return value == "write-all" or (isinstance(value, dict) and "write" in value.values())


def valid_permissions_map(value):
    return all(isinstance(scope, str) and access in ("read", "write", "none")
               for scope, access in value.items())


def workflow_findings(name, document, allowed):
    # Quote caller filenames so line breaks cannot emit GitHub Actions commands.
    if "permissions" in document:
        yield from permission_findings(repr(name), document["permissions"], (name, None) in allowed)
    else:
        yield f"{name!r}: missing top-level permissions block"
    for job, value in job_permissions(name, document):
        yield from permission_findings(f"{name!r} job {job!r}", value, (name, job) in allowed)


def job_permissions(name, document):
    jobs = document.get("jobs", {})
    if not isinstance(jobs, dict) or not all(isinstance(job, dict) for job in jobs.values()):
        raise CouldNotRun(f"{name!r}: jobs are not YAML mappings")
    for job_id, job in jobs.items():
        if "permissions" in job:
            yield job_id, job["permissions"]


def scan(directory):
    workflows = sorted(path for path in directory.iterdir() if path.suffix in WORKFLOW_SUFFIXES)
    if not workflows:
        raise CouldNotRun(f"{directory}: no workflow YAML files found")
    findings = []
    allowed = load_allowlist(directory.parent, findings)
    checked = 0
    for path in workflows:
        document = read_yaml(path)
        if not isinstance(document, dict):
            raise CouldNotRun(f"{path.name!r}: workflow is not a YAML mapping")
        if not is_reusable_only(document):
            checked += 1
            findings.extend(workflow_findings(path.name, document, allowed))
    return checked, len(workflows) - checked, findings


def self_test():
    planted = {
        "missing.yml": "on: push\n",
        "write-all.yml": "on: [workflow_call, push]\npermissions: write-all\n",
        "job-write.yml": "on: push\npermissions: {}\njobs:\n  publish:\n    permissions:\n      contents: write\n",
    }
    clean = {"read.yml": "on: push\npermissions: read-all\n", "reusable.yml": "on: workflow_call\n"}
    with tempfile.TemporaryDirectory() as directory:
        workflows = Path(directory) / "workflows"
        workflows.mkdir()
        for name, text in (planted | clean).items():
            (workflows / name).write_text(text, encoding="utf-8")
        checked, exempt, findings = scan(workflows)
    reported = {finding.split(maxsplit=1)[0].rstrip(":") for finding in findings}
    if reported != {repr(name) for name in planted} or (checked, exempt) != (4, 1):
        print(f"self-test: expected findings for {sorted(planted)}; found {findings}", file=sys.stderr)
        return 1
    print(f"self-test: found all {len(planted)} planted violations; {len(clean)} clean files passed")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dir", type=Path, help="scan workflow YAML files and read the allow-list in the parent directory")
    mode.add_argument("--self-test", action="store_true", help="plant violations and fail unless every one is found")
    arguments = parser.parse_args(argv)
    if yaml is None:
        print("could not run: PyYAML is not installed", file=sys.stderr)
        return 2
    try:
        if arguments.self_test:
            return self_test()
        checked, exempt, findings = scan(arguments.dir)
    except (CouldNotRun, OSError, UnicodeError) as error:
        print(f"could not run: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - any crash must not read as "violations found" in report mode
        print(f"could not run: {type(error).__name__}", file=sys.stderr)
        return 2
    for finding in findings:
        print(finding)
    print(f"Checked {checked} workflow(s); {exempt} reusable-only; {len(findings)} violation(s).")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
