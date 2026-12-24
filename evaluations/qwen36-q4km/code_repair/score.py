from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_FIXTURES = ROOT / "fixtures.jsonl"
GROUPS = ("fail_to_pass", "pass_to_pass")
TIMEOUT = 5
BASELINE_DATE = "2026-12-01T00:00:00+00:00"
CANDIDATE_LIMIT = 16_384

WORKER = """
import importlib.util
import json
import pathlib
import sys

args = json.load(sys.stdin)
module_path = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("candidate", module_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
before = json.dumps(args, sort_keys=True)
value = getattr(module, sys.argv[2])(*args)
print(json.dumps({"actual": value, "args_changed": before != json.dumps(args, sort_keys=True)}, allow_nan=False))
"""


def read_rows(payload: bytes) -> list[dict]:
    return [json.loads(line) for line in payload.decode("utf-8-sig").split("\n") if line.strip()]


def fixtures(path: Path = DEFAULT_FIXTURES) -> list[dict]:
    return read_rows(path.read_bytes())


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def git(repo: Path, *args: str) -> bytes:
    executable = shutil.which("git")
    if executable is None:
        raise OSError("Git is required.")
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_ATTR_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_AUTHOR_NAME="LlamaQuant Evaluation",
        GIT_AUTHOR_EMAIL="evaluation@example.invalid",
        GIT_AUTHOR_DATE=BASELINE_DATE,
        GIT_COMMITTER_NAME="LlamaQuant Evaluation",
        GIT_COMMITTER_EMAIL="evaluation@example.invalid",
        GIT_COMMITTER_DATE=BASELINE_DATE,
    )
    result = subprocess.run(
        [executable, "-c", "core.autocrlf=false", *args],
        cwd=repo,
        env=env,
        capture_output=True,
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode("utf-8", errors="replace").strip())
    return result.stdout


def create_baseline(repo: Path, fixture: dict) -> str:
    git(repo, "init", "--quiet", "--template=", "--object-format=sha1", "--initial-branch=main")
    source = repo / fixture["path"]
    source.write_text(fixture["source"], encoding="utf-8", newline="\n")
    git(repo, "add", "--", fixture["path"])
    git(repo, "commit", "--quiet", "--no-gpg-sign", "-m", f"Frozen baseline: {fixture['id']}")
    commit = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
    if commit != fixture["commit"]:
        raise ValueError(f"Baseline commit mismatch for {fixture['id']}: {commit}")
    return commit


def candidate_source(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("No candidate source returned.")
    source = value.strip()
    if source.startswith("```"):
        match = re.fullmatch(r"```(?:py|python)?[^\S\n]*\n(.*)\n```", source, re.DOTALL | re.IGNORECASE)
        if match is None:
            raise ValueError("Expected exactly one Python code block.")
        source = match.group(1)
    if len(source.encode("utf-8")) > CANDIDATE_LIMIT:
        raise ValueError("Candidate source exceeds the size limit.")
    source += "\n"
    ast.parse(source)
    return source


def stage(responses: Path, output: Path, fixture_path: Path = DEFAULT_FIXTURES) -> None:
    raw = responses.read_bytes()
    rows = read_rows(raw)
    by_id = {row["id"]: row for row in rows}
    if len(by_id) != len(rows):
        raise ValueError("Duplicate response IDs.")
    fixture_bytes = fixture_path.read_bytes()
    selected = read_rows(fixture_bytes)
    output.mkdir(parents=True, exist_ok=False)
    receipts = []
    for fixture in selected:
        case_id = fixture["id"]
        receipt = {"id": case_id, "commit": fixture["commit"]}
        receipts.append(receipt)
        row = by_id.get(case_id)
        if row is None or not isinstance(row.get("content"), str):
            receipt.update(status="generation_failed", reason="No response content.")
            continue
        if row.get("finish_reason") == "length":
            receipt.update(status="truncated", reason="Generation reached the token limit.")
            continue
        try:
            source = candidate_source(row["content"])
        except (SyntaxError, ValueError) as error:
            receipt.update(status="invalid_response", reason=str(error))
            continue
        with tempfile.TemporaryDirectory(prefix="llamaquant-repair-") as temporary:
            repo = Path(temporary)
            create_baseline(repo, fixture)
            (repo / fixture["path"]).write_text(source, encoding="utf-8", newline="\n")
            patch = git(repo, "diff", "--no-ext-diff", "--binary", "--", fixture["path"])
        if not patch:
            receipt.update(status="no_change", reason="Candidate matches baseline.")
            continue
        (output / f"{case_id}.patch").write_bytes(patch)
        receipt.update(status="staged", patch_sha256=sha256(patch))
    manifest_path = output / "stage.json"
    write_json(manifest_path, {
        "responses_sha256": sha256(raw),
        "fixtures_sha256": sha256(fixture_bytes),
        "cases": receipts,
    })
    print(sha256(manifest_path.read_bytes()))


def equal_value(actual, expected) -> bool:
    if type(expected) in (int, float):
        return type(actual) in (int, float) and actual == expected
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(equal_value(a, b) for a, b in zip(actual, expected))
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(equal_value(actual[k], value) for k, value in expected.items())
    return actual == expected


def run_test(repo: Path, fixture: dict, test: dict) -> dict:
    started = time.perf_counter()
    row = {"name": test["name"], "expected": test["expected"]}
    env = {key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}}
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", WORKER, fixture["path"], fixture["function"]],
            cwd=repo,
            env=env,
            input=json.dumps(test["args"], ensure_ascii=True),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        row.update(status="timeout")
    except OSError as error:
        row.update(status="environment_error", reason=str(error))
    else:
        if result.returncode:
            row.update(status="failed", reason=result.stderr.strip().splitlines()[-1][:500] if result.stderr else f"exit {result.returncode}")
        else:
            try:
                reply = json.loads(result.stdout)
                matches = equal_value(reply["actual"], test["expected"])
                args_changed = test.get("preserve_args", False) and reply["args_changed"]
                row.update(status="passed" if matches and not args_changed else "failed", actual=reply["actual"])
                if args_changed:
                    row["reason"] = "Input was mutated."
            except (json.JSONDecodeError, TypeError, KeyError) as error:
                row.update(status="failed", reason=f"Invalid test worker output: {error}")
    row["seconds"] = round(time.perf_counter() - started, 4)
    return row


def run_tests(repo: Path, fixture: dict) -> dict:
    return {group: [run_test(repo, fixture, test) for test in fixture[group]] for group in GROUPS}


def baseline(output: Path | None, fixture_path: Path = DEFAULT_FIXTURES) -> int:
    rows = []
    for fixture in fixtures(fixture_path):
        with tempfile.TemporaryDirectory(prefix="llamaquant-repair-") as temporary:
            repo = Path(temporary)
            commit = create_baseline(repo, fixture)
            tests = run_tests(repo, fixture)
        verified = all(result["status"] == "failed" for result in tests["fail_to_pass"]) and all(
            result["status"] == "passed" for result in tests["pass_to_pass"]
        )
        rows.append({"id": fixture["id"], "commit": commit, "baseline_verified": verified, **tests})
    report = {"cases": rows, "all_verified": all(row["baseline_verified"] for row in rows)}
    if output is None:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        write_json(output, report)
    return 0 if report["all_verified"] else 1


def verify(output: Path, approved: str, fixture_path: Path = DEFAULT_FIXTURES) -> None:
    raw = (output / "stage.json").read_bytes()
    if sha256(raw) != approved:
        raise ValueError("The approved SHA256 does not match stage.json.")
    stage_report = json.loads(raw)
    fixture_bytes = fixture_path.read_bytes()
    fixture_hash = stage_report.get("fixtures_sha256")
    if fixture_hash is None:
        if fixture_path.resolve() != DEFAULT_FIXTURES:
            raise ValueError("The approved stage does not identify an alternate fixture set.")
    elif sha256(fixture_bytes) != fixture_hash:
        raise ValueError("The fixture set does not match the approved stage.")
    manifest = {receipt["id"]: receipt for receipt in stage_report["cases"]}
    selected = read_rows(fixture_bytes)
    patches = {}
    for fixture in selected:
        case_id = fixture["id"]
        receipt = manifest[case_id]
        if receipt["commit"] != fixture["commit"]:
            raise ValueError(f"Baseline commit mismatch for {case_id}.")
        if receipt["status"] == "staged":
            patch = (output / f"{case_id}.patch").read_bytes()
            if sha256(patch) != receipt["patch_sha256"]:
                raise ValueError(f"Patch SHA256 mismatch for {case_id}.")
            patches[case_id] = patch
    scores = []
    for fixture in selected:
        case_id = fixture["id"]
        receipt = manifest[case_id]
        score = {
            "id": case_id,
            "commit": fixture["commit"],
            "patch_applied": False,
            "expected_tests": {group: len(fixture[group]) for group in GROUPS},
        }
        scores.append(score)
        if receipt["status"] != "staged":
            score.update(status=receipt["status"], reason=receipt["reason"])
            continue
        start = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="llamaquant-repair-") as temporary:
            repo = Path(temporary)
            create_baseline(repo, fixture)
            patch_path = repo / ".git" / "approved.patch"
            patch_path.write_bytes(patches[case_id])
            try:
                git(repo, "apply", "--check", str(patch_path))
                git(repo, "apply", str(patch_path))
                changed = git(repo, "diff", "--name-only", "-z").decode("utf-8").split("\0")
                if changed != [fixture["path"], ""] or git(repo, "ls-files", "--others", "--exclude-standard", "-z"):
                    raise RuntimeError("Patch changes files outside the requested source.")
            except (RuntimeError, subprocess.TimeoutExpired) as error:
                score.update(status="patch_failed", reason=str(error))
            else:
                score["patch_applied"] = True
                tests = run_tests(repo, fixture)
                statuses = {result["status"] for group in GROUPS for result in tests[group]}
                if statuses == {"passed"}:
                    status = "solved"
                elif "environment_error" in statuses:
                    status = "environment_error"
                elif "timeout" in statuses:
                    status = "timeout"
                else:
                    status = "test_failed"
                score.update(status=status, **tests)
        score["seconds"] = round(time.perf_counter() - start, 4)
    report = {
        "approved_stage_sha256": approved,
        "git_version": subprocess.check_output(["git", "--version"], text=True).strip(),
        "python_version": sys.version.split()[0],
        "test_timeout_seconds": TIMEOUT,
        "cases": scores,
    }
    write_json(output / "scores.json", report)


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    baseline_parser = subparsers.add_parser("baseline")
    baseline_parser.add_argument("--output", type=Path)
    stage_parser = subparsers.add_parser("stage")
    stage_parser.add_argument("--responses", type=Path, required=True)
    stage_parser.add_argument("--output", type=Path, required=True)
    verify_parser = subparsers.add_parser("verify")
    verify_parser.add_argument("--output", type=Path, required=True)
    verify_parser.add_argument("--approved-sha256", required=True)
    for command in (baseline_parser, stage_parser, verify_parser):
        command.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES)
    options = parser.parse_args()
    if options.command == "baseline":
        return baseline(options.output, options.fixtures)
    if options.command == "stage":
        stage(options.responses, options.output, options.fixtures)
    else:
        verify(options.output, options.approved_sha256.lower(), options.fixtures)
    return 0


if __name__ == "__main__":
    sys.exit(main())
