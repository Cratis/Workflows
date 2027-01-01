# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Offline checks of the affected-tests workflow, its composite action and its two scripts.

The map write-back runs against real local git remotes, including a push that loses a race, because that
is where a bot loses work or rewrites history.
"""
from pathlib import Path
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = ROOT / ".github/workflows/affected-tests.yml"
ACTION = ROOT / ".github/actions/affected-cli/action.yml"
OUTPUTS_SCRIPT = ROOT / ".github/scripts/affected-select-outputs.py"
COMMIT_SCRIPT = ROOT / ".github/scripts/commit-affected-maps.sh"
PINNED = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
BASH = shutil.which("bash")
MAPS = ".cratis/affected/maps"


def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def triggers(document):
    # YAML 1.1 reads the bare key `on` as the boolean True.
    return document.get("on", document.get(True))


def all_steps(document):
    for name, job in document["jobs"].items():
        for step in job.get("steps", []):
            yield name, step


class WorkflowContract(unittest.TestCase):
    def test_is_reusable_and_requires_a_pinned_cli_version(self):
        call = triggers(workflow())["workflow_call"]
        self.assertTrue(call["inputs"]["cli-version"]["required"])
        self.assertNotIn("default", call["inputs"]["cli-version"])

    def test_runner_is_an_input_defaulting_to_a_hosted_runner(self):
        self.assertEqual(triggers(workflow())["workflow_call"]["inputs"]["runs-on"]["default"], "ubuntu-latest")

    def test_the_support_runner_is_empty_by_default_so_a_caller_that_omits_it_keeps_one_runner(self):
        self.assertEqual(triggers(workflow())["workflow_call"]["inputs"]["support-runs-on"]["default"], "")
        self.assertEqual(triggers(workflow())["workflow_call"]["inputs"]["aggregate-runs-on"]["default"], "")

    def test_every_job_has_a_timeout(self):
        for name, job in workflow()["jobs"].items():
            self.assertIn("timeout-minutes", job, name)

    def test_pull_request_runs_are_cancelled_but_merge_runs_are_not(self):
        concurrency = workflow()["concurrency"]
        self.assertEqual(concurrency["cancel-in-progress"], "${{ github.event_name == 'pull_request' }}")
        self.assertIn("github.ref", concurrency["group"])

    def test_permissions_are_minimal(self):
        document = workflow()
        self.assertEqual(document["permissions"], {"contents": "read", "packages": "read"})
        writers = [name for name, job in document["jobs"].items() if job.get("permissions", {}).get("contents") == "write"]
        self.assertEqual(writers, ["merge"])

    def test_every_job_but_the_merge_job_declares_read_only_contents(self):
        # A caller grants contents: write as the merge job's ceiling; a job without its own permissions would inherit it.
        for name, job in workflow()["jobs"].items():
            if name != "merge":
                self.assertEqual(job.get("permissions"), {"contents": "read", "packages": "read"}, name)

    def test_every_job_runs_on_the_callers_runner(self):
        # A called workflow's jobs bill the caller, so a private caller must be able to keep every job off hosted runners.
        for name, job in workflow()["jobs"].items():
            # Only the jobs that build nothing may use another runner, and it falls back to the caller's.
            expected = "${{ inputs.support-runs-on || inputs.runs-on }}" if name in ("detect", "affected-tests") else "${{ inputs.runs-on }}"
            # The test job may run prebuilt tests, which need less than a build does; it falls back to the caller's runner too.
            expected = "${{ inputs.test-runs-on || inputs.runs-on }}" if name == "test" else expected
            # The aggregator checks out nothing, so a caller may give it the lightest runner of all.
            expected = "${{ inputs.aggregate-runs-on || inputs.support-runs-on || inputs.runs-on }}" if name == "affected-tests" else expected
            self.assertEqual(job["runs-on"], expected, name)

    def test_prebuilt_tests_and_shards_are_opt_in_so_a_caller_that_omits_them_keeps_one_building_job(self):
        document = workflow()
        inputs = triggers(document)["workflow_call"]["inputs"]
        self.assertEqual(inputs["prebuilt-artifact"]["default"], "")
        self.assertEqual(inputs["test-shards"]["default"], 1)
        self.assertEqual(inputs["test-runs-on"]["default"], "")
        test = document["jobs"]["test"]
        self.assertEqual(test["strategy"], {"fail-fast": False, "matrix": {"shard": "${{ fromJson(needs.detect.outputs.shards || fromJSON(inputs.selection || '{}').shards) }}"}},
                         "A failing shard never cancels the others: each runs classes no other shard runs")
        self.assertTrue(test["name"].startswith("Test${{ inputs.test-shards > 1 && "), "One shard keeps the job name callers know")
        self.assertEqual(document["jobs"]["detect"]["outputs"]["shards"], "${{ steps.shards.outputs.shards }}")

    def test_prebuilt_tests_download_the_artifact_outside_the_workspace_and_restore_no_caches(self):
        steps = workflow()["jobs"]["test"]["steps"]
        names = [step.get("name", step.get("uses", "")) for step in steps]
        download = next(step for step in steps if step.get("name") == "Download the prebuilt test projects")
        self.assertEqual(download["if"], "inputs.prebuilt-artifact != ''")
        self.assertEqual(download["with"], {"name": "${{ inputs.prebuilt-artifact }}", "path": "${{ runner.temp }}/prebuilt"})
        self.assertLess(names.index("Download the prebuilt test projects"), names.index("Prepare the build"), "The prepare command puts the output in place")
        prepare = next(step for step in steps if step.get("name") == "Prepare the build")
        self.assertEqual(prepare["env"]["PREBUILT_DIRECTORY"], "${{ inputs.prebuilt-artifact != '' && format('{0}/prebuilt', runner.temp) || '' }}")
        nuget = next(step for step in steps if step.get("uses", "").split(" ")[0].endswith("/dotnet-cache"))
        self.assertEqual(nuget["if"], "inputs.prebuilt-artifact == ''")
        self.assertFalse([step for step in workflow()["jobs"]["merge"]["steps"] if "prebuilt" in json.dumps(step)], "The merge job always builds, under the collector")

    def test_the_test_job_reports_its_peak_memory_so_a_smaller_runner_can_be_judged(self):
        steps = workflow()["jobs"]["test"]["steps"]
        self.assertEqual(steps[-1]["name"], "Report the container's peak memory")
        self.assertEqual(steps[-1]["if"], "always()")
        # The aggregator checks out nothing, so it prints the figures itself.
        for job in ["detect", "test"]:
            report = [step for step in workflow()["jobs"][job]["steps"] if step.get("name") == "Report the container's peak memory"]
            self.assertEqual(len(report), 1, job)
            self.assertEqual(report[0]["uses"].split(" ")[0], "./.cratis-workflows/.github/actions/runner-usage", job)
            self.assertEqual(report[0]["if"], "always()", job)

    def test_third_party_actions_are_pinned_by_full_sha(self):
        for name, step in all_steps(workflow()):
            uses = step.get("uses")
            if uses and not uses.startswith(("Cratis/", "./")):
                self.assertRegex(uses, PINNED, f"{name}: {uses}")

    def test_a_caller_can_detect_early_and_hand_the_selection_to_the_test_call(self):
        document = workflow()
        call = document[True]["workflow_call"]
        self.assertEqual(call["inputs"]["detect-only"]["default"], False)
        self.assertEqual(call["inputs"]["selection"]["default"], "")
        self.assertEqual(set(call["outputs"]), {"mode", "run-tests", "base-sha", "merge-projects", "shards"})
        # A supplied selection replaces detection; a failed detection must never read as "nothing to run".
        self.assertEqual(document["jobs"]["detect"]["if"], "inputs.selection == ''")
        for name in ("test", "merge"):
            self.assertIn("needs.detect.result != 'failure'", document["jobs"][name]["if"])
            self.assertIn("!inputs.detect-only", document["jobs"][name]["if"])
        check = document["jobs"]["affected-tests"]["steps"][0]
        self.assertIn("selection input carries no mode", check["run"])
        self.assertIn("-detect", document["concurrency"]["group"])

    def test_one_aggregator_always_runs_and_waits_for_every_other_job(self):
        document = workflow()
        always = "always() && !inputs.detect-only"
        aggregators = [job for job in document["jobs"].values() if job.get("if") == always]
        self.assertEqual(len(aggregators), 1)
        others = set(document["jobs"]) - {name for name, job in document["jobs"].items() if job.get("if") == always}
        self.assertEqual(set(aggregators[0]["needs"]), others)
        script = aggregators[0]["steps"][0]["run"]
        self.assertIn("needs.*.result", aggregators[0]["steps"][0]["env"]["RESULTS"])
        self.assertIn("skipped", script)

    def test_the_merge_job_can_split_per_test_project_without_changing_the_default(self):
        document = workflow()
        call = triggers(document)["workflow_call"]["inputs"]
        self.assertIs(call["split-merge"]["default"], False)
        merge = document["jobs"]["merge"]
        self.assertFalse(merge["strategy"]["fail-fast"])
        projects = next(step for step in document["jobs"]["detect"]["steps"] if step.get("id") == "projects")
        self.assertIn("projects='[\"\"]'", projects["run"])

    def test_only_a_pull_request_can_skip_work(self):
        select = next(step for name, step in all_steps(workflow()) if step.get("id") == "select")
        self.assertIn('if [ "$MODE" != pr ]', select["run"])
        self.assertIn('echo "run-tests=true"', select["run"])

    def test_cli_is_installed_before_build_caches_and_preparation(self):
        for job in workflow()["jobs"].values():
            steps = job["steps"]
            installer = [i for i, step in enumerate(steps) if step.get("uses", "").endswith("/affected-cli")]
            for i, step in enumerate(steps):
                if step.get("uses", "").endswith("/dotnet-cache") or step.get("name") == "Prepare the build":
                    self.assertEqual(len(installer), 1)
                    self.assertLess(installer[0], i)

    def test_the_build_cache_is_opt_in_and_restored_after_node_and_before_the_build(self):
        document = workflow()
        inputs = triggers(document)["workflow_call"]["inputs"]
        self.assertEqual(inputs["build-cache"]["type"], "boolean")
        self.assertIs(inputs["build-cache"]["default"], False, "A repository that omits it must keep exactly the build it had")
        self.assertEqual(inputs["build-cache-flavor"]["default"], "")
        test_steps = document["jobs"]["test"]["steps"]
        names = [step.get("name", step.get("uses", "")) for step in test_steps]
        restore = next(step for step in test_steps if step.get("name") == "Restore the build cache")
        self.assertEqual(restore["if"], "inputs.build-cache && inputs.prebuilt-artifact == ''", "Prebuilt tests compile nothing")
        self.assertEqual(restore["uses"].split(" ")[0], "./.github/actions/build-cache", "The repository's own action, never one from the pinned workflows checkout")
        self.assertEqual(restore["with"], {"mode": "restore", "flavor": "${{ inputs.build-cache-flavor }}"})
        index = names.index("Restore the build cache")
        self.assertGreater(index, names.index("Setup node"), "Making a restored build current is a script that needs Node")
        self.assertLess(index, names.index("Select and run the tests"), "The build must find the restored outputs")

    def test_the_build_cache_is_restored_for_the_test_job_only(self):
        # The merge job runs every test with coverage and builds differently; it does not restore a cache it was not given a flavor for.
        merge_steps = workflow()["jobs"]["merge"]["steps"]
        self.assertFalse([step for step in merge_steps if step.get("name") == "Restore the build cache"])

    def test_self_hosted_setup_uses_a_writable_dotnet_directory(self):
        for name, step in all_steps(workflow()):
            if step.get("uses", "").startswith("actions/setup-dotnet@"):
                self.assertEqual(step["env"]["DOTNET_INSTALL_DIR"], "${{ runner.temp }}/dotnet", name)

    def test_each_cli_install_uses_its_jobs_provisioned_sdk(self):
        jobs = workflow()["jobs"]
        for name in ("detect", "test", "merge"):
            with self.subTest(job=name):
                steps = jobs[name]["steps"]
                setup = next(step for step in steps if step.get("uses", "").startswith("actions/setup-dotnet@"))
                installer = next(step for step in steps if step.get("uses", "").endswith("/affected-cli"))
                self.assertLess(steps.index(setup), steps.index(installer))
                self.assertEqual(setup["with"]["global-json-file"], "${{ inputs.global-json-file }}")
                self.assertEqual(installer["with"]["sdk-version"], f"${{{{ steps.{setup['id']}.outputs.dotnet-version }}}}")

    def test_no_inputs_are_interpolated_into_shell_scripts(self):
        for name, step in all_steps(workflow()):
            self.assertNotRegex(step.get("run", ""), r"\$\{\{\s*(inputs|github)\.", f"{name}: {step.get('name')}")

    def test_map_commits_do_not_skip_ci(self):
        code = "\n".join(line for line in COMMIT_SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
        for forbidden in ["[skip ci]", "--force", "rebase", "--amend", "reset --hard"]:
            self.assertNotIn(forbidden, code)

    def test_maps_are_only_written_from_the_merge_job(self):
        document = workflow()
        self.assertIn("== 'merge'", document["jobs"]["merge"]["if"])
        self.assertIn("== 'true'", document["jobs"]["test"]["if"])
        self.assertIn("!= 'merge'", document["jobs"]["test"]["if"])
        self.assertIn("!inputs.detect-only", document["jobs"]["test"]["if"])


class ActionContract(unittest.TestCase):
    def test_requires_an_exact_version(self):
        action = yaml.safe_load(ACTION.read_text())
        self.assertTrue(action["inputs"]["version"]["required"])
        self.assertTrue(action["inputs"]["sdk-version"]["required"])
        run = action["runs"]["steps"][0]["run"]
        self.assertIn("exact version", run)
        self.assertIn("--tool-path", run)

    def test_rejects_ranges_and_latest(self):
        script = yaml.safe_load(ACTION.read_text())["runs"]["steps"][0]["run"]
        pattern = re.search(r'=~ (\^.*\$)\ \]\]', script).group(1)
        for good in ["3.150.0", "3.150.0-preview.1"]:
            self.assertRegex(good, pattern.replace("[0-9A-Za-z.-]", "[0-9A-Za-z.-]"))
        for bad in ["latest", "3.*", "3.150", "[3.0,4.0)", ""]:
            self.assertNotRegex(bad, pattern)


class Installer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.workspace = self.root / "workspace"
        runner_home = self.root / "runner home"
        self.runner = runner_home / "runner temp"
        self.bin = self.root / "bin"
        for path in (self.workspace, runner_home, self.runner, self.bin):
            path.mkdir()
        self.sdk_version = "10.0.103"
        (runner_home / "global.json").write_text(json.dumps({
            "sdk": {"version": "8.0.100", "rollForward": "latestPatch"},
        }))
        (self.workspace / "global.json").write_text(json.dumps({
            "sdk": {"version": "9.0.100", "rollForward": "latestPatch"},
            "msbuild-sdks": {"Example.Sdk": "1.0.0"},
        }))
        (self.workspace / "NuGet.Config").write_text("not the installer configuration")
        (self.runner / "cratis-cli").mkdir()  # A previous tool location must not be reused.
        dotnet = self.bin / "dotnet"
        dotnet.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "with open(os.environ['CALLS'], 'a') as log:\n"
            "    keys = ('DOTNET_CLI_HOME', 'NUGET_PACKAGES', 'NUGET_HTTP_CACHE_PATH',\n"
            "            'NUGET_PLUGINS_CACHE_PATH', 'NUGET_SCRATCH', 'NUGET_FALLBACK_PACKAGES')\n"
            "    print(json.dumps([os.getcwd(), args, {k: os.getenv(k) for k in keys}]), file=log)\n"
            "cwd = pathlib.Path.cwd()\n"
            "for directory in (cwd, *cwd.parents):\n"
            "    global_json = directory / 'global.json'\n"
            "    if global_json.is_file():\n"
            "        sdk = json.loads(global_json.read_text())['sdk']['version']\n"
            "        break\n"
            "else:\n"
            "    sys.exit('No SDK pin found')\n"
            "if sdk != os.environ['PROVISIONED_SDK']:\n"
            "    sys.exit(f'SDK {sdk} is not installed')\n"
            "if args[:2] == ['tool', 'install']:\n"
            "    tool = pathlib.Path(args[args.index('--tool-path') + 1])\n"
            "    tool.mkdir()\n"
            "    cli = tool / 'cratis'\n"
            "    cli.write_text('#!/bin/sh\\nprintf \\'%s\\\\n\\' \"$@\" > \"$PROBE_LOG\"\\nexit \"$PROBE_EXIT\"\\n')\n"
            "    cli.chmod(0o755)\n"
            "elif args[:2] == ['tool', 'list']:\n"
            "    print('Package Id      Version      Commands')\n"
            "    print('-------------------------------------')\n"
            "    print(os.environ['INSTALLED'])\n"
            "else:\n"
            "    sys.exit(1)\n")
        dotnet.chmod(0o755)
        self.env = {
            **os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
            "GITHUB_WORKSPACE": str(self.workspace), "RUNNER_TEMP": str(self.runner),
            "CLI_VERSION": "3.150.0", "INSTALLED": "cratis.cli 3.150.0 cratis", "PROBE_EXIT": "0",
            "PROVISIONED_SDK": self.sdk_version, "SDK_VERSION": self.sdk_version,
            "CALLS": str(self.root / "calls"), "PROBE_LOG": str(self.root / "probe"),
            "GITHUB_PATH": str(self.root / "path"), "GITHUB_OUTPUT": str(self.root / "output"),
            "NUGET_PACKAGES": str(self.workspace / "packages"),
            "NUGET_FALLBACK_PACKAGES": str(self.workspace / "fallback"),
        }

    def run_installer(self, **overrides):
        script = yaml.safe_load(ACTION.read_text())["runs"]["steps"][0]["run"]
        return subprocess.run([BASH, "-c", script], cwd=self.workspace,
                              env={**self.env, **overrides}, capture_output=True, text=True)

    def test_installs_only_from_the_pinned_source_and_exports_the_verified_tool(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        (cwd, install, caches), (list_cwd, tool_list, list_caches) = map(
            json.loads, (self.root / "calls").read_text().splitlines())
        directory = Path(cwd)
        tool = directory / "tool"
        config = directory / "NuGet.Config"
        self.assertEqual(directory.parent, self.runner)
        self.assertNotEqual(directory, self.runner / "cratis-cli")
        self.assertEqual(list_cwd, cwd)
        self.assertEqual(install, ["tool", "install", "Cratis.Cli", "--version", "3.150.0",
                                   "--tool-path", str(tool), "--configfile", str(config)])
        self.assertEqual(tool_list, ["tool", "list", "--tool-path", str(tool)])
        self.assertEqual(caches, list_caches)
        self.assertIsNone(caches.pop("NUGET_FALLBACK_PACKAGES"))
        self.assertEqual(len(set(caches.values())), len(caches))
        self.assertTrue(all(Path(path).parent == directory for path in caches.values()))
        sources = ET.parse(config).getroot().find("packageSources")
        self.assertEqual([node.tag for node in sources], ["clear", "add"])
        self.assertEqual(sources[1].get("value"), "https://api.nuget.org/v3/index.json")
        self.assertEqual((self.root / "probe").read_text().splitlines(), ["affected", "--help"])
        self.assertEqual((self.root / "path").read_text(), f"{tool}\n")
        self.assertEqual((self.root / "output").read_text(), f"path={tool}\n")

    def test_pins_the_provisioned_sdk_and_never_runs_dotnet_from_the_checkout(self):
        for version in (self.sdk_version, "10.0.100-preview.7.25380.108"):
            with self.subTest(version=version):
                calls = self.root / "calls"
                calls.unlink(missing_ok=True)
                result = self.run_installer(SDK_VERSION=version, PROVISIONED_SDK=version)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                directories = {Path(json.loads(line)[0]) for line in calls.read_text().splitlines()}
                self.assertEqual(len(directories), 1)
                directory = directories.pop()
                self.assertEqual(directory.parent, self.runner)
                generated = json.loads((directory / "global.json").read_text())
                self.assertEqual(generated, {"sdk": {
                    "version": version, "rollForward": "disable", "allowPrerelease": True,
                }})

    def test_rejects_invalid_sdk_versions_before_calling_dotnet(self):
        for version in ("", "10.0.x", "10.0.103-", " 10.0.103", '10.0.103"\ninvalid'):
            with self.subTest(version=version):
                self.assertNotEqual(self.run_installer(SDK_VERSION=version).returncode, 0)
                for path in ("calls", "probe", "path", "output"):
                    self.assertFalse((self.root / path).exists())

    def test_rejects_a_different_package_or_version_before_probing(self):
        for installed in ("other.cli 3.150.0 cratis", "cratis.cli 3.150.1 cratis", "cratis.cli 3.150.0 other"):
            with self.subTest(installed=installed):
                self.assertNotEqual(self.run_installer(INSTALLED=installed).returncode, 0)
                for path in ("probe", "path", "output"):
                    self.assertFalse((self.root / path).exists())

    def test_rejects_a_tool_without_affected_and_does_not_export_it(self):
        self.assertNotEqual(self.run_installer(PROBE_EXIT="1").returncode, 0)
        self.assertTrue((self.root / "probe").exists())
        for path in ("path", "output"):
            self.assertFalse((self.root / path).exists())

    def test_rejects_invalid_pins_and_runner_temp_inside_the_workspace(self):
        for overrides in ({"CLI_VERSION": "latest"}, {"RUNNER_TEMP": str(self.workspace)}):
            with self.subTest(overrides=overrides):
                self.assertNotEqual(self.run_installer(**overrides).returncode, 0)
                self.assertFalse((self.root / "calls").exists())


class SelectionSteps(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("commit", "-q", "--allow-empty", "-m", "Base without maps")
        self.base = self.git("rev-parse", "HEAD")
        self.map = self.repo / MAPS / "tests.json"
        self.map.parent.mkdir(parents=True)
        self.map.write_text("invalid map")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "Base with invalid map")
        self.invalid_base = self.git("rev-parse", "HEAD")
        self.map.write_text(json.dumps({"tests": [], "commit": self.base}))
        self.git("commit", "-qam", "Changed map")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        tool = self.root / "verified tool"
        tool.mkdir()
        cli = tool / "cratis"
        cli.write_text('''#!/usr/bin/env bash
case "$2" in
  select|run)
    printf '%s\\n' "$@" > "$CALLS"
    report_dir="$RUNNER_TEMP/affected-report"
    report="$RUN_REPORT"
    if [ "$2" = select ]; then
      report_dir="$RUNNER_TEMP/affected-detect"
      report="$SELECT_REPORT"
      [ "$SELECT_EXIT" = 0 ] || exit "$SELECT_EXIT"
    fi
    if [ "$report" != missing ]; then
      mkdir -p "$report_dir"
      printf '%s\\n' "$report" > "$report_dir/selection.json"
    fi
    ;;
  projects)
    [ "$3 $4" = '--output json-compact' ] || exit 9
    printf '%s\\n' "$PROJECTS_REPORT"
    exit "$PROJECTS_EXIT"
    ;;
  *) exit 9 ;;
esac
''')
        cli.chmod(0o755)
        self.calls = self.root / "args"
        self.output = self.root / "output"
        self.env = {
            **os.environ, "CLI_PATH": str(tool), "RUNNER_TEMP": str(self.root),
            "GITHUB_OUTPUT": str(self.output), "CALLS": str(self.calls), "SELECT_EXIT": "0",
            "MODE": "pr", "BASE_REF": "", "EVENT_BASE_REF": "main", "EVENT_BASE_SHA": self.base,
            "SCRIPTS": str(OUTPUTS_SCRIPT.parent), "FORCE_ALL": "false", "BASE_SHA": self.base,
            "LEVEL": "test", "CONFIGURATION": "Release", "FRAMEWORK": "",
            "COLLECTOR": "dotnet-coverage", "PARALLELISM": "1", "PROJECT": "",
            "SELECT_REPORT": json.dumps({"runEverything": False, "projects": [project("all")]}),
            "RUN_REPORT": json.dumps({"runEverything": True, "projects": [project("all")]}),
            "PROJECTS_EXIT": "0", "PROJECTS_REPORT": "[]",
            "PREBUILT": "false", "SHARD": "1", "SHARDS": "1",
        }
        jobs = workflow()["jobs"]
        self.detect = next(s["run"] for s in jobs["detect"]["steps"] if s.get("id") == "select")
        self.run_tests = next(s["run"] for s in jobs["test"]["steps"] if s.get("name") == "Select and run the tests")
        self.merge = next(s["run"] for s in jobs["merge"]["steps"] if s.get("name") == "Run every test with coverage attribution")
        self.aggregate = jobs["affected-tests"]["steps"][0]["run"]
        self.shards = next(s["run"] for s in jobs["detect"]["steps"] if s.get("id") == "shards")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def run_step(self, script, expected=0, **overrides):
        self.calls.unlink(missing_ok=True)
        self.output.write_text("")
        result = subprocess.run([BASH, "-c", script], cwd=self.repo, env={**self.env, **overrides},
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, expected, result.stderr + result.stdout)
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_detector_uses_the_event_commit_or_resolves_the_explicit_branch(self):
        self.git("update-ref", "refs/remotes/origin/trial", self.invalid_base)
        for ref, expected in (("", self.base), ("main", self.base), ("trial", self.invalid_base)):
            with self.subTest(ref=ref):
                args = self.run_step(self.detect, BASE_REF=ref)
                self.assertEqual(args[:6], ["affected", "select", "--from", expected, "--to", "HEAD"])
                self.assertEqual(self.output.read_text().splitlines(), [f"base-sha={expected}", "run-tests=true",
                                                                       "run-everything=false", "test-projects=1"])

    def test_pr_uses_whole_projects_regardless_of_maps_or_test_level_spelling(self):
        for base, level in ((self.base, "test"), (self.invalid_base, "TEST"), (self.base, "project")):
            with self.subTest(base=base, level=level):
                args = self.run_step(self.run_tests, BASE_SHA=base, LEVEL=level)
                self.assertEqual(args[:6], ["affected", "run", "--mode", "pr", "--level", "project"])
                self.assertEqual(args[args.index("--from") + 1], base)
                self.assertNotIn("--run-all", args)

    def test_one_job_builds_and_runs_everything_unless_the_caller_asks_otherwise(self):
        args = self.run_step(self.run_tests)
        self.assertNotIn("--no-build", args)
        self.assertNotIn("--shard", args)

    def test_prebuilt_tests_run_without_building_and_a_shard_runs_its_part(self):
        args = self.run_step(self.run_tests, PREBUILT="true", SHARD="3", SHARDS="4")
        self.assertIn("--no-build", args)
        self.assertEqual(args[args.index("--shard") + 1], "3/4")
        self.assertNotIn("--shard", self.run_step(self.run_tests, PREBUILT="true"))
        self.assertNotIn("--no-build", self.run_step(self.run_tests, SHARD="1", SHARDS="2"))

    def test_a_job_that_cannot_tell_its_shard_fails_instead_of_running_everything_or_nothing(self):
        for shard, shards in (("", "4"), ("x", "4"), ("1", "four")):
            with self.subTest(shard=shard, shards=shards):
                self.assertEqual(self.run_step(self.run_tests, expected=1, SHARD=shard, SHARDS=shards), [])

    def test_the_shards_are_listed_for_the_matrix_and_a_count_outside_1_to_32_is_refused(self):
        for count, expected in (("1", "shards=[1]\n"), ("4", "shards=[1,2,3,4]\n")):
            with self.subTest(count=count):
                self.run_step(self.shards, SHARDS=count)
                self.assertEqual(self.output.read_text(), expected)
        for count in ("0", "33", "2.5", "", "-1", "two"):
            with self.subTest(count=count):
                self.run_step(self.shards, expected=1, SHARDS=count)
                self.assertEqual(self.output.read_text(), "")

    def test_unknown_base_or_failed_detection_cannot_skip_work(self):
        for overrides in ({"EVENT_BASE_SHA": ""}, {"EVENT_BASE_SHA": "f" * 40},
                          {"BASE_REF": "missing"}, {"SELECT_EXIT": "7"}):
            with self.subTest(overrides=overrides):
                self.run_step(self.detect, **overrides)
                self.assertEqual(self.output.read_text(), "run-tests=true\n")
        for base in ("", "invalid", "f" * 40):
            with self.subTest(base=base):
                args = self.run_step(self.run_tests, BASE_SHA=base)
                self.assertIn("--run-all", args)
                self.assertNotIn("--from", args)

    def test_force_all_and_non_pr_modes_do_not_skip_work(self):
        self.assertEqual(self.run_step(self.detect, FORCE_ALL="true"), [])
        self.assertEqual(self.output.read_text(), "run-tests=true\n")
        self.assertIn("--run-all", self.run_step(self.run_tests, FORCE_ALL="true"))
        for mode in ("merge", "nightly"):
            with self.subTest(mode=mode):
                self.assertEqual(self.run_step(self.detect, MODE=mode), [])
                self.assertEqual(self.output.read_text(), "run-tests=true\n")
        args = self.run_step(self.run_tests, MODE="nightly", FRAMEWORK="net10.0")
        self.assertEqual(args[:6], ["affected", "run", "--mode", "nightly", "--level", "test"])
        self.assertEqual(args[-2:], ["--framework", "net10.0"])
        self.assertNotIn("--from", args)


    def test_detect_requires_strict_empty_discovery_and_keeps_known_skips(self):
        empty = json.dumps({"runEverything": True, "projects": []})
        for overrides in ({"PROJECTS_EXIT": "7"}, {"PROJECTS_REPORT": "{}"},
                          {"PROJECTS_REPORT": '["Source/Test.csproj"]'}):
            with self.subTest(overrides=overrides):
                self.run_step(self.detect, expected=1, SELECT_REPORT=empty, **overrides)
                self.assertNotIn("run-tests=false", self.output.read_text())
        self.run_step(self.detect, SELECT_REPORT=empty)
        self.assertIn("run-tests=false", self.output.read_text())
        self.run_step(self.detect, PROJECTS_EXIT="7",
                      SELECT_REPORT=json.dumps({"runEverything": False, "projects": [project("skip")]}))
        self.assertIn("run-tests=false", self.output.read_text())

    def test_execution_validates_real_report_when_detection_does_not_select(self):
        self.run_step(self.detect, SELECT_EXIT="7")
        self.assertEqual(self.output.read_text(), "run-tests=true\n")
        empty = json.dumps({"runEverything": True, "projects": []})
        for script, overrides in ((self.run_tests, {"BASE_SHA": ""}), (self.run_tests, {"FORCE_ALL": "true"}),
                                  (self.run_tests, {"MODE": "nightly"}), (self.merge, {})):
            with self.subTest(overrides=overrides):
                self.run_step(script, expected=1, RUN_REPORT=empty, PROJECTS_EXIT="7", **overrides)
                self.run_step(script, expected=1, RUN_REPORT="{}", **overrides)
                self.run_step(script, RUN_REPORT=empty, **overrides)
                # Failure to write a new report must not consume the previous valid report.
                self.run_step(script, expected=1, RUN_REPORT="missing", **overrides)
                self.run_step(script, PROJECTS_EXIT="7", **overrides)
        self.run_step(self.aggregate, expected=1, RESULTS="success failure skipped")
        self.run_step(self.aggregate, expected=1, RESULTS="success skipped failure")


def project(mode):
    return {"selection": {"project": "p", "mode": mode}}


class Remote:
    """A bare remote, with a working clone that did the tested merge and a second clone that races it."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.remote = self.folder / "remote.git"
        self.git(self.folder, "init", "--quiet", "--bare", "-b", "main", str(self.remote))
        self.clone = self.make_clone("clone")
        self.write(self.clone, "src.txt", "one")
        self.tested = self.commit(self.clone, "tested", push=True)
        self.other = self.make_clone("other")

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()

    def make_clone(self, name):
        path = self.folder / name
        subprocess.run(["git", "clone", "--quiet", str(self.remote), str(path)], capture_output=True, check=True)
        for key, value in [("user.name", "tester"), ("user.email", "t@example.com"), ("commit.gpgsign", "false")]:
            self.git(path, "config", key, value)
        return path

    def write(self, repo, relative, text):
        path = Path(repo) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self, repo, message, push=False):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "--quiet", "-m", message)
        if push:
            self.git(repo, "push", "--quiet", "origin", "HEAD:main")
        return self.git(repo, "rev-parse", "HEAD")

    def tip(self):
        return self.git(self.remote, "rev-parse", "main")

    def count(self):
        return int(self.git(self.remote, "rev-list", "--count", "main"))

    def commit_maps(self, **extra):
        env = {**os.environ, "BRANCH": "main", "TESTED_SHA": self.tested, "GIT_TERMINAL_PROMPT": "0", "RETRY_JITTER": "0", **extra}
        return subprocess.run([BASH, str(COMMIT_SCRIPT)], cwd=self.clone, env=env, capture_output=True, text=True)


@unittest.skipIf(BASH is None, "bash is required")
class CommitMaps(unittest.TestCase):
    def setUp(self):
        self._folder = tempfile.TemporaryDirectory()
        self.addCleanup(self._folder.cleanup)
        self.remote = Remote(self._folder.name)

    def test_nothing_changed_commits_nothing(self):
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote.tip(), self.remote.tested)

    def test_changed_maps_are_committed_and_pushed_on_top_of_the_tested_commit(self):
        self.remote.write(self.remote.clone, f"{MAPS}/Source/A.Specs/A.Specs.csproj.json", "{}\n")
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote.git(self.remote.remote, "rev-parse", "main~1"), self.remote.tested)
        self.assertEqual(self.remote.git(self.remote.remote, "log", "-1", "--format=%an"), "github-actions[bot]")
        self.assertNotIn("[skip ci]", self.remote.git(self.remote.remote, "log", "-1", "--format=%B"))

    def test_only_the_maps_are_committed_even_with_build_staging(self):
        self.remote.write(self.remote.clone, f"{MAPS}/a.json", "{}\n")
        self.remote.write(self.remote.clone, f"{MAPS}/notes.txt", "not a map")
        self.remote.write(self.remote.clone, "src.txt", "changed")
        self.remote.write(self.remote.clone, "unrelated.txt", "build output")
        self.remote.git(self.remote.clone, "add", "--", "src.txt", "unrelated.txt", f"{MAPS}/notes.txt")
        staged = self.remote.git(self.remote.clone, "diff", "--cached")
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = self.remote.git(self.remote.remote, "show", "--name-only", "--format=", "main").split()
        self.assertEqual(files, [f"{MAPS}/a.json"])
        self.assertEqual(self.remote.git(self.remote.remote, "show", "main:src.txt"), "one")
        self.assertEqual(self.remote.git(self.remote.clone, "diff", "--cached"), staged)

    def test_unrelated_staging_does_not_publish_a_commit(self):
        self.remote.write(self.remote.clone, "unrelated.txt", "build output")
        self.remote.git(self.remote.clone, "add", "--", "unrelated.txt")
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote.tip(), self.remote.tested)
        self.assertEqual(self.remote.git(self.remote.clone, "diff", "--cached", "--name-only"), "unrelated.txt")

    def test_deleted_maps_are_committed(self):
        self.remote.write(self.remote.clone, f"{MAPS}/old.json", "{}\n")
        self.remote.tested = self.remote.commit(self.remote.clone, "map", push=True)
        (self.remote.clone / MAPS / "old.json").unlink()
        self.assertEqual(self.remote.commit_maps().returncode, 0)
        self.assertEqual(self.remote.git(self.remote.remote, "ls-tree", "-r", "--name-only", "main").split(), ["src.txt"])

    def test_branch_that_moved_past_the_tested_commit_is_left_alone(self):
        self.remote.write(self.remote.other, "newer.txt", "newer")
        newer = self.remote.commit(self.remote.other, "newer", push=True)
        self.remote.write(self.remote.clone, f"{MAPS}/a.json", "{}\n")
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.remote.tip(), newer)
        self.assertIn("newer run will update the maps", result.stdout)

    def test_map_commits_of_sibling_jobs_do_not_count_as_the_branch_moving(self):
        self.remote.write(self.remote.other, f"{MAPS}/sibling.json", "{}\n")
        sibling = self.remote.commit(self.remote.other, "sibling maps", push=True)
        self.remote.write(self.remote.clone, f"{MAPS}/mine.json", "{}\n")
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        files = self.remote.git(self.remote.remote, "ls-tree", "-r", "--name-only", "main").split()
        self.assertIn(f"{MAPS}/sibling.json", files)
        self.assertIn(f"{MAPS}/mine.json", files)
        self.assertEqual(self.remote.git(self.remote.remote, "merge-base", "--is-ancestor", sibling, "main") or "ok", "ok")

    def test_push_that_loses_a_race_is_merged_and_retried_without_rewriting_history(self):
        self.remote.write(self.remote.clone, f"{MAPS}/a.json", "{}\n")
        # The hook moves the remote once, just before the first push, so that push is rejected as non-fast-forward.
        marker = self.remote.folder / "raced"
        racer = self.remote.other
        self.remote.write(racer, "raced.txt", "raced")
        raced = self.remote.commit(racer, "raced")
        hook = self.remote.clone / ".git/hooks/pre-push"
        hook.write_text(f"#!/bin/sh\nif [ ! -e '{marker}' ]; then touch '{marker}'; git -C '{racer}' push --quiet origin HEAD:main; fi\nexit 0\n")
        hook.chmod(0o755)
        self.remote.write(self.remote.clone, "unrelated.txt", "staged before merge")
        self.remote.git(self.remote.clone, "add", "--", "unrelated.txt")
        before = self.remote.count()
        result = self.remote.commit_maps()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Push rejected on attempt 1", result.stdout)
        self.assertEqual(self.remote.git(self.remote.remote, "merge-base", "--is-ancestor", raced, "main") or "ok", "ok")
        files = self.remote.git(self.remote.remote, "ls-tree", "-r", "--name-only", "main").split()
        self.assertIn(f"{MAPS}/a.json", files)
        self.assertIn("raced.txt", files)
        self.assertNotIn("unrelated.txt", files)
        self.assertGreater(self.remote.count(), before + 1)  # the racing commit, our map commit and the merge

    def test_a_push_that_never_succeeds_is_not_fatal(self):
        self.remote.write(self.remote.clone, f"{MAPS}/a.json", "{}\n")
        hook = self.remote.clone / ".git/hooks/pre-push"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        result = self.remote.commit_maps(MAX_ATTEMPTS="2")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Could not push the coverage maps after 2 attempts", result.stdout + result.stderr)
        self.assertEqual(self.remote.tip(), self.remote.tested)


if __name__ == "__main__":
    unittest.main()
