"""Loopback-only review application and hardened stdlib HTTP server."""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from v3.canonical import content_id, read_json, sha256_file
from v3.ledger import ReviewLedger, current_dependencies
from v3.publication import export_publication
from v3.transcript import (
    candidate_event_payload,
    compile_formal_transcript,
    evidence_window,
    validate_candidate,
    verification_payload,
)


ROOT = Path(__file__).resolve().parents[2]
ASSET_ROOT = ROOT / "review-ui" / "v3"
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


class ReviewApplication:
    _AUDIO_ONLY_SUFFIXES = {
        ".aac",
        ".flac",
        ".m4a",
        ".mp3",
        ".ogg",
        ".opus",
        ".wav",
    }
    _VIDEO_SUFFIXES = {".m4v", ".mkv", ".mov", ".mp4", ".webm"}

    def __init__(
        self,
        *,
        candidate_path: Path,
        ledger_path: Path,
        media_path: Path,
        media_root: Path | None = None,
    ):
        self.candidate_path = candidate_path.resolve()
        self.ledger_path = ledger_path.resolve()
        self.media_path = media_path.resolve()
        self.media_root = (media_root or media_path.parent).resolve()
        if not self.media_path.is_relative_to(self.media_root):
            raise ValueError("review media must stay inside the configured media root")
        if not self.media_path.is_file():
            raise ValueError(f"review media is missing: {self.media_path}")
        self.candidate = read_json(self.candidate_path)
        validate_candidate(self.candidate)
        if sha256_file(self.media_path) != self.candidate["media"]["sha256"]:
            raise ValueError("review media fingerprint differs from the candidate")
        self.media_kind = self._classify_media_path(self.media_path)
        self.transcript_id = self.candidate["candidate_id"]
        with ReviewLedger(self.ledger_path) as ledger:
            head = ledger.head("transcript", self.transcript_id)
            if head is None or head["state"] not in {
                "candidate",
                "in_review",
                "source_verified",
                "stale",
                "rejected",
            }:
                raise ValueError("candidate must be registered in the review ledger")
        self.session_token = secrets.token_urlsafe(32)
        self.csrf_token = secrets.token_urlsafe(32)

    @classmethod
    def _classify_media_path(cls, path: Path) -> str:
        suffix = path.suffix.casefold()
        if suffix in cls._AUDIO_ONLY_SUFFIXES:
            return "audio_only"
        if suffix in cls._VIDEO_SUFFIXES:
            return "video"
        return "unknown"

    @staticmethod
    def _dependency_keys(head: dict[str, Any]) -> set[tuple[str, str]]:
        payload = head.get("payload")
        if not isinstance(payload, dict):
            return set()
        dependencies = payload.get("dependencies")
        if not isinstance(dependencies, list):
            return set()
        keys: set[tuple[str, str]] = set()
        for dependency in dependencies:
            if not isinstance(dependency, dict):
                continue
            entity_type = dependency.get("entity_type")
            entity_id = dependency.get("entity_id")
            if isinstance(entity_type, str) and isinstance(entity_id, str):
                keys.add((entity_type, entity_id))
        return keys

    def _scoped_heads(self, heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return only descendants fully bound to this candidate transcript."""
        scoped_keys = {("transcript", self.transcript_id)}
        changed = True
        while changed:
            changed = False
            for head in heads:
                key = (head["entity_type"], head["entity_id"])
                if key in scoped_keys:
                    continue
                dependencies = self._dependency_keys(head)
                if dependencies and dependencies.issubset(scoped_keys):
                    scoped_keys.add(key)
                    changed = True
        return [
            head
            for head in heads
            if (head["entity_type"], head["entity_id"]) in scoped_keys
        ]

    def _scope_keys(self, ledger: ReviewLedger) -> set[tuple[str, str]]:
        return {
            (head["entity_type"], head["entity_id"])
            for head in self._scoped_heads(ledger.heads())
        }

    def summary(self) -> dict[str, Any]:
        with ReviewLedger(self.ledger_path) as ledger:
            heads = self._scoped_heads(ledger.heads())
            scoped_keys = {(head["entity_type"], head["entity_id"]) for head in heads}
            events = [
                event
                for event in ledger.events()
                if (event["entity_type"], event["entity_id"]) in scoped_keys
            ]
            draft = ledger.load_draft("transcript", self.transcript_id)
            ledger_report = ledger.verify_integrity()
        return {
            "candidate": self.candidate,
            "transcript_entity_id": self.transcript_id,
            "media_available": True,
            "media_review": {
                "kind": self.media_kind,
                "visual_basis_default": (
                    "local_media" if self.media_kind == "video" else "source_page"
                ),
            },
            "csrf_token": self.csrf_token,
            "heads": heads,
            "events": events,
            "transcript_draft": draft,
            "ledger": ledger_report,
            "evidence_notice": (
                "候选和草稿不是回答证据；只有完整走过人工门禁的 published "
                "主张才会进入 shadow publication。"
            ),
        }

    def save_draft(self, body: dict[str, Any]) -> dict[str, Any]:
        entity_type = str(body.get("entity_type") or "")
        entity_id = str(body.get("entity_id") or "")
        base_revision = body.get("base_revision")
        draft = body.get("draft")
        if not isinstance(base_revision, int) or not isinstance(draft, dict):
            raise ValueError("draft requires base_revision and a draft object")
        with ReviewLedger(self.ledger_path) as ledger:
            return ledger.save_draft(entity_type, entity_id, base_revision, draft)

    def begin_transcript_review(self, body: dict[str, Any]) -> dict[str, Any]:
        with ReviewLedger(self.ledger_path) as ledger:
            head = ledger.head("transcript", self.transcript_id)
            if head is None:
                raise ValueError("transcript candidate is missing")
            event = ledger.append_event(
                entity_type="transcript",
                entity_id=self.transcript_id,
                action="begin_review",
                reviewer_id=str(body.get("reviewer_id") or ""),
                human_confirmation=body.get("human_confirmation") is True,
                payload=candidate_event_payload(self.candidate),
                expected_revision=int(body.get("expected_revision", -1)),
                expected_base_fingerprint=str(
                    body.get("expected_base_fingerprint") or ""
                ),
                note=str(body.get("note") or ""),
            )
            return {
                "event": event,
                "head": ledger.head("transcript", self.transcript_id),
            }

    def preview_transcript(self, body: dict[str, Any]) -> dict[str, Any]:
        decisions = body.get("decisions")
        insertions = body.get("insertions", [])
        if not isinstance(decisions, list) or not isinstance(insertions, list):
            raise ValueError("transcript preview requires decisions and insertions")
        return compile_formal_transcript(self.candidate, decisions, insertions)

    def verify_transcript(self, body: dict[str, Any]) -> dict[str, Any]:
        compiled = self.preview_transcript(body)
        attestation = body.get("attestation")
        if not isinstance(attestation, dict):
            raise ValueError("transcript verification requires an attestation")
        payload = verification_payload(compiled, attestation)
        with ReviewLedger(self.ledger_path) as ledger:
            event = ledger.append_event(
                entity_type="transcript",
                entity_id=self.transcript_id,
                action="source_verify",
                reviewer_id=str(body.get("reviewer_id") or ""),
                human_confirmation=body.get("human_confirmation") is True,
                payload=payload,
                expected_revision=int(body.get("expected_revision", -1)),
                expected_base_fingerprint=str(
                    body.get("expected_base_fingerprint") or ""
                ),
                note=str(body.get("note") or ""),
            )
            return {
                "event": event,
                "head": ledger.head("transcript", self.transcript_id),
                "compiled": compiled,
            }

    def _transcript_head(self, ledger: ReviewLedger) -> dict[str, Any]:
        head = ledger.head("transcript", self.transcript_id)
        if head is None or head["state"] != "source_verified":
            raise ValueError(
                "teaching events require a current source-verified transcript"
            )
        return head

    def _teaching_event_payload(
        self, ledger: ReviewLedger, content_input: dict[str, Any]
    ) -> dict[str, Any]:
        transcript_head = self._transcript_head(ledger)
        formal = transcript_head["payload"]["content"]
        segment_ids = content_input.get("segment_ids", [])
        if not isinstance(segment_ids, list):
            raise ValueError("teaching event segment_ids must be a list")
        modality = content_input.get("modality")
        if modality in {"language", "multimodal"}:
            window = evidence_window(formal, segment_ids)
        else:
            window = {"segment_ids": [], "text": ""}
        window["visual_observation"] = str(
            content_input.get("visual_observation") or ""
        ).strip()
        if modality in {"visual", "multimodal"}:
            visual_basis = str(content_input.get("visual_review_basis") or "").strip()
            if visual_basis not in {"local_media", "source_page"}:
                raise ValueError(
                    "visual evidence requires local_media or source_page review basis"
                )
            if visual_basis == "local_media" and self.media_kind != "video":
                raise ValueError(
                    "the bound local media is not a visual-review-capable video"
                )
            visual_timestamps = content_input.get("visual_timestamps_ms")
            if not isinstance(visual_timestamps, list):
                raise ValueError("visual review timestamps must be a list")
            window["visual_review"] = {
                "review_basis": visual_basis,
                "timestamps_ms": visual_timestamps,
                "source_url": (
                    self.candidate["source"]["canonical_url"]
                    if visual_basis == "source_page"
                    else ""
                ),
                "media_sha256": (
                    self.candidate["media"]["sha256"]
                    if visual_basis == "local_media"
                    else ""
                ),
            }
        content = {
            "source_id": self.candidate["source"]["source_id"],
            "source": self.candidate["source"],
            "start_ms": content_input.get("start_ms"),
            "end_ms": content_input.get("end_ms"),
            "modality": modality,
            "evidence_boundary": str(
                content_input.get("evidence_boundary") or ""
            ).strip(),
            "formal_projection_sha256": formal["formal_projection_sha256"],
            "evidence_window": window,
            "viewing_value": str(content_input.get("viewing_value") or "").strip(),
            "watch_focus": str(content_input.get("watch_focus") or "").strip(),
        }
        return {
            "content": content,
            "dependencies": current_dependencies(
                ledger, [("transcript", self.transcript_id)]
            ),
        }

    @staticmethod
    def _claim_payload(
        ledger: ReviewLedger, content_input: dict[str, Any]
    ) -> dict[str, Any]:
        support_ids = content_input.get("support_event_ids")
        if not isinstance(support_ids, list):
            raise ValueError("claim support_event_ids must be a list")
        content = {
            "topic": str(content_input.get("topic") or "").strip(),
            "semantic_key": str(content_input.get("semantic_key") or "").strip(),
            "symptoms": content_input.get("symptoms"),
            "applicability": content_input.get("applicability"),
            "mechanism": str(content_input.get("mechanism") or "").strip(),
            "correction_direction": str(
                content_input.get("correction_direction") or ""
            ).strip(),
            "exclusions": content_input.get("exclusions"),
            "confidence": content_input.get("confidence"),
            "training_method": str(content_input.get("training_method") or "").strip(),
            "support_event_ids": support_ids,
            "aliases": content_input.get("aliases", []),
        }
        return {
            "content": content,
            "dependencies": current_dependencies(
                ledger,
                [("teaching_event", event_id) for event_id in support_ids],
            ),
        }

    @staticmethod
    def _publication_projection_payload(
        ledger: ReviewLedger, content_input: dict[str, Any]
    ) -> dict[str, Any]:
        teaching_event_id = str(content_input.get("teaching_event_id") or "").strip()
        event_head = ledger.head("teaching_event", teaching_event_id)
        if event_head is None or event_head["state"] != "source_verified":
            raise ValueError(
                "publication projections require a source-verified teaching event"
            )
        transcript_dependencies = [
            dependency
            for dependency in event_head["payload"].get("dependencies", [])
            if dependency["entity_type"] == "transcript"
        ]
        formal_segments: list[dict[str, Any]] = []
        if transcript_dependencies:
            transcript_head = ledger.head(
                "transcript", transcript_dependencies[0]["entity_id"]
            )
            if (
                transcript_head is None
                or transcript_head["state"] != "source_verified"
                or transcript_head["content_fingerprint"]
                != transcript_dependencies[0]["fingerprint"]
            ):
                raise ValueError(
                    "publication projection transcript dependency is stale"
                )
            formal_segments = transcript_head["payload"]["content"]["segments"]
        event_segment_ids = set(
            event_head["payload"]["content"]["evidence_window"].get("segment_ids", [])
        )
        raw_ranges = content_input.get("clip_ranges")
        if not isinstance(raw_ranges, list) or not raw_ranges:
            raise ValueError("publication projection requires clip ranges")
        clips = []
        for index, raw_range in enumerate(raw_ranges, start=1):
            if not isinstance(raw_range, dict):
                raise ValueError(f"publication range {index} must be an object")
            start = raw_range.get("start_ms")
            end = raw_range.get("end_ms")
            if not isinstance(start, int) or not isinstance(end, int):
                raise ValueError(f"publication range {index} times must be integers")
            selected = [
                segment
                for segment in formal_segments
                if segment["segment_id"] in event_segment_ids
                and segment["start_ms"] >= start
                and segment["end_ms"] <= end
            ]
            selected.sort(key=lambda segment: (segment["start_ms"], segment["end_ms"]))
            if selected and (
                selected[0]["start_ms"] != start or selected[-1]["end_ms"] != end
            ):
                raise ValueError(
                    f"publication range {index} must align to formal transcript boundaries"
                )
            clips.append(
                {
                    "start_ms": start,
                    "end_ms": end,
                    "segment_ids": [segment["segment_id"] for segment in selected],
                }
            )
        content = {
            "teaching_event_id": teaching_event_id,
            "clips": clips,
            "evidence_boundary": str(
                content_input.get("evidence_boundary") or ""
            ).strip(),
            "visual_observation": str(
                content_input.get("visual_observation") or ""
            ).strip(),
            "viewing_value": str(content_input.get("viewing_value") or "").strip(),
            "watch_focus": str(content_input.get("watch_focus") or "").strip(),
        }
        return {
            "content": content,
            "dependencies": current_dependencies(
                ledger, [("teaching_event", teaching_event_id)]
            ),
        }

    def transition_entity(self, body: dict[str, Any]) -> dict[str, Any]:
        entity_type = str(body.get("entity_type") or "")
        action = str(body.get("action") or "")
        if entity_type not in {
            "teaching_event",
            "semantic_claim",
            "publication_projection",
        }:
            raise ValueError(
                "workbench transition supports events, claims, and public projections only"
            )
        content_input = body.get("content")
        if not isinstance(content_input, dict):
            raise ValueError("transition requires a content object")
        with ReviewLedger(self.ledger_path) as ledger:
            supplied_id = str(body.get("entity_id") or "").strip()
            if entity_type == "teaching_event":
                payload = self._teaching_event_payload(ledger, content_input)
                generated_id = content_id(
                    "event",
                    {
                        "source_id": payload["content"]["source_id"],
                        "start_ms": payload["content"]["start_ms"],
                        "end_ms": payload["content"]["end_ms"],
                        "formal_projection_sha256": payload["content"][
                            "formal_projection_sha256"
                        ],
                    },
                )
            elif entity_type == "semantic_claim":
                generated_id = content_id(
                    "claim",
                    {
                        "topic": content_input.get("topic"),
                        "semantic_key": content_input.get("semantic_key"),
                    },
                )
                entity_id_for_head = supplied_id or generated_id
                current = ledger.head(entity_type, entity_id_for_head)
                if action in {"domain_approve", "publish", "withdraw", "reject"}:
                    if current is None:
                        raise ValueError(
                            "formal claim transition requires an existing claim"
                        )
                    payload = current["payload"]
                else:
                    payload = self._claim_payload(ledger, content_input)
            else:
                teaching_event_id = str(
                    content_input.get("teaching_event_id") or ""
                ).strip()
                generated_id = content_id(
                    "projection",
                    {"teaching_event_id": teaching_event_id},
                )
                entity_id_for_head = supplied_id or generated_id
                current = ledger.head(entity_type, entity_id_for_head)
                if action in {"approve", "reject"}:
                    if current is None:
                        raise ValueError(
                            "formal publication projection transition requires an existing draft"
                        )
                    payload = current["payload"]
                else:
                    payload = self._publication_projection_payload(
                        ledger, content_input
                    )
            entity_id = supplied_id or generated_id
            current = ledger.head(entity_type, entity_id)
            if current is not None and (entity_type, entity_id) not in self._scope_keys(
                ledger
            ):
                raise ValueError(
                    f"{entity_type} belongs to another candidate review scope"
                )
            if supplied_id and current is None and supplied_id != generated_id:
                raise ValueError(
                    f"new {entity_type} must use its content-derived identity"
                )
            machine_action = action == "create_draft"
            event = ledger.append_event(
                entity_type=entity_type,
                entity_id=entity_id,
                action=action,
                reviewer_id=(
                    "system:review-workbench"
                    if machine_action
                    else str(body.get("reviewer_id") or "")
                ),
                human_confirmation=(
                    False if machine_action else body.get("human_confirmation") is True
                ),
                payload=payload,
                expected_revision=int(body.get("expected_revision", -1)),
                expected_base_fingerprint=str(
                    body.get("expected_base_fingerprint") or ""
                ),
                note=str(body.get("note") or ""),
            )
            return {"event": event, "head": ledger.head(entity_type, entity_id)}

    def publication_preview(self) -> dict[str, Any]:
        with ReviewLedger(self.ledger_path) as ledger:
            return export_publication(ledger)


class ReviewHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


def make_handler(application: ReviewApplication) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "BadmintonEvidenceReview/3"

        def _allowed_hosts(self) -> set[str]:
            address = self.server.server_address
            if not isinstance(address, tuple) or len(address) < 2:
                return set()
            port = address[1]
            return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}

        def _valid_host(self) -> bool:
            return self.headers.get("Host", "") in self._allowed_hosts()

        def _token(self) -> str:
            header = self.headers.get("X-Review-Token", "")
            if header:
                return header
            return parse_qs(urlparse(self.path).query).get("token", [""])[0]

        def _send_headers(self, content_type: str, length: int) -> None:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "media-src 'self' blob:; connect-src 'self'; img-src 'self' data:; "
                "font-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )

        def send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_headers("application/json; charset=utf-8", len(body))
            self.end_headers()
            self.wfile.write(body)

        def send_asset(self, path: Path) -> None:
            body = path.read_bytes()
            content_type = (
                mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            )
            self.send_response(200)
            self._send_headers(content_type, len(body))
            self.end_headers()
            self.wfile.write(body)

        def send_media(self) -> None:
            size = application.media_path.stat().st_size
            start = 0
            end = size - 1
            status = 200
            requested = self.headers.get("Range")
            if requested:
                match = _RANGE.fullmatch(requested.strip())
                if match is None:
                    raise ValueError("unsupported media range")
                start_text, end_text = match.groups()
                if not start_text and not end_text:
                    raise ValueError("empty media range")
                if not start_text:
                    suffix = int(end_text)
                    start = max(0, size - suffix)
                else:
                    start = int(start_text)
                    end = int(end_text) if end_text else end
                if start < 0 or end < start or start >= size:
                    raise ValueError("media range is outside the file")
                end = min(end, size - 1)
                status = 206
            length = end - start + 1
            self.send_response(status)
            content_type = mimetypes.guess_type(application.media_path.name)[0]
            self._send_headers(content_type or "application/octet-stream", length)
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            with application.media_path.open("rb") as handle:
                handle.seek(start)
                remaining = length
                while remaining:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)

        def _require_api_access(self, post: bool = False) -> bool:
            if not self._valid_host():
                self.send_json(403, {"error": "invalid_host"})
                return False
            if not secrets.compare_digest(self._token(), application.session_token):
                self.send_json(403, {"error": "invalid_session_token"})
                return False
            if post:
                host = self.headers.get("Host", "")
                if self.headers.get("Origin") != f"http://{host}":
                    self.send_json(403, {"error": "invalid_origin"})
                    return False
                csrf = self.headers.get("X-CSRF-Token", "")
                if not secrets.compare_digest(csrf, application.csrf_token):
                    self.send_json(403, {"error": "invalid_csrf_token"})
                    return False
                if (
                    self.headers.get("Content-Type", "").split(";", 1)[0]
                    != "application/json"
                ):
                    self.send_json(415, {"error": "json_content_type_required"})
                    return False
            return True

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            try:
                if parsed.path.startswith("/api/"):
                    if not self._require_api_access():
                        return
                    if parsed.path == "/api/session":
                        self.send_json(200, application.summary())
                    elif parsed.path == "/api/media":
                        self.send_media()
                    elif parsed.path == "/api/publication-preview":
                        self.send_json(200, application.publication_preview())
                    else:
                        self.send_json(404, {"error": "not_found"})
                    return
                name = "index.html" if parsed.path in {"", "/"} else parsed.path[1:]
                if name not in {"index.html", "styles.css", "app.js"}:
                    self.send_json(404, {"error": "not_found"})
                    return
                self.send_asset(ASSET_ROOT / name)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (OSError, ValueError) as error:
                self.send_json(400, {"error": str(error)})

        def do_POST(self) -> None:
            if not self._require_api_access(post=True):
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 2_000_000:
                    raise ValueError("review request size is invalid")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("review request must be an object")
                path = urlparse(self.path).path
                if path == "/api/drafts":
                    result = application.save_draft(body)
                elif path == "/api/transcript/begin":
                    result = application.begin_transcript_review(body)
                elif path == "/api/transcript/preview":
                    result = application.preview_transcript(body)
                elif path == "/api/transcript/verify":
                    result = application.verify_transcript(body)
                elif path == "/api/entities/transition":
                    result = application.transition_entity(body)
                else:
                    self.send_json(404, {"error": "not_found"})
                    return
                self.send_json(200, result)
            except (json.JSONDecodeError, OSError, ValueError) as error:
                self.send_json(400, {"error": str(error)})

        def log_message(self, _format: str, *_args: object) -> None:
            return

    return Handler


def create_server(
    application: ReviewApplication, host: str = "127.0.0.1", port: int = 8765
) -> ReviewHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("review workbench may bind only to a loopback host")
    return ReviewHTTPServer((host, port), make_handler(application))


def token_from_url(url: str) -> str:
    values = parse_qs(urlparse(url).query)
    return values.get("token", [""])[0]
