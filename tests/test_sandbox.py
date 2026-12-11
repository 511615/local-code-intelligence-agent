import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.sandbox import (
    FIXED_TEST_COMMAND,
    SandboxError,
    SandboxLimits,
    _OutputCapture,
    _WSL_RECEIVER,
    _build_archive,
    _run_container,
    _valid_git_path,
    prepare_test_request,
    run_isolated_tests,
)
from backend.snapshot import git


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        git(self.root, "init", "--quiet", "--template=")
        self.source = self.root / "calculator.py"
        self.source.write_text("VALUE = 1\n", encoding="utf-8")
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_value.py").write_text(
            "import unittest\nfrom calculator import VALUE\n\n"
            "class ValueTests(unittest.TestCase):\n"
            "    def test_value(self):\n"
            "        self.assertEqual(VALUE, 2)\n",
            encoding="utf-8",
        )
        git(self.root, "add", "--", "calculator.py", "tests/test_value.py")
        git(self.root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--quiet", "--no-verify", "-m", "fixture")
        self.request = prepare_test_request(self.root, "calculator.py", "VALUE = 1", "VALUE = 2")

    def test_archive_uses_committed_snapshot_and_only_applies_reviewed_edit(self):
        self.source.write_text("VALUE = 900\n", encoding="utf-8")
        archive_bytes, edited_hash = _build_archive(
            self.root, self.request, SandboxLimits(),
        )
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
            candidate = archive.extractfile("workspace/calculator.py").read()
            other = archive.extractfile("workspace/tests/test_value.py").read()
        self.assertEqual(candidate, b"VALUE = 2\n")
        self.assertIn(b"assertEqual(VALUE, 2)", other)
        self.assertEqual(edited_hash, hashlib.sha256(candidate).hexdigest())
        self.assertEqual(self.source.read_text(encoding="utf-8"), "VALUE = 900\n")

    def test_snapshot_rejects_unsafe_git_paths(self):
        for path in (b"", b"../secret.py", b"a/../secret.py", b"/absolute.py", b"a\\b.py", b"a:b.py", b"bad\xff.py"):
            with self.subTest(path=path), self.assertRaises(SandboxError):
                _valid_git_path(path)

    def test_snapshot_applies_file_and_total_size_limits(self):
        with self.assertRaisesRegex(SandboxError, "file exceeds"):
            _build_archive(self.root, self.request, SandboxLimits(max_file_bytes=4))
        with self.assertRaisesRegex(SandboxError, "snapshot exceeds"):
            _build_archive(self.root, self.request, SandboxLimits(max_snapshot_bytes=20))

    def test_unapproved_request_never_checks_or_starts_container(self):
        with patch("backend.sandbox._preflight", side_effect=AssertionError("must not start")):
            result = run_isolated_tests(self.request, approved=False)
        self.assertEqual(result["status"], "approval_required")
        self.assertEqual(tuple(result["command"]), FIXED_TEST_COMMAND)

    def test_test_command_is_fixed_and_has_no_shell(self):
        self.assertEqual(FIXED_TEST_COMMAND, (
            "python3", "-I", "-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v",
        ))
        self.assertNotIn("shell", FIXED_TEST_COMMAND)

    def test_output_capture_keeps_exact_limit_and_detects_overflow(self):
        capture = _OutputCapture(5)
        capture.read(io.BytesIO(b"1234567"), capture.stdout)
        self.assertEqual(bytes(capture.stdout), b"12345")
        self.assertTrue(capture.exceeded.is_set())
        self.assertEqual(capture.total, 5)


    def test_cli_requires_interactive_confirmation_before_starting(self):
        result = subprocess.run(
            [sys.executable, "-m", "backend", "test-run", str(self.root), "calculator.py",
             "--old", "VALUE = 1", "--new", "VALUE = 2"],
            capture_output=True, stdin=subprocess.PIPE, text=True, check=False, timeout=15,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.count("\n{"), 0, repr(result.stdout))
        self.assertFalse("}\n{" in result.stdout, repr(result.stdout))
        plan = json.loads(result.stdout)
        self.assertEqual(plan["status"], "approval_required")
        self.assertEqual(tuple(plan["command"]), FIXED_TEST_COMMAND)
        self.assertIn("Interactive confirmation is required", result.stderr)
        self.assertIn("maximum_snapshot_bytes", plan["limits"])

    def test_container_run_reports_success_and_uses_fixed_command(self):
        class CompletedProcess:
            stdout = io.BytesIO(b"test output")
            stderr = io.BytesIO(b"")
            returncode = 0

            def poll(self):
                return 0

            def wait(self, **kwargs):
                return self.returncode

        with patch("backend.sandbox.subprocess.Popen", return_value=CompletedProcess()) as popen, \
                patch("backend.sandbox._remove_container") as remove:
            result, reason = _run_container("/home/lcia-sandbox/workspace", "sha256:image",
                                            SandboxLimits(), cancel=lambda: False)
        self.assertIsNone(reason)
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stdout"], b"test output")
        command = popen.call_args.args[0]
        self.assertEqual(tuple(command[-len(FIXED_TEST_COMMAND):]), FIXED_TEST_COMMAND)
        self.assertNotIn("--network=host", command)
        self.assertIn("--network=none", command)
        self.assertIn("--read-only", command)
        self.assertIn("--pull=never", command)
        remove.assert_called_once()

    def test_container_run_terminates_when_output_exceeds_limit(self):
        class RunningProcess:
            stdout = io.BytesIO(b"x" * 30)
            stderr = io.BytesIO(b"")
            returncode = None

            def poll(self):
                return self.returncode

            def wait(self, **kwargs):
                self.returncode = -9
                return self.returncode

            def kill(self):
                self.returncode = -9

        limits = SandboxLimits(output_bytes=10)
        with patch("backend.sandbox.subprocess.Popen", return_value=RunningProcess()), \
                patch("backend.sandbox._remove_container") as remove:
            result, reason = _run_container("/home/lcia-sandbox/workspace", "sha256:image", limits)
        self.assertEqual(reason, "output_limit")
        self.assertEqual(len(result["stdout"]) + len(result["stderr"]), 10)
        remove.assert_called_once()

    def test_container_run_reports_cancelled_and_timeout(self):
        class RunningProcess:
            stdout = io.BytesIO(b"")
            stderr = io.BytesIO(b"")
            returncode = None

            def poll(self):
                return self.returncode

            def wait(self, **kwargs):
                self.returncode = -9
                return self.returncode

            def kill(self):
                self.returncode = -9

        for expected, limits, cancel in (
            ("cancelled", SandboxLimits(), lambda: True),
            ("timeout", SandboxLimits(timeout_seconds=0), None),
        ):
            with self.subTest(expected=expected), \
                    patch("backend.sandbox.subprocess.Popen", return_value=RunningProcess()), \
                    patch("backend.sandbox._remove_container"):
                _, reason = _run_container("/home/lcia-sandbox/workspace", "sha256:image", limits, cancel)
            self.assertEqual(reason, expected)

    def test_wsl_receiver_rejects_link_entries_and_cleans_partial_directory(self):
        with TemporaryDirectory() as home:
            request = {"operation": "receive", "run_id": "a" * 32, "directory": "workspace",
                       "prefix": "workspace", "expected_hashes": {}}
            archive_bytes = io.BytesIO()
            with tarfile.open(fileobj=archive_bytes, mode="w") as archive:
                info = tarfile.TarInfo("workspace/escape")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                archive.addfile(info)
            result = subprocess.run([sys.executable, "-c", _WSL_RECEIVER],
                                    input=json.dumps(request).encode() + b"\n" + archive_bytes.getvalue(),
                                    capture_output=True, env={**os.environ, "HOME": home, "USERPROFILE": home}, check=False)
            self.assertNotEqual(result.returncode, 0)
            run_path = Path(home) / ".cache/local-code-intelligence-agent/runs" / ("a" * 32)
            self.assertTrue(run_path.exists())
            # The caller's finally cleanup handles even a partially received archive.
            cleanup = {"operation": "cleanup", "run_id": "a" * 32}
            cleaned = subprocess.run([sys.executable, "-c", _WSL_RECEIVER],
                                     input=json.dumps(cleanup).encode() + b"\n",
                                     capture_output=True, env={**os.environ, "HOME": home, "USERPROFILE": home}, check=True)
            self.assertEqual(json.loads(cleaned.stdout)["status"], "cleaned")
            self.assertFalse(run_path.exists())


if __name__ == "__main__":
    unittest.main()
