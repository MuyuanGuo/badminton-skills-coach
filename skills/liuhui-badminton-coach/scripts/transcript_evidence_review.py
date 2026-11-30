"""Apply source-bound passage exclusions to answer evidence."""

import hashlib
import json
import math
import re
from functools import lru_cache
from pathlib import Path


POLICY_PATH = Path(__file__).resolve().parents[1] / "references" / "transcript-evidence-review.json"
CAUTIONS = {
    "wording": "否定、错词或说话人自我纠正须与明确重述一起判断。",
    "visual": "文字无法确认指着画面描述的姿势、方向或位置。",
    "sequence": "动作先后或时机仍有歧义，须有明确重述支持。",
    "scope": "此段的对象、来球条件或示例范围须由清楚上下文支持。",
    "health": "本段不能作为伤病判断或安全保证。",
    "detail": "此段有转写或证据歧义，只使用含义明确且有上下文支持的部分。",
}


def evidence_fingerprint(segments, teaching_note):
    projection = {
        "segments": [[item["start"], item["end"], item["text"]] for item in segments],
        "notes": teaching_note["evidence"],
    }
    encoded = json.dumps(
        projection, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


@lru_cache(maxsize=1)
def load_review_policy():
    if not POLICY_PATH.is_file():
        return {}
    payload = json.loads(POLICY_PATH.read_bytes())
    if payload.get("schema_version") != 1 or not isinstance(payload.get("sources"), dict):
        raise ValueError("Invalid transcript evidence review policy")
    sources = payload["sources"]
    for video_id, review in sources.items():
        if (
            not isinstance(review, dict)
            or not re.fullmatch(r"[0-9]{19}|bilibili:BV[A-Za-z0-9]{10}", video_id)
            or not re.fullmatch(r"[0-9a-f]{64}", str(review.get("evidence_sha256", "")))
            or type(review.get("withhold_transcript", False)) is not bool
            or not isinstance(review.get("hold_ranges_seconds"), list)
        ):
            raise ValueError(f"Invalid transcript evidence review for {video_id}")
        if not isinstance(review.get("cautions", []), list):
            raise ValueError(f"Invalid transcript evidence cautions for {video_id}")
        ranges = list(review["hold_ranges_seconds"])
        for caution in review.get("cautions", []):
            if not isinstance(caution, dict) or caution.get("kind") not in CAUTIONS:
                raise ValueError(f"Invalid transcript evidence caution for {video_id}")
            ranges.append(caution.get("seconds"))
        for item in ranges:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not all(type(value) in (int, float) and math.isfinite(value) for value in item)
                or not 0 <= item[0] < item[1]
            ):
                raise ValueError(f"Invalid transcript evidence review range for {video_id}")
    return sources


def _timestamp_seconds(text):
    result = 0.0
    for unit in text.split(":"):
        result = 60 * result + float(unit)
    return result


def _intersects(start, end, ranges):
    return any(start < stop and begin < end for begin, stop in ranges)


def _note_range(item):
    timestamp = item.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        first, last = timestamp.split("-", 1)
        begin, end = _timestamp_seconds(first), _timestamp_seconds(last)
    except ValueError:
        return None
    return begin, max(end, begin + 1)


def filter_evidence(video_id, segments, teaching_note):
    """Return excluded segments, usable notes, and bound passage cautions."""

    policy = load_review_policy().get(video_id)
    if policy is None:
        return (), teaching_note, ()

    attached = evidence_fingerprint(segments, teaching_note) == policy["evidence_sha256"]
    holds = policy["hold_ranges_seconds"]
    withhold_transcript = policy.get("withhold_transcript", False) or (
        bool(holds) and not attached
    )
    cautions = policy.get("cautions", []) if attached else ()
    held_indexes = tuple(
        index for index, item in enumerate(segments)
        if withhold_transcript or _intersects(item["start"], item["end"], holds)
    )
    notes = []
    for item in teaching_note["evidence"]:
        if "visual_review_evidence" in item["roles"]:
            notes.append(item)
        elif not withhold_transcript and holds:
            bounds = _note_range(item)
            if bounds is not None and not _intersects(*bounds, holds):
                notes.append(item)
        elif not withhold_transcript:
            notes.append(item)
    return held_indexes, {**teaching_note, "evidence": notes}, cautions


def window_cautions(window, cautions):
    if not cautions:
        return []
    bounds = _note_range(window)
    if bounds is None:
        return []
    return list(dict.fromkeys(
        CAUTIONS[item["kind"]] for item in cautions
        if _intersects(*bounds, [item["seconds"]])
    ))


def exact_reviewed_windows(segments, expected_windows, withheld_indexes):
    """Hydrate reviewed text only when the stored span still matches exactly."""

    blocked = set(withheld_indexes)
    verified = []
    for expected in expected_windows:
        start, end = expected["source_seconds"]
        matching = [
            (index, item)
            for index, item in enumerate(segments)
            if start <= item["start"] and item["end"] <= end and item["start"] < end
        ]
        if not matching:
            continue
        first, last = matching[0][1], matching[-1][1]
        timestamp = f"{first['timestamp'].split('-', 1)[0]}-{last['timestamp'].rsplit('-', 1)[-1]}"
        transcript = "".join(item["text"] for _, item in matching)
        if (
            first["start"] == start
            and last["end"] == end
            and matching[-1][0] - matching[0][0] + 1 == len(matching)
            and not any(index in blocked for index, _ in matching)
            and timestamp == expected["timestamp"]
            and transcript == expected["text"]
        ):
            verified.append({"timestamp": timestamp, "text": transcript})
    return verified
