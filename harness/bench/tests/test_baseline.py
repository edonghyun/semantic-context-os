"""Replay the measured A/A cohort against its published report."""
import json
from pathlib import Path
import subprocess
import unittest


class BaselineTest(unittest.TestCase):
    def test_published_comparison(self):
        root = Path(__file__).resolve().parents[3]
        cohort = Path("harness/bench/baselines/2026-12-09")
        result = subprocess.run(
            ["harness/bench/bench", "compare", cohort / "A.json", cohort / "B.json"],
            cwd=root, capture_output=True, check=True, text=True,
        )
        expected = json.loads((root / cohort / "comparison.json").read_text())
        self.assertEqual(json.loads(result.stdout), expected)
