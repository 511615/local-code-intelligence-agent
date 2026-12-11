"""Preview one exact edit against a committed Python file."""

from difflib import unified_diff
from io import StringIO
from pathlib import Path, PurePosixPath
import re
import subprocess

from .snapshot import Limits, git


MAX_SOURCE_BYTES = Limits().max_file_bytes


def prepare_edit(repository: Path, path: str, old_text: str, new_text: str) -> tuple[dict, bytes]:
    """Return a committed-source preview and the replacement file bytes."""
    portable = PurePosixPath(path)
    if (not portable.parts or portable.is_absolute() or portable.as_posix() != path
            or any(part in {'.', '..'} for part in portable.parts)
            or re.search(r'[\\:\x00-\x1f\x7f]', path) or portable.suffix != '.py'):
        raise ValueError('Choose an existing Python file using a relative Git path')
    if not old_text or old_text == new_text:
        raise ValueError('The old text must be non-empty and differ from the replacement')
    if any('\0' in text or len(text.encode('utf-8')) > MAX_SOURCE_BYTES for text in (old_text, new_text)):
        raise ValueError('The edit must contain bounded UTF-8 text')

    root = repository.resolve(strict=True)
    try:
        if git(root, 'rev-parse', '--show-prefix', local_only=True).stdout.strip():
            raise ValueError('Pass the Git worktree root')
        options = ('--no-replace-objects', '--literal-pathspecs')
        revision = git(root, *options, 'rev-parse', '--verify', 'HEAD^{commit}', local_only=True).stdout.decode('ascii').strip()
        entry = git(root, *options, 'ls-tree', '-z', revision, '--', path, local_only=True).stdout
        metadata, separator, name = entry.partition(b'\t')
        if separator != b'\t' or name != path.encode('utf-8') + b'\0':
            raise ValueError('Choose one Python file tracked in HEAD')
        mode, kind, object_id = metadata.decode('ascii').split()
        if mode not in ('100644', '100755') or kind != 'blob':
            raise ValueError('Choose a regular tracked file')
        if int(git(root, *options, 'cat-file', '-s', object_id, local_only=True).stdout) > MAX_SOURCE_BYTES:
            raise ValueError('Source exceeds the file size limit')
        original = git(root, *options, 'cat-file', 'blob', object_id, local_only=True).stdout.decode('utf-8')
    except subprocess.CalledProcessError as error:
        raise ValueError('Could not read a committed Git revision and source file') from error

    position = original.find(old_text)
    if '\0' in original or position == -1 or original.find(old_text, position + 1) != -1:
        raise ValueError('The old text must occur exactly once in the committed UTF-8 file')
    edited = original.replace(old_text, new_text, 1)
    edited_bytes = edited.encode('utf-8')
    if len(edited_bytes) > MAX_SOURCE_BYTES:
        raise ValueError('The edited text exceeds the file size limit')

    diff = []
    for line in unified_diff(StringIO(original).readlines(), StringIO(edited).readlines(),
                             fromfile=f'a/{path}', tofile=f'b/{path}'):
        diff.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    result = {'status': 'preview', 'base_revision': revision, 'path': path, 'diff': ''.join(diff)}
    return result, edited_bytes


def preview_edit(repository: Path, path: str, old_text: str, new_text: str) -> dict:
    """Return a diff from Git objects without checking out or running repository code."""
    preview, _ = prepare_edit(repository, path, old_text, new_text)
    return preview
