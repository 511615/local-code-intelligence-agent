"""Prepare and score paired direct-context/RAG RepoQA Python runs."""

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import platform
import subprocess
import threading
import time

import httpx
from transformers import AutoTokenizer

from scripts.evaluate_retrieval import DATA_SHA256
from scripts.repoqa_official import REPOQA_COMMIT, load_repoqa


TOKENIZER_MODEL = "codellama/CodeLlama-7b-Instruct-hf"
TOKENIZER_REVISION = "22cb240e0292b0b5ab4c17ccd97aa3a2f799cbed"
CONTEXT_TOKENS = 16_384
SYSTEM_PROMPT = "You are a helpful assistant good at coding."
DEFAULT_RETRIEVAL_REPORT = Path("artifacts/phase2/repoqa-python-full-20261213.json")
DEFAULT_REPOQA_SOURCE = Path("artifacts/repoqa-official-reference")


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def tokenizer_identity(tokenizer):
    identity = {
        "model": TOKENIZER_MODEL,
        "revision": TOKENIZER_REVISION,
        "transformers": __import__("transformers").__version__,
    }
    tokenizer_path = Path(tokenizer.init_kwargs["vocab_file"]).parent
    files = {}
    for filename in (
        "tokenizer.json",
        "tokenizer.model",
        "tokenizer_config.json",
        "special_tokens_map.json",
    ):
        path = tokenizer_path / filename
        if path.is_file():
            files[filename] = sha256_file(path)
    identity["files_sha256"] = files
    return identity


def source_for_span(content, start_line, end_line):
    lines = content.splitlines(keepends=True)
    return "".join(lines[max(0, start_line - 1):end_line])


def make_rag_context(hits, content, tokenizer, max_tokens=CONTEXT_TOKENS):
    pieces = []
    seen = set()
    used_tokens = 0
    for hit in hits:
        key = (hit["path"], hit["start_line"], hit["end_line"])
        if key in seen:
            continue
        seen.add(key)
        source = source_for_span(content[hit["path"]], hit["start_line"], hit["end_line"])
        if not source:
            continue
        piece = f"# Path: {hit['path']}\n{source}"
        proposed = "\n".join([*pieces, piece])
        token_count = len(tokenizer.tokenize(proposed))
        if token_count > max_tokens:
            continue
        pieces.append(piece)
        used_tokens = token_count
    return "\n".join(pieces), used_tokens


def prompt_for_task(task, code_context):
    fields = {
        "instruction": task["instruction"],
        "code_context": code_context,
        "description": task["description"],
    }
    return "".join(fields[key] for key in task["template"].split("\n"))


def score_output(output, repo, needle, score_module, finish_reason):
    scoring_text = output
    appended_closing_fence = False
    if finish_reason == "stop" and output.count("```") % 2 == 1:
        scoring_text = output + "\n```"
        appended_closing_fence = True
    verdict, best_target, best_similarity = score_module.needle_evaluator(
        scoring_text, needle["name"], repo, "python", ignore_comments=False,
    )
    target_similarity = score_module.compute_function_similarity(
        score_module.sanitize_output(scoring_text, "python"),
        source_for_span(
            repo["content"][needle["path"]],
            needle["start_line"] + 1,
            needle["end_line"],
        ),
    )
    return {
        "best_target": best_target,
        "best_similarity": best_similarity,
        "target_similarity": target_similarity,
        "passed": verdict.value == "best_match" and best_similarity >= 0.8,
        "appended_closing_fence_for_official_parser": appended_closing_fence,
    }


def prepare(args):
    with args.dataset.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DATA_SHA256:
            raise ValueError("RepoQA release checksum mismatch")
    with gzip.open(args.dataset, "rt", encoding="utf-8") as stream:
        release = json.load(stream)
    with args.retrieval_report.open("r", encoding="utf-8") as stream:
        retrieval_report = json.load(stream)
    if retrieval_report.get("dataset_sha256") != DATA_SHA256:
        raise ValueError("Retrieval baseline belongs to another dataset")
    if retrieval_report.get("scope") != "python-full":
        raise ValueError("The paired evaluation requires the fixed Python full report")
    context_module, _, utility_module = load_repoqa(args.repoqa_source)
    retrieval_repos = {item["repo"]: item for item in retrieval_report["repositories"]}
    tokenizer = AutoTokenizer.from_pretrained(
        TOKENIZER_MODEL,
        revision=TOKENIZER_REVISION,
    )
    context_module.AutoTokenizer.from_pretrained = lambda *unused_args, **unused_kwargs: tokenizer
    tokenizer_info = tokenizer_identity(tokenizer)
    output_rows = []
    for repo in release["python"]:
        indexed_repo = retrieval_repos.get(repo["repo"])
        if indexed_repo is None or indexed_repo["commit"] != repo["commit_sha"]:
            raise ValueError(f"Missing or mismatched retrieval snapshot for {repo['repo']}")
        for needle_index, needle in enumerate(repo["needles"]):
            position_ratio = (needle_index + 0.5) / len(repo["needles"])
            direct = context_module.make_code_context(
                needle,
                [
                    (path, repo["content"][path])
                    for path in utility_module.topological_sort(repo["dependency"])
                ],
                position_ratio,
                CONTEXT_TOKENS,
                "python",
            )
            retrieval_question = next(
                item for item in indexed_repo["questions"]
                if item["number"] == needle_index + 1
            )
            hits = retrieval_question["runs"]["vector"]["hits"]
            rag, rag_tokens = make_rag_context(hits, repo["content"], tokenizer)
            task = {
                "language": "python",
                "repo": repo["repo"],
                "commit_sha": repo["commit_sha"],
                "needle_index": needle_index,
                "name": needle["name"],
                "path": needle["path"],
                "start_line": needle["start_line"],
                "end_line": needle["end_line"],
                "position_ratio": position_ratio,
                "description": f"\nFunction Description:{needle['description']}\n",
                "instruction": (
                    "Based on the function description and code context,"
                    " please retrieve and repeat the exact described function from the code context in a code block wrapped by ```:"
                ),
                "template": "instruction\ncode_context\ndescription\ninstruction",
                "direct_context": direct["code_context"],
                "direct_code_tokens": direct["code_context_ntokens"],
                "rag_context": rag,
                "rag_code_tokens": rag_tokens,
                "retrieval_hits": [
                    {key: hit[key] for key in ("path", "name", "kind", "start_line", "end_line", "score")}
                    for hit in hits
                ],
                "retrieval_hit_contains_target": any(
                    hit["path"] == needle["path"]
                    and hit["start_line"] <= needle["end_line"] + 1
                    and hit["end_line"] >= needle["start_line"] + 1
                    for hit in hits
                ),
            }
            output_rows.append(task)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        for row in output_rows:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    metadata = {
        "repoqa_source_commit": REPOQA_COMMIT,
        "dataset_sha256": DATA_SHA256,
        "retrieval_report": str(args.retrieval_report),
        "retrieval_dataset_sha256": retrieval_report["dataset_sha256"],
        "tokenizer": tokenizer_info,
        "context_code_tokens": CONTEXT_TOKENS,
        "tasks": len(output_rows),
    }
    args.output.with_suffix(".metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(metadata, ensure_ascii=False, indent=2))


def gpu_memory():
    result = subprocess.run(
        ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=5, check=True,
    )
    return [int(line) for line in result.stdout.splitlines()]


def available_ram_mib():
    import ctypes
    status = (ctypes.c_uint64 * 8)()
    ctypes.cast(status, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.sizeof(status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return status[2] // (1024 * 1024)


def launch_server(args):
    command = [
        str(args.server), "--model", str(args.model), "--host", "127.0.0.1",
        "--port", str(args.port), "--ctx-size", str(args.context_size),
        "--parallel", "1", "--n-gpu-layers", "99", "--batch-size", str(args.batch_size),
        "--ubatch-size", str(args.ubatch_size),
        "--cache-type-k", args.cache_type_k, "--cache-type-v", args.cache_type_v,
        "--flash-attn", args.flash_attn, "--offline", "--device", "CUDA0", "-lv", "4",
    ]
    log = args.output.with_suffix(".server.log").open("w", encoding="utf-8")
    process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
    client = httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=args.timeout, trust_env=False)
    for _ in range(180):
        if process.poll() is not None:
            log.close()
            raise RuntimeError("llama-server exited during startup")
        try:
            if client.get("/health").status_code == 200:
                return process, log, client
        except httpx.HTTPError:
            pass
        time.sleep(0.5)
    process.terminate()
    log.close()
    raise TimeoutError("llama-server health check timed out")


def request_answer(client, task, condition, max_new_tokens, stop_at_code_fence, engine="vllm"):
    context = task["direct_context"] if condition == "direct" else task["rag_context"]
    prompt = prompt_for_task(task, context)
    request = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "max_tokens": max_new_tokens,
        "stream": False,
    }
    if engine == "vllm":
        request.update(model="coder", repetition_penalty=1.0, top_p=1.0)
    else:
        request.update(model="local-qwen", cache_prompt=False)
    if stop_at_code_fence:
        request["stop"] = ["\n```"]
    response = client.post("/v1/chat/completions", json=request)
    response.raise_for_status()
    payload = response.json()
    choice = payload["choices"][0]
    return (
        choice["message"]["content"],
        payload.get("usage", {}),
        choice.get("finish_reason"),
    )


def evaluate(args):
    tasks = [json.loads(line) for line in args.prepared.read_text(encoding="utf-8").splitlines()]
    args.results.parent.mkdir(parents=True, exist_ok=True)
    run_config = {
        "engine": args.engine,
        "prepared_sha256": sha256_file(args.prepared),
        "parallel": 1,
        "max_new_tokens": args.max_new_tokens,
        "stop_at_code_fence": args.stop_at_code_fence,
        "conditions": list(args.conditions),
    }
    config_path = args.results.with_suffix(".config.json")
    if args.engine == "vllm":
        with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False) as probe:
            models = probe.get("/v1/models").raise_for_status().json()["data"]
        model = next(m for m in models if m["id"] == "coder" and m["owned_by"] == "vllm")
        run_config.update(model=model["root"], context_size=model["max_model_len"],
                          repetition_penalty=1.0, top_p=1.0)
    else:
        run_config.update(server=str(args.server), model=str(args.model), context_size=args.context_size,
                          batch_size=args.batch_size, ubatch_size=args.ubatch_size,
                          cache_type_k=args.cache_type_k, cache_type_v=args.cache_type_v,
                          flash_attn=args.flash_attn)
    if args.results.exists() and args.results.stat().st_size:
        if not config_path.exists() or json.loads(config_path.read_text(encoding="utf-8")) != run_config:
            raise ValueError("Missing or different inference configuration. Choose a new results path.")
    else:
        config_path.write_text(json.dumps(run_config, ensure_ascii=False, indent=2), encoding="utf-8")
    with gzip.open(args.dataset, "rt", encoding="utf-8") as stream:
        release = json.load(stream)
    repos = {repo["repo"]: repo for repo in release["python"]}
    _, score_module, _ = load_repoqa(args.repoqa_source)
    existing = set()
    if args.results.exists():
        for line in args.results.read_text(encoding="utf-8").splitlines():
            row = json.loads(line)
            if "score" in row:
                existing.add((row["repo"], row["name"], row["condition"]))
    if args.engine == "vllm":
        process = log = None
        client = httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=args.timeout, trust_env=False)
    else:
        process, log, client = launch_server(args)
    stop = threading.Event()
    resource_samples = []

    def sample():
        while not stop.wait(0.5):
            try:
                resource_samples.append({
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                    "gpu_used_mib": gpu_memory(),
                    "system_ram_available_mib": available_ram_mib(),
                })
            except Exception:
                continue

    started = time.monotonic()
    monitor = threading.Thread(target=sample, daemon=True)
    monitor.start()
    selected_tasks = tasks[:args.limit] if args.limit else tasks
    try:
        if args.stability_repeats:
            stability_tasks = []
            for task in sorted(tasks, key=lambda row: row["direct_code_tokens"], reverse=True):
                if task["repo"] not in {row["repo"] for row in stability_tasks}:
                    stability_tasks.append(task)
                if len(stability_tasks) == 3:
                    break
            stability_path = args.results.with_suffix(".stability.jsonl")
            with stability_path.open("a", encoding="utf-8") as stability_stream:
                for task in stability_tasks:
                    repo = repos[task["repo"]]
                    needle = next(n for n in repo["needles"] if n["name"] == task["name"])
                    for repeat in range(1, args.stability_repeats + 1):
                        started_request = time.perf_counter()
                        output, usage, finish_reason = request_answer(
                            client, task, "direct", args.max_new_tokens, args.stop_at_code_fence, args.engine
                        )
                        score = score_output(output, repo, needle, score_module, finish_reason)
                        row = {
                            "repo": task["repo"],
                            "name": task["name"],
                            "repeat": repeat,
                            "score": score,
                            "usage": usage,
                            "finish_reason": finish_reason,
                            "elapsed_seconds": round(time.perf_counter() - started_request, 3),
                        }
                        stability_stream.write(json.dumps(row, ensure_ascii=False) + "\n")
                        stability_stream.flush()
                        print(
                            f"stability {task['repo']} {task['name']} "
                            f"{repeat}/{args.stability_repeats} pass={score['passed']} "
                            f"input={usage.get('prompt_tokens')} tokens",
                            flush=True,
                        )
        if not args.stability_only:
            with args.results.open("a", encoding="utf-8") as stream:
                for task in selected_tasks:
                    repo = repos[task["repo"]]
                    for condition in args.conditions:
                        key = (task["repo"], task["name"], condition)
                        if key in existing or (args.heldout_only and task["repo"] in {"psf/black", "marshmallow-code/marshmallow"}):
                            continue
                        try:
                            request_start = time.perf_counter()
                            output, usage, finish_reason = request_answer(
                                client, task, condition, args.max_new_tokens, args.stop_at_code_fence, args.engine
                            )
                            request_seconds = time.perf_counter() - request_start
                            needle = next(n for n in repo["needles"] if n["name"] == task["name"])
                            score = score_output(output, repo, needle, score_module, finish_reason)
                            result = {
                                "repo": task["repo"],
                                "commit_sha": task["commit_sha"],
                                "name": task["name"],
                                "condition": condition,
                                "request_seconds": request_seconds,
                                "output": output,
                                "usage": usage,
                                "finish_reason": finish_reason,
                                "score": score,
                                "retrieval_hit_contains_target": task["retrieval_hit_contains_target"],
                                "input_code_tokens": task["direct_code_tokens"] if condition == "direct" else task["rag_code_tokens"],
                            }
                            stream.write(json.dumps(result, ensure_ascii=False) + "\n")
                            stream.flush()
                            existing.add(key)
                            print(
                                f"{task['repo']} {task['name']} {condition} "
                                f"pass={score['passed']} bleu={score['best_similarity']:.3f} "
                                f"input={usage.get('prompt_tokens')} tokens",
                                flush=True,
                            )
                        except Exception as error:
                            result = {
                                "repo": task["repo"], "commit_sha": task["commit_sha"],
                                "name": task["name"], "condition": condition,
                                "error": f"{type(error).__name__}: {error}",
                            }
                            stream.write(json.dumps(result, ensure_ascii=False) + "\n")
                            stream.flush()
                            raise RuntimeError("Evaluation interrupted, resume with the same config") from error
    finally:
        stop.set()
        monitor.join(timeout=3)
        client.close()
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if log is not None:
            log.close()
        args.results.with_suffix(".resources.json").write_text(
            json.dumps(resource_samples, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if not args.stability_only:
        summarize_results(args.results, args.summary)


def summarize_results(results_path, summary_path):
    rows = [json.loads(line) for line in results_path.read_text(encoding="utf-8").splitlines()]
    grouped = {}
    for condition in ("direct", "rag"):
        selected = [row for row in rows if row["condition"] == condition and "score" in row]
        grouped[condition] = {
            "completed": len(selected),
            "passed": sum(row["score"]["passed"] for row in selected),
            "pass_rate": (
                sum(row["score"]["passed"] for row in selected) / len(selected)
                if selected else None
            ),
            "mean_bleu": (
                sum(row["score"]["best_similarity"] for row in selected) / len(selected)
                if selected else None
            ),
        }
    paired = {}
    for repo in sorted({row["repo"] for row in rows}):
        direct = {
            row["name"]: row["score"]["passed"]
            for row in rows if row["repo"] == repo and row["condition"] == "direct" and "score" in row
        }
        rag = {
            row["name"]: row["score"]["passed"]
            for row in rows if row["repo"] == repo and row["condition"] == "rag" and "score" in row
        }
        common = direct.keys() & rag.keys()
        paired[repo] = {
            "paired": len(common),
            "direct_passed": sum(direct[name] for name in common),
            "rag_passed": sum(rag[name] for name in common),
            "rag_only_passes": sum(rag[name] and not direct[name] for name in common),
            "direct_only_passes": sum(direct[name] and not rag[name] for name in common),
        }
    summary = {
        "results": str(results_path),
        "conditions": grouped,
        "paired_by_repository": paired,
        "paired_total": {
            key: sum(item[key] for item in paired.values())
            for key in ("paired", "direct_passed", "rag_passed", "rag_only_passes", "direct_only_passes")
        },
        "python": platform.python_version(),
        "model": json.loads(results_path.with_suffix(".config.json").read_text(encoding="utf-8"))["model"]
        if results_path.with_suffix(".config.json").exists() else "Qwen2.5-Coder-7B-Instruct Q4_K_M",
        "repoqa_commit": REPOQA_COMMIT,
        "score_rule": "official BLEU method4, target must be most similar and score >= 0.8",
    }
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("artifacts/repoqa-range.gz"))
    parser.add_argument("--retrieval-report", type=Path, default=DEFAULT_RETRIEVAL_REPORT)
    parser.add_argument("--mode", choices=("prepare", "evaluate", "summarize"), required=True)
    parser.add_argument("--repoqa-source", type=Path, default=DEFAULT_REPOQA_SOURCE)
    parser.add_argument("--prepared", type=Path, default=Path("artifacts/phase2/repoqa-python-paired-official-20261213.jsonl"))
    parser.add_argument("--output", type=Path, default=Path("artifacts/phase2/repoqa-python-paired-official-20261213.jsonl"))
    parser.add_argument("--results", type=Path, default=Path("artifacts/phase2/repoqa-python-paired-official-results-20261213.jsonl"))
    parser.add_argument("--summary", type=Path, default=Path("artifacts/phase2/repoqa-python-paired-official-summary-20261213.json"))
    parser.add_argument("--server", type=Path, default=Path("D:/local-code-intelligence-agent/runtime/b12644-cuda/llama-server.exe"))
    parser.add_argument("--model", type=Path, default=Path("D:/local-code-intelligence-agent/models/qwen2.5-coder-7b-instruct-q4_k_m.gguf"))
    parser.add_argument("--engine", choices=("llama.cpp", "vllm"), default="vllm")
    parser.add_argument("--port", type=int)
    parser.add_argument("--context-size", type=int, default=20_480)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--ubatch-size", type=int, default=128)
    parser.add_argument("--cache-type-k", choices=("f16", "q8_0", "q4_0"), default="f16")
    parser.add_argument("--cache-type-v", choices=("f16", "q8_0", "q4_0"), default="f16")
    parser.add_argument("--flash-attn", choices=("auto", "on", "off"), default="auto")
    parser.add_argument("--max-new-tokens", type=int, default=1024)
    parser.add_argument(
        "--stop-at-code-fence",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Stop after the requested code fence to avoid wasting generation on trailing text",
    )
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--limit", type=int, default=0, help="Evaluate only the first N prepared tasks")
    parser.add_argument("--stability-repeats", type=int, default=0,
                        help="Repeat three real direct-context requests before the paired run")
    parser.add_argument("--stability-only", action="store_true",
                        help="Stop after the repeated real-context stability checks")
    parser.add_argument("--heldout-only", action="store_true")
    parser.add_argument(
        "--conditions",
        nargs="+",
        choices=("direct", "rag"),
        default=("direct", "rag"),
        help="Conditions to run, for example --conditions direct",
    )
    args = parser.parse_args()
    if args.port is None:
        args.port = 18542 if args.engine == "vllm" else 54562
    if args.mode == "prepare":
        prepare(args)
    elif args.mode == "evaluate":
        evaluate(args)
    else:
        summarize_results(args.results, args.summary)


if __name__ == "__main__":
    main()
