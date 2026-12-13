"""Run bounded streaming smoke requests against a local llama.cpp server."""

import argparse
import ctypes
import os
import json
import socket
import sqlite3
import subprocess
import time
from threading import Event, Thread
import urllib.error
import urllib.request
from pathlib import Path


def verify_fts5():
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(code)")
        db.execute("INSERT INTO docs VALUES (?)", ("UserService refresh token",))
        assert db.execute(
            "SELECT count(*) FROM docs WHERE docs MATCH ?", ("refresh",)
        ).fetchone() == (1,)
    print(f"FTS5 OK (SQLite {sqlite3.sqlite_version})")


def gpu_memory():
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        return [int(line) for line in result.stdout.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def available_ram_mib():
    if os.name != "nt":
        return None
    # MEMORYSTATUSEX begins with two DWORDs followed by seven 64-bit values.
    status = (ctypes.c_uint64 * 8)()
    ctypes.cast(status, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status[2] // (1024 * 1024)


def sample_resources(stop, samples):
    start = time.monotonic()
    while not stop.is_set():
        samples.append({
            "elapsed_ms": round((time.monotonic() - start) * 1000),
            "gpu_used_mib": gpu_memory(),
            "system_ram_available_mib": available_ram_mib(),
        })
        stop.wait(0.2)


def wait_for_health(base_url, process):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("llama-server exited during startup")
        try:
            with urllib.request.urlopen(base_url + "/health", timeout=2) as response:
                if json.load(response).get("status") == "ok":
                    return
        except (urllib.error.URLError, TimeoutError):
            time.sleep(0.5)
    raise TimeoutError("llama-server startup timed out")


def count_tokens(base_url, content):
    request = urllib.request.Request(
        base_url + "/tokenize",
        data=json.dumps({"content": content, "add_special": False}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return len(json.load(response)["tokens"])


def build_prompt(base_url, input_budget, case_id):
    question = f"Case {case_id}.\ndef double(x):\n    return x * 2\nWhat is double(4)? Answer briefly."
    if input_budget is None:
        return question

    # Leave room for chat-template tokens. Confirm the final size via chat usage.
    padding = "\n# Prior code reference for local inference benchmarking."
    low, high = 0, input_budget
    while low < high:
        middle = (low + high + 1) // 2
        candidate = f"Case {case_id}." + padding * middle + "\n" + question
        if count_tokens(base_url, candidate) > input_budget - 64:
            high = middle - 1
        else:
            low = middle
    return f"Case {case_id}." + padding * low + "\n" + question


def request_completion(base_url, input_budget, case_id, max_output_tokens):
    prompt = build_prompt(base_url, input_budget, case_id)
    body = {
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_output_tokens,
        "cache_prompt": False,
        "temperature": 0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    request = urllib.request.Request(
        base_url + "/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    start = time.perf_counter()
    first = None
    chunks = []
    usage = None
    finished = False
    with urllib.request.urlopen(request, timeout=120) as response:
        for line in response:
            now = time.perf_counter()
            if now - start > 120:
                raise TimeoutError("Generation exceeded wall-clock budget")
            if not line.startswith(b"data: "):
                continue
            data = line[6:].strip()
            if data == b"[DONE]":
                finished = True
                break
            event = json.loads(data)
            usage = event.get("usage") or usage
            for choice in event.get("choices", []):
                content = choice.get("delta", {}).get("content")
                if content:
                    first = first if first is not None else now
                    chunks.append(content)
    if first is None or not finished:
        raise RuntimeError("Incomplete streaming response")
    if not usage or not usage.get("completion_tokens"):
        raise RuntimeError("Streaming response did not report token usage")
    if input_budget is not None and not input_budget - 128 <= usage["prompt_tokens"] <= input_budget:
        raise RuntimeError(f"Prompt did not reach configured input budget: {usage}")
    return {
        "load": "long" if input_budget is not None else "short",
        "case_id": case_id,
        "first_output_ms": round((first - start) * 1000),
        "elapsed_ms": round((time.perf_counter() - start) * 1000),
        "usage": usage,
        "answer": "".join(chunks),
        "gpu_used_mib_after": gpu_memory(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--context", type=int, choices=(4096, 8192, 20480), default=4096)
    parser.add_argument("--device", help="llama.cpp device name from --list-devices")
    parser.add_argument("--input-budget", type=int)
    parser.add_argument("--gpu-layers", type=int, default=99)
    parser.add_argument("--cache-type-k", choices=("f16", "q8_0", "q4_0"), default="f16")
    parser.add_argument("--cache-type-v", choices=("f16", "q8_0", "q4_0"), default="f16")
    parser.add_argument("--flash-attn", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--ubatch-size", type=int, default=128)
    parser.add_argument("--max-output-tokens", type=int, default=64)
    parser.add_argument("--repeats", type=int, choices=(1, 3), default=3)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fts-only", action="store_true")
    args = parser.parse_args()
    verify_fts5()
    if args.fts_only:
        return
    if not args.server or not args.model or not args.server.is_file() or not args.model.is_file():
        parser.error("Provide existing --server and --model paths")
    defaults = {4096: 3072, 8192: 6000, 20480: 17000}
    input_budget = defaults[args.context] if args.input_budget is None else args.input_budget
    if not 0 < args.ubatch_size <= args.batch_size:
        parser.error("Require 0 < ubatch-size <= batch-size")
    if args.max_output_tokens <= 0 or not 256 <= input_budget <= args.context - args.max_output_tokens:
        parser.error("Reserve a positive output budget and at least 256 input tokens within context")
    output = args.output or Path("artifacts/phase0") / time.strftime("%Y%m%d-%H%M%S")
    output.mkdir(parents=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}"
    command = [
        str(args.server.resolve()), "--model", str(args.model.resolve()),
        "--host", "127.0.0.1", "--port", str(port), "--ctx-size", str(args.context),
        "--parallel", "1", "--n-gpu-layers", str(args.gpu_layers),
        "--batch-size", str(args.batch_size), "--ubatch-size", str(args.ubatch_size),
        "--cache-type-k", args.cache_type_k, "--cache-type-v", args.cache_type_v,
        "--flash-attn", args.flash_attn, "--offline", "-lv", "4",
    ]
    if args.device:
        command.extend(["--device", args.device])
    setup = {
        "command": command,
        "gpu_used_mib_before": gpu_memory(),
        "cache_type_k": args.cache_type_k,
        "cache_type_v": args.cache_type_v,
        "flash_attn": args.flash_attn,
        "batch_size": args.batch_size,
        "ubatch_size": args.ubatch_size,
        "max_output_tokens": args.max_output_tokens,
    }
    (output / "setup.json").write_text(json.dumps(setup, indent=2), encoding="utf-8")
    stop = Event()
    samples = []
    sampler = Thread(target=sample_resources, args=(stop, samples), daemon=True)
    sampler.start()
    try:
        run_probe(args, output, base_url, command, input_budget)
    finally:
        stop.set()
        sampler.join()
        (output / "resource_samples.json").write_text(
            json.dumps(samples), encoding="utf-8"
        )
    print(output)


def run_probe(args, output, base_url, command, input_budget):
    with (output / "server.log").open("wb") as log:
        with subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT) as process:
            try:
                wait_for_health(base_url, process)
                for budget in (None, input_budget):
                    for trial in range(args.repeats):
                        case_id = f"{'long' if budget else 'short'}-{trial + 1}"
                        result = request_completion(
                            base_url, budget, case_id, args.max_output_tokens
                        )
                        with (output / "results.jsonl").open("a", encoding="utf-8") as results:
                            results.write(json.dumps(result, ensure_ascii=False) + "\n")
                        print(json.dumps(result, ensure_ascii=True), flush=True)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()


if __name__ == "__main__":
    main()
