"""Collect matched answers from a local llama.cpp chat server."""

import argparse
import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
DEFAULT_LIMITS = {"extraction": 260, "qa_standard": 12, "qa_open": 250, "code_repair": 320}


def dataset_specs(root):
    limits = DEFAULT_LIMITS
    if root.resolve() != ROOT:
        limits = json.loads((root / "limits.json").read_text(encoding="utf-8"))
        if (not isinstance(limits, dict) or set(limits) != set(DEFAULT_LIMITS)
                or any(type(value) is not int or value < 1 for value in limits.values())):
            raise ValueError("limits.json must specify a positive integer for each evaluation task")
    return (
        (root / "datasets/extraction.jsonl", lambda _: limits["extraction"]),
        (root / "datasets/qa.jsonl", lambda case: limits[f"qa_{case['kind']}"]),
        (root / "code_repair/cases.jsonl", lambda _: limits["code_repair"]),
    )


DATASETS = dataset_specs(ROOT)


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def digest(body):
    return hashlib.sha256(body).hexdigest()


def request_body(model, prompt, limit):
    return json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "seed": 42,
        "cache_prompt": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "max_tokens": limit,
    }, ensure_ascii=False).encode("utf-8")


def generate(port, alias, case_id, body):
    endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
    request = Request(endpoint, data=body, headers={"Content-Type": "application/json"})
    started = time.perf_counter()
    with urlopen(request, timeout=2400) as response:
        payload = json.load(response)
    elapsed = time.perf_counter() - started
    choice, = payload["choices"]
    message = choice["message"]
    if payload["model"] != alias or message["role"] != "assistant":
        raise ValueError(f"Unexpected model or message role for {case_id}")
    return {
        "id": case_id,
        "model": alias,
        "request_sha256": digest(body),
        "response_id": payload["id"],
        "engine": payload["system_fingerprint"],
        "content": message.get("content") or "",
        "reasoning_content": message.get("reasoning_content"),
        "finish_reason": choice["finish_reason"],
        "seconds": round(elapsed, 3),
        "usage": payload["usage"],
        "timings": payload["timings"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--dataset-root", type=Path, default=ROOT)
    args = parser.parse_args()
    if not 1 <= args.workers <= 4:
        parser.error("--workers must be between 1 and 4")

    cases = {}
    for path, limit in dataset_specs(args.dataset_root):
        for case in read_jsonl(path):
            case_id = case["id"]
            if case_id in cases:
                raise ValueError(f"Duplicate dataset ID {case_id}")
            cases[case_id] = request_body(args.model, case["prompt"], limit(case))

    done = set()
    if args.output.exists():
        for row in read_jsonl(args.output):
            case_id = row["id"]
            if (case_id in done or row["model"] != args.model or case_id not in cases
                    or row["request_sha256"] != digest(cases[case_id])):
                raise ValueError(f"Output file does not match this run: {case_id}")
            done.add(case_id)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    failures = {}
    with args.output.open("a", encoding="utf-8", newline="\n") as output, ThreadPoolExecutor(args.workers) as pool:
        pending = {
            pool.submit(generate, args.port, args.model, case_id, body): case_id
            for case_id, body in cases.items() if case_id not in done
        }
        for future in as_completed(pending):
            case_id = pending[future]
            try:
                row = future.result()
            except (OSError, ValueError, KeyError) as error:
                failures[case_id] = str(error)
                print(f"{case_id}: {error}", flush=True)
                continue
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            print(
                f"{case_id}: {row['finish_reason']}, {row['usage']['completion_tokens']} tokens, {row['seconds']:.1f}s",
                flush=True,
            )
            done.add(case_id)
    print(f"{args.model}: {len(done)}/{len(cases)} recorded; {time.perf_counter() - started:.3f}s for this invocation")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
