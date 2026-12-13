"""Compare local OpenAI-compatible engines using identical cold and shared prompts."""
import argparse
import json
import math
import statistics
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Thread

from phase0_smoke import sample_resources


def request(port, prompt):
    payload = dict(model="coder", prompt=prompt, max_tokens=64, temperature=0,
                   stream=True, stream_options={"include_usage": True}, ignore_eos=True)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/completions",
                                 json.dumps(payload).encode(), {"Content-Type": "application/json"})
    start = time.perf_counter()
    first = usage = None
    with urllib.request.urlopen(req, timeout=60) as stream:
        for line in stream:
            if not line.startswith(b"data: "):
                continue
            if line[6:].strip() == b"[DONE]":
                break
            event = json.loads(line[6:])
            usage = event.get("usage") or usage
            if event.get("choices") and event["choices"][0].get("text") and first is None:
                first = time.perf_counter() - start
        else:
            raise ValueError("Stream ended early")
    elapsed = time.perf_counter() - start
    if first is None or not usage or usage["completion_tokens"] != 64:
        raise ValueError(f"Incomplete response: {usage}")
    return dict(ttft=first, elapsed=elapsed, decode=63 / (elapsed - first), usage=usage)


def benchmark(port, runs, eight):
    request(port, "Write Python code for a binary tree.")
    cases = [("single", 1, 120), ("pair", 2, 120), ("four", 4, 120),
             ("long", 1, 420), ("shared", 1, 420)]
    if eight:
        cases.append(("eight", 8, 120))
    with ThreadPoolExecutor(8) as pool:
        for name, width, lines in cases:
            rounds = []
            runs[name] = rounds
            for i in range(3):
                prompts = []
                for j in range(width):
                    key = "common" if name == "shared" else f"{name}-{i}-{j}"
                    prompts.append(f"# {key}\n" + "# code reference\n" * lines
                                   + f"def fibonacci_{i}(n):\n")
                start = time.perf_counter()
                rows = list(pool.map(lambda p: request(port, p), prompts))
                rounds.append(dict(seconds=time.perf_counter() - start, rows=rows))
            rows = [row for group in rounds for row in group["rows"]]
            latencies = sorted(row["elapsed"] for row in rows)
            print(name, "input", rows[0]["usage"]["prompt_tokens"],
                  "ttft", statistics.median(row["ttft"] for row in rows),
                  "decode", statistics.median(row["decode"] for row in rows),
                  "p50", statistics.median(latencies), "p95", latencies[math.ceil(.95 * len(rows))-1],
                  "throughput", 64 * len(rows) / sum(group["seconds"] for group in rounds), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("output", type=Path)
    parser.add_argument("--eight", action="store_true")
    args = parser.parse_args()
    runs, samples = {}, []
    stop = Event()
    monitor = Thread(target=sample_resources, args=(stop, samples))
    with args.output.open("x", encoding="utf-8") as report:
        monitor.start()
        try:
            benchmark(args.port, runs, args.eight)
        finally:
            stop.set()
            monitor.join()
            json.dump(dict(runs=runs, samples=samples), report)
