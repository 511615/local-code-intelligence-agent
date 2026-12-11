import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.editing import WritebackConflict, prepare_edit, preview_edit, writeback_edit
from backend.snapshot import git


class EditPreviewTests(unittest.TestCase):
    def setUp(self):
        self.repo = Path(self.enterContext(TemporaryDirectory()))
        git(self.repo, 'init', '--quiet', '--template=')
        self.source = self.repo / 'calculator.py'
        self.source.write_bytes(b'VALUE = 1\nOTHER = 1\n# aaa\n')
        git(self.repo, 'add', '--', self.source.name)
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--quiet', '--no-verify', '-m', 'fixture')
        self.revision = git(self.repo, 'rev-parse', 'HEAD').stdout.decode().strip()

    def test_preview_uses_head_and_preserves_local_edit(self):
        self.source.write_bytes(b'VALUE = 99\nOTHER = 1\n')
        before = git(self.repo, 'status', '--porcelain').stdout
        result = preview_edit(self.repo, self.source.name, 'VALUE = 1', 'VALUE = 2')
        self.assertEqual(result['base_revision'], self.revision)
        self.assertIn('-VALUE = 1\n+VALUE = 2\n', result['diff'])
        self.assertEqual(self.source.read_bytes(), b'VALUE = 99\nOTHER = 1\n')
        self.assertEqual(git(self.repo, 'status', '--porcelain').stdout, before)

    def test_rejects_ambiguous_or_missing_old_text(self):
        for old in ('1', 'aa', 'missing', ''):
            with self.subTest(old=old), self.assertRaises(ValueError):
                preview_edit(self.repo, self.source.name, old, 'replacement')

    def test_rejects_paths_outside_the_supported_scope(self):
        (self.repo / 'new.py').write_bytes(b'VALUE = 1\n')
        for path in ('../calculator.py', './calculator.py', 'new.py', '*.py', '.git/config'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                preview_edit(self.repo, path, 'VALUE = 1', 'VALUE = 2')

    def test_git_diff_marks_missing_final_newline(self):
        result = preview_edit(self.repo, self.source.name, '# aaa\n', '# bbb')
        self.assertTrue(result['diff'].endswith('+# bbb\n\\ No newline at end of file\n'))

    def test_cli_returns_json_without_writing_to_the_repository(self):
        result = subprocess.run(
            [sys.executable, '-m', 'backend', 'edit-preview', str(self.repo), self.source.name,
             '--old', 'VALUE = 1', '--new', 'VALUE = 2'],
            capture_output=True, text=True, check=True, timeout=15,
        )
        self.assertEqual(json.loads(result.stdout)['status'], 'preview')
        self.assertEqual(git(self.repo, 'status', '--porcelain').stdout, b'')


    def test_writeback_checks_conflicts_and_cleans_up_replacement_failure(self):
        old, new = 'VALUE = 1', 'VALUE = 2'
        _, edited = prepare_edit(self.repo, self.source.name, old, new)
        original = self.source.read_bytes()

        def apply():
            return writeback_edit(self.repo, self.revision, self.source.name, old, new, edited)

        other = self.repo / 'untracked.txt'
        other.touch()
        with self.assertRaises(WritebackConflict):
            apply()
        other.unlink()
        git(self.repo, 'update-index', '--assume-unchanged', self.source.name)
        self.source.write_bytes(b'VALUE = 9\n')
        with self.assertRaises(WritebackConflict):
            apply()
        self.assertEqual(self.source.read_bytes(), b'VALUE = 9\n')
        self.source.write_bytes(original)
        git(self.repo, 'update-index', '--no-assume-unchanged', self.source.name)
        with patch('backend.editing.os.replace', side_effect=PermissionError), self.assertRaises(PermissionError):
            apply()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(list(self.repo.glob('.lcia-*.tmp')), [])
        self.assertEqual(apply()['status'], 'written')
        self.assertEqual(self.source.read_bytes(), edited)
        self.assertEqual(git(self.repo, 'diff', '--cached', '--name-only').stdout, b'')
        self.assertEqual(git(self.repo, 'rev-parse', 'HEAD').stdout.decode().strip(), self.revision)

    def test_writeback_rejects_changed_head_and_link(self):
        old, new = 'VALUE = 1', 'VALUE = 2'
        _, edited = prepare_edit(self.repo, self.source.name, old, new)
        arguments = self.repo, self.revision, self.source.name, old, new, edited
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--quiet', '--allow-empty', '-m', 'advance HEAD')
        with self.assertRaises(WritebackConflict):
            writeback_edit(*arguments)
        from backend.editing import _checked_target
        other = self.repo / 'outside-target.txt'
        other.write_bytes(self.source.read_bytes())
        self.source.unlink()
        try:
            self.source.symlink_to(other)
        except OSError as error:
            self.skipTest(f'Symlink creation unavailable: {error}')
        with self.assertRaises(WritebackConflict):
            _checked_target(self.repo, self.source.name)


    def test_writeback_checks_worktree_without_running_configured_filter(self):
        (self.repo / '.gitattributes').write_bytes(b'*.py filter=fixture\n')
        git(self.repo, 'add', '.gitattributes')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '--quiet', '-m', 'attributes')
        git(self.repo, 'config', 'filter.fixture.clean', 'lcia-fixture-nonexistent-command')
        git(self.repo, 'config', 'filter.fixture.required', 'true')
        old, new = 'VALUE = 1', 'VALUE = 2'
        preview, edited = prepare_edit(self.repo, self.source.name, old, new)
        original = self.source.read_bytes()
        self.source.write_bytes(original + b'# draft\n')
        arguments = self.repo, preview['base_revision'], self.source.name, old, new, edited
        with self.assertRaises(WritebackConflict):
            writeback_edit(*arguments)
        self.assertEqual(self.source.read_bytes(), original + b'# draft\n')
        self.source.write_bytes(original)
        self.assertEqual(writeback_edit(*arguments)['status'], 'written')
        self.assertEqual(self.source.read_bytes(), edited)
