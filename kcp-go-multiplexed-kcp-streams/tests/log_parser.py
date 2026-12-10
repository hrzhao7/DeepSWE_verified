"""Score a completed framework run using the task's qualification manifest."""

from collections import Counter
import json
import os
from pathlib import Path
import re
from xml.etree import ElementTree


RANK = {"passed": 0, "skipped": 1, "xfailed": 1, "failed": 2, "error": 3}


def normalize(name, grading):
    name = str(name).strip()
    if grading.get("id_normalize") == "ctrl_to_space":
        name = re.sub(r"[\r\n\t]", " ", name)
    name = name.strip()
    return grading.get("test_id_aliases", {}).get(name, name)


def named_cases(report, grading):
    if grading.get("format", "ctrf") == "junit":
        for case in ElementTree.parse(report).iter("testcase"):
            name = (case.get("name") or "").strip()
            category = (case.get("classname") or "").strip()
            if not name:
                continue
            status, reason = "passed", ""
            for entry in case:
                kind = entry.tag.rsplit("}", 1)[-1]
                state = {"failure": "failed", "error": "error", "skipped": "skipped"}.get(kind)
                if kind == "skipped" and entry.get("type") == "pytest.xfail":
                    state = "xfailed"
                if state and RANK[state] > RANK[status]:
                    status = state
                    reason = "\n".join(t.strip() for t in (entry.get("message"), entry.text) if t)
            yield f"{category}.{name}" if category else name, status, reason
        return

    cases = json.loads(report.read_bytes())["results"]["tests"]
    if not isinstance(cases, list):
        raise ValueError("CTRF tests must be a list")
    for case in cases:
        name = str(case.get("name") or "").strip()
        if not name:
            continue
        suite = case.get("suite")
        if isinstance(suite, list):
            suite = suite[0] if suite else None
        suite = str(suite or "").strip()
        if grading.get("node_id") == "suite.name" and suite:
            name = f"{suite}.{name}"
        status = str(case.get("status") or "").strip().lower()
        status = {"pending": "skipped", "other": "skipped", "broken": "error", "unknown": "error"}.get(status, status)
        if status not in RANK:
            raise ValueError(f"Unsupported CTRF status {status!r}")
        reason = "" if status == "passed" else str(case.get("message") or case.get("trace") or "")
        yield name, status, reason


def manifest_ids(values, grading):
    if not isinstance(values, list) or any(not isinstance(x, str) or not x.strip() for x in values):
        raise ValueError("Qualification test IDs must be nonempty strings")
    names = [normalize(name, grading) for name in values]
    if len(names) != len(set(names)):
        raise ValueError("Qualification contains duplicate normalized test IDs")
    return set(names)


def phase_errors(logs, required_phases):
    path = logs / "execution.tsv"
    if not path.is_file():
        return ["Required execution records are missing"] if required_phases else []
    errors, seen = [], set()
    for line in path.read_text().splitlines():
        try:
            phase, status, xml = line.split("\t")
            rc = int(status)
        except ValueError:
            errors.append("Malformed execution record")
            continue
        if phase in seen:
            errors.append(f"Duplicate execution record for {phase}")
        seen.add(phase)
        if rc not in (0, 1):
            errors.append(f"{phase} exited with {rc}")
        elif rc == 1:
            try:
                entries = ElementTree.parse(logs / Path(xml).name).iter("testcase")
                has_failure = any(case.find("failure") is not None or case.find("error") is not None for case in entries)
            except (OSError, ElementTree.ParseError):
                has_failure = False
            if not has_failure:
                errors.append(f"{phase} exited without a reported test failure")
    errors.extend(f"Execution record missing for {phase}" for phase in sorted(set(required_phases) - seen))
    return errors


def timed_out_feature(raw_log, feature_cases):
    if not raw_log.is_file():
        return None
    with raw_log.open(encoding="utf-8", errors="replace") as stream:
        active, timeouts = set(), {}
        for line in stream:
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            action, package, name = (event.get(key) for key in ("Action", "Package", "Test"))
            if name:
                case = f"{package}.{name}"
                if case not in feature_cases:
                    continue
                if action in ("run", "cont"):
                    active.add(case)
                elif action in ("pass", "fail", "skip", "pause"):
                    active.discard(case)
                elif action == "output" and case in active and event.get("Output", "").strip() == "panic: test timed out after 3m0s":
                    timeouts[package] = case
            elif action == "fail" and package in timeouts:
                elapsed = event.get("Elapsed")
                if isinstance(elapsed, (int, float)) and elapsed >= 180:
                    return timeouts[package]
    return None


def collect(tests, logs, *, check_phases=True):
    config = json.loads((tests / "config.json").read_bytes())
    grading = config["grade"]
    qualification = json.loads((tests / "qualification.json").read_bytes())
    integrity_file = tests / "integrity.json"
    integrity = json.loads(integrity_file.read_bytes()) if integrity_file.is_file() else {}
    grading = {**grading, "test_id_aliases": integrity.get("test_id_aliases", {})}
    f2p = manifest_ids(qualification["fail_to_pass"], grading)
    p2p = manifest_ids(qualification["pass_to_pass"], grading)
    additions = manifest_ids(qualification.get("required_additions", []), grading)
    if not f2p or (f2p & p2p) or (additions & (f2p | p2p)):
        raise ValueError("Qualification needs a nonempty feature set with disjoint test groups")
    required = f2p | p2p | additions
    seen, historical, missing_reports, invalid_reports = {}, {}, [], []
    feature_reports = set(integrity.get("feature_reports", []))
    for path in grading["reports"]:
        report = logs / Path(path).name
        if not report.is_file():
            missing_reports.append(path)
            continue
        try:
            observations = list(named_cases(report, grading))
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ElementTree.ParseError):
            invalid_reports.append(path)
            continue
        # Apart from the explicit build gate, a zero-case report cannot certify execution.
        if not observations:
            invalid_reports.append(path)
        for raw, status, reason in observations:
            key = normalize(raw, grading)
            if key not in historical or RANK[status] > RANK[historical[key]]:
                historical[key] = status
            if key in f2p and feature_reports and report.name not in feature_reports:
                continue
            previous = seen.get(key)
            if previous is None or RANK[status] > RANK[previous[0]]:
                seen[key] = (status, reason)

    passed = {name for name, (status, _) in seen.items() if status == "passed"}
    missing = sorted(required - seen.keys())
    errors = phase_errors(logs, integrity.get("required_phases", [])) if check_phases else []
    errors.extend(f"Test error: {name}" for name, (status, _) in seen.items() if status == "error")
    if integrity.get("vitest_file_errors", False):
        for name, (status, _) in seen.items():
            file, _, title = name.partition(": ")
            if status == "failed" and file == title:
                errors.append(f"Runtime test file could not load: {file}")
    report_errors = (
        [(path, f"Missing report: {path}") for path in missing_reports]
        + [(path, f"Invalid or empty report: {path}") for path in invalid_reports]
    )
    timeout_case = None
    # Go may time out before the first test emits a terminal result. The
    # native Go events still establish failure when regression reports are intact.
    if (missing and not errors and set(missing) <= f2p
            and all(Path(path).name in feature_reports for path, _ in report_errors)):
        timeout_case = timed_out_feature(logs / "run.log", f2p)
        if timeout_case in missing:
            seen[timeout_case] = ("failed", "Go feature test exceeded the 180-second suite timeout")
            missing.remove(timeout_case)
        else:
            timeout_case = None
    if timeout_case is None:
        errors.extend(message for _, message in report_errors)
        if missing:
            errors.append(f"{len(missing)} required test results missing")

    reward = int(not errors and required <= passed)
    verdict = "passed" if reward else ("evaluation_error" if errors else "candidate_failed")
    original_f2p = {normalize(name, grading) for name in config["f2p_node_ids"]}
    original_p2p = {normalize(name, grading) for name in config["p2p_node_ids"]}
    # Preserve the historical comparison without weakening the stricter verdict.
    upstream_reward = int(bool(original_f2p) and all(
        historical.get(name) == "passed" for name in original_f2p | original_p2p
    ))
    parsed, ctrf, diagnostics = [], [], []
    for name, (status, reason) in sorted(seen.items()):
        if name not in required:
            if status in ("failed", "error"):
                diagnostics.append({"name": name, "status": status, "message": reason})
            continue
        parsed.append({"name": name, "status": "failed" if status == "error" else status})
        row = {"name": name, "status": "skipped" if status == "xfailed" else status}
        if reason:
            row["message"] = reason
        ctrf.append(row)
    for name in missing:
        ctrf.append({"name": name, "status": "unknown", "message": "Required test did not report a result",
                     "extra": {"observed_status": "missing"}})
    counts = Counter(row["status"] for row in ctrf)
    return {
        "parsed-results.json": {"tests": parsed},
        "ctrf.json": {"reportFormat": "CTRF", "specVersion": "1.0.0", "results": {
            "tool": {"name": grading.get("tool_label", "deepswe")},
            "tests": ctrf, "summary": {"tests": len(ctrf), **dict(counts)},
        }},
        "reward.json": {"reward": reward},
        "reward-details.json": {
            "eval_exit_code": 0 if reward else (2 if errors else 1),
            "verdict": verdict,
            "upstream_whitelist_reward": upstream_reward,
            "missing_reports": missing_reports, "missing_required_cases": missing,
            "errors": errors, "unscored_failures": diagnostics,
            "timed_out_test": timeout_case,
            "f2p_passed": len(f2p & passed), "f2p_total": len(f2p),
            "p2p_passed": len(p2p & passed), "p2p_total": len(p2p),
            "additional_passed": len(additions & passed), "additional_total": len(additions),
        },
    }


def main():
    tests = Path(os.environ.get("TESTS_DIR", "/tests"))
    logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
    for name, contents in collect(tests, logs).items():
        (logs / name).write_text(json.dumps(contents, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
