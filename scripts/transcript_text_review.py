"""Track contextual transcript reads against the exact teaching corpus and bytes."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, TypeGuard

ROOT = Path(__file__).resolve().parents[1]
FALLBACK_REPORT = (
    "data/tmp/bilibili-history-recovery-20261129/github-backup-comparison.json"
)
BACKUP_FROM_USER = "https://github.com/MuyuanGuo/liuhui-badminton-transcripts.git"
VISUAL_REVIEW = "data/review/visual_review_annotations.json"
PLATFORMS = ("bilibili", "douyin")
NATIVE_IDS = {"bilibili": r"BV[A-Za-z0-9]{10}", "douyin": r"[0-9]{19}"}
DATALESS = 0x40000000
ANSWER_IMPACTS = {"none", "possible", "blocking"}
RETRIEVAL_STATES = {"none", "possible", "blocked", "verified_miss"}
RETRIEVAL_CAUSES = {
    "term",
    "admission",
    "absent",
    "chunk",
    "rank",
    "timing",
    "near_duplicate",
    "false_merge",
    "duplicate_flood",
    "context",
    "citation",
    "unknown",
}
RETRIEVAL_FIELDS = (
    "query",
    "snapshot_sha256",
    "candidate_video_ids",
    "ranked_video_ids",
    "top_k",
    "answer_context_video_ids",
    "cited_video_ids",
)
SCHEMA_VERSION = 1


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value: Any) -> str:
    return digest(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
    )


def safe_path(root: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    if (
        not path.parts
        or path.is_absolute()
        or any(part in {".", ".."} for part in path.parts)
        or path.as_posix() != relative
        or "\\" in relative
    ):
        raise ValueError(f"unsafe relative path: {relative!r}")
    current = root
    for part in path.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"symlink is not an evidence input: {current}")
    return current


def private_path(root: Path, path: Path) -> Path:
    absolute = path if path.is_absolute() else root / path
    try:
        relative = absolute.relative_to(root).as_posix()
    except ValueError as error:
        raise ValueError(
            "review artifacts must stay under this repo's data/tmp"
        ) from error
    if not relative.startswith("data/tmp/"):
        raise ValueError("review artifacts must stay under this repo's data/tmp")
    return safe_path(root, relative)


def read_bytes(path: Path) -> bytes:
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"expected a regular file: {path}")
    if getattr(metadata, "st_flags", 0) & DATALESS:
        raise ValueError(f"file is an unhydrated iCloud placeholder: {path}")
    return path.read_bytes()


def json_object(data: bytes | str, label: str) -> dict[str, Any]:
    try:
        value = json.loads(data)
    except (UnicodeError, ValueError) as error:
        raise ValueError(f"invalid JSON in {label}") from error
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object in {label}")
    return value


def native_id(platform: str, value: Any) -> str:
    if (
        not isinstance(platform, str)
        or platform not in NATIVE_IDS
        or not isinstance(value, str)
    ):
        raise ValueError(f"invalid source identity: {platform}/{value!r}")
    identifier = value.removeprefix(f"{platform}:")
    if re.fullmatch(NATIVE_IDS[platform], identifier) is None:
        raise ValueError(f"invalid source identity: {platform}/{value!r}")
    return identifier


def teaching_sources(root: Path) -> dict[tuple[str, str], dict[str, str]]:
    sources = {}
    for platform in PLATFORMS:
        path = safe_path(root, f"data/{platform}_classification_ledger.json")
        ledger = json_object(read_bytes(path), str(path))
        rows = ledger.get("videos")
        if not isinstance(rows, list):
            raise ValueError(f"missing videos in {path}")
        count = 0
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"malformed teaching ledger row in {path}")
            if platform == "bilibili":
                include = row.get("transcription_required") is True
            else:
                include = row.get("decision") == "保留：教学"
            if not include:
                continue
            identifier = native_id(platform, row.get("video_id"))
            key = (platform, identifier)
            if key in sources:
                raise ValueError(
                    f"duplicate teaching identity: {platform}/{identifier}"
                )
            sources[key] = {"title": row["title"], "url": row["url"]}
            count += 1
        label = (
            "required_transcription_policy" if platform == "bilibili" else "保留：教学"
        )
        if ledger.get("counts", {}).get(label) != count:
            raise ValueError(
                f"teaching row count differs from self-reported count in {path}"
            )
    return sources


def transcript_segments(
    data: bytes, platform: str, identifier: str
) -> list[dict[str, Any]]:
    payload = json_object(data, f"{platform}/{identifier} transcript")
    if native_id(platform, payload.get("video_id")) != identifier:
        raise ValueError(
            f"transcript belongs to a different source: {platform}/{identifier}"
        )
    if payload.get("platform", platform) != platform:
        raise ValueError(
            f"transcript has a different platform: {platform}/{identifier}"
        )
    segments = payload.get("segments")
    if not isinstance(segments, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("text"), str)
        for row in segments
    ):
        raise ValueError(
            f"transcript has no readable segment records: {platform}/{identifier}"
        )
    return segments


def raw_paths(root: Path, platform: str) -> dict[str, list[str]]:
    directory = safe_path(root, f"data/transcripts/{platform}")
    paths: dict[str, list[str]] = {}
    for path in directory.rglob("*.json"):
        if re.fullmatch(NATIVE_IDS[platform], path.stem):
            paths.setdefault(path.stem, []).append(path.relative_to(root).as_posix())
    return paths


def git(repo: Path, *arguments: str, data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *arguments],
            input=data,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(
            f"cannot read the pinned transcript backup at {repo}"
        ) from error
    return result.stdout


def read_git_projections(
    root: Path, report: str | None, repository: str | None
) -> tuple[dict[str, Any] | None, dict[str, tuple[dict[str, Any], bytes]]]:
    if report is None and repository is None:
        return None, {}
    if not report or not repository:
        raise ValueError(
            "the fallback requires both a comparison report and a Git clone"
        )
    report_path = private_path(root, Path(report))
    report_bytes = read_bytes(report_path)
    manifest = json_object(report_bytes, report)
    commit = manifest.get("git_head")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("the fallback report must pin a full Git commit")
    repo = Path(repository)
    if not repo.is_absolute() or repo.resolve(strict=True) != repo:
        raise ValueError("the fallback clone must be an absolute, resolved directory")
    if git(repo, "remote", "get-url", "origin").decode().strip() != BACKUP_FROM_USER:
        raise ValueError(
            "the fallback clone does not identify the user-supplied repository"
        )
    git(repo, "cat-file", "-e", f"{commit}^{{commit}}")

    entries = {}
    rows = manifest.get("files")
    if not isinstance(rows, list):
        raise ValueError("expected file bindings in the fallback report")
    for row in rows:
        identifier = native_id("bilibili", row.get("video_id"))
        if identifier in entries:
            raise ValueError(f"duplicate backup file: {identifier}")
        rel = row.get("readable_projection_path")
        if rel is None:
            continue
        pattern = rf"transcripts/bilibili/{re.escape(identifier)}--[0-9a-f]{{10}}\.json"
        if not isinstance(rel, str) or not re.fullmatch(pattern, rel):
            raise ValueError(f"unsafe or mismatched projected path for {identifier}")
        entries[identifier] = row
    if manifest.get("covered_with_projection") != len(entries):
        raise ValueError("the fallback report's file count does not match its bindings")

    requests = [
        f"{commit}:{row['readable_projection_path']}" for row in entries.values()
    ]
    blobs = git(
        repo,
        "cat-file",
        "--batch",
        data="".join(f"{item}\n" for item in requests).encode(),
    )
    offset = 0
    projections = {}
    for identifier, row in entries.items():
        boundary = blobs.find(b"\n", offset)
        header = blobs[offset:boundary].split() if boundary >= 0 else []
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            raise ValueError(
                f"cannot read the pinned projected transcript for {identifier}"
            )
        length = int(header[2])
        end = boundary + 1 + length
        data = blobs[boundary + 1 : end]
        offset = end + 1
        if (
            blobs[end:offset] != b"\n"
            or len(data) != length
            or row.get("file_bytes") != length
            or row.get("file_sha256") != digest(data)
        ):
            raise ValueError(
                f"backup transcript does not match the pinned bytes: {identifier}"
            )
        segments = transcript_segments(data, "bilibili", identifier)
        if len(segments) != row.get("segment_count") or not segments:
            raise ValueError(
                f"backup transcript has an unexpected segment count: {identifier}"
            )
        projections[identifier] = (row, data)
    if offset != len(blobs):
        raise ValueError("unexpected data after reading the projected transcripts")
    source = {
        "report": report,
        "report_sha256": digest(report_bytes),
        "repository": repository,
        "commit": commit,
    }
    return source, projections


def visual_annotations(root: Path) -> dict[str, str]:
    file = safe_path(root, VISUAL_REVIEW)
    annotations = json_object(read_bytes(file), str(file))
    return {
        row["video_id"]: fingerprint(row)
        for row in annotations["items"]
        if row.get("review_status") == "approved"
        and isinstance(row.get("review_notes"), str)
        and row["review_notes"].strip()
    }


def read_recovered_text(
    root: Path, report: str
) -> tuple[dict[str, str], dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]]:
    proof_path = private_path(root, Path(report))
    proof_bytes = read_bytes(proof_path)
    proof = json_object(proof_bytes, report)
    if not isinstance(proof.get("results"), list):
        raise ValueError("the recovered-text report has no source bindings")
    by_id = {}
    for row in proof["results"]:
        identifier = native_id("bilibili", row.get("bvid"))
        expected_path = proof_path.parent / "asr" / f"{identifier}.json"
        if (
            identifier in by_id
            or row.get("status") != "verified_regeneration"
            or row.get("transcript_path") != str(expected_path)
        ):
            raise ValueError(f"malformed recovered-text proof for {identifier}")
        source_path = private_path(root, expected_path)
        source_bytes = read_bytes(source_path)
        sha256 = digest(source_bytes)
        segments = transcript_segments(source_bytes, "bilibili", identifier)
        if (
            row.get("transcript_file_sha256") != sha256
            or row.get("new_transcript_summary", {}).get("segment_count")
            != len(segments)
            or not segments
        ):
            raise ValueError(
                f"recovered transcript does not match the proof for {identifier}"
            )
        by_id[identifier] = (
            {
                "transcript_path": source_path.relative_to(root).as_posix(),
                "transcript_sha256": sha256,
                "segment_count": len(segments),
                "source_proof_sha256": digest(proof_bytes),
            },
            segments,
        )
    return {"report": report, "report_sha256": digest(proof_bytes)}, by_id


def build_inventory(
    root: Path,
    fallback_report: str | None,
    fallback_repository: str | None,
    recovered_text_report: str | None = None,
) -> tuple[dict[str, Any], dict[tuple[str, str], list[dict[str, Any]]]]:
    teaching = teaching_sources(root)
    transcripts = {platform: raw_paths(root, platform) for platform in PLATFORMS}
    visual = visual_annotations(root)
    backup, projections = read_git_projections(
        root, fallback_report, fallback_repository
    )
    source_inputs: dict[str, Any] = {
        "bilibili_fallback": backup,
        "visual_review": VISUAL_REVIEW,
    }
    recovered: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    if recovered_text_report:
        source_inputs["bilibili_recovered_text"], recovered = read_recovered_text(
            root, recovered_text_report
        )
    rows = []
    text = {}
    for (platform, identifier), source_metadata in sorted(teaching.items()):
        row: dict[str, Any] = {
            "platform": platform,
            "video_id": identifier,
            **source_metadata,
        }
        available_raw = []
        for relative in transcripts[platform].get(identifier, []):
            source = safe_path(root, relative)
            metadata = source.lstat()
            if getattr(metadata, "st_flags", 0) & DATALESS:
                continue
            data = read_bytes(source)
            segments = transcript_segments(data, platform, identifier)
            available_raw.append((relative, digest(data), segments))
        if len({entry[1] for entry in available_raw}) > 1:
            raise ValueError(
                f"conflicting original transcript files: {platform}/{identifier}"
            )
        if available_raw:
            path, sha256, segments = min(available_raw, key=lambda entry: entry[0])
            row.update(transcript_path=path, transcript_sha256=sha256)
            if segments and any(segment["text"].strip() for segment in segments):
                row.update(
                    provenance="original_transcript", segment_count=len(segments)
                )
                text[platform, identifier] = segments
            elif platform == "douyin" and identifier in visual and not segments:
                row.update(
                    provenance="verified_visual_only",
                    segment_count=0,
                    visual_annotation_sha256=visual[identifier],
                )
            else:
                row.update(provenance="unavailable_text", segment_count=0)
        elif platform == "bilibili" and identifier in projections:
            binding, data = projections[identifier]
            segments = transcript_segments(data, platform, identifier)
            row.update(
                provenance="git_projected_transcript",
                transcript_path=binding["readable_projection_path"],
                transcript_sha256=binding["file_sha256"],
                segment_count=len(segments),
                fallback_commit=backup["commit"] if backup else None,
            )
            text[platform, identifier] = segments
        elif platform == "bilibili" and identifier in recovered:
            binding, segments = recovered[identifier]
            row.update(provenance="recovered_text_copy", **binding)
            text[platform, identifier] = segments
        else:
            row.update(provenance="unavailable_text", segment_count=0)
        rows.append(row)
    return {
        "schema_version": SCHEMA_VERSION,
        "source_inputs": source_inputs,
        "sources": rows,
    }, text


def read_manifest(
    root: Path, path: Path
) -> tuple[Path, dict[str, Any], dict[tuple[str, str], list[dict[str, Any]]]]:
    path = private_path(root, path)
    manifest = json_object(read_bytes(path), str(path))
    inputs = manifest.get("source_inputs")
    if not isinstance(inputs, dict):
        raise ValueError("review inventory has no source bindings")
    backup = inputs.get("bilibili_fallback")
    if backup is not None and not isinstance(backup, dict):
        raise ValueError("invalid fallback binding in the review inventory")
    recovered = inputs.get("bilibili_recovered_text")
    if recovered is not None and not isinstance(recovered, dict):
        raise ValueError("invalid recovered-text binding in the review inventory")
    expected, segments = build_inventory(
        root,
        backup.get("report") if backup else None,
        backup.get("repository") if backup else None,
        recovered.get("report") if recovered else None,
    )
    receipt_fields = {"sealed_batches", "retrieval_snapshot_sha256"}
    if {
        key: value for key, value in manifest.items() if key not in receipt_fields
    } != expected:
        raise ValueError(
            "review inventory no longer matches the teaching source or transcript bytes"
        )
    return path, manifest, segments


def read_one(
    root: Path, path: Path, platform: str, identifier: str
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read only the requested source and check its bytes against the inventory."""
    path = private_path(root, path)
    manifest = json_object(read_bytes(path), str(path))
    matches = [
        row
        for row in manifest["sources"]
        if (row["platform"], row["video_id"]) == (platform, identifier)
    ]
    if len(matches) != 1 or not matches[0]["segment_count"]:
        raise ValueError(f"no unique readable text for {platform}/{identifier}")
    row = matches[0]
    relative = row["transcript_path"]
    provenance = row["provenance"]
    if provenance == "original_transcript":
        if (
            not relative.startswith(f"data/transcripts/{platform}/")
            or PurePosixPath(relative).name != f"{identifier}.json"
        ):
            raise ValueError("the inventory's original path does not match the video")
        data = read_bytes(safe_path(root, relative))
    elif provenance == "recovered_text_copy":
        if PurePosixPath(relative).name != f"{identifier}.json":
            raise ValueError("the inventory's recovered path does not match the video")
        data = read_bytes(private_path(root, Path(relative)))
    elif provenance == "git_projected_transcript":
        backup = manifest["source_inputs"]["bilibili_fallback"]
        commit = backup["commit"]
        pattern = rf"transcripts/bilibili/{re.escape(identifier)}--[0-9a-f]{{10}}\.json"
        if (
            platform != "bilibili"
            or not re.fullmatch(pattern, relative)
            or not re.fullmatch(r"[0-9a-f]{40}", commit)
            or row["fallback_commit"] != commit
        ):
            raise ValueError("the inventory's Git projection does not match the video")
        repo = Path(backup["repository"])
        if (
            git(repo, "remote", "get-url", "origin").decode().strip()
            != BACKUP_FROM_USER
        ):
            raise ValueError(
                "the fallback clone does not identify the user-supplied repository"
            )
        data = git(repo, "show", f"{commit}:{relative}")
    else:
        raise ValueError(f"unrecognized text provenance: {provenance}")
    if digest(data) != row["transcript_sha256"]:
        raise ValueError(
            f"text file changed after the inventory: {platform}/{identifier}"
        )
    segments = transcript_segments(data, platform, identifier)
    if len(segments) != row["segment_count"]:
        raise ValueError(
            f"text segment count changed after the inventory: {platform}/{identifier}"
        )
    return row, segments


def nonempty(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value.strip())


def valid_ranges(ranges: Any, segment_count: int, *, complete: bool = True) -> bool:
    if not isinstance(ranges, list) or not ranges:
        return False
    next_segment = 1
    for pair in ranges:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(type(index) is not int for index in pair)
            or pair[0] < next_segment
            or (complete and pair[0] != next_segment)
            or not pair[0] <= pair[1] <= segment_count
        ):
            return False
        next_segment = pair[1] + 1
    return not complete or next_segment == segment_count + 1


def string_list(value: Any) -> bool:
    return isinstance(value, list) and all(nonempty(item) for item in value)


def sha256_value(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def expected_queries(review: dict[str, Any], count: int, label: str) -> set[str]:
    entries = review.get("expected_queries", [])
    if not isinstance(entries, list):
        raise ValueError(f"{label} has malformed expected queries")
    queries = set()
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or not nonempty(entry.get("query"))
            or not string_list(entry.get("expected_terms", []))
            or (
                "expected_segment_ranges" in entry
                and not valid_ranges(
                    entry["expected_segment_ranges"], count, complete=False
                )
            )
        ):
            raise ValueError(f"{label} has a malformed expected query")
        if entry["query"] in queries:
            raise ValueError(f"{label} repeats an expected query")
        queries.add(entry["query"])
    return queries


def check_issue(issue: Any, segment_count: int, label: str) -> None:
    if not isinstance(issue, dict):
        raise ValueError(f"{label} has a malformed issue")
    first, last = issue.get("segment_start"), issue.get("segment_end")
    impact = issue.get("answer_impact")
    if (
        type(first) is not int
        or type(last) is not int
        or not (1 <= first <= last <= segment_count)
        or not isinstance(impact, str)
        or impact not in ANSWER_IMPACTS
        or type(issue.get("needs_human")) is not bool
        or not nonempty(issue.get("kind"))
        or not nonempty(issue.get("note"))
        or (impact == "blocking" and issue["needs_human"] is not True)
    ):
        raise ValueError(f"{label} has invalid issue bounds or review fields")
    retrieval = issue.get("retrieval_impact")
    if retrieval is not None:
        if (
            not isinstance(retrieval, dict)
            or not isinstance(retrieval.get("state"), str)
            or retrieval["state"] not in RETRIEVAL_STATES
            or not isinstance(retrieval.get("cause", "unknown"), str)
            or retrieval.get("cause", "unknown") not in RETRIEVAL_CAUSES
            or ("query" in retrieval and not nonempty(retrieval["query"]))
            or not string_list(retrieval.get("expected_terms", []))
        ):
            raise ValueError(f"{label} has invalid retrieval-impact fields")
    confirmation = issue.get("editorial_confirmation")
    if confirmation is not None:
        if (
            not isinstance(confirmation, dict)
            or not all(
                nonempty(confirmation.get(k))
                for k in ("reviewer", "confirmed_at", "note")
            )
            or re.match(
                r"(?i)^(codex|assistant|system|model|machine|ai)(:|$)",
                confirmation["reviewer"],
            )
            or confirmation.get("basis") != "transcript_text"
            or confirmation.get("resolution")
            not in ("text_interpretable", "answer_unaffected")
        ):
            raise ValueError(f"{label} has an invalid textual editorial confirmation")


def review_batches(
    root: Path, path: Path, name: str = "reviews"
) -> dict[str, tuple[str, list[dict[str, Any]]]]:
    directory = private_path(root, path.parent / name)
    if not directory.exists():
        return {}
    if not directory.is_dir():
        raise ValueError(f"not a review batch directory: {directory}")
    batches = {}
    for path in sorted(directory.glob("*.jsonl")):
        private_path(root, path)
        data = read_bytes(path)
        rows = [
            json_object(line, f"{path.name}:{number}")
            for number, line in enumerate(data.splitlines(), 1)
            if line.strip()
        ]
        if not rows:
            raise ValueError(f"empty review batch: {path.name}")
        key = path.name if name == "reviews" else f"{name}/{path.name}"
        batches[key] = (digest(data), rows)
    return batches


def validated_reviews(
    source_rows: Mapping[tuple[str, str], dict[str, Any]],
    batches: dict[str, tuple[str, list[dict[str, Any]]]],
) -> dict[tuple[str, str], dict[str, Any]]:
    reviews: dict[tuple[str, str], dict[str, Any]] = {}
    for filename, (_, rows) in batches.items():
        for review in rows:
            platform = review.get("platform")
            if not isinstance(platform, str):
                raise ValueError(f"{filename} has a missing source platform")
            identifier = native_id(platform, review.get("video_id"))
            key = (platform, identifier)
            label = f"{filename} {platform}/{identifier}"
            if key in reviews:
                raise ValueError(f"duplicate contextual read receipt: {label}")
            row = source_rows.get(key)
            if row is None or row["segment_count"] == 0:
                raise ValueError(
                    f"{label} has no matching readable teaching transcript"
                )
            count = row["segment_count"]
            if review.get("transcript_sha256") != row["transcript_sha256"]:
                raise ValueError(f"{label} belongs to different transcript bytes")
            if not valid_ranges(review.get("read_ranges"), count):
                raise ValueError(
                    f"{label} does not document a complete, nonoverlapping read"
                )
            if not nonempty(review.get("reviewer")) or not nonempty(
                review.get("summary")
            ):
                raise ValueError(
                    f"{label} needs a reviewer and contextual read summary"
                )
            issues = review.get("issues")
            if not isinstance(issues, list):
                raise ValueError(f"{label} needs an issues array")
            expected_queries(review, count, label)
            for issue in issues:
                check_issue(issue, count, label)
            reviews[key] = review
    return reviews


def checked_video_ids(values: Any, label: str) -> set[str]:
    if not string_list(values) or len(set(values)) != len(values):
        raise ValueError(f"invalid ordered video IDs in {label}")
    for value in values:
        platform, separator, identifier = value.partition(":")
        if not separator or native_id(platform, identifier) != identifier:
            raise ValueError(f"invalid result identity in {label}")
    return set(values)


def retrieval_observations(
    root: Path,
    sources: Mapping[tuple[str, str], dict[str, Any]],
    planned: Mapping[tuple[str, str], set[str]],
    batches: dict[str, tuple[str, list[dict[str, Any]]]],
) -> tuple[dict[tuple[str, str, str, str], dict[str, Any]], dict[str, str]]:
    observations: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    receipts: dict[str, str] = {}
    for filename, (_, rows) in batches.items():
        for row in rows:
            platform, query, snapshot = (
                row.get("platform"),
                row.get("query"),
                row.get("snapshot_sha256"),
            )
            if not isinstance(platform, str):
                raise ValueError(f"{filename} has a missing source platform")
            identifier = native_id(platform, row.get("video_id"))
            key = (platform, identifier)
            label = f"{filename} {platform}/{identifier}"
            if (
                key not in planned
                or not isinstance(query, str)
                or query not in planned[key]
                or not sha256_value(snapshot)
                or row.get("transcript_sha256") != sources[key]["transcript_sha256"]
            ):
                raise ValueError(
                    f"{label} does not bind a planned query and its source"
                )
            observation_key = (*key, query, snapshot)
            if observation_key in observations:
                raise ValueError(f"duplicate retrieval observation for {label}")
            relative, expected = row.get("run_receipt"), row.get("run_receipt_sha256")
            if not nonempty(relative) or not sha256_value(expected):
                raise ValueError(f"missing retrieval run receipt for {label}")
            receipt = private_path(root, Path(relative))
            data = read_bytes(receipt)
            if digest(data) != expected:
                raise ValueError(f"changed retrieval run receipt for {label}")
            saved = json_object(data, str(receipt))
            if any(row.get(field) != saved.get(field) for field in RETRIEVAL_FIELDS):
                raise ValueError(f"{label} does not match the saved retrieval result")
            included = checked_video_ids(row.get("candidate_video_ids"), label)
            ranked = checked_video_ids(row.get("ranked_video_ids"), label)
            context_ids = row.get("answer_context_video_ids")
            context = (
                checked_video_ids(context_ids, label)
                if context_ids is not None
                else set()
            )
            cited_ids = row.get("cited_video_ids")
            cited = (
                checked_video_ids(cited_ids, label) if cited_ids is not None else set()
            )
            top_k = row.get("top_k")
            if (
                not ranked <= included
                or not context <= included
                or not cited <= included
                or (context_ids is not None and not cited <= context)
                or type(top_k) is not int
                or not 1 <= top_k <= 1000
            ):
                raise ValueError(
                    f"{label} has inconsistent candidate, rank or citation results"
                )
            target = f"{platform}:{identifier}"
            observations[observation_key] = {
                "candidate_found": target in included,
                "recalled": target in row["ranked_video_ids"][:top_k],
                "answer_context_checked": context_ids is not None,
                "selected_into_context": target in context,
                "citation_checked": cited_ids is not None,
                "cited": target in cited,
            }
            receipts[relative] = expected
    return observations, receipts


def recall_retest_resolves(issue: dict[str, Any], observation: dict[str, Any]) -> bool:
    cause = issue.get("cause", "unknown")
    if cause in {"term", "admission", "absent", "rank"}:
        return bool(observation.get("recalled"))
    if cause == "citation":
        return bool(observation.get("cited"))
    # Rank alone does not verify a chunk, timing, passage, or deduplication finding.
    return False


def verify_review_manifest(
    root: Path,
    path: Path,
    required_ids_by_platform: Mapping[str, Collection[str]] | None = None,
    *,
    include_findings: bool = False,
) -> dict[str, Any]:
    """Verify coverage and exact inputs. This does not authenticate a reviewer's claims."""
    root = root.resolve(strict=True)
    path, manifest, segments = read_manifest(root, path)
    batches = review_batches(root, path)
    observation_batches = review_batches(root, path, "retrieval")
    hashes = {name: batch[0] for name, batch in (batches | observation_batches).items()}
    sealed = "sealed_batches" in manifest
    if sealed and manifest["sealed_batches"] != hashes:
        raise ValueError(
            "sealed contextual review batches are missing, added or changed"
        )
    sources = {(row["platform"], row["video_id"]): row for row in manifest["sources"]}
    reviews = validated_reviews(sources, batches)
    planned = {
        key: expected_queries(row, len(segments[key]), str(key))
        for key, row in reviews.items()
    }
    observations, receipt_hashes = retrieval_observations(
        root, sources, planned, observation_batches
    )
    snapshot = manifest.get("retrieval_snapshot_sha256")
    if "retrieval_snapshot_sha256" in manifest and (
        not sealed or not sha256_value(snapshot)
    ):
        raise ValueError("retrieval snapshot is only valid on a sealed manifest")
    if required_ids_by_platform is None:
        scope = set(sources)
    else:
        scope = {
            (platform, native_id(platform, identifier))
            for platform, ids in required_ids_by_platform.items()
            for identifier in ids
        }
        if not scope or scope - sources.keys():
            raise ValueError(
                "the requested source scope does not match the current teaching ledger"
            )
    issues = [
        (platform, identifier, issue)
        for platform, identifier in sorted(scope & reviews.keys())
        for issue in reviews[platform, identifier]["issues"]
    ]
    pending = [
        row
        for row in issues
        if row[2]["needs_human"] and not row[2].get("editorial_confirmation")
    ]
    missing_reviews = (scope & segments.keys()) - reviews.keys()
    unavailable = {
        key for key in scope if sources[key]["provenance"] == "unavailable_text"
    }
    visual = {
        key for key in scope if sources[key]["provenance"] == "verified_visual_only"
    }
    answer_impact = [
        (p, i, row) for p, i, row in pending if row["answer_impact"] != "none"
    ]
    planned_keys = {
        (*key, query) for key in scope & planned.keys() for query in planned[key]
    }
    checked = {
        key: row
        for key, row in observations.items()
        if key[:3] in planned_keys and (snapshot is None or key[3] == snapshot)
    }
    retrieval_issues = [
        (p, i, row["retrieval_impact"])
        for p, i, row in issues
        if row.get("retrieval_impact")
    ]
    known_misses = {
        key[:3]
        for key, row in observations.items()
        if key[:3] in planned_keys and not row["recalled"]
    }
    if any(
        row["state"] == "verified_miss" and (p, i, row.get("query")) not in known_misses
        for p, i, row in retrieval_issues
    ):
        raise ValueError(
            "a verified retrieval miss requires a matching saved search result"
        )
    retrieval_blocks = [
        (p, i, row)
        for p, i, row in retrieval_issues
        if row["state"] in {"blocked", "verified_miss"}
        and not (
            snapshot
            and recall_retest_resolves(
                row, checked.get((p, i, row.get("query"), snapshot), {})
            )
        )
    ]
    observed_misses = {key[:3] for key, row in checked.items() if not row["recalled"]}
    active_misses = {
        key
        for key in known_misses
        if not (snapshot and checked.get((*key, snapshot), {}).get("recalled"))
    }
    original_hashes: dict[str, dict[str, str]] = {p: {} for p in PLATFORMS}
    projected_hashes: dict[str, dict[str, str]] = {p: {} for p in PLATFORMS}
    recovered_hashes: dict[str, dict[str, str]] = {p: {} for p in PLATFORMS}
    provenance_hashes = {
        "git_projected_transcript": projected_hashes,
        "recovered_text_copy": recovered_hashes,
    }
    for key in sorted(scope & (reviews.keys() | visual)):
        source = sources[key]
        target = provenance_hashes.get(source["provenance"], original_hashes)
        target[key[0]][key[1]] = source["transcript_sha256"]
    cover_all = not missing_reviews and not unavailable
    report = {
        "source_count": len(scope),
        "platform_counts": dict(Counter(platform for platform, _ in sorted(scope))),
        "provenance_counts": dict(
            Counter(sources[key]["provenance"] for key in sorted(scope))
        ),
        "readable_text_count": len(scope & segments.keys()),
        "contextual_reads_recorded": len(scope & reviews.keys()),
        "segment_reads_recorded": sum(
            len(segments[key]) for key in scope & reviews.keys()
        ),
        "all_readable_text_reviewed": not missing_reviews,
        "all_text_read": cover_all,
        "missing_review_ids": [f"{p}:{i}" for p, i in sorted(missing_reviews)],
        "unavailable_text_ids": [f"{p}:{i}" for p, i in sorted(unavailable)],
        "verified_visual_only_ids": [f"{p}:{i}" for p, i in sorted(visual)],
        "pending_human_issue_count": len(pending),
        "pending_answer_impact_issue_count": len(answer_impact),
        "pending_answer_impact_ids": sorted({f"{p}:{i}" for p, i, _ in answer_impact}),
        "pending_retrieval_block_count": len(retrieval_blocks) + len(active_misses),
        "pending_retrieval_block_ids": sorted(
            {f"{p}:{i}" for p, i, _ in retrieval_blocks}
            | {f"{p}:{i}" for p, i, _ in active_misses}
        ),
        "retrieval": {
            "snapshot_sha256": snapshot,
            "planned_queries": len(planned_keys),
            "readable_sources_without_expected_queries": [
                f"{p}:{i}"
                for p, i in sorted(scope & segments.keys())
                if not planned.get((p, i))
            ],
            "text_based_possible_issues": sum(
                row["state"] == "possible" for _, _, row in retrieval_issues
            ),
            "observations": len(checked),
            "queries_with_observations": len({key[:3] for key in checked}),
            "candidate_hits": sum(row["candidate_found"] for row in checked.values()),
            "top_k_hits": sum(row["recalled"] for row in checked.values()),
            "queries_with_observed_misses": len(observed_misses),
            "queries_with_unresolved_historical_misses": len(active_misses),
            "answer_context_checks": sum(
                row["answer_context_checked"] for row in checked.values()
            ),
            "selected_into_answer_context": sum(
                row["selected_into_context"] for row in checked.values()
            ),
            "citation_checks": sum(row["citation_checked"] for row in checked.values()),
            "citations_observed": sum(row["cited"] for row in checked.values()),
        },
        "reviewed_native_transcript_sha256": original_hashes,
        "reviewed_projected_transcript_sha256": projected_hashes,
        "reviewed_recovered_text_sha256": recovered_hashes,
        "batches_sealed": sealed,
        "eligible_for_release": sealed
        and cover_all
        and not answer_impact
        and not retrieval_blocks
        and not active_misses,
        "review_fingerprint": fingerprint(
            {
                "manifest": manifest,
                "batch_sha256": hashes,
                "retrieval_receipt_sha256": receipt_hashes,
            }
        ),
    }
    if include_findings:
        report["findings"] = [
            {
                **issue,
                "platform": platform,
                "video_id": identifier,
                "title": sources[platform, identifier]["title"],
                "url": sources[platform, identifier]["url"],
                "transcript_sha256": sources[platform, identifier]["transcript_sha256"],
                "segment_start_seconds": seconds(
                    segments[platform, identifier][issue["segment_start"] - 1].get(
                        "start"
                    )
                ),
                "segment_end_seconds": seconds(
                    segments[platform, identifier][issue["segment_end"] - 1].get("end")
                ),
            }
            for platform, identifier, issue in issues
        ]
    return report


def require_review_release(
    root: Path,
    path: Path,
    required_ids_by_platform: Mapping[str, Collection[str]] | None = None,
) -> dict[str, Any]:
    report = verify_review_manifest(root, path, required_ids_by_platform)
    if not report["eligible_for_release"]:
        raise ValueError(
            "transcript review blocks release: "
            f"{len(report['missing_review_ids'])} missing reads, "
            f"{len(report['unavailable_text_ids'])} unavailable transcripts, "
            f"{report['pending_answer_impact_issue_count']} unresolved answer-impact issues, "
            f"{report['pending_retrieval_block_count']} retrieval blockers; "
            f"sealed={report['batches_sealed']}"
        )
    return report


def write_new(root: Path, path: Path, value: Any) -> None:
    path = private_path(root, path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(payload)


def seconds(value: Any) -> float | None:
    return (
        value
        if type(value) in {int, float} and math.isfinite(value) and value >= 0
        else None
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("inventory")
    inventory.add_argument("--output", type=Path, required=True)
    inventory.add_argument("--fallback-report", default=FALLBACK_REPORT)
    inventory.add_argument(
        "--fallback-repo", default=str(ROOT.parent / ".local/upstream")
    )
    inventory.add_argument("--recovered-text-report")
    for name in ("verify", "gate", "seal", "read"):
        command = commands.add_parser(name)
        command.add_argument("--manifest", type=Path, required=True)
        if name == "seal":
            command.add_argument("--output", type=Path, required=True)
            command.add_argument("--retrieval-snapshot-sha256")
        elif name == "verify":
            command.add_argument("--include-findings", action="store_true")
        elif name == "read":
            command.add_argument("platform", choices=PLATFORMS)
            command.add_argument("video_id")
            command.add_argument("--start", type=int, default=1)
            command.add_argument("--limit", type=int, default=75)
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    try:
        if args.command == "inventory":
            value, _ = build_inventory(
                root,
                args.fallback_report,
                args.fallback_repo,
                args.recovered_text_report,
            )
            write_new(root, args.output, value)
            result = {"sources": len(value["sources"]), "manifest": str(args.output)}
        elif args.command == "verify":
            result = verify_review_manifest(
                root, args.manifest, include_findings=args.include_findings
            )
        elif args.command == "gate":
            result = require_review_release(root, args.manifest)
        elif args.command == "seal":
            path, value, _ = read_manifest(root, args.manifest)
            output = private_path(root, args.output)
            if path.parent != output.parent:
                raise ValueError(
                    "the sealed manifest must stay next to the open manifest and reviews"
                )
            batches = review_batches(root, path)
            observation_batches = review_batches(root, path, "retrieval")
            sources = {
                (row["platform"], row["video_id"]): row for row in value["sources"]
            }
            reviews = validated_reviews(sources, batches)
            planned = {
                key: expected_queries(row, sources[key]["segment_count"], str(key))
                for key, row in reviews.items()
            }
            retrieval_observations(root, sources, planned, observation_batches)
            if "sealed_batches" in value:
                raise ValueError(
                    "seal the open inventory, not an already sealed manifest"
                )
            value["sealed_batches"] = {
                name: batch[0]
                for name, batch in (batches | observation_batches).items()
            }
            if args.retrieval_snapshot_sha256:
                if not sha256_value(args.retrieval_snapshot_sha256):
                    raise ValueError("retrieval snapshot requires a SHA-256")
                value["retrieval_snapshot_sha256"] = args.retrieval_snapshot_sha256
            write_new(root, output, value)
            result = {"sealed_batches": len(batches), "manifest": str(output)}
        else:
            if args.start < 1 or not 1 <= args.limit <= 200:
                raise ValueError("read requires a 1-based start and a limit of 1–200")
            identifier = native_id(args.platform, args.video_id)
            row, segments = read_one(root, args.manifest, args.platform, identifier)
            if args.start > len(segments):
                raise ValueError("start exceeds the segment count")
            page = list(
                enumerate(
                    segments[args.start - 1 : args.start - 1 + args.limit], args.start
                )
            )
            result = {
                **row,
                "columns": ["segment", "start_seconds", "end_seconds", "text"],
                "segments": [
                    [
                        i,
                        seconds(entry.get("start")),
                        seconds(entry.get("end")),
                        entry["text"],
                    ]
                    for i, entry in page
                ],
                "next_start": page[-1][0] + 1 if page[-1][0] < len(segments) else None,
            }
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
