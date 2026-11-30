"""Project the complete text audit into source-bound runtime cautions."""

import argparse
import json
import re
import sys
from pathlib import Path

from project_artifacts import atomic_write_text
from transcript_text_review import verify_review_manifest


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills/liuhui-badminton-coach"
DEFAULT_OUTPUT = SKILL / "references/transcript-evidence-review.json"
sys.path.insert(0, str(SKILL / "scripts"))

from retrieval_projection import compact_teaching_note  # noqa: E402
from transcript_evidence_review import evidence_fingerprint  # noqa: E402

CAUTION_PATTERNS = (
    ("health", r"health|safety|injury|medical|受伤|不伤|疼痛|伤病|脱水|损伤|不疼"),
    ("wording", r"negation|correction|contradiction|asr_self|否定|自我纠正|说反|错了.{0,8}改"),
    ("visual", r"visual|direction|missing_context|画面|左右|方向|可视"),
    ("sequence", r"sequence|timing|先后|时序|时机"),
    ("scope", r"condition|scope|actor|speaker|条件|当事|个案|范围"),
)


def category(finding):
    detail = f"{finding['kind'].lower()} {finding['note']}"
    return next(
        (kind for kind, pattern in CAUTION_PATTERNS if re.search(pattern, detail)),
        "detail",
    )


def project_policy(report, knowledge, previous):
    if not report["all_readable_text_reviewed"] or not report["batches_sealed"]:
        raise ValueError("A sealed and complete text audit is required")
    videos = {video["video_id"]: video for video in knowledge["videos"]}
    if len(videos) != len(knowledge["videos"]):
        raise ValueError("Duplicate video ID in the combined knowledge")

    def source_fingerprint(video_id):
        if video_id not in videos:
            raise ValueError(f"Reviewed video is missing from the knowledge: {video_id}")
        video = videos[video_id]
        return evidence_fingerprint(
            video.get("transcript_segments") or [],
            compact_teaching_note(video["teaching_note"]),
        )

    sources = {}
    for video_id, old in previous.get("sources", {}).items():
        if not old.get("hold_ranges_seconds") and not old.get("withhold_transcript"):
            continue
        if source_fingerprint(video_id) != old["evidence_sha256"]:
            raise ValueError(f"Reassess the held evidence after transcript changes: {video_id}")
        sources[video_id] = {key: value for key, value in old.items() if key != "cautions"}

    for item in report["findings"]:
        if item["answer_impact"] != "blocking":
            continue
        if (item.get("editorial_confirmation") or {}).get("resolution") in {
            "text_interpretable",
            "answer_unaffected",
        }:
            continue
        video_id = item["video_id"]
        if item["platform"] == "bilibili":
            video_id = f"bilibili:{video_id}"
        start = item["segment_start_seconds"]
        end = item["segment_end_seconds"]
        if start is None or end is None or not 0 <= start < end:
            raise ValueError(f"Reviewed issue has an invalid time span: {video_id}")
        if video_id not in sources:
            sources[video_id] = {
                "evidence_sha256": source_fingerprint(video_id),
                "hold_ranges_seconds": [],
            }
        caution = {"seconds": [start, end], "kind": category(item)}
        entries = sources[video_id].setdefault("cautions", [])
        if caution not in entries:
            entries.append(caution)
    for source in sources.values():
        if source.get("cautions"):
            source["cautions"].sort(key=lambda item: (item["seconds"], item["kind"]))
    return {
        "schema_version": 1,
        "sources": dict(sorted(sources.items())),
        "review_fingerprint": report["review_fingerprint"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--knowledge", required=True, type=Path)
    parser.add_argument("--output", default=DEFAULT_OUTPUT, type=Path)
    parser.add_argument("--check", action="store_true")
    arguments = parser.parse_args()
    previous = (
        json.loads(arguments.output.read_bytes()) if arguments.output.exists() else {}
    )
    report = verify_review_manifest(ROOT, arguments.manifest, include_findings=True)
    knowledge = json.loads(arguments.knowledge.read_bytes())
    policy = project_policy(report, knowledge, previous)
    if arguments.check:
        if policy != previous:
            raise SystemExit("Transcript evidence review policy is stale")
    else:
        atomic_write_text(
            arguments.output, json.dumps(policy, ensure_ascii=False, indent=2) + "\n"
        )
    print(f"{len(policy['sources'])} transcript evidence records")


if __name__ == "__main__":
    main()
