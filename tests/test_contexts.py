"""Tests for checkpoints, briefs and result artifacts."""
import errno
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from subr import contexts as C


def git_repo():
    path = tempfile.mkdtemp()
    subprocess.run(["git", "init", "-q", path], check=True)
    subprocess.run(["git", "-C", path, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", path, "config", "user.name", "t"], check=True)
    with open(os.path.join(path, "a.py"), "w") as f:
        f.write("x = 1\n")
    subprocess.run(["git", "-C", path, "add", "."], check=True)
    subprocess.run(["git", "-C", path, "commit", "-qm", "init"], check=True)
    return path


class TestCheckpoints(unittest.TestCase):
    def test_clean_repo_verifies(self):
        path = git_repo()
        cp = C.checkpoint(path)
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertTrue(ok, detail)

    def test_subdirectory_checkout_is_normalized_to_repo_root(self):
        path = git_repo()
        subdir = os.path.join(path, "pkg")
        os.makedirs(subdir)
        root_cp = C.checkpoint(path)
        sub_cp = C.checkpoint(subdir)
        self.assertEqual(sub_cp, root_cp)
        self.assertEqual(C.canonical_checkout(subdir), os.path.realpath(path))

    def test_edit_invalidates(self):
        path = git_repo()
        cp = C.checkpoint(path)
        with open(os.path.join(path, "a.py"), "a") as f:
            f.write("y = 2\n")
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_ephemeral_files_excluded(self):
        path = git_repo()
        cp = C.checkpoint(path)
        cache = os.path.join(path, "__pycache__")
        os.makedirs(cache)
        with open(os.path.join(cache, "a.pyc"), "w") as f:
            f.write("bytes")
        os.makedirs(os.path.join(path, ".pytest_cache"))
        with open(os.path.join(path, ".pytest_cache", "v"), "w") as f:
            f.write("x")
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertTrue(ok, f"ephemeral artifacts invalidated checkpoint: {detail}")

    def test_meaningful_untracked_included(self):
        path = git_repo()
        cp = C.checkpoint(path)
        with open(os.path.join(path, "new_module.py"), "w") as f:
            f.write("z = 3\n")
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_binary_tracked_content_change_invalidates(self):
        path = git_repo()
        target = os.path.join(path, "blob.bin")
        with open(target, "wb") as f:
            f.write(b"\x00\x01\x00\x02")
        subprocess.run(["git", "-C", path, "add", "blob.bin"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "binary"], check=True)
        cp = C.checkpoint(path)
        with open(target, "wb") as f:
            f.write(b"\x00\x03\x00\x04")
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_non_utf8_tracked_change_is_fingerprinted_not_a_crash(self):
        path = git_repo()
        target = os.path.join(path, "latin.txt")
        with open(target, "wb") as f:
            f.write(b"value=\xff\n")
        subprocess.run(["git", "-C", path, "add", "latin.txt"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "nonutf8"], check=True)
        cp = C.checkpoint(path)
        with open(target, "wb") as f:
            f.write(b"value=\xfe\n")
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)
        self.assertIn("differs", detail)

    def test_external_diff_cannot_blind_checkpoint(self):
        path = git_repo()
        script = os.path.join(path, "constant-diff.sh")
        with open(script, "w") as f:
            f.write("#!/bin/sh\nprintf 'constant\\n'\n")
        os.chmod(script, 0o755)
        old = os.environ.get("GIT_EXTERNAL_DIFF")
        os.environ["GIT_EXTERNAL_DIFF"] = script
        try:
            with open(os.path.join(path, "a.py"), "a") as f:
                f.write("y = 2\n")
            cp = C.checkpoint(path)
            with open(os.path.join(path, "a.py"), "a") as f:
                f.write("z = 3\n")
            ok, _ = C.verify_checkpoint(path, cp)
        finally:
            if old is None:
                os.environ.pop("GIT_EXTERNAL_DIFF", None)
            else:
                os.environ["GIT_EXTERNAL_DIFF"] = old
        self.assertFalse(ok)

    def test_untracked_mode_change_invalidates(self):
        path = git_repo()
        target = os.path.join(path, "script.py")
        with open(target, "w") as f:
            f.write("print('x')\n")
        cp = C.checkpoint(path)
        os.chmod(target, 0o755)
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_untracked_leading_space_path_is_hashed_exactly(self):
        path = git_repo()
        target = os.path.join(path, " leading.txt")
        with open(target, "w") as f:
            f.write("one\n")
        cp = C.checkpoint(path)
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertTrue(ok, detail)
        with open(target, "w") as f:
            f.write("two\n")
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_untracked_non_utf8_filename_is_hashed_exactly(self):
        path = git_repo()
        target_bytes = os.fsencode(path) + b"/bad-\xff-name.txt"
        try:
            fd = os.open(target_bytes, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.EILSEQ):
                self.skipTest("filesystem does not permit invalid UTF-8 filenames")
            raise
        try:
            os.write(fd, b"one\n")
        finally:
            os.close(fd)
        cp = C.checkpoint(path)
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertTrue(ok, detail)
        with os.fdopen(os.open(target_bytes, os.O_WRONLY), "wb") as f:
            f.write(b"two\n")
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_untracked_symlink_retarget_invalidates(self):
        path = git_repo()
        for name in ("one.txt", "two.txt"):
            with open(os.path.join(path, name), "w") as f:
                f.write("same\n")
        link = os.path.join(path, "link.txt")
        os.symlink("one.txt", link)
        cp = C.checkpoint(path)
        os.unlink(link)
        os.symlink("two.txt", link)
        ok, _ = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)

    def test_gitignored_files_excluded(self):
        path = git_repo()
        with open(os.path.join(path, ".gitignore"), "w") as f:
            f.write("*.log\n")
        subprocess.run(["git", "-C", path, "add", ".gitignore"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "ignore"], check=True)
        cp = C.checkpoint(path)
        with open(os.path.join(path, "run.log"), "w") as f:
            f.write("noise")
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertTrue(ok, detail)

    def test_head_move_invalidates(self):
        path = git_repo()
        cp = C.checkpoint(path)
        with open(os.path.join(path, "a.py"), "a") as f:
            f.write("y = 2\n")
        subprocess.run(["git", "-C", path, "add", "."], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "second"], check=True)
        ok, detail = C.verify_checkpoint(path, cp)
        self.assertFalse(ok)
        self.assertIn("HEAD", detail)


class TestCheckoutDiff(unittest.TestCase):
    def test_diff_includes_tracked_edits_and_untracked_files(self):
        path = git_repo()
        with open(os.path.join(path, "a.py"), "a") as f:
            f.write("feature = True\n")
        with open(os.path.join(path, "new_module.py"), "w") as f:
            f.write("new_value = 3\n")
        diff = C.checkout_diff(path)
        self.assertIn("+feature = True", diff)
        self.assertIn("new_module.py", diff)
        self.assertIn("+new_value = 3", diff)

    def test_diff_against_task_base_includes_committed_implementation(self):
        path = git_repo()
        base = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"],
                              check=True, capture_output=True, text=True).stdout.strip()
        with open(os.path.join(path, "a.py"), "a") as f:
            f.write("committed_feature = True\n")
        subprocess.run(["git", "-C", path, "add", "a.py"], check=True)
        subprocess.run(["git", "-C", path, "commit", "-qm", "implementation"], check=True)
        self.assertEqual(C.checkout_diff(path), "(no diff: checkout matches HEAD)")
        diff = C.checkout_diff(path, base_rev=base)
        self.assertIn("+committed_feature = True", diff)

    def test_empty_untracked_file_is_represented(self):
        path = git_repo()
        open(os.path.join(path, "empty.py"), "w").close()
        diff = C.checkout_diff(path)
        self.assertIn("empty.py", diff)
        self.assertIn("empty", diff.lower())

    def test_untracked_symlink_diff_does_not_embed_target_contents(self):
        path = git_repo()
        outside = os.path.join(tempfile.mkdtemp(), "outside-secret")
        with open(outside, "w") as f:
            f.write("SECRET_CANARY\n")
        os.symlink(outside, os.path.join(path, "linked-secret"))
        diff = C.checkout_diff(path)
        self.assertNotIn("SECRET_CANARY", diff)
        self.assertIn("linked-secret", diff)
        self.assertIn("120000", diff)
        self.assertIn("symlink target:", diff)

    def test_untracked_control_binary_is_marked_without_raw_control_bytes(self):
        path = git_repo()
        with open(os.path.join(path, "blob.bin"), "wb") as f:
            f.write(b"\x00\x01binary-secret\n")
        diff = C.checkout_diff(path)
        self.assertIn("blob.bin", diff)
        self.assertIn("binary or control-character content", diff)
        self.assertNotIn("binary-secret", diff)
        self.assertFalse(any(ord(c) < 32 and c not in "\n\t\r" for c in diff))

    def test_display_relpath_is_utf8_inverse_and_lossy(self):
        self.assertEqual(C._display_relpath("cafe\u0301.py"), "cafe\u0301.py")
        display = C._display_relpath("bad-\udcff-name.bin")
        self.assertEqual(display, "bad-�-name.bin")
        display.encode("utf-8")

    def test_untracked_non_utf8_filename_is_displayed_lossily_not_crashing_encode(self):
        path = git_repo()
        target_bytes = os.fsencode(path) + b"/bad-\xff-name.bin"
        try:
            fd = os.open(target_bytes, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.EILSEQ):
                self.skipTest("filesystem does not permit invalid UTF-8 filenames")
            raise
        try:
            os.write(fd, b"text\n")
        finally:
            os.close(fd)
        diff = C.checkout_diff(path)
        diff.encode("utf-8")
        self.assertIn("bad-", diff)
        self.assertNotIn("\udcff", diff)


class TestBriefs(unittest.TestCase):
    TASK = {"request": "implement the parser", "level": "medium", "plan_revision": 2}

    def test_implementer_brief_sections(self):
        ev = {"plan": "step 1: write tokenizer", "decisions": "use recursive descent",
              "validation_commands": "python3 -m unittest", "failures": "attempt1: regex approach failed"}
        b = C.assemble_brief(self.TASK, "implement", ev)
        self.assertIn("tokenizer", b["text"])
        self.assertIn("recursive descent", b["text"])
        self.assertIn("unittest", b["text"])
        self.assertIn("regex approach", b["text"])

    def test_reviewer_excludes_self_assessment(self):
        ev = {"plan": "p", "diff": "+new code", "criteria": "must parse",
              "check_results": "tests pass", "implementer_notes": "I did a great job"}
        b = C.assemble_brief(self.TASK, "review", ev)
        self.assertIn("+new code", b["text"])
        self.assertNotIn("great job", b["text"])

    def test_budget_drops_optional_first(self):
        ev = {"plan": "p", "validation_commands": "c",
              "history": "x" * 40000}  # ~10k tokens of optional recall history
        b = C.assemble_brief(self.TASK, "implement", ev, budget_tokens=2000)
        self.assertIn("history", b["omissions"])
        self.assertTrue(b["fit"])

    def test_failed_attempts_are_mandatory_for_correction_briefs(self):
        ev = {"plan": "p", "validation_commands": "c",
              "failures": "review finding detail " + ("x" * 40000)}
        b = C.assemble_brief(self.TASK, "correct", ev, budget_tokens=2000)
        self.assertNotIn("failed-attempts", b["omissions"])
        self.assertIn("review finding detail", b["text"])
        self.assertTrue(b["overflow"])
        self.assertFalse(b["fit"])

    def test_mandatory_never_truncated_but_overflow_flags(self):
        ev = {"plan": "p" * 40000, "validation_commands": "c"}
        b = C.assemble_brief(self.TASK, "implement", ev, budget_tokens=1000)
        self.assertTrue(b["overflow"])
        self.assertFalse(b["fit"])
        self.assertIn("p" * 100, b["text"])  # mandatory content present in full

    def test_model_context_shrinks_budget(self):
        ev = {"plan": "p"}
        b = C.assemble_brief(self.TASK, "implement", ev, budget_tokens=14000,
                             model_context=8000)
        self.assertEqual(b["budget"], 8000 - 4096)


class TestResultArtifacts(unittest.TestCase):
    def valid(self):
        return {"schema_version": 1, "task_id": "task-1", "attempt_id": "a1",
                "phase": "implementing", "role": "implement", "status": "success",
                "decisions": [], "checks": [{"name": "tests", "result": "pass"}],
                "failures": [], "findings": []}

    def test_valid_passes(self):
        self.assertEqual(C.validate_result_artifact(self.valid(), "task-1", "a1"), [])

    def test_missing_fields(self):
        problems = C.validate_result_artifact({"schema_version": 1})
        self.assertTrue(any("missing" in p for p in problems))

    def test_task_mismatch(self):
        problems = C.validate_result_artifact(self.valid(), "task-other", "a1")
        self.assertTrue(any("task mismatch" in p for p in problems))

    def test_attempt_mismatch(self):
        problems = C.validate_result_artifact(self.valid(), "task-1", "other")
        self.assertTrue(any("attempt mismatch" in p for p in problems))

    def test_invalid_status(self):
        a = self.valid()
        a["status"] = "done"
        self.assertTrue(C.validate_result_artifact(a))

    def test_json_valid_wrong_types_are_problems_not_crashes(self):
        cases = []
        a = self.valid(); a["status"] = ["success"]; cases.append(("status-list", a))
        a = self.valid(); a["checks"] = None; cases.append(("checks-null", a))
        a = self.valid(); a["findings"] = 123; cases.append(("findings-int", a))
        a = self.valid(); a["checks"] = [{"name": None, "result": "fail"}]; cases.append(("check-name-null", a))
        for name, artifact in cases:
            with self.subTest(name=name):
                problems = C.validate_result_artifact(artifact)
                self.assertTrue(problems)
                self.assertIsInstance(problems, list)

    def test_bad_check_shape(self):
        a = self.valid()
        a["checks"] = [{"name": "tests"}]
        self.assertTrue(C.validate_result_artifact(a))

    def test_not_an_object(self):
        self.assertTrue(C.validate_result_artifact([1, 2]))


if __name__ == "__main__":
    unittest.main()
