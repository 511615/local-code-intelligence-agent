"""Preview one exact edit against a committed Python file."""

from difflib import unified_diff
from hashlib import sha256
from io import StringIO
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile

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


class WritebackConflict(ValueError):
    """The tested change no longer applies to the local worktree."""


def _checked_target(root: Path, path: str) -> tuple[Path, os.stat_result]:
    relative = Path(path)
    if (relative.as_posix() != path or relative.anchor or relative.suffix != '.py'
            or any(part in {'.', '..'} or part.casefold() == '.git' for part in relative.parts)
            or (os.name == 'nt' and (relative.is_reserved() or any(
                part.endswith(('.', ' ')) or Path(part).is_reserved() for part in relative.parts)))):
        raise WritebackConflict('目标路径已失效，请重新预览')
    target = root
    for part in relative.parts:
        target /= part
        try:
            info = target.lstat()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise WritebackConflict('目标路径已变化，请重新预览') from error
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise WritebackConflict('目标路径包含链接，请重新预览')
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or target.resolve() != target or not target.is_relative_to(root)):
        raise WritebackConflict('目标须为仓库内独立的普通文件，请重新预览')
    return target, info


def _require_clean_worktree(repository: Path, temporary: str | None = None) -> None:
    entries = git(repository, 'ls-files', '-v', '--stage', '-z', local_only=True).stdout.split(b'\0')
    if any(entry[:1] == b'S' or entry[:1].islower() for entry in entries if entry):
        raise WritebackConflict('Git 索引含可能隐藏文件变化的标记，请检查后重新预览')
    if any(entry[2:9] == b'160000 ' for entry in entries):
        raise WritebackConflict('工作区包含子模块，无法安全写回')
    filters = git(repository, 'config', '--null', '--name-only', '--get-regexp',
                  r'^filter\..*\.(clean|process|required)$', check=False, local_only=True)
    if filters.returncode not in (0, 1):
        filters.check_returncode()
    # Git status can run content filters while refreshing the index.
    options = ['-c', 'core.fsmonitor=false']
    for key in sorted(set(filters.stdout.split(b'\0')) - {b''}):
        name = key.decode('utf-8')
        value = 'false' if name.endswith('.required') else ''
        options.extend(('-c', f'{name}={value}'))
    exclusion = ('--', '.', f':(top,exclude,literal){temporary}') if temporary else ()
    if git(repository, *options, 'status', '--porcelain=v1',
           '--untracked-files=all', '--ignore-submodules=none', *exclusion, local_only=True).stdout:
        raise WritebackConflict('工作区存在未提交修改，请处理后重新预览')


def writeback_edit(repository: Path, revision: str, path: str, old_text: str,
                   new_text: str, edited_bytes: bytes) -> dict:
    """Apply the exact tested bytes to a clean worktree at the reviewed revision."""
    try:
        preview, current_candidate = prepare_edit(repository, path, old_text, new_text)
    except ValueError as error:
        raise WritebackConflict('提交基线或文件内容已变化，请重新预览') from error
    if preview['base_revision'] != revision or current_candidate != edited_bytes:
        raise WritebackConflict('提交基线已变化，请重新预览并测试')

    _require_clean_worktree(repository)

    options = ('--no-replace-objects', '--literal-pathspecs')
    original = git(repository, *options, 'cat-file', 'blob', f'{revision}:{path}', local_only=True).stdout
    target, before = _checked_target(repository, path)
    with target.open('rb') as stream:
        if stream.read(MAX_SOURCE_BYTES + 1) != original:
            raise WritebackConflict('目标文件字节与测试基线不同，请检查文件和换行设置')

    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix='.lcia-', suffix='.tmp', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(edited_bytes)
            os.chmod(temporary, stat.S_IMODE(before.st_mode))
            stream.flush()
            os.fsync(stream.fileno())

        _require_clean_worktree(repository, temporary.relative_to(repository).as_posix())
        current_revision = git(repository, *options, 'rev-parse', '--verify', 'HEAD^{commit}',
                               local_only=True).stdout.decode('ascii').strip()
        if current_revision != revision:
            raise WritebackConflict('写回前提交已变化，请重新预览')
        target, after = _checked_target(repository, path)
        with target.open('rb') as stream:
            if (not os.path.samestat(before, after) or before.st_mode != after.st_mode
                    or stream.read(MAX_SOURCE_BYTES + 1) != original):
                raise WritebackConflict('写回前目标已变化，请重新预览')
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'status': 'written', 'base_revision': revision, 'path': path,
            'sha256': sha256(edited_bytes).hexdigest()}
