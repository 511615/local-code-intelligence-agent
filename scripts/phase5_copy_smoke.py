"""Check temporary-copy mechanics with a toy repository created by this script."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


def git(directory: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-c', 'core.autocrlf=false', *args], cwd=directory,
        text=True, capture_output=True, check=True, timeout=15,
    ).stdout


def stop_fixture_process(copy: Path, mode: str) -> None:
    with subprocess.Popen(
        [sys.executable, '-I', '-B', '-c', 'import time; time.sleep(60)'],
        cwd=copy,
    ) as process:
        try:
            if mode == 'timeout':
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    return
                raise AssertionError('Expected the fixture process to time out')
        finally:
            process.kill()
            process.wait(timeout=5)


def check_copy(source: Path, mode: str) -> None:
    started = perf_counter()
    with TemporaryDirectory(prefix='lcia-phase5-copy-') as directory:
        temporary = Path(directory)
        copy = temporary / 'copy'
        git(temporary, 'clone', '--quiet', '--template=', '--no-hardlinks', '--', str(source), str(copy))
        replacement = 3 if mode == 'failure' else 2
        (copy / 'calculator.py').write_bytes(f'VALUE = {replacement}\n'.encode())
        diff = git(copy, 'diff', '--', 'calculator.py')
        assert '-VALUE = 1' in diff and f'+VALUE = {replacement}' in diff, diff

        if mode in ('success', 'failure'):
            result = subprocess.run(
                [sys.executable, '-I', '-B', 'check_value.py'], cwd=copy,
                capture_output=True, text=True, timeout=5,
            )
            assert result.returncode == int(mode == 'failure'), result.stderr
            if mode == 'failure':
                assert 'unexpected value' in result.stderr, result.stderr
        else:
            stop_fixture_process(copy, mode)

    assert not temporary.exists(), temporary
    assert (source / 'calculator.py').read_bytes() == b'VALUE = 1\n'
    assert not git(source, 'status', '--porcelain')
    print(f'{mode}: diff captured, copy removed, source unchanged ({perf_counter() - started:.2f}s)')


def main() -> None:
    with TemporaryDirectory(prefix='lcia-phase5-source-') as directory:
        source = Path(directory)
        git(source, 'init', '--quiet', '--template=')
        (source / 'calculator.py').write_bytes(b'VALUE = 1\n')
        (source / 'check_value.py').write_bytes(
            b"import runpy\nassert runpy.run_path('calculator.py')['VALUE'] == 2, 'unexpected value'\n"
        )
        git(source, 'add', '--', 'calculator.py', 'check_value.py')
        git(source, '-c', 'user.name=Phase 5 Probe', '-c', 'user.email=probe@example.invalid',
            'commit', '--quiet', '--no-verify', '-m', 'Fixture')
        for mode in ('success', 'failure', 'timeout', 'cancel'):
            check_copy(source, mode)


if __name__ == '__main__':
    main()
