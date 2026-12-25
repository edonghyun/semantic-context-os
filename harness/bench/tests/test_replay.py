"""Replay synthetic measurements through the same file-only CLI used by a developer."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest


FIXTURES = Path(__file__).resolve().parent / "fixtures"
BENCH = FIXTURES.parents[1] / "bench"
BASE = FIXTURES / "base.json"
REPEAT = FIXTURES / "repeat.json"
POLICY = FIXTURES / "replay-policy.json"


class ReplayTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def write_run(self, path, change):
        run = json.loads(path.read_text())
        change(run)
        output = self.work / path.name
        output.write_text(json.dumps(run))
        return output

    def compare(self, base=BASE, candidate=REPEAT, policy=POLICY, axis="auto"):
        command = [str(BENCH), "compare", str(base), str(candidate)]
        command.extend(["--axis", axis])
        if policy:
            command.extend(["--policy", str(policy)])
        result = subprocess.run(command, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_same_build_reproduces_five_paired_differences(self):
        report = self.compare()
        self.assertEqual(report, self.compare())
        self.assertTrue(report["comparable"])
        self.assertEqual(report["axis"], "aa")
        self.assertEqual(report["correctness"], "pass")
        self.assertEqual(report["latency_verdict"], "no_difference_detected")
        self.assertEqual(report["base"]["success"], 20)
        self.assertEqual(report["candidate"]["scheduled"], 20)
        self.assertEqual(report["candidate"]["attempted"], 20)
        self.assertEqual(report["candidate"]["recall_at_k"], 1)
        self.assertEqual([p["base"]["p95_ms"] for p in report["pairs"]], [6, 7, 8, 9, 10])
        self.assertEqual([p["delta_ms"] for p in report["pairs"]], [1, -1, 1, -1, 1])
        self.assertEqual(report["delta_ms"], {"min": -1, "median": 1, "max": 1})

    def test_unconfigured_policy_reports_differences_without_warning(self):
        report = self.compare(policy=None)
        self.assertEqual(report["latency_verdict"], "held")
        self.assertEqual(report["delta_ms"]["max"], 1)

    def test_repeated_injected_delay(self):
        def inject(run):
            run["build_sha256"] = "1" * 64
            for pair in run["pairs"]:
                for sample in pair["samples"]:
                    sample["elapsed_ns"] += 20_000_000

        report = self.compare(candidate=self.write_run(REPEAT, inject))
        self.assertEqual(report["axis"], "build")
        self.assertEqual(report["correctness"], "pass")
        self.assertEqual(report["latency_verdict"], "degraded")
        self.assertEqual(report["delta_ms"]["min"], 19)

    def test_faster_empty_success_fails_correctness(self):
        report = self.compare(candidate=FIXTURES / "empty.json")
        self.assertEqual(report["candidate"]["success"], 20)
        self.assertEqual(report["candidate"]["recall_at_k"], 0)
        self.assertEqual(report["correctness"], "fail")
        self.assertEqual(report["latency_verdict"], "held")

    def test_identical_forbidden_hit_on_both_arms(self):
        def expose_private_document(run):
            sample = run["pairs"][0]["samples"][0]
            sample["results"].append("private-B")

        report = self.compare(self.write_run(BASE, expose_private_document),
                              self.write_run(REPEAT, expose_private_document))
        self.assertEqual(report["candidate"]["recall_at_k"], 1)
        self.assertEqual(report["correctness"], "fail")
        self.assertEqual(report["latency_verdict"], "held")

    def test_timeout_retains_attempt_and_excludes_duration_from_success_p95(self):
        def time_out(run):
            sample = run["pairs"][0]["samples"][-1]
            sample.pop("results")
            sample.update(status="timeout", elapsed_ns=5_000_000_000)

        report = self.compare(candidate=self.write_run(REPEAT, time_out))
        candidate = report["candidate"]
        self.assertEqual((candidate["success"], candidate["attempted"], candidate["scheduled"]),
                         (19, 20, 20))
        self.assertEqual(candidate["counts"]["timeout"], 1)
        self.assertEqual(report["pairs"][0]["candidate"]["p95_ms"], 6)
        self.assertEqual(report["latency_verdict"], "held")

    def test_missing_scheduled_sample(self):
        report = self.compare(candidate=self.write_run(REPEAT, lambda r: r["pairs"][0]["samples"].pop()))
        candidate = report["candidate"]
        self.assertEqual((candidate["success"], candidate["attempted"], candidate["scheduled"]),
                         (19, 19, 20))
        self.assertEqual(report["latency_verdict"], "held")

    def test_incompatible_conditions_hold_latency(self):
        for field in ("boundary", "machine", "answers_sha256", "dataset_sha256"):
            with self.subTest(field=field):
                candidate = self.write_run(REPEAT, lambda r: r["conditions"].update({field: "different"}))
                report = self.compare(candidate=candidate)
                self.assertFalse(report["comparable"])
                self.assertEqual(report["latency_verdict"], "held")
                self.assertTrue(report["reasons"])

    def test_scale_comparison_requires_same_build(self):
        def grow_dataset(run):
            run["conditions"].update(hidden_documents=32, dataset_sha256="f" * 64)

        base = self.write_run(BASE, lambda r: r["conditions"].update(hidden_documents=0))
        candidate = self.write_run(REPEAT, grow_dataset)
        scale = self.compare(base, candidate, axis="scale")
        self.assertTrue(scale["comparable"])
        self.assertEqual(scale["axis"], "scale")
        changed = self.write_run(candidate, lambda r: r.update(build_sha256="1" * 64))
        for axis in ("build", "scale"):
            with self.subTest(axis=axis):
                mixed = self.compare(base, changed, axis=axis)
                self.assertFalse(mixed["comparable"])
                self.assertEqual(mixed["latency_verdict"], "held")

    def test_new_format_requires_its_own_parser(self):
        candidate = self.write_run(REPEAT, lambda r: r.update(format_version=2))
        report = self.compare(candidate=candidate)
        self.assertFalse(report["comparable"])
        self.assertEqual(report["correctness"], "unverified")
        self.assertEqual(report["latency_verdict"], "held")


if __name__ == "__main__":
    unittest.main()
