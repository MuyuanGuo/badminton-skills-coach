#!/usr/bin/env python3
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path


def decode_chunk_ngram_postings(encoded):
    if not isinstance(encoded, str):
        return encoded
    if not encoded:
        return ()
    return tuple(int(index) for index in encoded.split(","))


def video_transcript_segments(video):
    segments = video.get("transcript_segments")
    if segments is not None:
        return segments
    encoded = video.get("transcript_segments_json")
    if not encoded:
        return []
    return json.loads(encoded)


SKILL_ROOT = Path(__file__).resolve().parents[1]
MINIMUM_PYTHON = (3, 10)
LATEST_RELEASE_URL = (
    "https://api.github.com/repos/MuyuanGuo/badminton-skills-coach/releases/latest"
)
REQUIRED_SKILL_FILES = [
    "SKILL.md",
    "scripts/audit_answer.py",
    "scripts/answer_candidate_selection.py",
    "scripts/answer_constraints.py",
    "scripts/answer_continuation.py",
    "scripts/answer_packet.py",
    "scripts/answer_retrieval_plan.py",
    "scripts/answer_scope.py",
    "scripts/answer_selection_policy.py",
    "scripts/diagnostic_contract.py",
    "scripts/feedback_ranking.py",
    "scripts/prepare_answer_context.py",
    "scripts/query_planning.py",
    "scripts/render_answer.py",
    "scripts/retrieval_projection.py",
    "scripts/retrieval_ranking.py",
    "scripts/runtime_store.py",
    "scripts/search_knowledge.py",
    "scripts/token_budget.py",
    "scripts/transcript_evidence_review.py",
    "scripts/navigate_topics.py",
    "scripts/feedback.py",
    "references/runtime-store.sqlite3",
    "references/retrieval-rules.json",
    "references/answer-modality-rules.json",
    "references/answer-selection-rules.json",
    "references/answer-audit-rules.json",
    "references/answer-workflow.md",
    "references/continuation.md",
    "references/diagnosis.md",
    "references/build-manifest.json",
    "references/practice-plan-rules.json",
    "references/practice.md",
    "references/feedback-rules.json",
    "references/feedback-signals.json",
    "references/topic-map.json",
    "references/transcript-evidence-review.json",
]
DEPENDENCY_CHECK_TIMEOUT_SECONDS = 30
MODEL_CHECK_TIMEOUT_SECONDS = 60
JSON_SKILL_FILES = [
    path for path in REQUIRED_SKILL_FILES if path.endswith(".json")
]


def run_diagnostic_command(command, *, timeout, **kwargs):
    try:
        return subprocess.run(command, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            command,
            124,
            stdout="",
            stderr=f"diagnostic timed out after {timeout} seconds",
        )


def check(name, ok, detail, remediation=None, required=True):
    return {
        "name": name,
        "status": "pass" if ok else "fail" if required else "warn",
        "required": required,
        "detail": detail,
        "remediation": None if ok else remediation,
    }


def nearest_existing_parent(path):
    candidate = Path(path).expanduser()
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def validate_chunk_index(knowledge, retrieval):
    chunk_index = retrieval.get("chunk_index")
    if not chunk_index:
        return []
    errors = []
    records = retrieval.get("videos") or []
    chunks = chunk_index.get("chunks") or []
    config = chunk_index.get("config") or {}
    source_allowlist = set(
        config.get("cluster_source_allowlist")
        or config.get("source_allowlist")
        or ["bilibili_video"]
    )
    knowledge_by_id = {
        str(video.get("video_id")): video
        for video in knowledge.get("videos", [])
    }
    ranges_by_video = {}
    chunk_ids = []
    for chunk_position, chunk in enumerate(chunks):
        video_index = chunk.get("video_index")
        if not isinstance(video_index, int) or not 0 <= video_index < len(records):
            errors.append(f"chunk[{chunk_position}].video_index")
            continue
        video_id = str(records[video_index].get("video_id"))
        video = knowledge_by_id.get(video_id)
        if video is None:
            errors.append(f"chunk[{chunk_position}].missing_video")
            continue
        if video.get("source_type") not in source_allowlist:
            errors.append(f"chunk[{chunk_position}].source_type")
        segments = video_transcript_segments(video or {})
        start = chunk.get("start_segment")
        end = chunk.get("end_segment")
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or not 0 <= start < end <= len(segments)
        ):
            errors.append(f"chunk[{chunk_position}].segment_range")
            continue
        raw_text = "".join(
            str(item.get("text") or "") for item in segments[start:end]
        )
        if hashlib.sha256(raw_text.encode("utf-8")).hexdigest() != chunk.get(
            "text_sha256"
        ):
            errors.append(f"chunk[{chunk_position}].text_sha256")
        start_ms = chunk.get("start_ms")
        end_ms = chunk.get("end_ms")
        if (
            not isinstance(start_ms, int)
            or not isinstance(end_ms, int)
            or start_ms < 0
            or end_ms < start_ms
        ):
            errors.append(f"chunk[{chunk_position}].time_range")
        else:
            try:
                expected_start_ms = max(
                    0,
                    round(
                        float(segments[start].get("start") or 0.0) * 1000
                    ),
                )
                expected_end_ms = max(
                    expected_start_ms,
                    round(
                        float(
                            segments[end - 1].get("end")
                            or segments[end - 1].get("start")
                            or 0.0
                        )
                        * 1000
                    ),
                )
            except (TypeError, ValueError):
                expected_start_ms = expected_end_ms = None
            if expected_start_ms is None or (
                start_ms != expected_start_ms
                or end_ms != expected_end_ms
            ):
                errors.append(f"chunk[{chunk_position}].time_alignment")
        if not chunk.get("cluster_id"):
            errors.append(f"chunk[{chunk_position}].cluster_id")
        chunk_ids.append(chunk.get("chunk_id"))
        ranges_by_video.setdefault(video_id, []).append((start, end))

    if len(chunk_ids) != len(set(chunk_ids)) or any(
        not isinstance(chunk_id, str) or not chunk_id
        for chunk_id in chunk_ids
    ):
        errors.append("chunk_ids")

    expected_indexed_video_ids = {
        str(record.get("video_id"))
        for record in records
        if record.get("source_type") in source_allowlist
        and video_transcript_segments(
            knowledge_by_id.get(str(record.get("video_id"))) or {}
        )
    }
    for video_id in sorted(expected_indexed_video_ids):
        segments = video_transcript_segments(
            knowledge_by_id.get(video_id) or {}
        )
        if not segments:
            continue
        ranges = sorted(ranges_by_video.get(video_id, []))
        if (
            not ranges
            or ranges[0][0] != 0
            or ranges[-1][1] != len(segments)
            or any(
                left[1] != right[0]
                for left, right in zip(ranges, ranges[1:])
            )
        ):
            errors.append(f"chunk_coverage:{video_id}")

    def validate_postings(name, postings):
        for key, indexes in postings.items():
            if (
                indexes != sorted(set(indexes))
                or any(
                    not isinstance(index, int)
                    or not 0 <= index < len(chunks)
                    for index in indexes
                )
            ):
                errors.append(f"{name}:{key}")

    validate_postings(
        "chunk_term_postings", chunk_index.get("term_postings") or {}
    )
    expected_term_postings = {}
    for index, chunk in enumerate(chunks):
        for term in (chunk.get("field_term_frequencies") or {}):
            expected_term_postings.setdefault(term, []).append(index)
    if (chunk_index.get("term_postings") or {}) != expected_term_postings:
        errors.append("chunk_term_postings_content")
    vocabulary = chunk_index.get("ngram_vocabulary") or []
    ngram_postings = chunk_index.get("ngram_postings") or []
    if vocabulary != sorted(set(vocabulary)) or len(vocabulary) != len(
        ngram_postings
    ):
        errors.append("chunk_ngram_vocabulary")
    else:
        validate_postings(
            "chunk_ngram_postings",
            {
                gram: list(decode_chunk_ngram_postings(indexes))
                for gram, indexes in zip(vocabulary, ngram_postings)
            },
        )
    cluster_ids = {chunk.get("cluster_id") for chunk in chunks}
    if chunk_index.get("chunk_count") != len(chunks):
        errors.append("chunk_count")
    if chunk_index.get("cluster_count") != len(cluster_ids):
        errors.append("chunk_cluster_count")
    expected_average_length = round(
        sum(
            int(chunk.get("normalized_length") or 0)
            for chunk in chunks
        )
        / max(1, len(chunks)),
        4,
    )
    if chunk_index.get("average_chunk_length") != expected_average_length:
        errors.append("chunk_average_length")
    term_postings = chunk_index.get("term_postings") or {}
    term_cluster_df = (
        chunk_index.get("term_cluster_document_frequency") or {}
    )
    if set(term_postings) != set(term_cluster_df):
        errors.append("chunk_term_cluster_df_keys")
    for term, postings in term_postings.items():
        cluster_df = term_cluster_df.get(term)
        expected = len({chunks[index]["cluster_id"] for index in postings})
        if cluster_df != expected or cluster_df > len(postings):
            errors.append(f"chunk_term_cluster_df:{term}")

    stable_chunk_indexes = [
        index
        for index, chunk in enumerate(chunks)
        if records[chunk["video_index"]].get(
            "retrieval_cohort", "stable_baseline"
        )
        == "stable_baseline"
    ]
    for index, chunk in enumerate(chunks):
        stable = index in stable_chunk_indexes
        if stable != bool(chunk.get("stable_cluster_id")):
            errors.append(f"chunk[{index}].stable_cluster_id")
    stable_cluster_ids = {
        chunks[index]["stable_cluster_id"]
        for index in stable_chunk_indexes
    }
    if chunk_index.get("stable_cluster_count") != len(stable_cluster_ids):
        errors.append("chunk_stable_cluster_count")
    expected_stable_average = round(
        sum(
            int(chunks[index].get("normalized_length") or 0)
            for index in stable_chunk_indexes
        )
        / max(1, len(stable_chunk_indexes)),
        4,
    )
    if (
        chunk_index.get("stable_average_chunk_length")
        != expected_stable_average
    ):
        errors.append("chunk_stable_average_length")
    expected_stable_term_df = {}
    for term, postings in term_postings.items():
        stable_clusters = {
            chunks[index]["stable_cluster_id"]
            for index in postings
            if index in stable_chunk_indexes
        }
        if stable_clusters:
            expected_stable_term_df[term] = len(stable_clusters)
    if (
        chunk_index.get("stable_term_cluster_document_frequency") or {}
    ) != expected_stable_term_df:
        errors.append("chunk_stable_term_cluster_df")
    return sorted(set(errors))


def validate_retrieval_cohorts(retrieval):
    records = retrieval.get("videos") or []
    errors = []
    allowed = {"stable_baseline", "automatic_expansion"}
    invalid = [
        str(record.get("video_id"))
        for record in records
        if record.get("retrieval_cohort", "stable_baseline") not in allowed
    ]
    if invalid:
        errors.append("invalid_cohort:" + ",".join(invalid[:8]))
    stable_records = [
        record
        for record in records
        if record.get("retrieval_cohort", "stable_baseline")
        == "stable_baseline"
    ]
    if retrieval.get("stable_indexable_video_count") != len(stable_records):
        errors.append("stable_indexable_video_count")
    expected_term_df = {}
    for record in stable_records:
        for term in record.get("lexicon_terms", []):
            expected_term_df[term] = expected_term_df.get(term, 0) + 1
    if retrieval.get("stable_term_document_frequency") != dict(
        sorted(expected_term_df.items())
    ):
        errors.append("stable_term_document_frequency")

    fields = ("title", "teaching_note", "transcript")
    expected_counts = {
        field: sum(
            int(record.get("field_lengths", {}).get(field) or 0) > 0
            for record in stable_records
        )
        for field in fields
    }
    if retrieval.get("stable_field_document_counts") != expected_counts:
        errors.append("stable_field_document_counts")
    expected_df = {}
    for field in fields:
        frequencies = {}
        for record in stable_records:
            for term in (
                record.get("field_term_frequencies", {})
                .get(field, {})
            ):
                frequencies[term] = frequencies.get(term, 0) + 1
        expected_df[field] = dict(sorted(frequencies.items()))
    if (
        retrieval.get("stable_field_term_document_frequency")
        != expected_df
    ):
        errors.append("stable_field_term_document_frequency")
    expected_average = {
        field: round(
            sum(
                int(record.get("field_lengths", {}).get(field) or 0)
                for record in stable_records
            )
            / max(1, len(stable_records)),
            4,
        )
        for field in fields
    }
    if retrieval.get("stable_average_field_lengths") != expected_average:
        errors.append("stable_average_field_lengths")
    return errors


def skill_checks(skill_root=SKILL_ROOT, run_smoke=True):
    skill_root = Path(skill_root).resolve()
    checks = [
        check(
            "python_version",
            sys.version_info >= MINIMUM_PYTHON,
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "Install Python 3.10 or newer.",
        )
    ]
    missing = [path for path in REQUIRED_SKILL_FILES if not (skill_root / path).is_file()]
    checks.append(
        check(
            "skill_files",
            not missing,
            "all required files present" if not missing else "missing: " + ", ".join(missing),
            "Reinstall the Skill from a complete release archive.",
        )
    )

    payloads = {}
    json_errors = []
    for relative in JSON_SKILL_FILES:
        path = skill_root / relative
        if not path.is_file():
            continue
        try:
            payloads[relative] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            json_errors.append(f"{relative}: {error}")
    checks.append(
        check(
            "skill_json",
            not json_errors and len(payloads) == len(JSON_SKILL_FILES),
            "all bundled JSON parsed" if not json_errors else "; ".join(json_errors),
            "Reinstall the Skill; one or more bundled resources are corrupt.",
        )
    )

    runtime_path = skill_root / "references" / "runtime-store.sqlite3"
    runtime_errors = []
    runtime_detail = "runtime store unavailable"
    try:
        uri = f"file:{runtime_path.resolve().as_posix()}?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        try:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                runtime_errors.append("quick_check")
            if connection.execute("PRAGMA application_id").fetchone()[0] != 0x4C484243:
                runtime_errors.append("application_id")
            if connection.execute("PRAGMA user_version").fetchone()[0] != 2:
                runtime_errors.append("schema_version")
            metadata = {
                key: json.loads(value)
                for key, value in connection.execute(
                    "SELECT key, value FROM store_metadata"
                )
            }
            table_counts = {
                table: int(
                    connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in (
                    "knowledge_videos",
                    "transcript_payloads",
                    "retrieval_videos",
                    "chunks",
                )
            }
            expected_counts = {
                "knowledge_videos": metadata.get("knowledge_video_count"),
                "transcript_payloads": metadata.get(
                    "transcript_payload_count"
                ),
                "retrieval_videos": metadata.get("retrieval_video_count"),
                "chunks": metadata.get("chunk_count"),
            }
            if table_counts != expected_counts or any(
                not count for count in table_counts.values()
            ):
                runtime_errors.append("table_counts")
            knowledge_ids = {
                row[0]
                for row in connection.execute("SELECT video_id FROM knowledge_videos")
            }
            retrieval_ids = {
                row[0]
                for row in connection.execute("SELECT video_id FROM retrieval_videos")
            }
            if not retrieval_ids.issubset(knowledge_ids):
                runtime_errors.append("video_alignment")
            runtime_detail = (
                f"videos={table_counts['knowledge_videos']}, "
                f"transcripts={table_counts['transcript_payloads']}, "
                f"chunks={table_counts['chunks']}, schema=2"
            )
        finally:
            connection.close()
    except (OSError, sqlite3.DatabaseError, TypeError, ValueError) as error:
        runtime_errors.append(type(error).__name__)
        runtime_detail = str(error)
    checks.append(
        check(
            "runtime_store",
            not runtime_errors,
            runtime_detail if not runtime_errors else "; ".join(runtime_errors),
            "Reinstall a release with an intact immutable runtime store.",
        )
    )

    manifest = payloads.get("references/build-manifest.json", {})
    artifact_errors = []
    for artifact in manifest.get("skill_artifacts", []):
        path = skill_root / artifact.get("path", "")
        if not path.is_file():
            artifact_errors.append(f"missing:{artifact.get('path')}")
            continue
        content = path.read_bytes()
        if len(content) != artifact.get("bytes"):
            artifact_errors.append(f"size:{artifact.get('path')}")
        if hashlib.sha256(content).hexdigest() != artifact.get("sha256"):
            artifact_errors.append(f"sha256:{artifact.get('path')}")
    manifest_without_id = dict(manifest)
    expected_build_id = manifest_without_id.pop("build_id", None)
    canonical_manifest = (
        json.dumps(
            manifest_without_id,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    actual_build_id = hashlib.sha256(canonical_manifest).hexdigest()
    manifest_ok = bool(manifest) and not artifact_errors and (
        expected_build_id == actual_build_id
    )
    checks.append(
        check(
            "build_manifest",
            manifest_ok,
            f"build_id={expected_build_id}, artifacts={len(manifest.get('skill_artifacts', []))}"
            if manifest_ok
            else "; ".join(artifact_errors)
            or "manifest build_id mismatch",
            "Reinstall a complete release or rebuild its deterministic manifest.",
        )
    )

    feedback_dir = Path(
        os.environ.get(
            "LIUHUI_FEEDBACK_DIR",
            Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
            / "feedback"
            / "liuhui-badminton-coach",
        )
    ).expanduser()
    writable_parent = nearest_existing_parent(feedback_dir)
    checks.append(
        check(
            "feedback_directory",
            os.access(writable_parent, os.W_OK),
            f"future local feedback path: {feedback_dir}",
            "Set LIUHUI_FEEDBACK_DIR to a writable private directory.",
            required=False,
        )
    )

    if run_smoke and not missing and not json_errors:
        completed = run_diagnostic_command(
            [
                sys.executable,
                str(skill_root / "scripts" / "search_knowledge.py"),
                "网前框架",
                "--plan-only",
                "--no-local-personalization",
            ],
            cwd=skill_root,
            text=True,
            capture_output=True,
            check=False,
            timeout=DEPENDENCY_CHECK_TIMEOUT_SECONDS,
        )
        smoke_ok = completed.returncode == 0
        if smoke_ok:
            try:
                smoke_ok = json.loads(completed.stdout).get("query") == "网前框架"
            except json.JSONDecodeError:
                smoke_ok = False
        checks.append(
            check(
                "search_smoke_test",
                smoke_ok,
                "plan-only retrieval succeeded" if smoke_ok else (completed.stderr or completed.stdout)[-600:],
                "Run search_knowledge.py directly to inspect the reported error.",
            )
        )
        context_completed = run_diagnostic_command(
            [
                sys.executable,
                str(skill_root / "scripts" / "prepare_answer_context.py"),
                "网前框架怎么做才不会身体僵硬",
                "--max-videos",
                "2",
                "--no-local-personalization",
            ],
            cwd=skill_root,
            text=True,
            capture_output=True,
            check=False,
            timeout=DEPENDENCY_CHECK_TIMEOUT_SECONDS,
        )
        context_ok = context_completed.returncode == 0
        if context_ok:
            try:
                context_payload = json.loads(context_completed.stdout)
                context_ok = bool(context_payload.get("selected_videos")) and all(
                    item.get("label", "").startswith("V")
                    for item in context_payload["selected_videos"]
                )
            except json.JSONDecodeError:
                context_ok = False
        checks.append(
            check(
                "answer_context_smoke_test",
                context_ok,
                "answer context and evidence lookup succeeded"
                if context_ok
                else (context_completed.stderr or context_completed.stdout)[-600:],
                "Run prepare_answer_context.py directly to inspect the reported error.",
            )
        )
    return checks


def command_check(command, required=True):
    path = shutil.which(command)
    return check(
        f"command_{command}",
        bool(path),
        path or "not found",
        f"Install `{command}` and make it available on PATH.",
        required=required,
    )


def resolve_transcription_python(repo_root, override=None):
    if override:
        candidate = Path(override).expanduser()
        return candidate.absolute() if candidate.is_file() else None
    if os.environ.get("LIUHUI_TRANSCRIPTION_PYTHON"):
        candidate = Path(os.environ["LIUHUI_TRANSCRIPTION_PYTHON"]).expanduser()
        return candidate.absolute() if candidate.is_file() else None
    repo_root = Path(repo_root)
    candidates = [
        repo_root / ".venv" / "bin" / "python",
        repo_root / ".venv" / "Scripts" / "python.exe",
    ]
    candidates.append(Path(sys.executable))
    # Preserve a virtualenv launcher path; resolving its symlink bypasses venv site-packages.
    return next((path.absolute() for path in candidates if path.is_file()), None)


def transcription_checks(repo_root, override=None, include_curl=True):
    repo_root = Path(repo_root).resolve()
    python_path = resolve_transcription_python(repo_root, override)
    checks = [command_check("curl")] if include_curl else []
    checks.append(
        check(
            "transcription_python",
            python_path is not None,
            str(python_path) if python_path else "not found",
            "Create .venv and install the pinned requirements-transcription.txt, or set LIUHUI_TRANSCRIPTION_PYTHON.",
        )
    )
    faster_whisper_ok = False
    if python_path:
        dependency_results = {}
        for check_name, module_name in [
            ("faster_whisper", "faster_whisper"),
            ("pyyaml", "yaml"),
            ("yt_dlp", "yt_dlp"),
        ]:
            completed = run_diagnostic_command(
                [
                    str(python_path),
                    "-c",
                    (
                        f"import {module_name} as dependency; "
                        "print(getattr(dependency, '__version__', 'installed'))"
                    ),
                ],
                text=True,
                capture_output=True,
                check=False,
                timeout=DEPENDENCY_CHECK_TIMEOUT_SECONDS,
            )
            dependency_results[check_name] = completed.returncode == 0
            checks.append(
                check(
                    check_name,
                    completed.returncode == 0,
                    completed.stdout.strip() or completed.stderr.strip()[-600:],
                    f"{python_path} -m pip install --require-hashes -r {repo_root / 'requirements-transcription.txt'}",
                )
            )
        faster_whisper_ok = dependency_results["faster_whisper"]
        browser_completed = run_diagnostic_command(
            [
                str(python_path),
                "scripts/download_douyin_browser_batch.py",
                "batch-doctor",
                "--preflight-only",
            ],
            cwd=repo_root,
            text=True,
            capture_output=True,
            check=False,
            timeout=DEPENDENCY_CHECK_TIMEOUT_SECONDS,
        )
        checks.append(
            check(
                "douyin_browser_download",
                browser_completed.returncode == 0,
                browser_completed.stdout.strip()
                or browser_completed.stderr.strip()[-600:],
                (
                    "Install requirements-transcription.txt and Node.js 22+, "
                    "then install Chrome/Edge or set LIUHUI_CHROME."
                ),
            )
        )
    if python_path and faster_whisper_ok:
        model_completed = run_diagnostic_command(
            [
                str(python_path),
                "-c",
                (
                    "import json, pathlib, sys; from faster_whisper import WhisperModel; "
                    "config=json.loads(pathlib.Path(sys.argv[1]).read_text()); "
                    "spec=config['models']['small']; "
                    "WhisperModel(spec['repository'], revision=spec['revision'], "
                    "device='cpu', compute_type='int8', local_files_only=True); "
                    "print('model ready')"
                ),
                str(repo_root / "config" / "transcription_models.json"),
            ],
            text=True,
            capture_output=True,
            check=False,
            timeout=MODEL_CHECK_TIMEOUT_SECONDS,
        )
        checks.append(
            check(
                "faster_whisper_model",
                model_completed.returncode == 0,
                model_completed.stdout.strip()
                or model_completed.stderr.strip()[-600:],
                (
                    "Run scripts/batch_transcribe_directory.py once after installing "
                    "the hash-locked requirements; it warms the pinned revision."
                ),
            )
        )
    free_gb = shutil.disk_usage(repo_root).free / (1024**3)
    checks.append(
        check(
            "free_disk_space",
            free_gb >= 8,
            f"{free_gb:.1f} GiB available",
            "Free at least 8 GiB before downloading and transcribing a batch.",
        )
    )
    return checks


def maintainer_checks(repo_root, transcription=False, override=None):
    repo_root = Path(repo_root).resolve()
    required_paths = [
        "README.md",
        "config",
        "data/knowledge/douyin_knowledge_base.json",
        "scripts/validate_project.py",
        "requirements-transcription.txt",
        "config/transcription_models.json",
    ]
    missing = [path for path in required_paths if not (repo_root / path).exists()]
    checks = [
        check(
            "repository_files",
            not missing,
            "repository layout present" if not missing else "missing: " + ", ".join(missing),
            "Run this command from a complete repository checkout or pass --repo-root.",
        ),
        command_check("git"),
        command_check("curl"),
        command_check("node"),
        command_check("unzip", required=False),
    ]
    if transcription:
        checks.extend(
            transcription_checks(repo_root, override, include_curl=False)
        )
    return checks


def installed_version_metadata(skill_root=SKILL_ROOT):
    skill_root = Path(skill_root)
    feedback = json.loads(
        (skill_root / "references" / "feedback-rules.json").read_text(
            encoding="utf-8"
        )
    )
    manifest = json.loads(
        (skill_root / "references" / "build-manifest.json").read_text(
            encoding="utf-8"
        )
    )
    return {
        "installed_version": feedback.get("skill_version"),
        "stable_version_at_build": feedback.get("stable_version"),
        "channel": feedback.get("channel"),
        "build_id": manifest.get("build_id"),
    }


def latest_release_check(installed_version, timeout=10):
    request = urllib.request.Request(
        LATEST_RELEASE_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "BadmintonSkillsCoachDoctor/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            latest = json.loads(response.read().decode("utf-8"))["tag_name"].removeprefix(
                "v"
            )
    except (
        OSError,
        KeyError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        urllib.error.URLError,
    ) as error:
        return check(
            "latest_release",
            False,
            f"could not query latest release: {error}",
            "Check the Releases page when network access is available.",
            required=False,
        )
    current = latest == installed_version
    return check(
        "latest_release",
        current,
        (
            f"installed={installed_version}, latest={latest}"
            if current
            else f"update available: installed={installed_version}, latest={latest}"
        ),
        "Install the latest signed release archive and rerun doctor.py.",
        required=False,
    )


def summarize(profile, checks, skill_root=SKILL_ROOT):
    failures = [item for item in checks if item["status"] == "fail"]
    warnings = [item for item in checks if item["status"] == "warn"]
    try:
        version = installed_version_metadata(skill_root)
    except (OSError, KeyError, json.JSONDecodeError):
        version = {
            "installed_version": None,
            "stable_version_at_build": None,
            "channel": None,
            "build_id": None,
        }
    return {
        "profile": profile,
        "ok": not failures,
        "api_key_required": False,
        "version": version,
        "checks": checks,
        "summary": {
            "passed": sum(item["status"] == "pass" for item in checks),
            "warnings": len(warnings),
            "failed": len(failures),
        },
    }


def main(default_profile="skill"):
    parser = argparse.ArgumentParser(
        description="Diagnose the Liu Hui badminton Skill and maintainer runtime."
    )
    parser.add_argument(
        "--profile",
        choices=["skill", "maintainer", "transcription", "all"],
        default=default_profile,
    )
    parser.add_argument("--skill-root", type=Path, default=SKILL_ROOT)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument("--transcription-python", type=Path)
    parser.add_argument("--no-smoke", action="store_true")
    parser.add_argument(
        "--check-update",
        action="store_true",
        help="Compare the installed version with the latest GitHub release.",
    )
    args = parser.parse_args()

    repo_root = (args.repo_root or args.skill_root.resolve().parents[1]).resolve()
    checks = (
        []
        if args.profile == "transcription"
        else skill_checks(args.skill_root, run_smoke=not args.no_smoke)
    )
    if args.profile in {"maintainer", "all"}:
        checks.extend(
            maintainer_checks(
                repo_root,
                transcription=args.profile == "all",
                override=args.transcription_python,
            )
        )
    elif args.profile == "transcription":
        checks.extend(transcription_checks(repo_root, args.transcription_python))
    if args.check_update:
        installed = installed_version_metadata(args.skill_root)["installed_version"]
        checks.append(latest_release_check(installed))
    result = summarize(args.profile, checks, args.skill_root)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
