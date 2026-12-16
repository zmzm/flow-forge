"""Grounded planning and implementation may verify the upstream handoff."""

import tempfile
import unittest
from pathlib import Path

from tests import _bootstrap  # noqa: F401

# isort: split

from pipeline_runner import step_message


class DelegationPromptTests(unittest.TestCase):
    def test_scoped_inspection_and_output_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = (Path(tmp) / "report.md").resolve()
            for step in ("grounded", "execution"):
                with self.subTest(step=step):
                    message = step_message(step, step, output)
                    self.assertIn("attached previous plan as the starting point", message)
                    self.assertIn("Inspect relevant source and tests", message)
                    self.assertIn("permissions already granted", message)
                    self.assertIn("Reuse current investigation evidence", message)
                    self.assertNotIn("Read ONLY", message)
                    self.assertIn(f"ONLY to '{output}'", message)
