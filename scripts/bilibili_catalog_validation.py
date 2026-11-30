"""Validate the frozen Bilibili campaign and the current catalog independently."""

import json
from collections import Counter
from hashlib import sha256

from bilibili_pipeline import (
    BVID_PATTERN,
    classify_video,
    extract_bvid,
    may_enter_knowledge_base,
)
from build_bilibili_transcription_plan import ids_sha256, stable_payload_sha256
from check_bilibili_updates import (
    normalize_snapshot_shape,
    parse_iso_datetime,
    validate_snapshot,
)


# This fingerprint anchors historical archive metadata independently of live counts.
FROZEN_PLAN_ID = "7190ec14b484264cf5ed0997e05f1cccc908968cebb9334b27b54cc3a57a6366"
POLICY_REQUIRED = "required_transcription_policy"
POLICY_EXCLUDED = "excluded_transcription_policy"
REVIEW_DECISIONS = {"candidate_liuhui_teaching", "review_pending"}


def validate_archived_plan(plan, archive_path, source):
    plan_content = {key: value for key, value in plan.items() if key != "plan_id"}
    if (
        plan.get("plan_id") != FROZEN_PLAN_ID
        or stable_payload_sha256(plan_content) != FROZEN_PLAN_ID
    ):
        raise ValueError("Bilibili frozen transcription plan fingerprint changed")

    sets = {
        name: set(plan[f"{name}_bvids"])
        for name in ("required", "excluded", "baseline_completed", "pending")
    }
    required, excluded, completed, pending = sets.values()
    baseline_ids = required | excluded
    if (
        required & excluded
        or completed & pending
        or completed | pending != required
        or plan["counts"] != {
            "archive": len(baseline_ids),
            **{name: len(ids) for name, ids in sets.items()},
        }
        or plan["set_sha256"] != {name: ids_sha256(ids) for name, ids in sets.items()}
    ):
        raise ValueError("Bilibili frozen transcription plan sets are inconsistent")

    archive_bytes = archive_path.read_bytes()
    snapshot, _ = normalize_snapshot_shape(json.loads(archive_bytes))
    observed_at = parse_iso_datetime(snapshot.get("collected_at"))
    # Check archived evidence at its recorded capture time.
    if not validate_snapshot(snapshot, source, current_time=observed_at)["full_profile_archive"]:
        raise ValueError("Bilibili catalog validation requires a complete profile archive")
    snapshot_ids = {extract_bvid(row) for row in snapshot["videos"]}
    frozen_archive = plan["archive"]
    frozen_at = parse_iso_datetime(frozen_archive["generated_at"])
    if observed_at < frozen_at:
        raise ValueError("Bilibili full archive predates the frozen campaign")
    if observed_at == frozen_at:
        if (
            sha256(archive_bytes).hexdigest() != frozen_archive["sha256"]
            or snapshot_ids != baseline_ids
            or len(snapshot_ids) != frozen_archive["video_count"]
        ):
            raise ValueError("Bilibili frozen full archive differs from the transcription plan")
    return required, excluded, snapshot_ids


def rows_by_bvid(rows, label):
    indexed = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"Bilibili {label} has a non-object record")
        bvid = row.get("bvid")
        if not isinstance(bvid, str) or not BVID_PATTERN.fullmatch(bvid):
            raise ValueError(f"Bilibili {label} has an invalid BVID")
        if bvid in indexed:
            raise ValueError(f"Bilibili {label} repeats {bvid}")
        indexed[bvid] = row
    return indexed


def validate_current_catalog(index, ledger, review, *, rules, source, archived_plan):
    baseline_required, baseline_excluded, snapshot_ids = archived_plan
    profile_id = source["profile_id"]
    index_rows = rows_by_bvid(index["videos"], "video index")
    ledger_rows = rows_by_bvid(ledger["videos"], "classification ledger")
    if index.get("profile_id") != profile_id or index_rows.keys() != ledger_rows.keys():
        raise ValueError("Bilibili classification ledger does not exactly cover the video index")
    if not (baseline_required | baseline_excluded | snapshot_ids) <= ledger_rows.keys():
        raise ValueError("Bilibili catalog is missing records from a complete archive")
    counts = Counter(row.get("decision") for row in ledger_rows.values())
    if ledger.get("counts") != counts:
        raise ValueError("Bilibili classification ledger counts do not match its records")

    eligible = set()
    for bvid, row in ledger_rows.items():
        indexed = index_rows[bvid]
        if any(
            record.get("video_id") != f"bilibili:{bvid}"
            or record.get("url") != f"https://www.bilibili.com/video/{bvid}/"
            or record.get("uploader_profile_id") != profile_id
            or record.get("source_platform") != "bilibili"
            for record in (indexed, row)
        ) or indexed.get("missing_since") != row.get("missing_since"):
            raise ValueError(f"Bilibili catalog identity or availability differs for {bvid}")
        if bvid in snapshot_ids and row.get("missing_since"):
            raise ValueError(f"Bilibili latest full archive video is marked missing: {bvid}")

        classified = classify_video(indexed, rules)
        if any(
            row.get(field) != classified[field]
            for field in (
                "decision", "collection_policy", "transcription_required",
                "classification_rules_version", "classification_rules_hash",
            )
        ):
            raise ValueError(f"Bilibili ledger does not match the current source policy: {bvid}")
        decision = row["decision"]
        if (bvid in baseline_required and decision != POLICY_REQUIRED) or (
            bvid in baseline_excluded and decision != POLICY_EXCLUDED
        ):
            raise ValueError(f"Bilibili ledger changed a frozen archive policy: {bvid}")
        admitted = may_enter_knowledge_base(row)
        if row.get("knowledge_admission_eligible") is not admitted:
            raise ValueError(f"Bilibili ledger admission differs from verified evidence: {bvid}")
        if decision == POLICY_REQUIRED and not admitted:
            raise ValueError(f"Bilibili required video has no verified origin: {bvid}")
        if admitted:
            if decision != POLICY_REQUIRED:
                raise ValueError(f"Bilibili release admission requires a confirmed policy: {bvid}")
            eligible.add(bvid)

    review_ids = rows_by_bvid(review["items"], "origin review queue").keys()
    expected_review = {
        bvid for bvid, row in ledger_rows.items()
        if row["decision"] in REVIEW_DECISIONS
    }
    if review_ids != expected_review:
        raise ValueError("Bilibili origin review queue does not match unconfirmed videos")
    return eligible
