# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
"""Offline checks for the runner-usage action: it reports from cgroup files and never fails a job."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/actions/runner-usage/report.sh"
GIB = 1073741824


def report(files, sizes="2,4,6,10", annotate="true"):
    with tempfile.TemporaryDirectory() as directory:
        cgroup = Path(directory, "cgroup")
        cgroup.mkdir()
        for name, text in files.items():
            (cgroup / name).write_text(text)
        output, summary = Path(directory, "output"), Path(directory, "summary")
        output.touch()
        summary.touch()
        result = subprocess.run(
            ["bash", str(SCRIPT)], capture_output=True, text=True,
            env={**os.environ, "RUNNER_USAGE_CGROUP": str(cgroup), "RUNNER_USAGE_SIZES": sizes,
                 "RUNNER_USAGE_ANNOTATE": annotate, "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)})
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return result, outputs, summary.read_text()


def cgroup(peak, limit, hits=0, kills=0, stalled=0, stalled_fully=0, pressure=True):
    files = {
        "memory.peak": f"{int(peak * GIB)}\n",
        "memory.max": f"{int(limit * GIB)}\n" if limit else "max\n",
        "memory.events": f"low 0\nhigh 0\nmax {hits}\noom 0\noom_kill {kills}\noom_group_kill 0\n",
        "cpu.stat": "usage_usec 125000000\nuser_usec 1\nnr_periods 10\nnr_throttled 7\n",
    }
    if pressure:
        files["memory.pressure"] = (
            f"some avg10=0.00 avg60=0.00 avg300=0.00 total={stalled * 1000000}\n"
            f"full avg10=0.00 avg60=0.00 avg300=0.00 total={stalled_fully * 1000000}\n")
    return files


class RunnerUsage(unittest.TestCase):
    def test_it_reports_the_peak_against_the_limit_in_the_log_the_summary_and_the_outputs(self):
        result, outputs, summary = report(cgroup(7.7, 10, stalled=4, stalled_fully=1))
        self.assertEqual(result.returncode, 0)
        line = ("Runner usage: memory peak 7.7 of 10.0 GiB (77%), limit hit 0 times, killed 0 times, "
                "waited for memory 4s (1s with every task waiting); CPU 125s, throttled 7 times.")
        self.assertIn(line, result.stdout)
        self.assertIn(line, summary)
        self.assertEqual(outputs, {"peak-bytes": str(int(7.7 * GIB)), "limit-bytes": str(10 * GIB), "limit-hits": "0", "stalled-seconds": "4"})

    def test_a_job_that_needs_its_runner_gets_no_annotation(self):
        result, _, _ = report(cgroup(7.7, 10))
        self.assertNotIn("::", result.stdout)

    def test_a_job_at_its_limit_that_never_waited_for_memory_is_not_short_of_it(self):
        # A build writes thousands of files; their page cache fills the limit and is given back for nothing.
        result, outputs, _ = report(cgroup(10.0, 10, hits=12600, stalled=3))
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("::warning::", result.stdout)
        self.assertIn("limit hit 12600 times", result.stdout)
        self.assertEqual(outputs["limit-hits"], "12600")

    def test_a_job_that_waited_for_memory_is_told_to_move_up(self):
        result, outputs, _ = report(cgroup(4.0, 4, hits=3053, stalled=95, stalled_fully=40))
        self.assertIn("::warning::This job was short of memory on its 4.0 GiB runner: it waited 95s for memory and was killed 0 times. Move it up a runner size.", result.stdout)
        self.assertEqual(outputs["stalled-seconds"], "95")
        self.assertNotIn("::notice::", result.stdout)

    def test_a_short_wait_is_not_a_warning(self):
        result, _, _ = report(cgroup(3.9, 4, hits=400, stalled=29))
        self.assertNotIn("::warning::", result.stdout)

    def test_a_killed_job_is_told_to_move_up_whatever_it_waited(self):
        result, _, _ = report(cgroup(4.0, 4, hits=2, kills=1))
        self.assertIn("::warning::", result.stdout)
        result, _, _ = report(cgroup(4.0, 4, hits=2, kills=1, pressure=False))
        self.assertIn("::warning::", result.stdout)

    def test_a_kernel_without_pressure_accounting_says_so_and_never_warns_on_limit_hits_alone(self):
        result, outputs, _ = report(cgroup(4.0, 4, hits=3053, pressure=False))
        self.assertEqual(result.returncode, 0)
        self.assertIn("waited for memory not measured here;", result.stdout)
        self.assertNotIn("::warning::", result.stdout)
        self.assertEqual(outputs["stalled-seconds"], "")

    def test_a_job_that_fits_a_smaller_size_is_told_the_smallest_with_a_quarter_free(self):
        result, _, _ = report(cgroup(0.8, 10))
        self.assertIn("::notice::This job peaked at 0.8 GiB on a 10.0 GiB runner. It fits a 2 GiB runner, with a quarter of that free.", result.stdout)
        result, _, _ = report(cgroup(2.5, 10))
        self.assertIn("It fits a 4 GiB runner", result.stdout)
        result, _, _ = report(cgroup(3.3, 10, pressure=False))
        self.assertIn("It fits a 6 GiB runner", result.stdout)

    def test_the_sizes_on_offer_are_the_callers(self):
        result, _, _ = report(cgroup(0.8, 10), sizes="4,8")
        self.assertIn("It fits a 4 GiB runner", result.stdout)

    def test_annotations_can_be_turned_off(self):
        result, _, summary = report(cgroup(4.0, 4, hits=3053, stalled=95), annotate="false")
        self.assertNotIn("::", result.stdout)
        self.assertIn("waited for memory 95s", summary)

    def test_a_runner_without_a_limit_reports_the_peak_only(self):
        result, outputs, _ = report(cgroup(1.5, None))
        self.assertEqual(result.returncode, 0)
        self.assertIn("Runner usage: memory peak 1.5 GiB (no limit), CPU 125s.", result.stdout)
        self.assertEqual(outputs["limit-bytes"], "")
        self.assertNotIn("::", result.stdout)

    def test_a_runner_without_cgroup_accounting_reports_nothing_and_succeeds(self):
        result, outputs, summary = report({})
        self.assertEqual(result.returncode, 0)
        self.assertIn("nothing to report", result.stdout)
        self.assertEqual(outputs, {"peak-bytes": "", "limit-bytes": "", "limit-hits": "", "stalled-seconds": ""})
        self.assertEqual(summary, "")

    def test_the_action_runs_the_script_and_asks_for_nothing(self):
        action = (ROOT / ".github/actions/runner-usage/action.yml").read_text()
        self.assertIn('run: bash "$GITHUB_ACTION_PATH/report.sh"', action)
        self.assertNotIn("token", action.split("runs:", 1)[1])
        self.assertIn('default: "2,4,6,10"', action)
        self.assertIn("value: ${{ steps.report.outputs.stalled-seconds }}", action)


if __name__ == "__main__":
    unittest.main()
