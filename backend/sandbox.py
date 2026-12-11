"""Run a fixed project test command inside the local rootless Podman sandbox."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .editing import prepare_edit
from .snapshot import git


BASE_IMAGE = "localhost/lcia-phase5:noble"
TEST_IMAGE = "localhost/lcia-phase5.1:noble"
BASE_IMAGE_DIGEST = "156726bbc8b95461603d2af7d5abb3613b1a574f2bc2aebebb8c4e0a00c90a9b"
BASE_IMAGE_ID = f"sha256:{BASE_IMAGE_DIGEST}"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
REQUIREMENT_FILES = ("requirements-qa.txt", "requirements-retrieval.txt")
FIXED_TEST_COMMAND = ("python3", "-I", "-B", "-m", "unittest", "discover", "-s", "tests", "-t", ".", "-v")
IMAGE_LABEL_PREFIX = "org.local-code-intelligence-agent.sandbox"


@dataclass(frozen=True)
class SandboxLimits:
    distribution: str = "Ubuntu-24.04"
    timeout_seconds: float = 300.0
    output_bytes: int = 256 * 1024
    max_files: int = 10_000
    max_snapshot_bytes: int = 64 * 1024 * 1024
    max_file_bytes: int = 8 * 1024 * 1024
    memory: str = "1g"
    cpus: str = "1"
    pids: int = 64
    tmpfs: str = "256m"
    shm_size: str = "16m"


@dataclass(frozen=True)
class TestRequest:
    repository: Path
    base_revision: str
    path: str
    old_text: str
    new_text: str
    edited_bytes: bytes
    diff: str


class SandboxError(RuntimeError):
    """The isolated test could not be safely prepared or completed."""


_WSL_RECEIVER = r'''
import hashlib
import json
import re
import shutil
import sys
import tarfile
from pathlib import Path

MAX_FILES = 10000
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
RUN_ID = re.compile(r"^[0-9a-f]{32}$")


def base_dir():
    home = Path.home()
    if home.is_symlink() or not home.is_dir():
        raise ValueError("invalid WSL home directory")
    current = home
    for name in (".cache", "local-code-intelligence-agent", "runs"):
        current = current / name
        if current.exists() or current.is_symlink():
            if current.is_symlink() or not current.is_dir():
                raise ValueError("invalid WSL temporary directory")
        else:
            current.mkdir(mode=0o700)
            current.chmod(0o700)
    return current


def safe_path(name, prefix):
    if not name.startswith(prefix + "/") or "\\" in name or ":" in name:
        raise ValueError("invalid snapshot path")
    relative = name[len(prefix) + 1:]
    parts = relative.split("/")
    if not relative or any(part in ("", ".", "..") for part in parts):
        raise ValueError("invalid snapshot path")
    if any(any(ord(char) < 32 or ord(char) == 127 for char in part) for part in parts):
        raise ValueError("invalid snapshot path")
    return relative, parts


def receive(header):
    run_id = header.get("run_id", "")
    directory_name = header.get("directory", "")
    prefix = header.get("prefix", "")
    if not RUN_ID.fullmatch(run_id) or directory_name not in ("workspace", "context"):
        raise ValueError("invalid run identifier")
    if prefix != directory_name:
        raise ValueError("invalid archive prefix")
    runs = base_dir()
    root = runs / run_id
    if root.exists() or root.is_symlink():
        raise ValueError("run directory already exists")
    root.mkdir(mode=0o700)
    directory = root / directory_name
    directory.mkdir(mode=0o755)
    seen = set()
    hashes = {}
    total = 0
    count = 0
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for item in archive:
            relative, parts = safe_path(item.name, prefix)
            if not item.isfile() or item.size < 0 or item.size > MAX_FILE_BYTES:
                raise ValueError("snapshot contains an unsupported file")
            if relative in seen:
                raise ValueError("snapshot contains a duplicate path")
            seen.add(relative)
            count += 1
            total += item.size
            if count > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise ValueError("snapshot exceeds its size limit")
            parent = directory
            for part in parts[:-1]:
                parent = parent / part
                if parent.exists():
                    if parent.is_symlink() or not parent.is_dir():
                        raise ValueError("snapshot path conflicts with a file")
                else:
                    parent.mkdir(mode=0o755)
            target = parent / parts[-1]
            source = archive.extractfile(item)
            if source is None:
                raise ValueError("snapshot file could not be read")
            digest = hashlib.sha256()
            remaining = item.size
            with target.open("xb") as output:
                while remaining:
                    block = source.read(min(65536, remaining))
                    if not block:
                        raise ValueError("snapshot file ended unexpectedly")
                    output.write(block)
                    digest.update(block)
                    remaining -= len(block)
            target.chmod(0o755 if item.mode & 0o111 else 0o644)
            hashes[relative] = digest.hexdigest()
    expected = header.get("expected_hashes", {})
    if not count or any(hashes.get(name) != value for name, value in expected.items()):
        raise ValueError("snapshot files did not match the reviewed input")
    print(json.dumps({"status": "prepared", "run_id": run_id,
                      "directory": str(directory)}, separators=(",", ":")))


def cleanup(header):
    run_id = header.get("run_id", "")
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run identifier")
    runs = base_dir()
    target = runs / run_id
    if target.parent != runs or target.is_symlink():
        raise ValueError("invalid cleanup path")
    if target.exists():
        shutil.rmtree(target)
    if target.exists():
        raise ValueError("temporary directory remains")
    print(json.dumps({"status": "cleaned", "run_id": run_id}, separators=(",", ":")))


try:
    line = sys.stdin.buffer.readline(65537)
    if len(line) > 65536 or not line.endswith(b"\n"):
        raise ValueError("invalid request header")
    request = json.loads(line)
    if request.get("operation") == "receive":
        receive(request)
    elif request.get("operation") == "cleanup":
        cleanup(request)
    else:
        raise ValueError("invalid operation")
except Exception as error:
    print(json.dumps({"status": "error", "message": str(error)}, separators=(",", ":")), file=sys.stderr)
    raise SystemExit(1)
'''


def _valid_git_path(raw_path: bytes) -> str:
    try:
        name = raw_path.decode("utf-8")
    except UnicodeDecodeError as error:
        raise SandboxError("snapshot contains a non-UTF-8 path") from error
    portable = PurePosixPath(name)
    parts = name.split("/")
    if (not name or portable.is_absolute() or "\\" in name or ":" in name
            or any(part in ("", ".", "..") for part in parts)
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise SandboxError("snapshot contains an unsafe path")
    return name


def _tree_entries(repository: Path, revision: str, limits: SandboxLimits) -> list[tuple[str, str, str, int]]:
    raw = git(repository, "--no-replace-objects", "ls-tree", "-r", "-l", "-z", revision, local_only=True).stdout
    if len(raw) > 16 * 1024 * 1024:
        raise SandboxError("snapshot file list exceeds the size limit")
    entries = []
    total = 0
    for item in raw.split(b"\0"):
        if not item:
            continue
        metadata, separator, path_bytes = item.partition(b"\t")
        if not separator:
            raise SandboxError("Git returned an invalid snapshot entry")
        fields = metadata.decode("ascii").split()
        if len(fields) != 4:
            raise SandboxError("Git returned an invalid snapshot entry")
        mode, kind, object_id, size_text = fields
        name = _valid_git_path(path_bytes)
        if mode not in ("100644", "100755") or kind != "blob" or size_text == "-":
            raise SandboxError(f"snapshot contains an unsupported entry: {name}")
        size = int(size_text)
        if size > limits.max_file_bytes:
            raise SandboxError(f"snapshot file exceeds the size limit: {name}")
        total += size
        if total > limits.max_snapshot_bytes:
            raise SandboxError("snapshot exceeds the size limit")
        entries.append((name, object_id, mode, size))
        if len(entries) > limits.max_files:
            raise SandboxError("snapshot contains too many files")
    if not entries:
        raise SandboxError("snapshot is empty")
    return entries


def _read_blobs(repository: Path, entries: list[tuple[str, str, str, int]]) -> list[bytes]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    input_data = "".join(f"{object_id}\n" for _, object_id, _, _ in entries).encode("ascii")
    result = subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repository), "--no-replace-objects",
         "cat-file", "--batch"],
        input=input_data, capture_output=True, check=True, timeout=120, env=env,
    )
    data = result.stdout
    offset = 0
    blobs = []
    for _, object_id, _, expected_size in entries:
        header_end = data.find(b"\n", offset)
        if header_end < 0:
            raise SandboxError("Git returned an incomplete blob")
        fields = data[offset:header_end].decode("ascii").split()
        if len(fields) != 3 or fields[0] != object_id or fields[1] != "blob":
            raise SandboxError("Git returned an invalid blob header")
        size = int(fields[2])
        if size != expected_size:
            raise SandboxError("Git blob size changed while preparing the snapshot")
        offset = header_end + 1
        end = offset + size
        if end >= len(data) or data[end:end + 1] != b"\n":
            raise SandboxError("Git returned an incomplete blob")
        blobs.append(data[offset:end])
        offset = end + 1
    if offset != len(data):
        raise SandboxError("Git returned unexpected blob data")
    return blobs


def _build_archive(repository: Path, request: TestRequest, limits: SandboxLimits) -> tuple[bytes, str]:
    entries = _tree_entries(repository, request.base_revision, limits)
    blobs = _read_blobs(repository, entries)
    if any(name.startswith("tests/") for name, _, _, _ in entries) and not any(
            name == "tests/__init__.py" for name, _, _, _ in entries):
        # Python 3.12 requires unittest's start directory to be importable.
        # Keep the user's committed tree unchanged and add only this empty test-package marker.
        entries.append(("tests/__init__.py", "", "100644", 0))
        blobs.append(b"")
    archive_bytes = io.BytesIO()
    edited_hash = None
    with tarfile.open(fileobj=archive_bytes, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for (name, _, mode, _), content in zip(entries, blobs):
            if name == request.path:
                try:
                    original = content.decode("utf-8")
                except UnicodeDecodeError as error:
                    raise SandboxError("edited source is not valid UTF-8") from error
                position = original.find(request.old_text)
                if position < 0 or original.find(request.old_text, position + 1) >= 0:
                    raise SandboxError("the approved edit no longer matches the Git snapshot")
                expected = original.replace(request.old_text, request.new_text, 1).encode("utf-8")
                if expected != request.edited_bytes:
                    raise SandboxError("the reviewed edit does not match the Git snapshot")
                content = request.edited_bytes
                edited_hash = hashlib.sha256(content).hexdigest()
            info = tarfile.TarInfo(name=f"workspace/{name}")
            info.size = len(content)
            info.mode = 0o755 if mode == "100755" else 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(content))
    if edited_hash is None:
        raise SandboxError("edited file is missing from the Git snapshot")
    result = archive_bytes.getvalue()
    if len(result) > limits.max_snapshot_bytes + 8 * 1024 * 1024:
        raise SandboxError("packed snapshot exceeds the size limit")
    return result, edited_hash


def prepare_test_request(repository: Path, path: str, old_text: str, new_text: str) -> TestRequest:
    preview, edited_bytes = prepare_edit(repository, path, old_text, new_text)
    return TestRequest(repository.resolve(strict=True), preview["base_revision"], path,
                       old_text, new_text, edited_bytes, preview["diff"])


def _run_wsl_python(distribution: str, script: str, input_bytes: bytes,
                    timeout: float = 30.0) -> dict:
    try:
        result = subprocess.run(["wsl.exe", "-d", distribution, "--", "python3", "-I", "-c", script],
                                input=input_bytes, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError("could not communicate with the WSL sandbox") from error
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace")[-2000:]
        raise SandboxError(message or "WSL sandbox preparation failed")
    try:
        response = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SandboxError("WSL returned an invalid sandbox response") from error
    if response.get("status") not in ("prepared", "cleaned"):
        raise SandboxError(response.get("message", "WSL sandbox operation failed"))
    return response


def _archive_header(run_id: str, directory: str, expected_hashes: dict[str, str]) -> bytes:
    request = {"operation": "receive", "run_id": run_id, "directory": directory,
               "prefix": directory, "expected_hashes": expected_hashes}
    return json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"


def _create_wsl_directory(archive: bytes, directory: str, expected_hashes: dict[str, str],
                          limits: SandboxLimits, run_id: str) -> str:
    response = _run_wsl_python(limits.distribution, _WSL_RECEIVER,
                               _archive_header(run_id, directory, expected_hashes) + archive)
    if response.get("run_id") != run_id:
        raise SandboxError("WSL prepared an unexpected snapshot")
    path = response.get("directory", "")
    parts = PurePosixPath(path).parts
    expected_suffix = (".cache", "local-code-intelligence-agent", "runs", run_id, directory)
    if (len(parts) < len(expected_suffix) + 2 or parts[0] != "/" or parts[1] != "home"
            or tuple(parts[-len(expected_suffix):]) != expected_suffix):
        raise SandboxError("WSL returned an invalid snapshot path")
    return path


def _create_wsl_snapshot(archive: bytes, edited_path: str, edited_hash: str,
                         limits: SandboxLimits, run_id: str) -> str:
    return _create_wsl_directory(archive, "workspace", {edited_path: edited_hash}, limits, run_id)


def _cleanup_wsl_snapshot(run_id: str, limits: SandboxLimits) -> None:
    request = json.dumps({"operation": "cleanup", "run_id": run_id}, separators=(",", ":")).encode("ascii") + b"\n"
    response = _run_wsl_python(limits.distribution, _WSL_RECEIVER, request, timeout=15)
    if response.get("run_id") != run_id:
        raise SandboxError("WSL cleaned an unexpected snapshot")


def _requirements_hash() -> str:
    digest = hashlib.sha256()
    for name in REQUIREMENT_FILES:
        digest.update(name.encode("ascii"))
        digest.update(b"\0")
        digest.update((PROJECT_ROOT / name).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _preflight(limits: SandboxLimits) -> str:
    try:
        info = subprocess.run(["wsl.exe", "-d", limits.distribution, "--", "podman", "info", "--format",
                               "{{.Host.Security.Rootless}}"], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError("WSL or Podman is unavailable") from error
    if info.returncode or info.stdout.decode("ascii", "replace").strip().lower() != "true":
        raise SandboxError("rootless Podman is required")
    try:
        inspected = subprocess.run(["wsl.exe", "-d", limits.distribution, "--", "podman", "image", "inspect",
                                    TEST_IMAGE], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError("the Phase 5.1 test image is unavailable") from error
    if inspected.returncode:
        raise SandboxError("build the local Phase 5.1 test image before running tests")
    try:
        image = json.loads(inspected.stdout.decode("utf-8"))[0]
        labels = image["Config"]["Labels"] or {}
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise SandboxError("the test image metadata is invalid") from error
    expected = {
        f"{IMAGE_LABEL_PREFIX}.phase": "5.1",
        f"{IMAGE_LABEL_PREFIX}.base-image-id": BASE_IMAGE_ID,
        f"{IMAGE_LABEL_PREFIX}.requirements-sha256": _requirements_hash(),
    }
    if any(labels.get(name) != value for name, value in expected.items()):
        raise SandboxError("the local test image does not match the pinned base and test dependencies")
    return image["Id"]


class _OutputCapture:
    def __init__(self, limit: int):
        self.limit = limit
        self.lock = threading.Lock()
        self.total = 0
        self.stdout = bytearray()
        self.stderr = bytearray()
        self.exceeded = threading.Event()

    def read(self, stream, target: bytearray) -> None:
        while True:
            block = stream.read(8192)
            if not block:
                return
            with self.lock:
                available = max(0, self.limit - self.total)
                accepted = min(available, len(block))
                if accepted:
                    target.extend(block[:accepted])
                    self.total += accepted
                if accepted < len(block):
                    self.exceeded.set()


def _remove_container(name: str, limits: SandboxLimits) -> None:
    try:
        result = subprocess.run(["wsl.exe", "-d", limits.distribution, "--", "podman", "rm",
                                 "--force", "--ignore", name], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError("container cleanup failed") from error
    if result.returncode:
        raise SandboxError(result.stderr.decode("utf-8", "replace")[-2000:] or "container cleanup failed")


def _run_container(snapshot: str, image_id: str, limits: SandboxLimits,
                   cancel: Callable[[], bool] | None = None) -> tuple[dict, str | None]:
    name = f"lcia-test-{uuid.uuid4().hex}"
    command = ["wsl.exe", "-d", limits.distribution, "--", "podman", "run", "--rm", "--name", name,
               "--pull=never", "--http-proxy=false", "--network=none", "--read-only", "--read-only-tmpfs=false",
               "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={limits.tmpfs},mode=1777",
               "--shm-size", limits.shm_size, "--memory", limits.memory, "--memory-swap", limits.memory,
               "--cpus", limits.cpus, "--pids-limit", str(limits.pids), "--cap-drop=all",
               "--security-opt=no-new-privileges", "--user=65532:65532", "--env=HOME=/tmp",
               "--workdir=/workspace", "--log-driver=none", "--timeout", str(max(1, int(limits.timeout_seconds))),
               "--volume", f"{snapshot}:/workspace:ro", image_id, *FIXED_TEST_COMMAND]
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    except OSError as error:
        raise SandboxError("could not start the isolated test container") from error
    capture = _OutputCapture(limits.output_bytes)
    readers = [threading.Thread(target=capture.read, args=(process.stdout, capture.stdout), daemon=True),
               threading.Thread(target=capture.read, args=(process.stderr, capture.stderr), daemon=True)]
    for reader in readers:
        reader.start()
    started = time.monotonic()
    reason = None
    callback_error = None
    try:
        while process.poll() is None:
            if capture.exceeded.is_set():
                reason = "output_limit"
                break
            if cancel and cancel():
                reason = "cancelled"
                break
            if time.monotonic() - started >= limits.timeout_seconds:
                reason = "timeout"
                break
            time.sleep(0.05)
    except KeyboardInterrupt:
        reason = "cancelled"
    except Exception as error:
        reason = "cancelled"
        callback_error = error

    cleanup_error = None
    if reason:
        try:
            _remove_container(name, limits)
        except SandboxError as error:
            cleanup_error = error
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    else:
        process.wait()
        _remove_container(name, limits)
    for reader in readers:
        reader.join(timeout=5)
    if cleanup_error:
        raise cleanup_error
    if any(reader.is_alive() for reader in readers):
        raise SandboxError("container output streams did not close")
    if callback_error is not None:
        raise SandboxError("could not monitor the isolated test container") from callback_error
    if capture.exceeded.is_set() and reason is None:
        reason = "output_limit"
    result = {"exit_code": process.returncode, "stdout": bytes(capture.stdout),
              "stderr": bytes(capture.stderr), "elapsed_seconds": round(time.monotonic() - started, 3)}
    return result, reason


def run_isolated_tests(request: TestRequest, *, approved: bool,
                       limits: SandboxLimits | None = None,
                       cancel: Callable[[], bool] | None = None) -> dict:
    """Run the fixed unittest command after explicit approval."""
    limits = limits or SandboxLimits()
    preview = {"status": "preview", "base_revision": request.base_revision,
               "path": request.path, "diff": request.diff}
    if not approved:
        return {**preview, "status": "approval_required", "command": list(FIXED_TEST_COMMAND)}

    image_id = _preflight(limits)
    archive, edited_hash = _build_archive(request.repository, request, limits)
    run_id = uuid.uuid4().hex
    try:
        snapshot = _create_wsl_snapshot(archive, request.path, edited_hash, limits, run_id)
        result, stop_reason = _run_container(snapshot, image_id, limits, cancel)
        if stop_reason:
            status = stop_reason
        elif result["exit_code"] == 0:
            status = "passed"
        elif result["exit_code"] in (125, 126, 127):
            status = "execution_error"
        else:
            status = "failed"
        return {"status": status, "base_revision": request.base_revision, "path": request.path,
                "command": list(FIXED_TEST_COMMAND), "exit_code": result["exit_code"],
                "elapsed_seconds": result["elapsed_seconds"],
                "stdout": result["stdout"].decode("utf-8", "replace"),
                "stderr": result["stderr"].decode("utf-8", "replace"),
                "output_truncated": stop_reason == "output_limit", "diff": request.diff}
    finally:
        _cleanup_wsl_snapshot(run_id, limits)


def _build_context_archive() -> tuple[bytes, dict[str, str]]:
    files = {"Containerfile": PROJECT_ROOT / "containers" / "Containerfile",
             "requirements-qa.txt": PROJECT_ROOT / "requirements-qa.txt",
             "requirements-retrieval.txt": PROJECT_ROOT / "requirements-retrieval.txt"}
    output = io.BytesIO()
    hashes = {}
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, source in files.items():
            payload = source.read_bytes()
            hashes[name] = hashlib.sha256(payload).hexdigest()
            info = tarfile.TarInfo(name=f"context/{name}")
            info.size = len(payload)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(payload))
    return output.getvalue(), hashes


def build_test_image(distribution: str = "Ubuntu-24.04") -> str:
    """Build the pinned local test image from the Phase 5.0 base image."""
    limits = SandboxLimits(distribution=distribution)
    try:
        info = subprocess.run(["wsl.exe", "-d", distribution, "--", "podman", "info", "--format",
                               "{{.Host.Security.Rootless}}"], capture_output=True, timeout=15, check=False)
        base = subprocess.run(["wsl.exe", "-d", distribution, "--", "podman", "image", "inspect",
                               BASE_IMAGE], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SandboxError("WSL or Podman is unavailable") from error
    if info.returncode or info.stdout.decode("ascii", "replace").strip().lower() != "true":
        raise SandboxError("rootless Podman is required to build the test image")
    if base.returncode:
        raise SandboxError("the verified Phase 5.0 base image is unavailable")
    try:
        base_id = json.loads(base.stdout.decode("utf-8"))[0]["Id"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise SandboxError("the Phase 5.0 base image metadata is invalid") from error
    if base_id.removeprefix("sha256:") != BASE_IMAGE_DIGEST:
        raise SandboxError("the Phase 5.0 base image does not match the verified image")

    archive, file_hashes = _build_context_archive()
    requirement_hash = _requirements_hash()
    run_id = uuid.uuid4().hex
    try:
        context = _create_wsl_directory(archive, "context", file_hashes, limits, run_id)
        build = subprocess.run(
            ["wsl.exe", "-d", distribution, "--", "podman", "build", "--network=host", "--pull=never",
             "--tag", TEST_IMAGE, "--build-arg", f"SANDBOX_REQUIREMENTS_SHA256={requirement_hash}",
             "--build-arg", f"SANDBOX_BASE_IMAGE_ID={BASE_IMAGE_ID}", "--file", f"{context}/Containerfile", context],
            capture_output=True, timeout=900, check=False,
        )
        if build.returncode:
            detail = build.stderr.decode("utf-8", "replace")[-3000:]
            raise SandboxError(detail or "test image build failed")
    except subprocess.TimeoutExpired as error:
        raise SandboxError("test image build exceeded 15 minutes") from error
    finally:
        _cleanup_wsl_snapshot(run_id, limits)
    return _preflight(limits)
