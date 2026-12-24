"""Score extraction and objective questions, and prepare the two blind review orders."""

import argparse
import json
import math
import random
import re
import unicodedata
from pathlib import Path

from run import ROOT, dataset_specs, read_jsonl

MODELS = ("bf16", "q4_k_m")


def forbid_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def forbid_nonfinite(name):
    raise ValueError(f"Non-JSON number: {name}")


def read_object(content):
    value = json.loads(content, object_pairs_hook=forbid_duplicate_keys, parse_constant=forbid_nonfinite)
    if not isinstance(value, dict):
        raise ValueError("JSON root must be an object")
    return value


def same_json(actual, expected):
    if type(actual) in (int, float) and type(expected) in (int, float):
        return (type(actual) is int or math.isfinite(actual)) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(same_json(actual[key], expected[key]) for key in expected)
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(same_json(a, b) for a, b in zip(actual, expected))
    return actual == expected


def score_extraction(case, reply):
    expected = case["expected"]
    try:
        actual = read_object(reply["content"])
    except ValueError as error:
        return {
            "id": case["id"], "parsed": False, "exact": False, "correct_fields": 0,
            "returned_fields": 0, "required_fields": len(expected), "missing": sorted(expected),
            "wrong": [], "extra": [], "parse_error": str(error),
        }
    actual_keys, expected_keys = actual.keys(), expected.keys()
    missing = sorted(expected_keys - actual_keys)
    extra = sorted(actual_keys - expected_keys)
    wrong = sorted(key for key in expected_keys & actual_keys if not same_json(actual[key], expected[key]))
    return {
        "id": case["id"], "parsed": True, "exact": not (missing or extra or wrong),
        "correct_fields": len(expected_keys & actual_keys) - len(wrong),
        "returned_fields": len(actual), "required_fields": len(expected),
        "missing": missing, "wrong": wrong, "extra": extra,
    }


def normalize_answer(value):
    return unicodedata.normalize("NFKC", value).strip().upper()


def score_standard(case, reply):
    actual = normalize_answer(reply["content"])
    return {
        "id": case["id"], "answer": actual, "accepted": case["accepted"],
        "correct": actual in {normalize_answer(option) for option in case["accepted"]},
    }


def extraction_metrics(rows):
    correct = sum(row["correct_fields"] for row in rows)
    returned = sum(row["returned_fields"] for row in rows)
    required = sum(row["required_fields"] for row in rows)
    return {
        "exact": sum(row["exact"] for row in rows), "parsed": sum(row["parsed"] for row in rows),
        "n": len(rows), "correct_fields": correct, "returned_fields": returned, "required_fields": required,
        "precision": correct / returned if returned else None,
        "recall": correct / required if required else None,
        "f1": 2 * correct / (returned + required) if returned + required else None,
    }


def costs(replies):
    return {
        "prompt_tokens": sum(row["usage"]["prompt_tokens"] for row in replies),
        "completion_tokens": sum(row["usage"]["completion_tokens"] for row in replies),
        "request_seconds_sum": round(sum(row["seconds"] for row in replies), 3),
        "length_stops": [row["id"] for row in replies if row["finish_reason"] == "length"],
    }


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_matched(results, cases, aliases=MODELS):
    expected_ids = {case["id"] for case in cases}
    models = {}
    for model in aliases:
        rows = read_jsonl(results / f"{model}.jsonl")
        by_id = {row["id"]: row for row in rows}
        if len(by_id) != len(rows) or set(by_id) != expected_ids or any(row["model"] != model for row in rows):
            raise ValueError(f"Duplicate, missing, or mismatched evaluation rows for {model}")
        models[model] = by_id
    return models


def blind(open_cases, replies, blind_dir, key_path, aliases=MODELS):
    blind_dir.mkdir(parents=True, exist_ok=True)
    rng = random.Random(413)
    first, second, key = [], [], {}
    assignments = list(aliases) * (len(open_cases) // 2)
    if len(open_cases) % 2:
        assignments.append(rng.choice(aliases))
    rng.shuffle(assignments)
    for case, model_a in zip(open_cases, assignments):
        case_id = case["id"]
        model_b = next(model for model in aliases if model != model_a)
        answer_a = replies[model_a][case_id]["content"]
        answer_b = replies[model_b][case_id]["content"]
        item = {field: case[field] for field in ("id", "prompt", "rubric")}
        first.append({**item, "A": answer_a, "B": answer_b})
        second.append({**item, "A": answer_b, "B": answer_a})
        key[case_id] = {"order-1": {"A": model_a, "B": model_b}, "order-2": {"A": model_b, "B": model_a}}
    write_json(blind_dir / "order-1.json", first)
    write_json(blind_dir / "order-2.json", second)
    write_json(key_path, key)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--blind-dir", type=Path, required=True)
    parser.add_argument("--dataset-root", type=Path, default=ROOT)
    parser.add_argument("--models", nargs=2, default=MODELS, metavar=("FIRST", "SECOND"))
    args = parser.parse_args()
    if len(set(args.models)) != 2 or any(not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name) for name in args.models):
        parser.error("--models requires two distinct aliases using letters, digits, underscores or hyphens")
    extraction, qa, repair = [read_jsonl(path) for path, _ in dataset_specs(args.dataset_root)]
    standard = [case for case in qa if case["kind"] == "standard"]
    open_cases = [case for case in qa if case["kind"] == "open"]
    replies = load_matched(args.results, extraction + qa + repair, args.models)

    results = {}
    for model, rows in replies.items():
        fields = [score_extraction(case, rows[case["id"]]) for case in extraction]
        answers = [score_standard(case, rows[case["id"]]) for case in standard]
        results[model] = {
            "extraction": {"metrics": extraction_metrics(fields), "cases": fields},
            "qa_standard": {"correct": sum(row["correct"] for row in answers), "n": len(answers), "cases": answers},
            "costs": {
                name: costs([rows[case["id"]] for case in group])
                for name, group in (("extraction", extraction), ("qa_standard", standard),
                                    ("qa_open", open_cases), ("code_repair", repair))
            },
        }
    write_json(args.results / "rules.json", results)
    blind(open_cases, replies, args.blind_dir, args.results / "blind-key.json", args.models)


if __name__ == "__main__":
    main()
