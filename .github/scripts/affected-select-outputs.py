#!/usr/bin/env python3
# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Validate a CLI selection report before using it to skip work or accept a test run."""
import argparse
import json
import os
import subprocess
import sys


def read_selection(path):
    with open(path, encoding="utf-8") as handle:
        report = json.load(handle)
    projects, everything = report["projects"], report["runEverything"]
    if not isinstance(projects, list) or not isinstance(everything, bool):
        raise ValueError("invalid selection report shape")
    modes = [project["selection"]["mode"] for project in projects]
    if any(mode not in ("all", "filtered", "skip") for mode in modes):
        raise ValueError("invalid selection mode")
    return modes, everything


def confirm_empty(cli):
    result = subprocess.run([cli, "affected", "projects", "--output", "json-compact"],
                            stdout=subprocess.PIPE, text=True, check=True)
    projects = json.loads(result.stdout)
    if not isinstance(projects, list) or any(not isinstance(path, str) or not path for path in projects):
        raise ValueError("invalid project discovery report")
    if projects:
        raise ValueError("discovered test projects missing from the selection report")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report")
    parser.add_argument("cli", help="path to the verified Cratis CLI")
    parser.add_argument("--verify-run", action="store_true", help="require a usable report from an executed run")
    args = parser.parse_args()
    try:
        modes, everything = read_selection(args.report)
        if not modes:
            confirm_empty(args.cli)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("::error title=affected-tests::could not validate test selection against project discovery", file=sys.stderr)
        return 1
    if args.verify_run:
        return 0
    count = sum(mode != "skip" for mode in modes)
    text = f"run-tests={str(count > 0).lower()}\nrun-everything={str(everything).lower()}\ntest-projects={count}\n"
    if destination := os.environ.get("GITHUB_OUTPUT"):
        with open(destination, "a", encoding="utf-8") as handle:
            handle.write(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
