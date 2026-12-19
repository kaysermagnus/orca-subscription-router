"""Parser contract tests for the review-evidence gate.

The verdict parser is security-critical: it must never let prose in the
reasons override the verdict itself. The fail-open case below is the
regression fixture for the bug OCR/Swift-Qwen found: a block verdict whose
reasons mention "cannot approve" previously parsed as approve.
"""
import importlib.util
import os
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location(
    "gate", os.path.join(os.path.dirname(__file__), "..", "scripts", "check_review_evidence.py"))
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


def parse(body):
    fd, p = tempfile.mkstemp(suffix=".md")
    os.write(fd, body.encode())
    os.close(fd)
    try:
        return gate.parse_verdict(p)
    finally:
        os.unlink(p)


class TestParseVerdict(unittest.TestCase):
    def test_block_with_approve_in_reasons_is_block(self):
        """Regression: fail-open found by OCR review. Never weaken this."""
        self.assertEqual(
            parse("## Verdict\nblock — cannot approve: SQL injection in query builder"),
            "block")

    def test_plain_approve(self):
        self.assertEqual(parse("## Verdict\napprove — looks fine"), "approve")

    def test_compound_verdict_not_truncated_to_prefix(self):
        self.assertEqual(parse("## Verdict\napprove-with-findings: two minors"),
                         "approve-with-findings")

    def test_compound_with_prose(self):
        self.assertEqual(parse("## Verdict\napprove-with-findings not just approve"),
                         "approve-with-findings")

    def test_missing_section(self):
        self.assertIsNone(parse("## Findings\nno verdict here"))

    def test_empty_section(self):
        self.assertIsNone(parse("## Verdict\n"))

    def test_blank_lines_before_verdict_are_skipped(self):
        self.assertEqual(parse("## Verdict\n\n\nblock — real"), "block")

    def test_markdown_decorated_verdict_is_unrecognized_not_crash(self):
        """Decoration fails closed deliberately: strict format, precise error."""
        self.assertEqual(parse("## Verdict\n**block** — x"), "unrecognized")
        self.assertEqual(parse("## Verdict\n- approve"), "unrecognized")
        self.assertEqual(parse("## Verdict\nVerdict: block"), "unrecognized")

    def test_unrelated_prose_is_unrecognized(self):
        self.assertEqual(parse("## Verdict\nmaybe — unclear"), "unrecognized")

    def test_case_insensitive_section_marker(self):
        self.assertEqual(parse("## VERDICT\napprove — fine"), "approve")


if __name__ == "__main__":
    unittest.main()
