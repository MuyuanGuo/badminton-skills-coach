"""Rebuild post-baseline Bilibili records without recreating historical ASR."""

import hashlib
import json
import re
import subprocess
from collections import Counter

from bilibili_catalog_validation import rows_by_bvid
from bilibili_pipeline import may_enter_knowledge_base
from bilibili_storage import (
    bilibili_transcript_roots,
    index_exact_transcript_candidates,
)
from build_bilibili_knowledge import (
    build_queue_records,
    build_shingle_index,
    knowledge_payload,
    load_valid_queue_transcript,
    reconcile_updated_at,
    transcript_integrity,
    validate_queue_classification_policy,
)
from migrate_bilibili_evidence_admission import migrate_record
from project_artifacts import atomic_write_text


BASELINE_COMMIT = "6a7b8be84a6c44f2b107d1f69c11f3fba59045fa"
BASELINE_MANIFEST_SHA256 = (
    "5b82546c4b1d2bf674864d2ab1d8fbb5ce98259848fd4d5abc0ecb12ec51fdc3"
)
BASELINE_RECORD_COUNT = 602
BASELINE_MANIFEST = "data/knowledge/build_manifest.json"
KNOWLEDGE = "data/knowledge/bilibili_knowledge_base.json"
QUEUE = "data/processing/bilibili_queue.json"
LEDGER = "data/bilibili_classification_ledger.json"
QUALITY_RULES = "config/knowledge_quality_rules.json"
CLASSIFICATION_RULES = "config/bilibili_classification_rules.json"
SHA256 = re.compile(r"[0-9a-f]{64}")


def _read_json(root, path):
    return json.loads((root / path).read_bytes())


def _pinned_json(root, path, expected_hash):
    try:
        contents = subprocess.check_output(
            ["git", "show", f"{BASELINE_COMMIT}:{path}"],
            cwd=root,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(f"Pinned Bilibili baseline unavailable for {path}") from error
    if hashlib.sha256(contents).hexdigest() != expected_hash:
        raise ValueError(f"Pinned Bilibili baseline hash mismatch for {path}")
    return json.loads(contents)


def load_baseline(root):
    manifest = _pinned_json(root, BASELINE_MANIFEST, BASELINE_MANIFEST_SHA256)
    source_hashes = manifest["corpus"]["source_hashes"]
    rules_hashes = {row["path"]: row["sha256"] for row in manifest["rules"]}
    for path in (QUALITY_RULES, CLASSIFICATION_RULES):
        if hashlib.sha256((root / path).read_bytes()).hexdigest() != rules_hashes[path]:
            raise ValueError(f"Bilibili baseline is incompatible with changed {path}")
    return (
        manifest,
        _pinned_json(root, KNOWLEDGE, source_hashes[KNOWLEDGE]),
        _pinned_json(root, QUEUE, source_hashes[QUEUE]),
        _pinned_json(root, LEDGER, source_hashes[LEDGER]),
    )


def _index(rows, field, label):
    indexed = {}
    for row in rows:
        key = row.get(field)
        if not isinstance(key, str) or not key or key in indexed:
            raise ValueError(f"Invalid or duplicate Bilibili ID in {label}: {key}")
        indexed[key] = row
    return indexed


def _ledger_evidence(row):
    # Reobserving a profile card only advances last_seen_at.
    return {key: value for key, value in row.items() if key != "last_seen_at"}


def _verify_historical_native_transcripts(
    historical, queue, transcripts, reviewed, rules
):
    for bvid in sorted(historical.keys() & reviewed.keys()):
        integrity = historical[bvid]["quality"]["transcript"]["integrity"]
        for candidate in transcripts.get(bvid, []):
            try:
                raw = load_valid_queue_transcript(
                    queue[bvid], candidate, reviewed_sha256=reviewed[bvid]
                )
            except OSError:
                continue
            if (
                transcript_integrity(raw, rules)["transcript_sha256"]
                != integrity["transcript_sha256"]
            ):
                raise ValueError(
                    f"Reviewed historical Bilibili transcript changed: {bvid}; "
                    "rebuild with verified raw transcripts"
                )
            break
        else:
            raise ValueError(
                f"Reviewed historical Bilibili transcript unavailable: {bvid}"
            )


def build_incremental_knowledge(
    *,
    baseline,
    queue,
    ledger,
    existing,
    transcripts,
    rules,
    douyin,
    review_fingerprint,
    reviewed_transcripts,
    local_candidate=False,
):
    if not SHA256.fullmatch(review_fingerprint or ""):
        raise ValueError(
            "Bilibili incremental build requires a verified transcript review"
        )
    manifest, historical_knowledge, historical_queue, historical_ledger = baseline
    historical = _index(historical_knowledge["videos"], "source_video_id", "baseline")
    old_queue = _index(historical_queue["items"], "video_id", "baseline queue")
    old_ledger = rows_by_bvid(historical_ledger["videos"], "baseline ledger")
    old_required = {
        bvid
        for bvid, row in old_ledger.items()
        if row["decision"] == "required_transcription_policy"
    }
    if len(historical) != BASELINE_RECORD_COUNT or not (
        historical.keys() == old_queue.keys() == old_required
    ):
        raise ValueError(
            "Pinned Bilibili baseline does not cover the exact historical set"
        )

    current_knowledge = _index(
        existing["videos"], "source_video_id", "existing knowledge"
    )
    current_queue = _index(queue["items"], "video_id", "queue")
    current_ledger = rows_by_bvid(ledger["videos"], "classification ledger")
    validate_queue_classification_policy(queue, ledger)
    for bvid, historical_row in historical.items():
        live_ledger = _ledger_evidence(current_ledger.get(bvid, {}))
        if (
            current_knowledge.get(bvid) != historical_row
            or current_queue.get(bvid) != old_queue[bvid]
            or live_ledger != _ledger_evidence(old_ledger[bvid])
        ):
            raise ValueError(
                f"Historical Bilibili record {bvid} changed; "
                "rebuild with verified raw transcripts"
            )

    current_required = {
        bvid
        for bvid, row in current_ledger.items()
        if row["decision"] == "required_transcription_policy"
    }
    counts = Counter(item.get("status") for item in current_queue.values())
    if (
        current_queue.keys() != current_required
        or counts != queue.get("counts")
        or set(counts) != {"transcribed"}
    ):
        raise ValueError(
            "Bilibili incremental release requires an exact, terminal queue"
        )

    _verify_historical_native_transcripts(
        historical, old_queue, transcripts, reviewed_transcripts, rules
    )
    delta_ids = sorted(current_required - old_required)
    for bvid in delta_ids:
        row, ledger_row = current_queue[bvid], current_ledger[bvid]
        origin_fields = (
            "origin_verification",
            "classification_rules_hash",
            "classification_rules_version",
        )
        origin_matches = all(
            row.get(field) == ledger_row.get(field) for field in origin_fields
        )
        if (
            row.get("evidence_id") != f"bilibili:{bvid}"
            or not origin_matches
            or not may_enter_knowledge_base(ledger_row)
        ):
            raise ValueError(
                f"Bilibili incremental review did not verify the source of {bvid}"
            )
        source_bytes = row.get("transcript_source_bytes")
        if (
            not SHA256.fullmatch(str(row.get("transcript_source_sha256") or ""))
            or type(source_bytes) is not int
            or source_bytes <= 0
        ):
            raise ValueError(
                f"Bilibili incremental transcript lacks a media fingerprint: {bvid}"
            )
        if not SHA256.fullmatch(reviewed_transcripts.get(bvid) or ""):
            raise ValueError(
                f"Bilibili incremental transcript was not reviewed as native ASR: {bvid}"
            )

    duplicate_index = build_shingle_index(
        [
            *historical.values(),
            *(
                row
                for row in douyin["videos"]
                if row.get("source_type") == "douyin_video"
            ),
        ]
    )
    records = build_queue_records(
        {"items": [current_queue[bvid] for bvid in delta_ids]},
        transcripts,
        rules,
        duplicate_index,
        reviewed_transcripts=reviewed_transcripts,
    )
    records = [migrate_record(record, rules) for record in records]
    payload = knowledge_payload(
        sorted(
            [*historical.values(), *records], key=lambda row: row["source_video_id"]
        ),
        queue,
        rules,
    )
    payload["bilibili_build"] = {
        "mode": "historical_baseline_incremental",
        "baseline_commit": BASELINE_COMMIT,
        "baseline_build_id": manifest["build_id"],
        "baseline_knowledge_sha256": manifest["corpus"]["source_hashes"][KNOWLEDGE],
        "historical_records_reused": BASELINE_RECORD_COUNT,
        "raw_verified_bvids": delta_ids,
        "review_fingerprint": review_fingerprint,
    }
    if local_candidate:
        payload["bilibili_build"]["local_candidate"] = True
    result, _changed = reconcile_updated_at(payload, existing)
    return result


def write_incremental_knowledge(
    root, *, douyin, review_fingerprint, reviewed_transcripts
):
    baseline = load_baseline(root)
    existing = _read_json(root, KNOWLEDGE)
    payload = build_incremental_knowledge(
        baseline=baseline,
        queue=_read_json(root, QUEUE),
        ledger=_read_json(root, LEDGER),
        existing=existing,
        transcripts=index_exact_transcript_candidates(bilibili_transcript_roots(root)),
        rules=_read_json(root, QUALITY_RULES),
        douyin=douyin,
        review_fingerprint=review_fingerprint,
        reviewed_transcripts=reviewed_transcripts,
    )
    data = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if (root / KNOWLEDGE).read_text(encoding="utf-8") != data:
        atomic_write_text(root / KNOWLEDGE, data)
