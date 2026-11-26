"""Media catalog builder and highlight-uncertainty scoring."""

from __future__ import annotations

import re
from typing import Optional

from revx.models import (
    ClipQualityReport,
    ClipTranscript,
    MediaCatalog,
    MediaCatalogClip,
    SceneSegment,
    SourceClip,
)

_STOPWORDS = frozenset({
    "the", "and", "was", "today", "ride", "riding", "with", "that", "this",
    "from", "then", "into", "about", "there", "were", "what", "when", "for",
})


def _extract_keywords(text: Optional[str]) -> set[str]:
    if not text:
        return set()
    words = re.findall(r"[a-zA-Z0-9]{3,}", text.lower())
    return {w for w in words if w not in _STOPWORDS}


def build_media_catalog(
    day_id: str,
    source_clips: list[SourceClip],
    scenes_by_clip: dict[str, list[SceneSegment]],
    frame_counts_by_clip: dict[str, int],
    quality_by_clip: dict[str, ClipQualityReport],
    transcripts_by_clip: dict[str, ClipTranscript],
    proxies_by_clip: dict[str, Optional[str]],
    manifest_version: int = 1,
) -> MediaCatalog:
    """Assemble the structured media_catalog.json model for a day."""
    catalog_clips: list[MediaCatalogClip] = []
    total_duration = 0.0

    for clip in source_clips:
        cid = clip.clip_id
        total_duration += clip.duration_seconds
        tr = transcripts_by_clip.get(cid)
        qual = quality_by_clip[cid]

        catalog_clips.append(
            MediaCatalogClip(
                clip_id=cid,
                source_order=clip.source_order,
                original_filename=clip.original_filename,
                duration_seconds=clip.duration_seconds,
                resolution=clip.resolution,
                fps=clip.fps,
                codec=clip.codec,
                color_profile=clip.color_profile,
                bit_depth=clip.bit_depth,
                recording_timestamp=(
                    clip.recording_timestamp.isoformat() if clip.recording_timestamp else None
                ),
                proxy_path=proxies_by_clip.get(cid),
                audio_path=tr.audio_path if tr else None,
                scene_count=len(scenes_by_clip.get(cid, [])),
                frame_count=frame_counts_by_clip.get(cid, 0),
                has_speech=tr.has_speech if tr else False,
                detected_language=tr.language if tr else None,
                quality=qual,
            )
        )

    return MediaCatalog(
        day_id=day_id,
        source_manifest_version=manifest_version,
        clip_count=len(catalog_clips),
        total_duration_seconds=round(total_duration, 3),
        clips=catalog_clips,
    )


def score_highlight_candidates(
    source_clips: list[SourceClip],
    scenes_by_clip: dict[str, list[SceneSegment]],
    quality_by_clip: dict[str, ClipQualityReport],
    transcripts_by_clip: dict[str, ClipTranscript],
    creative_note: Optional[str],
    voice_note_text: Optional[str] = None,
) -> tuple[list[dict], bool]:
    """Score clips/scenes as candidate highlights and detect ambiguity.

    Returns:
        (sorted candidates descending by score, highlight_uncertain flag)
    """
    brief_keywords = _extract_keywords(creative_note) | _extract_keywords(voice_note_text)
    candidates: list[dict] = []

    for clip in source_clips:
        cid = clip.clip_id
        qual = quality_by_clip[cid]
        tr = transcripts_by_clip.get(cid)
        scenes = scenes_by_clip.get(cid, [])

        speech_text = " ".join(s.text for s in tr.segments) if tr else ""
        speech_words = _extract_keywords(speech_text)
        keyword_hits = sorted(brief_keywords & speech_words)

        # Combine visual quality, speech density, and brief overlap
        score = 0.5 * qual.usable_score
        if tr and tr.has_speech:
            score += 0.2
        if keyword_hits:
            score += min(0.3, 0.15 * len(keyword_hits))

        top_scene = scenes[len(scenes) // 2] if scenes else None
        candidates.append({
            "clip_id": cid,
            "source_order": clip.source_order,
            "scene_id": top_scene.scene_id if top_scene else None,
            "start_time": top_scene.start_time if top_scene else 0.0,
            "end_time": top_scene.end_time if top_scene else clip.duration_seconds,
            "score": round(score, 3),
            "usable_score": qual.usable_score,
            "has_speech": bool(tr and tr.has_speech),
            "keyword_hits": keyword_hits,
        })

    candidates.sort(key=lambda item: item["score"], reverse=True)

    # Highlight is uncertain if there are >= 2 clips without clear separation or no keyword hits
    uncertain = False
    if len(candidates) >= 2:
        gap = candidates[0]["score"] - candidates[1]["score"]
        has_keyword_anchor = any(c["keyword_hits"] for c in candidates)
        if gap < 0.08 or not has_keyword_anchor:
            uncertain = True

    return candidates, uncertain
