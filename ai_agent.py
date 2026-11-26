"""
AI Agent Module — Caption-Only Fast SEO & Smart Upload Scheduler.

Optimized for Render Free Tier (<80MB RAM, zero CPU-intensive work):
  - Input: TikTok caption text only (no frames, no audio, no thumbnail fetch)
  - Single API call → viral YouTube title + description + hashtags + best slot
  - Gemini Flash primary, Groq Llama fallback
"""

import json
import logging
import time

from groq import Groq
from google import genai
from google.genai import types
from pydantic import BaseModel

import config
import scheduler_planner

log = logging.getLogger(__name__)


# ── AI Client helpers ────────────────────────────────────────────────────────

def _get_groq_client():
    if not config.GROQ_API_KEY:
        log.error("❌ No GROQ_API_KEY configured! Set it in your .env file.")
        return None
    return Groq(api_key=config.GROQ_API_KEY)


def _get_gemini_client():
    if not config.GEMINI_API_KEY:
        log.error("❌ No GEMINI_API_KEY configured! Set it in your .env file.")
        return None
    # Force api_version='v1beta' so structured JSON mode with response_schema works cleanly
    return genai.Client(
        api_key=config.GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta"),
    )


# ── Output schema ────────────────────────────────────────────────────────────

class VideoSEOAndSchedule(BaseModel):
    seo_title: str
    seo_description: str
    seo_hashtags: str
    selected_slot_index: int
    schedule_reason: str


# ── Helpers ──────────────────────────────────────────────────────────────────

def _format_slots_for_prompt(candidate_slots: list[dict]) -> str:
    if not candidate_slots:
        return "Slot 0: Default next available peak slot"
    lines = []
    for idx, s in enumerate(candidate_slots):
        lines.append(
            f"Slot {idx}: {s.get('day', '')} at {s.get('publish_at_local', '')} "
            f"(UTC: {s.get('publish_at_utc_iso', '')}) — "
            f"Window: {s.get('slot_label', 'peak').upper()}, "
            f"Viewer Activity: {s.get('activity_level', 'HIGH')}"
        )
    return "\n".join(lines)


def _build_prompt(tiktok_caption: str, tiktok_author: str, channel: int, candidate_slots: list[dict]) -> str:
    slots_text = _format_slots_for_prompt(candidate_slots)
    max_slot_idx = max(0, len(candidate_slots) - 1)
    return f"""You are a YouTube Shorts SEO expert and viral growth strategist.

Based ONLY on this TikTok caption, write high-performing YouTube Shorts metadata:

TikTok Caption: "{tiktok_caption}"
Creator: @{tiktok_author}
Channel: {channel}

RULES:
1. Title: punchy, curiosity-inducing, under 90 characters. No clickbait lies.
2. Description: engaging, relatable, or asks a question to drive comments. Under 200 characters.
3. Hashtags: 5-8 highly relevant hashtags as a single space-separated string (e.g. "#shorts #viral #fyp").
4. Pick the best publish slot (index 0 to {max_slot_idx}) for this content's niche and audience timing.
5. Write a 1-sentence schedule_reason explaining your slot choice.

Available Publish Slots:
{slots_text}

Respond ONLY in JSON with keys: seo_title, seo_description, seo_hashtags, selected_slot_index (integer), schedule_reason."""


# ── Provider implementations ─────────────────────────────────────────────────

def _analyze_with_gemini(client, prompt: str, candidate_slots: list[dict]) -> dict | None:
    try:
        log.info("  🧠 Gemini Flash generating SEO from caption...")
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[prompt],
            config={
                "response_mime_type": "application/json",
                "response_schema": VideoSEOAndSchedule,
                "temperature": 0.85,
            },
        )
        result = response.parsed
        if not result.seo_title.strip():
            log.warning("  ⚠️ Gemini returned empty title")
            return None

        return {
            "seo_title": result.seo_title.strip(),
            "seo_description": result.seo_description.strip(),
            "seo_hashtags": result.seo_hashtags.strip(),
            "selected_slot_index": int(result.selected_slot_index or 0),
            "schedule_reason": result.schedule_reason.strip(),
        }
    except Exception as e:
        log.error(f"  ❌ Gemini SEO failed: {e}")
        return None


def _analyze_with_groq(client, prompt: str, candidate_slots: list[dict]) -> dict | None:
    try:
        log.info("  🧠 Groq Llama generating SEO from caption...")
        response = client.chat.completions.create(
            model="meta-llama/llama-4-scout-17b-16e-instruct",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.7,
            response_format={"type": "json_object"},
        )
        text = response.choices[0].message.content.strip()
        result = json.loads(text)

        title = str(result.get("seo_title", "")).strip()
        if not title:
            log.warning("  ⚠️ Groq returned empty title")
            return None

        return {
            "seo_title": title,
            "seo_description": str(result.get("seo_description", "")).strip(),
            "seo_hashtags": str(result.get("seo_hashtags", "")).strip(),
            "selected_slot_index": int(result.get("selected_slot_index", 0) or 0),
            "schedule_reason": str(result.get("schedule_reason", "Selected optimal peak viewer window.")).strip(),
        }
    except Exception as e:
        log.error(f"  ❌ Groq SEO failed: {e}")
        return None


# ── Public API ───────────────────────────────────────────────────────────────

def optimize_video_seo(
    tiktok_caption: str,
    tiktok_author: str,
    video_path: str = "",        # kept for call-site compatibility, ignored
    cover_url: str = "",         # kept for call-site compatibility, ignored
    channel: int = 1,
    candidate_slots: list[dict] | None = None,
) -> dict | None:
    """
    Single-call caption-only AI pipeline:
    generates viral YouTube Shorts metadata + selects the optimal publish slot.
    No frames, no audio, no thumbnail download — pure text in, JSON out.
    """
    # 1. Fetch candidate unbooked peak slots (today + tomorrow only)
    if candidate_slots is None:
        try:
            candidate_slots = scheduler_planner.get_upcoming_publish_slots(
                channel, count=4, per_day=2
            )
        except Exception as e:
            log.warning(f"  ⚠️ Could not compute candidate slots: {e}")
            candidate_slots = []

    # 2. Build a single unified prompt
    prompt = _build_prompt(tiktok_caption, tiktok_author, channel, candidate_slots)

    # 3. Try primary AI provider, fall back to secondary
    result = None
    primary = config.get_ai_primary_provider()
    log.info(f"  🔄 Primary AI provider: {primary}")

    if primary == "gemini":
        gemini_client = _get_gemini_client()
        if gemini_client:
            result = _analyze_with_gemini(gemini_client, prompt, candidate_slots)
        if not result:
            log.warning("  ⚠️ Falling back to Groq...")
            groq_client = _get_groq_client()
            if groq_client:
                result = _analyze_with_groq(groq_client, prompt, candidate_slots)
    else:
        groq_client = _get_groq_client()
        if groq_client:
            result = _analyze_with_groq(groq_client, prompt, candidate_slots)
        if not result:
            log.warning("  ⚠️ Falling back to Gemini...")
            gemini_client = _get_gemini_client()
            if gemini_client:
                result = _analyze_with_gemini(gemini_client, prompt, candidate_slots)

    # 4. Resolve chosen schedule slot
    chosen_slot = candidate_slots[0] if candidate_slots else None
    if result and candidate_slots:
        idx = result.get("selected_slot_index", 0)
        if isinstance(idx, int) and 0 <= idx < len(candidate_slots):
            chosen_slot = candidate_slots[idx]

    if result:
        # Sanitise title/description
        title = result["seo_title"].replace("<", "").replace(">", "").strip()
        desc = result["seo_description"].replace("<", "").replace(">", "").strip()
        if len(title) > 95:
            title = title[:92] + "..."

        result["seo_title"] = title
        result["seo_description"] = desc

        if chosen_slot:
            result["publish_at_utc_iso"] = chosen_slot["publish_at_utc_iso"]
            result["publish_at_local"] = chosen_slot["publish_at_local"]
            result["publish_day"] = chosen_slot.get("day", "")

        log.info(f"  ✨ AI Title: {title}")
        if chosen_slot:
            log.info(
                f"  📅 Scheduled: {chosen_slot['publish_at_local']} "
                f"({result.get('schedule_reason', 'Optimal peak window')})"
            )
        return result

    # 5. Hard fallback — no AI quota; still return a schedule so uploading never breaks
    log.warning("  ⚠️ Both AI providers failed. Using caption as title + top peak slot.")
    if chosen_slot:
        return {
            "seo_title": (tiktok_caption or "Check this out!")[:92].replace("<", "").replace(">", ""),
            "seo_description": tiktok_caption or "",
            "seo_hashtags": config.get_custom_hashtags(),
            "publish_at_utc_iso": chosen_slot["publish_at_utc_iso"],
            "publish_at_local": chosen_slot["publish_at_local"],
            "publish_day": chosen_slot.get("day", ""),
            "schedule_reason": "Fallback: AI quota exceeded, used top peak slot",
        }

    return None
