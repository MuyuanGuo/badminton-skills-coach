#!/usr/bin/env python3
"""Compare text-only answer behavior using private, reviewed evidence fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


CASE_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
EVIDENCE_ID = re.compile(r"(?:bilibili:BV[a-zA-Z0-9]{10}|douyin:[0-9]{19})")
TIMESTAMP = re.compile(r"(\d+(?::[0-5]\d){1,2})\s*[-–—]\s*(\d+(?::[0-5]\d){1,2})")
CLAIM_LINE = re.compile(r"^\[([A-Za-z][\w.-]*)\](?:关于“[^”]*”：)?(.*)$")
VIDEO_LABEL = re.compile(r"\[(V[1-9]\d*)\]")
ENTRY_POINTS = ("prepare_answer_context.py", "render_answer.py", "audit_answer.py")
APPROVED_STATES = {"target_anchor", "approved_alternative_anchor"}


def load_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def write_json(path, payload):
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def qualified_id(value):
    if isinstance(value, str) and value.isdigit():
        return f"douyin:{value}"
    return value


def packed_id(video):
    return qualified_id(video.get("evidence_id") or video.get("video_id"))


def seconds_range(timestamp):
    matched = TIMESTAMP.fullmatch(timestamp)
    if not matched:
        raise ValueError(f"unexpected packet timestamp: {timestamp!r}")

    def seconds(clock):
        value = 0
        for component in clock.split(":"):
            value = value * 60 + int(component)
        return value

    return tuple(seconds(clock) for clock in matched.groups())


def validate_fixture(fixture):
    cases = fixture.get("cases")
    if fixture.get("schema_version") != 1 or not isinstance(cases, list) or not cases:
        raise ValueError("expected a nonempty schema-version-1 cases registry")
    seen = set()
    for case in cases:
        case_id = case["id"]
        if (
            not CASE_ID.fullmatch(case_id)
            or case_id in seen
            or not case["query"].strip()
        ):
            raise ValueError(f"invalid or duplicate case ID or empty query: {case_id}")
        seen.add(case_id)
        if not case.get("focus") or not case.get("expected_answer"):
            raise ValueError(f"{case_id}: review focus and expected answer are required")
        requirements = case.get("requirements", [])
        if not requirements and not case.get("text_checks"):
            raise ValueError(f"{case_id}: no evidence requirements or text checks")
        requirements_seen = set()
        for requirement in requirements:
            name, sources = requirement["name"], requirement["sources"]
            if name in requirements_seen or not sources:
                raise ValueError(f"{case_id}: duplicate or empty requirement {name!r}")
            requirements_seen.add(name)
            if not any(source.get("role") == "target" for source in sources):
                raise ValueError(f"{case_id}: each requirement needs a target source")
            if len({source["id"] for source in sources}) != len(sources):
                raise ValueError(f"{case_id}: duplicate evidence ID in {name!r}")
            for source in sources:
                if not EVIDENCE_ID.fullmatch(source["id"]) or source[
                    "role"
                ] not in {"target", "approved_alternative"}:
                    raise ValueError(f"{case_id}: invalid evidence ID or role")
                if source["role"] == "approved_alternative" and not source.get(
                    "rationale"
                ):
                    raise ValueError(f"{case_id}: approved alternative lacks a rationale")
                if not source["seconds"] or any(
                    not math.isfinite(begin)
                    or not math.isfinite(end)
                    or not 0 <= begin < end
                    for begin, end in source["seconds"]
                ):
                    raise ValueError(f"{case_id}: invalid time anchor")
        for check in case.get("text_checks", []):
            if check["mode"] not in {"require", "forbid"} or not check["pattern"]:
                raise ValueError(f"{case_id}: invalid text check")
            re.compile(check["pattern"])
    return cases


def command(skill_dir, entry, arguments, timeout):
    result = subprocess.run(
        [sys.executable, str(skill_dir / "scripts" / entry), *map(str, arguments)],
        cwd=skill_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if result.returncode and entry != "audit_answer.py":
        raise ValueError(
            f"{entry} failed ({result.returncode}): {result.stderr.strip()}"
        )
    return result


def pack_fingerprint(skill_dir):
    """Hash packaged Python entry points and the exact references they read."""
    digest = hashlib.sha256()
    scripts = skill_dir / "scripts"
    for filename in ENTRY_POINTS:
        if not (scripts / filename).is_file():
            raise ValueError(f"missing normal entry point {scripts / filename}")
    inputs = sorted([
        *scripts.rglob("*.py"),
        *[p for p in (skill_dir / "references").rglob("*") if p.is_file()],
        *[p for p in (skill_dir / "config").rglob("*") if p.is_file()],
        skill_dir / "SKILL.md",
    ])
    for path in inputs:
        digest.update(path.relative_to(skill_dir).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def authorized_windows(packet):
    """Return window IDs authorized for each claim, including reviewed atoms."""
    claims = {row["claim_id"]: row for row in packet["claim_evidence_map"]}
    videos = {row["label"]: row for row in packet["selected_videos"]}
    plan = packet["answer_plan"]
    atoms = {row["atom_id"]: row for row in plan.get("selected_evidence_atoms", [])}
    by_claim = defaultdict(set)
    for directive in plan["claim_directives"]:
        claim_id = directive["claim_id"]
        mode = directive["mode"]
        if mode == "compose_from_reviewed_atoms":
            for atom_id in directive.get("atom_ids", []):
                by_claim[claim_id].update(atoms[atom_id].get("window_ids", []))
        if mode == "compose_from_claim_scoped_source":
            eligible = set(directive.get("evidence_labels", []))
            for evidence in claims[claim_id].get("evidence", []):
                label = evidence["label"]
                if label in eligible:
                    by_claim[claim_id].update(
                        evidence.get("window_ids")
                        or videos.get(label, {}).get("window_ids", [])
                    )
    return by_claim, atoms, videos


def answer_windows(packet, draft, markdown):
    by_claim, atoms, videos = authorized_windows(packet)
    claim_ids = {claim["claim_id"] for claim in packet["claim_evidence_map"]}
    windows = packet.get("evidence_windows", {})
    cited = set()
    chosen_atoms = set()
    claim_lines = []
    for line in markdown.splitlines():
        parsed = CLAIM_LINE.match(line)
        if not parsed:
            continue
        claim_id, body = parsed.groups()
        if claim_id not in claim_ids:
            continue
        claim_lines.append(body)
        labels = set(VIDEO_LABEL.findall(body))
        timestamps = {match.group() for match in TIMESTAMP.finditer(body)}
        for window_id in by_claim.get(claim_id, ()):
            window = windows[window_id]
            if (
                window["label"] in labels
                and window["timestamp"] in timestamps
                and window["text"] in body
            ):
                cited.add(window_id)
        for atom_id, atom in atoms.items():
            claim_text = atom.get("verbalizable_claim")
            if claim_text and atom.get("video_label") in labels and claim_text in body:
                chosen_atoms.add((claim_id, atom_id))
    # Atom citations omit timestamps. Supplied drafts also bind explicit atom IDs.
    if draft is not None:
        chosen_atoms &= {
            (block["claim_id"], block["atom_id"])
            for block in draft["blocks"] if block["type"] == "claim_atom"
        }
    for claim_id, atom_id in chosen_atoms:
        citation_windows = set(atoms[atom_id].get("window_ids", []))
        cited.update(citation_windows & by_claim.get(claim_id, set()))
    selected_ids = {packed_id(row) for row in videos.values()}
    packet_windows = [
        (packed_id(videos[windows[key]["label"]]), seconds_range(windows[key]["timestamp"]))
        for key in sorted(set().union(*by_claim.values()))
    ]
    answer_evidence = [
        (packed_id(videos[windows[key]["label"]]), seconds_range(windows[key]["timestamp"]))
        for key in sorted(cited)
    ]
    return selected_ids, packet_windows, answer_evidence, "\n".join(claim_lines)


def classify(requirement, selected_ids, windows):
    known_ids = {source["id"] for source in requirement["sources"]}
    matches = []
    for source in requirement["sources"]:
        for identifier, (start, end) in windows:
            if identifier == source["id"] and any(
                min(end, right) - max(start, left) >= 1
                for left, right in source["seconds"]
            ):
                matches.append(
                    {"id": identifier, "role": source["role"], "seconds": [start, end]}
                )
    roles = {match["role"] for match in matches}
    if "target" in roles:
        state = "target_anchor"
    elif "approved_alternative" in roles:
        state = "approved_alternative_anchor"
    elif any(identifier in known_ids for identifier, _ in windows):
        state = "known_source_outside_anchor"
    elif known_ids & selected_ids:
        state = "known_source_not_used"
    elif windows:
        state = "other_source_unjudged"
    else:
        state = "no_claim_window"
    return {"state": state, "matches": matches}


def context_membership(context, requirement):
    selection = context["selection"]
    stages = {
        "preclaim_semantic": selection.get("preclaim_semantic_candidate_video_ids", []),
        "semantic_answerable": selection.get("semantic_answerable_video_ids", []),
        "synthesis_candidate": selection.get("synthesis_candidate_video_ids", []),
        "selected_context": [packed_id(row) for row in context["selected_videos"]],
    }
    known_ids = {source["id"] for source in requirement["sources"]}
    return {
        stage: sorted(known_ids.intersection(map(qualified_id, identifiers)))
        for stage, identifiers in stages.items()
    }


def compare_cases(cases):
    counts = {stage: Counter() for stage in ("packet", "rendered")}
    for case in cases:
        baseline, candidate = case["baseline"], case["candidate"]
        transitions = {}
        for name, before in baseline["requirements"].items():
            after = candidate["requirements"][name]
            transitions[name] = {
                "context_membership_changed": (
                    before["context_membership"] != after["context_membership"]
                )
            }
            for stage, changes in counts.items():
                prior = before[stage]["state"]
                current = after[stage]["state"]
                transition = {
                    (True, True): "retained",
                    (False, False): "unconfirmed",
                    (False, True): "gained",
                    (True, False): "lost",
                }[prior in APPROVED_STATES, current in APPROVED_STATES]
                transitions[name][stage] = {
                    "before": prior, "after": current, "change": transition
                }
                changes[transition] += 1
        case["comparison"] = {
            "audit_changed": baseline["audit_passed"] != candidate["audit_passed"],
            "requirements": transitions,
        }
    return {stage: dict(changes) for stage, changes in counts.items()}


def run_case(skill_dir, case, side_dir, draft_dir, timeout):
    directory = side_dir / case["id"]
    directory.mkdir()
    context_path = directory / "context.json"
    packet_path = directory / "packet.json"
    answer_path = directory / "answer.md"
    query = case["query"]
    result = command(skill_dir, ENTRY_POINTS[0], [
        query, "--no-local-personalization", "--answer-packet",
        "--audit-context", context_path,
    ], timeout)
    packet_path.write_text(result.stdout, encoding="utf-8")
    packet = load_json(packet_path)
    context = load_json(context_path)
    if context["query"] != query or packet["query"]["original"] != query:
        raise ValueError(f"{case['id']}: question differs from context or packet")
    arguments = ["--packet", packet_path]
    draft = None
    draft_sha256 = None
    if draft_dir:
        draft_bytes = (draft_dir / f"{case['id']}.json").read_bytes()
        draft_sha256 = hashlib.sha256(draft_bytes).hexdigest()
        draft = json.loads(draft_bytes)
        draft_path = directory / "draft.json"
        draft_path.write_bytes(draft_bytes)
        arguments.extend(["--draft", draft_path])
    rendered = command(skill_dir, ENTRY_POINTS[1], arguments, timeout)
    answer_path.write_text(rendered.stdout, encoding="utf-8")
    result = command(skill_dir, ENTRY_POINTS[2], [
        query, "--context", context_path, "--packet", packet_path,
        "--answer", answer_path,
    ], timeout)
    audit = json.loads(result.stdout)
    passed = audit.get("passed")
    if type(passed) is not bool or (result.returncode == 0) != passed:
        raise ValueError(f"{case['id']}: invalid audit: {result.stderr.strip()}")
    write_json(directory / "audit.json", audit)
    selected, packet_windows, answer_evidence, answer_prose = answer_windows(
        packet, draft, rendered.stdout
    )
    requirements = {
        requirement["name"]: {
            "context_membership": context_membership(context, requirement),
            "packet": classify(requirement, selected, packet_windows),
            "rendered": classify(requirement, selected, answer_evidence),
        }
        for requirement in case.get("requirements", [])
    }
    text_checks = {
        check["name"]: {
            "match": bool(re.search(check["pattern"], answer_prose)),
            "expected_match": check["mode"] == "require",
        }
        for check in case.get("text_checks", [])
    }
    return {
        "input": "explicit_draft" if draft is not None else "deterministic_render_default",
        "draft_sha256": draft_sha256,
        "audit_passed": audit["passed"],
        "audit_error_count": len(audit.get("violations", [])),
        "requirements": requirements,
        "text_checks": text_checks,
        "rendered_claim_windows": answer_evidence,
        "semantic_answer_verdict": "requires_independent_review",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--cases", required=True, type=Path, help="Private schema-version-1 fixture JSON"
    )
    for side in ("baseline", "candidate"):
        parser.add_argument(f"--{side}-skill-dir", required=True, type=Path)
        parser.add_argument(
            f"--{side}-drafts-dir", type=Path,
            help="Optional per-case render draft JSON files",
        )
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if args.workers < 1 or args.timeout <= 0:
        parser.error("workers and timeout must be positive")
    fixture_path = args.cases.resolve()
    cases = validate_fixture(load_json(fixture_path))
    output = args.output_dir.resolve()
    if output.exists():
        parser.error("output directory must be new to preserve previous results")
    output.mkdir(mode=0o700, parents=True)
    report = {
        "fixture_sha256": hashlib.sha256(fixture_path.read_bytes()).hexdigest(),
        "scope": (
            "Normal Skill context, compact packet, renderer and audit. A window hit "
            "means at least one second of overlap with a reviewed source anchor. "
            "Judge semantic correctness independently."
        ),
        "sides": {},
        "cases": [
            {key: case[key] for key in ("id", "query", "focus", "expected_answer")}
            for case in cases
        ],
    }
    for side in ("baseline", "candidate"):
        skill_path = getattr(args, f"{side}_skill_dir").resolve()
        draft_dir = getattr(args, f"{side}_drafts_dir")
        if draft_dir:
            draft_dir = draft_dir.resolve()
        side_dir = output / side
        side_dir.mkdir()
        fingerprint = pack_fingerprint(skill_path)
        with ThreadPoolExecutor(max_workers=args.workers) as workers:
            results = list(workers.map(
                lambda case: run_case(
                    skill_path, case, side_dir, draft_dir, args.timeout
                ),
                cases,
            ))
        if pack_fingerprint(skill_path) != fingerprint:
            raise ValueError(f"{side} snapshot changed during evaluation")
        report["sides"][side] = {
            "skill_dir": str(skill_path),
            "skill_sha256": fingerprint,
            "audit_pass_count": sum(result["audit_passed"] for result in results),
            "rendered_requirement_states": dict(Counter(
                r["rendered"]["state"]
                for result in results for r in result["requirements"].values()
            )),
        }
        for case_record, result in zip(report["cases"], results, strict=True):
            case_record[side] = result
    report["comparison"] = compare_cases(report["cases"])
    write_json(output / "report.json", report)
    summary = {key: report[key] for key in ("sides", "comparison")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
