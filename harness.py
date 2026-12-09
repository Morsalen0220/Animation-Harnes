from __future__ import annotations

import array
import base64
import concurrent.futures
import hashlib
import json
import logging
import math
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parent
LEGACY_ROOT = ROOT.parent / "Custom-Harness"
if LEGACY_ROOT.is_dir():
    sys.path.insert(0, str(LEGACY_ROOT))
else:
    # Keep a standalone copy of the shared helper so a GitHub clone can run directly.
    sys.path.insert(0, str(ROOT / "legacy_support"))
from media_utils import (  # Reuse existing harness utilities; keep behavior consistent.
    SingleInstanceLock,
    get_video_encoder_args,
    setup_rotating_logging,
    wait_for_file_ready,
)

INPUT = ROOT / "input"
SFX = ROOT / "sound_effects"
APIKEY_DIR = ROOT / "apikey"
PROCESSING = ROOT / "processing"
OUTPUT = ROOT / "output"
COMPLETED = ROOT / "completed"
FAILED = ROOT / "failed"
LOGS = ROOT / "logs"
SETTINGS_PATH = ROOT / "settings.json"

# Permanent database files (stored outside logs/ and without 'cache' in filename so PC cleaners never delete them)
SFX_CATALOG_PATH = SFX / "sfx_catalog.json"
MANIFEST_PATH = OUTPUT / ".rendered_manifest.json"
LEGACY_MANIFEST_PATH = LOGS / "rendered_manifest.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "width": 2160,
    "height": 3840,
    "capture_width": 2160,
    "capture_height": 3840,
    "jpeg_quality": 96,
    "fps": 30,
    "auto_meaningful_name": True,
    "min_title_words": 9,
    "target_lufs": -14.0,
    "sidechain_ducking": True,
    "max_sound_effects": 6,
    "music_volume": 0.45,
    "effect_volume": 0.85,
    "music_fade_seconds": 1.2,
    "watch_interval_seconds": 3,
}
_LAST_VALID_SETTINGS: dict[str, Any] = dict(DEFAULT_SETTINGS)

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".aac"}
MAX_SINGLE_SFX_SECONDS = 25.0
REFERENCE_SFX_PEAK_DB = -2.5
AI_LISTEN_BATCH_SIZE = 15

FAILED_INPUTS: dict[str, float] = {}
_AI_PLAN_CACHE: dict[str, tuple[str, str, list[SfxCue]]] = {}

GEMINI_LISTEN_MODELS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("gemini-flash-lite-latest", {}),
    ("gemini-3-flash-preview", {"thinkingLevel": "MINIMAL"}),
)

GEMINI_MODELS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("gemini-3-flash-preview", {"thinkingLevel": "LOW"}),
    ("gemini-flash-lite-latest", {}),
)


@dataclass(frozen=True)
class SfxProfile:
    path: Path
    duration: float
    max_db: float
    mean_db: float
    lead_silence: float
    peak_offset: float = 0.0
    category: str = "general"
    hit_type: str = "instant"
    usable: bool = True
    mood: str = ""
    description: str = ""
    ai_listened: bool = False

    @property
    def active_duration(self) -> float:
        return max(0.05, round(self.duration - self.lead_silence, 2))

    @property
    def calibration_db(self) -> float:
        return max(-12.0, min(15.0, round(REFERENCE_SFX_PEAK_DB - self.max_db, 2)))


@dataclass(frozen=True)
class SfxCue:
    profile: SfxProfile
    cue_time: float
    ai_volume: float = 0.72
    clip_duration: float | None = None
    sync_to_peak: bool = False
    pan: float = 0.0
    reason: str = ""


def load_settings() -> dict[str, Any]:
    global _LAST_VALID_SETTINGS
    try:
        loaded = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            merged = {**DEFAULT_SETTINGS, **loaded}
            _LAST_VALID_SETTINGS = merged
            return merged
    except Exception as exc:
        logging.warning("Could not read settings.json (%s); using previous/default settings.", exc)
    return dict(_LAST_VALID_SETTINGS)


def setup() -> None:
    for folder in (INPUT, SFX, APIKEY_DIR, PROCESSING, OUTPUT, COMPLETED, FAILED, LOGS):
        folder.mkdir(parents=True, exist_ok=True)
    setup_rotating_logging(LOGS / "harness.log")


def animation_duration(path: Path) -> float:
    source = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"\bDURATION\s*=\s*(\d+(?:\.\d+)?)", source)
    return max(1.0, float(match.group(1))) if match else 30.0


# ================= MANIFEST & >=9-WORD MEANINGFUL FILENAME HELPERS =================
def _load_manifest() -> dict[str, dict[str, Any]]:
    for path in (MANIFEST_PATH, LEGACY_MANIFEST_PATH):
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


def _save_manifest(manifest: dict[str, dict[str, Any]]) -> None:
    try:
        MANIFEST_PATH.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logging.warning("Could not save render manifest: %s", exc)


def _fallback_meaningful_title(html: Path, source: str, min_words: int = 9) -> str:
    parts: list[str] = []
    title_match = re.search(r"<title>(.*?)</title>", source, flags=re.IGNORECASE | re.DOTALL)
    if title_match:
        raw_title = title_match.group(1).strip()
        head = re.split(r"\s*[—–\-|]\s*", raw_title)[0].strip()
        if head:
            parts.append(head)

    for txt in re.findall(r'fillText\(\s*["\']([^"\']{4,60})["\']', source):
        clean_txt = " ".join(txt.split())
        if clean_txt and clean_txt.casefold() not in " ".join(parts).casefold():
            parts.append(clean_txt)
        if len(" ".join(parts).split()) >= min_words:
            break

    if not parts:
        stem = re.sub(r"\(\d+\)", " ", html.stem)
        stem = re.sub(
            r"\b(?:\d+s|split[_\s-]*screen|stickman|animation|canvas|vertical|4k|video|final|v\d+)\b",
            " ",
            stem,
            flags=re.IGNORECASE,
        )
        parts.append(stem.replace("_", " ").replace("-", " "))

    return _sanitize_video_title(" ".join(parts), fallback_stem=html.stem, min_words=min_words)


def _sanitize_video_title(
    raw_title: str,
    fallback_stem: str = "Animation Video",
    min_words: int = 9,
) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f—–,;!?]+', " ", raw_title or "")
    if cleaned.lower().strip().endswith(".mp4"):
        cleaned = cleaned.strip()[:-4]
    cleaned = re.sub(r"[._-]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._-")
    if len(cleaned) < 3:
        cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f_]+', " ", fallback_stem).strip(" .") or "Visual Story"

    words = [w for w in cleaned.split() if any(ch.isalnum() for ch in w)]
    filler_words = [
        "A", "Deep", "Emotional", "Life", "Lesson", "Everyone",
        "Needs", "To", "Understand", "Today",
    ]
    existing_lower = {w.casefold() for w in words}
    for extra in filler_words:
        if len(words) >= min_words:
            break
        if extra.casefold() not in existing_lower:
            words.append(extra)
            existing_lower.add(extra.casefold())
    while len(words) < min_words:
        words.append("Story")

    if len(words) > max(16, min_words):
        words = words[: max(16, min_words)]
    while len(" ".join(words)) > 140 and len(words) > min_words:
        words.pop()

    normalized_words = [
        (w.capitalize() if (len(w) > 1 and (w.isupper() or w.islower())) else (w.upper() if w.lower() == "i" else w))
        for w in words
    ]
    return " ".join(normalized_words)


def _resolve_output_target(
    html: Path,
    proposed_title: str,
    settings: dict[str, Any],
    manifest: dict[str, dict[str, Any]],
) -> Path:
    if not bool(settings.get("auto_meaningful_name", True)):
        return OUTPUT / f"{html.stem}.mp4"

    min_words = max(1, int(settings.get("min_title_words", 9)))
    html_key = str(html.resolve())
    clean_title = _sanitize_video_title(proposed_title, fallback_stem=html.stem, min_words=min_words)
    other_claimed = {
        entry.get("output_file", "").casefold()
        for k, entry in manifest.items()
        if k != html_key and isinstance(entry, dict) and entry.get("output_file")
    }
    prev_own_file = (manifest.get(html_key) or {}).get("output_file", "")

    candidate_name = f"{clean_title}.mp4"
    counter = 2
    while True:
        candidate_path = OUTPUT / candidate_name
        is_own_previous = prev_own_file and candidate_name.casefold() == prev_own_file.casefold()
        claimed_by_other = candidate_name.casefold() in other_claimed
        exists_unclaimed = candidate_path.exists() and not is_own_previous
        if not claimed_by_other and not exists_unclaimed:
            return candidate_path
        candidate_name = f"{clean_title} {counter}.mp4"
        counter += 1


# ================= PERMANENT AI AUDIO LISTENING & ACOUSTIC CATALOG =================
def _discover_api_keys() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {"gemini": [], "xai": [], "groq": [], "openrouter": [], "openai": []}
    if not APIKEY_DIR.is_dir():
        return found

    for file_path in sorted(APIKEY_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not file_path.is_file() or file_path.name.startswith("."):
            continue
        try:
            text = file_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for key in re.findall(r"AIza[0-9A-Za-z_-]{30,}", text):
            if key not in found["gemini"]:
                found["gemini"].append(key)
        for key in re.findall(r"xai-[0-9A-Za-z_-]{20,}", text):
            if key not in found["xai"]:
                found["xai"].append(key)
        for key in re.findall(r"gsk_[0-9A-Za-z_-]{20,}", text):
            if key not in found["groq"]:
                found["groq"].append(key)
        for key in re.findall(r"sk-or-[0-9A-Za-z_-]{20,}", text):
            if key not in found["openrouter"]:
                found["openrouter"].append(key)
        for key in re.findall(r"sk-(?!or-|ant-)[0-9A-Za-z_-]{20,}", text):
            if key not in found["openai"]:
                found["openai"].append(key)
    return found


def _probe_single_sfx_pcm(path: Path) -> dict[str, Any]:
    """Fast PCM 16kHz mono measurement of duration, peak dB, RMS dB, leading silence, and climax peak offset."""
    sr = 16000
    win = 320  # 20ms window
    try:
        res = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                "-i", str(path), "-t", "27",
                "-ac", "1", "-ar", str(sr), "-f", "s16le", "-",
            ],
            capture_output=True,
            timeout=15,
        )
        raw = res.stdout
        n_bytes = len(raw) - (len(raw) % 2)
        if n_bytes < 64:
            return {"duration": 1.0, "max_db": -6.0, "mean_db": -18.0, "lead_silence": 0.0, "peak_offset": 0.0}

        samples = array.array("h")
        samples.frombytes(raw[:n_bytes])
        if sys.byteorder != "little":
            samples.byteswap()

        n_samples = len(samples)
        dur = round(n_samples / sr, 3)
        if dur > MAX_SINGLE_SFX_SECONDS:
            return {"duration": dur, "max_db": 0.0, "mean_db": -14.0, "lead_silence": 0.0, "peak_offset": 0.0}

        n_wins = max(1, n_samples // win)
        win_rms_sq: list[float] = []
        overall_peak = 1
        total_sq = 0.0
        lead_win: int | None = None
        thresh_amp = 184  # -45 dBFS

        for w in range(n_wins):
            base = w * win
            chunk = samples[base : base + win]
            w_peak = 0
            w_sq = 0.0
            for s in chunk:
                a = -s if s < 0 else s
                if a > w_peak:
                    w_peak = a
                w_sq += s * s
            if w_peak > overall_peak:
                overall_peak = w_peak
            total_sq += w_sq
            win_rms_sq.append(w_sq / len(chunk))
            if lead_win is None and w_peak > thresh_amp:
                lead_win = w

        start_w = lead_win if lead_win is not None else 0
        lead_sil = round(start_w * 0.020, 3)
        if lead_sil >= dur - 0.05:
            lead_sil = 0.0
            start_w = 0

        # Find 60ms (3-window) smoothed perceptual climax peak within first 5.0s of active sound
        end_w = min(n_wins, start_w + 250)
        best_w = start_w
        best_energy = -1.0
        for w in range(start_w, end_w):
            w_hi = min(end_w, w + 3)
            avg_e = sum(win_rms_sq[w:w_hi]) / max(1, w_hi - w)
            if avg_e > best_energy:
                best_energy = avg_e
                best_w = w
        peak_offset = round(max(0.0, (best_w - start_w) * 0.020), 3)

        max_db = round(20.0 * math.log10(max(1, overall_peak) / 32768.0), 2)
        mean_db = round(10.0 * math.log10(max(1.0, total_sq / n_samples) / (32768.0 * 32768.0)), 2)
        return {
            "duration": dur,
            "max_db": max_db,
            "mean_db": mean_db,
            "lead_silence": lead_sil,
            "peak_offset": peak_offset,
        }
    except Exception:
        return {"duration": 1.5, "max_db": -6.0, "mean_db": -18.0, "lead_silence": 0.0, "peak_offset": 0.0}


def _encode_preview_mp3(item: tuple[Path, float]) -> tuple[str, str | None]:
    path, lead_sil = item
    try:
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, lead_sil):.3f}", "-i", str(path),
            "-t", "3.8", "-ac", "1", "-ar", "16000",
            "-c:a", "libmp3lame", "-b:a", "32k", "-f", "mp3", "-",
        ]
        res = subprocess.run(cmd, capture_output=True, check=True, timeout=12)
        if not res.stdout:
            return path.name, None
        return path.name, base64.b64encode(res.stdout).decode("ascii")
    except Exception:
        return path.name, None


def _listen_batch_with_gemini(
    api_key: str,
    batch_entries: list[tuple[str, str]],
) -> dict[str, dict[str, Any]]:
    """Send a batch of (filename, base64_mp3) clips to Gemini to listen and describe actual audio."""
    parts: list[dict[str, Any]] = [
        {
            "text": (
                "Listen carefully to each numbered sound effect audio clip below (do NOT guess solely from the filename; "
                "describe what you ACTUALLY hear in the audio).\n"
                "For every clip `id`, return a JSON array object with:\n"
                "- `id`: integer matching the clip id\n"
                "- `category`: one of `ui_pop`, `whoosh`, `riser`, `impact`, `fire`, `typing`, `chime_sparkle`, "
                "`alert`, `ambient`, `harsh_unsuitable`\n"
                "- `hit_type`: `instant` (sharp immediate attack at start), `swell` (gradually builds up to a peak/whoosh), "
                "or `loop` (continuous repeated texture like typing, crackle, counting, heartbeat)\n"
                "- `usable`: boolean — set `false` ONLY if the audio is harsh static/distortion, loud meme screaming, "
                "gunshot, car/train roar, song music, or broken noise unsuitable for clean storytelling animations\n"
                "- `mood`: 2 to 5 concise mood/scene tags (e.g. `warm, romantic, gentle reveal` or `clean subtle UI bubble`)\n"
                "- `description`: 6 to 14 words vividly describing the real sound texture, pitch, and decay."
            )
        }
    ]
    for idx, (fname, b64_audio) in enumerate(batch_entries):
        parts.append({"text": f"Clip id={idx} (file: {fname}):"})
        parts.append({"inlineData": {"mimeType": "audio/mp3", "data": b64_audio}})

    for attempt in range(3):
        saw_rate_limit = False
        for model, thinking_cfg in GEMINI_LISTEN_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            gen_cfg: dict[str, Any] = {"responseMimeType": "application/json", "temperature": 0.1}
            if thinking_cfg:
                gen_cfg["thinkingConfig"] = thinking_cfg
            payload = json.dumps({"contents": [{"parts": parts}], "generationConfig": gen_cfg}).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                resp_parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                txt = "".join(p.get("text", "") for p in resp_parts if isinstance(p, dict) and not p.get("thought"))
                cleaned = txt.strip()
                s_idx, e_idx = cleaned.find("["), cleaned.rfind("]")
                if s_idx != -1 and e_idx > s_idx:
                    cleaned = cleaned[s_idx : e_idx + 1]
                arr = json.loads(cleaned)
                if isinstance(arr, dict):
                    for v in arr.values():
                        if isinstance(v, list):
                            arr = v
                            break
                if not isinstance(arr, list):
                    continue
                out: dict[str, dict[str, Any]] = {}
                for item in arr:
                    if not isinstance(item, dict):
                        continue
                    cid = item.get("id")
                    if isinstance(cid, int) and 0 <= cid < len(batch_entries):
                        fname = batch_entries[cid][0]
                        cat = str(item.get("category", "general")).strip().lower()
                        ht = str(item.get("hit_type", "instant")).strip().lower()
                        if ht in ("continuous", "sustained"):
                            ht = "loop"
                        elif ht not in ("instant", "swell", "loop"):
                            ht = "instant"
                        usable = bool(item.get("usable", True))
                        if cat == "harsh_unsuitable":
                            usable = False
                        out[fname] = {
                            "category": cat,
                            "hit_type": ht,
                            "usable": usable,
                            "mood": str(item.get("mood", "")).strip()[:80],
                            "description": str(item.get("description", "")).strip()[:140],
                            "ai_listened": True,
                        }
                if out:
                    return out
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    return {}
                if exc.code == 429:
                    saw_rate_limit = True
                continue
            except Exception as exc:
                logging.debug("Gemini audio batch listen failed (%s): %s", model, type(exc).__name__)
                continue
        if saw_rate_limit and attempt < 2:
            wait_s = 12 * (attempt + 1)
            logging.info("  Rate limit reached; waiting %ds before continuing audio catalog...", wait_s)
            time.sleep(wait_s)
        elif attempt < 2:
            time.sleep(2)
    return {}


def _save_catalog_db(db: dict[str, dict[str, Any]]) -> None:
    try:
        ordered = dict(sorted(db.items(), key=lambda kv: kv[0].lower()))
        SFX_CATALOG_PATH.write_text(json.dumps(ordered, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        logging.warning("Could not write %s: %s", SFX_CATALOG_PATH, exc)


def load_sfx_catalog(enable_ai_listening: bool = True) -> list[SfxProfile]:
    """
    Load permanent sound_effects/sfx_catalog.json, probing acoustic levels/peaks for any new files
    and having Gemini actually listen to any un-listened audio clips in batches.
    """
    files = sorted(
        (p for p in SFX.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS),
        key=lambda p: p.name.lower(),
    )
    if not files:
        return []

    db: dict[str, dict[str, Any]] = {}
    if SFX_CATALOG_PATH.exists():
        try:
            loaded = json.loads(SFX_CATALOG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                db = loaded
        except Exception:
            db = {}

    to_probe: list[Path] = []
    for p in files:
        st = p.stat()
        sig = f"{st.st_size}:{round(st.st_mtime, 2)}"
        rec = db.get(p.name)
        if not isinstance(rec, dict) or rec.get("sig") != sig or "peak_offset" not in rec:
            to_probe.append(p)

    db_dirty = False
    if to_probe:
        logging.info("Measuring acoustic peaks & leading silence for %d sound effect(s)...", len(to_probe))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for p, metrics in zip(to_probe, pool.map(_probe_single_sfx_pcm, to_probe)):
                st = p.stat()
                prev = db.get(p.name) if isinstance(db.get(p.name), dict) else {}
                same_size = isinstance(prev, dict) and str(prev.get("sig", "")).startswith(f"{st.st_size}:")
                preserved_ai = (
                    {
                        k: prev[k]
                        for k in ("category", "hit_type", "usable", "mood", "description", "ai_listened")
                        if k in prev
                    }
                    if same_size
                    else {}
                )
                db[p.name] = {
                    "sig": f"{st.st_size}:{round(st.st_mtime, 2)}",
                    **metrics,
                    **preserved_ai,
                }
        db_dirty = True
        _save_catalog_db(db)

    # AI Multimodal Audio Listening for any short SFX not yet listened to
    if enable_ai_listening:
        gemini_keys = _discover_api_keys().get("gemini", [])
        if gemini_keys:
            unlistened: list[tuple[Path, float]] = []
            for p in files:
                rec = db.get(p.name, {})
                dur = float(rec.get("duration", 99.0))
                if dur <= MAX_SINGLE_SFX_SECONDS and not rec.get("ai_listened"):
                    unlistened.append((p, float(rec.get("lead_silence", 0.0))))

            if unlistened:
                logging.info(
                    "AI Audio Catalog: Gemini is listening to %d new sound effect(s) to build permanent profiles...",
                    len(unlistened),
                )
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    encoded_pairs = [
                        (fname, b64)
                        for fname, b64 in pool.map(_encode_preview_mp3, unlistened)
                        if b64 is not None
                    ]

                total_to_listen = len(encoded_pairs)
                done_count = 0
                for start_i in range(0, total_to_listen, AI_LISTEN_BATCH_SIZE):
                    if start_i > 0:
                        time.sleep(1.8)
                    batch = encoded_pairs[start_i : start_i + AI_LISTEN_BATCH_SIZE]
                    heard = _listen_batch_with_gemini(gemini_keys[0], batch)
                    if not heard:
                        logging.warning("AI listening paused early; remaining files will retry next run.")
                        break
                    for fname, ai_meta in heard.items():
                        if fname in db:
                            db[fname].update(ai_meta)
                    done_count += len(heard)
                    _save_catalog_db(db)
                    db_dirty = False
                    logging.info(
                        "  AI Audio Catalog progress: %d/%d sound effects cataloged -> %s",
                        min(start_i + len(batch), total_to_listen),
                        total_to_listen,
                        SFX_CATALOG_PATH.name,
                    )

    if db_dirty:
        _save_catalog_db(db)

    profiles: list[SfxProfile] = []
    for p in files:
        rec = db.get(p.name)
        if not isinstance(rec, dict):
            continue
        dur = float(rec.get("duration", 1.5))
        if dur > MAX_SINGLE_SFX_SECONDS:
            continue
        profiles.append(
            SfxProfile(
                path=p,
                duration=dur,
                max_db=float(rec.get("max_db", -6.0)),
                mean_db=float(rec.get("mean_db", -18.0)),
                lead_silence=float(rec.get("lead_silence", 0.0)),
                peak_offset=float(rec.get("peak_offset", 0.0)),
                category=str(rec.get("category", "general")),
                hit_type=str(rec.get("hit_type", "instant")),
                usable=bool(rec.get("usable", True)),
                mood=str(rec.get("mood", "")),
                description=str(rec.get("description", "")),
                ai_listened=bool(rec.get("ai_listened", False)),
            )
        )
    return profiles


# ================= AI STORY TITLE & SOUND DESIGN DIRECTOR =================
def _extract_story_and_timeline_digest(source: str, max_chars: int = 24000) -> str:
    no_style = re.sub(r"<style\b[^>]*>.*?</style>", "", source, flags=re.IGNORECASE | re.DOTALL)
    skip_re = re.compile(
        r"^\s*ctx\.(?:moveTo|lineTo|bezierCurveTo|quadraticCurveTo|arc|arcTo|ellipse|rect|beginPath|closePath|stroke|fill|save|restore|clip|strokeStyle|fillStyle|lineWidth|shadowColor|shadowBlur|globalAlpha)\b"
        r"|^\s*\w+\.addColorStop\("
        r"|^\s*(?:lThigh|rThigh|lShin|rShin|lUpperA|rUpperA|lForeA|rForeA)\s*="
    )
    local_offset_re = re.compile(r"\bconst\s+(\w+)\s*=\s*t\s*-\s*(\d+(?:\.\d+)?)")
    kept: list[str] = []
    current_base = 0.0
    current_var = ""
    for idx, line in enumerate(no_style.splitlines(), 1):
        stripped = line.strip()
        if not stripped or skip_re.match(stripped):
            continue
        m_off = local_offset_re.search(stripped)
        if m_off:
            current_var = m_off.group(1)
            current_base = float(m_off.group(2))
            stripped += f"  /* GLOBAL_TIME_NOTE: global sec = {current_base} + {current_var} */"
        elif current_var and current_base > 0:
            # Annotate sub-offsets like `hitTime = 3.1` or `blastT = localT - 2.6` or `leapStart = 1.65`
            m_sub = re.search(
                rf"(?:\b(?:hitTime|leapStart|cageDropT|dropT|impactT)\s*=\s*(\d+(?:\.\d+)?)|\b\w+\s*=\s*{re.escape(current_var)}\s*-\s*(\d+(?:\.\d+)?))",
                stripped,
            )
            if m_sub:
                sub_val = float(m_sub.group(1) or m_sub.group(2))
                stripped += f"  /* EXACT_GLOBAL_SEC = {current_base + sub_val:.2f}s */"
        kept.append(f"L{idx}: {stripped}")
    digest = "\n".join(kept)
    if len(digest) <= max_chars:
        return digest
    head = digest[:3500]
    tail = digest[-(max_chars - 3550) :]
    return f"{head}\n...\n{tail}"


def _effective_max_sfx(duration: float, settings: dict[str, Any]) -> int:
    configured = max(0, int(settings["max_sound_effects"]))
    if configured == 0:
        return 0
    scaled = round(duration / 3.2)
    return max(configured, min(12, scaled))


def _build_director_ai_prompt(
    source: str,
    duration: float,
    max_effects: int,
    catalog: list[SfxProfile],
    min_words: int = 9,
) -> str:
    digest = _extract_story_and_timeline_digest(source)
    usable_catalog = [p for p in catalog if p.usable] or catalog
    catalog_lines: list[str] = []
    for p in usable_catalog:
        if p.ai_listened and p.description:
            catalog_lines.append(
                f"{p.path.name} | {p.category} | {p.hit_type}(dur={p.active_duration:.1f}s,pk={p.peak_offset:.2f}s) "
                f"| {p.mood} | {p.description}"
            )
        else:
            catalog_lines.append(f"{p.path.name} | dur={p.active_duration:.1f}s,pk={p.peak_offset:.2f}s")
    catalog_text = "\n".join(catalog_lines)
    max_words = max(min_words + 4, 13)
    min_cues = min(max_effects, max(4, round(duration / 4.5)))

    return (
        "You are an Academy-Award animation sound designer and viral video editor.\n"
        f"Analyze the complete HTML5 Canvas animation below (total duration = {duration:.2f} seconds) and return:\n"
        f"1) `video_title`: A meaningful, natural English story title containing AT LEAST {min_words} WORDS "
        f"({min_words} to {max_words} words, Title Case, plain words without punctuation or .mp4) capturing the "
        "video's core topic, emotion, or life lesson — e.g.:\n"
        "   'True Strength Means Rising Above Every Cage That Tries To Hold You'\n"
        "   'True Love Always Needs Equal Effort From Both Partners Every Day'\n"
        f"   CRITICAL: `video_title` MUST have {min_words} or more separate words! No technical words (Stickman, 15s, 30s, Canvas, HTML).\n"
        f"2) `cues`: Between {min_cues} and {max_effects} masterfully chosen sound effects from AVAILABLE_SFX_CATALOG "
        f"covering ALL major scenes and dramatic visual events across the entire 0.0s to {duration:.1f}s timeline.\n\n"
        "CRITICAL TIMELINE MATH & FULL-VIDEO COVERAGE RULES:\n"
        "- NEVER leave scenes silent! Inspect EVERY scene (`renderScene1`..`renderScene5`, `renderTopPanel`, `renderBottomPanel`, etc.) "
        "and place a fitting sound on EVERY major physical impact, blast/shockwave, fire scene, flight/soar climax, speech bubble, or typewriter reveal.\n"
        "- USE GLOBAL TIMESTAMPS (`EXACT_GLOBAL_SEC` / `SCENE_START + localT`): When a scene defines `localT = t - 12.0` and an event "
        "happens at `blastT = localT - 2.6`, `sec` MUST be `14.60` (`12.0 + 2.6`), NOT `12.0` or `2.6`!\n"
        "- Match physical spectacles accurately using the listened acoustic descriptions:\n"
        "  * Iron cage/barrier slamming, meteor hitting ground -> heavy metallic/cinematic impact or crash at exact impact second\n"
        "  * Energy spark charging + concentric golden shockwave rings (`blastT`, screen shake) -> powerful cinematic boom/shockwave/magic blast at exact blast second (plus optional riser leading into it)\n"
        "  * Roaring fire sprint scene -> burning fire / crackling flames (`clip_sec` = scene duration, e.g. 5.8)\n"
        "  * Cliff leap + wings unfolding + soaring flight -> uplifting riser/whoosh (`sync_to_peak: true`) or shimmering magic sparkle at exact leap second\n"
        "  * Speech bubbles -> clean UI pop/notification; Typewriter text -> typewriter/keyboard typing (`clip_sec` = typing duration)\n"
        f"- Every `sec` MUST satisfy 0.0 <= sec < {max(0.2, duration - 0.15):.2f}. Leading silence is already stripped.\n"
        "- Copy `file` VERBATIM (only the filename before ` | `, including extension) from AVAILABLE_SFX_CATALOG.\n"
        "- Set `sync_to_peak`: `true` ONLY when a `whoosh` or `riser`/`swell` climax should land right on `sec`; `false` for instant impacts, blasts, fire, chimes, typing.\n"
        "- Set `clip_sec` (number or null): set a number for `loop` or sustained scene sounds (burning fire for 5.8s, typing for 2.2s) so it fades out cleanly when the scene ends.\n"
        "- Set `volume` (0.50 to 1.0): 0.52-0.65 for typing/sustained fire loops, 0.68-0.82 for pops/sparkles/whooshes, 0.85-1.00 for major impacts, shockwave blasts, and soaring climax.\n"
        "- Set `pan` (-0.25 to +0.25): negative for left-side action, positive for right-side action, 0.0 for center.\n"
        "- Space cues >= 0.45s apart and use each file at most once.\n\n"
        "Return ONLY valid JSON:\n"
        "{\n"
        '  "video_title": "Minimum Nine Words Meaningful English Video Story Title Here Today",\n'
        '  "cues": [\n'
        '    {"sec": 1.0, "file": "exact_name.mp3", "volume": 0.78, "clip_sec": null, "sync_to_peak": false, "pan": 0.0, "reason": "short note"}\n'
        "  ]\n"
        "}\n\n"
        f"AVAILABLE_SFX_CATALOG (listened acoustic profiles):\n{catalog_text}\n\n"
        f"ANIMATION_CODE_DIGEST:\n{digest}"
    )


def _parse_director_ai_json(
    raw_text: str,
    profiles_by_name: dict[str, SfxProfile],
    duration: float,
    max_effects: int,
    fallback_title: str,
    min_words: int = 9,
) -> tuple[str, list[SfxCue]]:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        cleaned = cleaned[first_brace : last_brace + 1]

    parsed = json.loads(cleaned)
    raw_title = fallback_title
    raw_cues: list[Any] = []
    if isinstance(parsed, dict):
        if isinstance(parsed.get("video_title"), str) and parsed["video_title"].strip():
            raw_title = parsed["video_title"].strip()
        if isinstance(parsed.get("cues"), list):
            raw_cues = parsed["cues"]
    elif isinstance(parsed, list):
        raw_cues = parsed

    lower_lookup = {name.casefold(): prof for name, prof in profiles_by_name.items()}
    cues: list[SfxCue] = []
    used: set[Path] = set()

    for item in raw_cues:
        if not isinstance(item, dict):
            continue
        file_name = str(item.get("file", "")).strip()
        file_name_clean = file_name.split("|")[0].strip()
        file_name_clean = re.sub(r"\s*\(\d+(?:\.\d+)?s\)\s*$", "", file_name_clean)
        prof = (
            profiles_by_name.get(file_name)
            or profiles_by_name.get(file_name_clean)
            or lower_lookup.get(file_name.casefold())
            or lower_lookup.get(file_name_clean.casefold())
        )
        if prof is None or prof.path in used:
            continue
        try:
            sec = float(item.get("sec", -1))
        except (TypeError, ValueError):
            continue
        if sec < 0.0 or sec >= duration - 0.08:
            continue

        try:
            ai_vol = max(0.20, min(1.0, float(item.get("volume", 0.70))))
        except (TypeError, ValueError):
            ai_vol = 0.70

        try:
            pan = max(-0.32, min(0.32, float(item.get("pan", 0.0))))
        except (TypeError, ValueError):
            pan = 0.0

        sync_peak = bool(item.get("sync_to_peak", False)) or (
            prof.hit_type == "swell" and prof.category in ("whoosh", "riser")
        )

        clip_raw = item.get("clip_sec")
        clip_dur: float | None = None
        if clip_raw is not None:
            try:
                val = float(clip_raw)
                if 0.15 <= val < duration:
                    clip_dur = min(val, duration)
            except (TypeError, ValueError):
                clip_dur = None

        reason = str(item.get("reason", "")).strip()[:95]
        cues.append(
            SfxCue(
                profile=prof,
                cue_time=round(sec, 3),
                ai_volume=round(ai_vol, 2),
                clip_duration=clip_dur,
                sync_to_peak=sync_peak,
                pan=round(pan, 2),
                reason=reason,
            )
        )
        used.add(prof.path)
        if len(cues) >= max_effects:
            break

    cues.sort(key=lambda c: c.cue_time)
    return _sanitize_video_title(raw_title, fallback_stem=fallback_title, min_words=min_words), cues


def _query_gemini_director(
    api_key: str,
    prompt: str,
    profiles_by_name: dict[str, SfxProfile],
    duration: float,
    max_effects: int,
    fallback_title: str,
    min_words: int = 9,
) -> tuple[str, str, list[SfxCue]] | None:
    for attempt in range(3):
        saw_rate_limit = False
        for model, thinking_cfg in GEMINI_MODELS:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            gen_cfg: dict[str, Any] = {"responseMimeType": "application/json", "temperature": 0.1}
            if thinking_cfg:
                gen_cfg["thinkingConfig"] = thinking_cfg
            payload = json.dumps({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_cfg}).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=40) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
                if not text:
                    continue
                title, cues = _parse_director_ai_json(
                    text, profiles_by_name, duration, max_effects, fallback_title, min_words=min_words
                )
                if cues:
                    return f"AI ({model} + Audio Catalog)", title, cues
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    logging.warning("Gemini API key rejected (HTTP %d).", exc.code)
                    return None
                if exc.code == 429:
                    saw_rate_limit = True
                continue
            except Exception as exc:
                logging.debug("Gemini %s request failed: %s", model, type(exc).__name__)
                continue
        if attempt < 2:
            wait_s = 10 * (attempt + 1) if saw_rate_limit else 3
            logging.info("Retrying AI Sound Director in %ds (attempt %d/3)...", wait_s, attempt + 2)
            time.sleep(wait_s)
    return None


def _query_openai_compat_director(
    provider: str,
    endpoint: str,
    model: str,
    api_key: str,
    prompt: str,
    profiles_by_name: dict[str, SfxProfile],
    duration: float,
    max_effects: int,
    fallback_title: str,
    min_words: int = 9,
) -> tuple[str, str, list[SfxCue]] | None:
    payload = json.dumps(
        {"model": model, "temperature": 0.1, "messages": [{"role": "user", "content": prompt}]}
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "AnimationHarness/4.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        text = body["choices"][0]["message"]["content"]
        title, cues = _parse_director_ai_json(
            text, profiles_by_name, duration, max_effects, fallback_title, min_words=min_words
        )
        if cues or title:
            return f"AI ({provider}:{model} + Audio Catalog)", title, cues
    except Exception as exc:
        logging.debug("%s API call failed: %s", provider, type(exc).__name__)
    return None


def _extract_cue_times(source: str) -> dict[str, float]:
    patterns = (
        r"cue\.([A-Za-z_$][\w$]*)\s*&&\s*t\s*>=\s*(\d+(?:\.\d+)?)",
        r"!cue\.([A-Za-z_$][\w$]*)[^\n;]{0,100}?t\s*>=\s*(\d+(?:\.\d+)?)",
    )
    reverse_patterns = (
        r"\bt\s*>=\s*(\d+(?:\.\d+)?)\s*&&\s*!?cue\.([A-Za-z_$][\w$]*)",
        r"\bt\s*>=\s*(\d+(?:\.\d+)?)[^\n;]{0,100}?!?cue\.([A-Za-z_$][\w$]*)",
    )
    cue_times: dict[str, float] = {}
    for pattern in patterns:
        for name, sec in re.findall(pattern, source):
            cue_times.setdefault(name.lower(), float(sec))
    for pattern in reverse_patterns:
        for sec, name in re.findall(pattern, source):
            cue_times.setdefault(name.lower(), float(sec))
    return cue_times


def _select_effects_offline_smart(
    source: str,
    catalog: list[SfxProfile],
    duration: float,
    max_effects: int,
) -> list[SfxCue]:
    usable_cat = [p for p in catalog if p.usable] or catalog
    rules: list[tuple[str, tuple[str, ...], tuple[str, ...], str, float, float | None, bool]] = [
        ("speech bubble", ("drawspeechbubble", "bubble"), ("ui-pop", "pop", "notification 01", "notification 02"), "ui_pop", 0.62, None, False),
        ("typewriter text", ("typewriter", "fulltext.slice"), ("typewriter", "keyboard typing", "tuping"), "typing", 0.45, 2.2, False),
        ("fire flare", ("flare", "campfire", "fireintensity"), ("match lighting", "debris crackle", "crackle"), "fire", 0.68, None, False),
        ("hearts / sparkle", ("drawheart", "hearts", "sparkle"), ("shimmer", "shine", "bell chimes", "magical"), "chime_sparkle", 0.62, None, False),
        ("title transition", ("filltext", "fadein"), ("simple-whoosh", "whoosh slow", "swish", "mini, whoosh"), "whoosh", 0.60, None, True),
        ("impact / break", ("impact", "smash", "crash", "explode"), ("impact", "boom"), "impact", 0.85, None, False),
    ]

    time_hits: list[tuple[float, str]] = []
    for match in re.finditer(
        r"(?:\bt\s*(?:>=|>|===)\s*(\d+(?:\.\d+)?)|smoothstep\(\s*(\d+(?:\.\d+)?)\s*,|\(\s*t\s*-\s*(\d+(?:\.\d+)?)\s*\))",
        source,
    ):
        sec_str = match.group(1) or match.group(2) or match.group(3)
        if not sec_str:
            continue
        sec = float(sec_str)
        if sec <= 0.05 or sec >= duration - 0.15:
            continue
        start = max(0, match.start() - 180)
        end = min(len(source), match.end() + 220)
        time_hits.append((sec, source[start:end].lower()))

    cues: list[SfxCue] = []
    used_files: set[Path] = set()
    used_times: list[float] = []

    for sec, window in sorted(time_hits, key=lambda item: item[0]):
        if any(abs(sec - prev) < 0.55 for prev in used_times):
            continue
        for label, triggers, file_terms, cat_name, vol, default_clip, peak_sync in rules:
            if not any(tok in window for tok in triggers):
                continue
            chosen = next(
                (
                    prof for prof in usable_cat
                    if prof.path not in used_files
                    and (prof.category == cat_name or any(term in prof.path.stem.lower() for term in file_terms))
                ),
                None,
            )
            if chosen is not None:
                clip_dur = min(default_clip, duration - sec) if default_clip else None
                cues.append(
                    SfxCue(
                        profile=chosen,
                        cue_time=round(sec, 3),
                        ai_volume=vol,
                        clip_duration=clip_dur,
                        sync_to_peak=peak_sync,
                        reason=label,
                    )
                )
                used_files.add(chosen.path)
                used_times.append(sec)
                break
        if len(cues) >= max_effects:
            break
    return cues


def plan_title_and_effects(
    html: Path,
    duration: float,
    settings: dict[str, Any],
) -> tuple[str, str, list[SfxCue]]:
    source = html.read_text(encoding="utf-8", errors="replace")
    min_words = max(1, int(settings.get("min_title_words", 9)))
    fallback_title = _fallback_meaningful_title(html, source, min_words=min_words)
    catalog = load_sfx_catalog(enable_ai_listening=True)
    max_effects = _effective_max_sfx(duration, settings)

    explicit_cues: list[SfxCue] = []
    cue_times = _extract_cue_times(source)
    if cue_times and catalog and max_effects > 0:
        usable_cat = [p for p in catalog if p.usable] or catalog
        semantic = {
            "brk": ("impact", "break", "crash", "hit", "boom", "smash"),
            "break": ("impact", "break", "crash", "hit", "boom", "smash"),
            "stow": ("chime", "spark", "shine", "collect", "pickup", "gem", "magic"),
            "sky": ("whoosh", "sweep", "transition", "rise", "wind", "swell"),
            "nine": ("flash", "sweep", "whoosh", "transition"),
        }
        aliases = {
            "impact": semantic["brk"], "collision": semantic["brk"], "fall": semantic["brk"],
            "whoosh": semantic["sky"], "swoosh": semantic["sky"],
            "sparkle": semantic["stow"], "diamond": semantic["stow"],
        }
        used: set[Path] = set()
        for cue, sec in sorted(cue_times.items(), key=lambda item: (item[1], item[0])):
            if sec < 0 or sec >= duration:
                continue
            terms = semantic.get(cue, aliases.get(cue, (cue,)))
            match = next(
                (prof for prof in usable_cat if prof.path not in used and any(t in prof.path.stem.lower() for t in terms)),
                None,
            )
            if match:
                explicit_cues.append(
                    SfxCue(
                        profile=match,
                        cue_time=sec,
                        ai_volume=0.80,
                        sync_to_peak=(match.hit_type == "swell"),
                        reason=f"JS cue.{cue}",
                    )
                )
                used.add(match.path)
            if len(explicit_cues) >= max_effects:
                break

    keys = _discover_api_keys()
    if any(keys.values()):
        profiles_by_name = {prof.path.name: prof for prof in catalog}
        cat_sig = "\n".join(f"{p.path.name}:{p.ai_listened}:{p.usable}" for p in catalog)
        cache_sig = hashlib.sha256(
            (source + "\0" + cat_sig + f"\0{max_effects}\0{duration:.2f}\0{min_words}").encode(
                "utf-8", errors="replace"
            )
        ).hexdigest()
        if cache_sig in _AI_PLAN_CACHE:
            cached_mode, cached_title, cached_cues = _AI_PLAN_CACHE[cache_sig]
            return f"{cached_mode} [cached]", cached_title, list(cached_cues)

        prompt = _build_director_ai_prompt(source, duration, max_effects, catalog, min_words=min_words)

        for gkey in keys["gemini"]:
            res = _query_gemini_director(
                gkey, prompt, profiles_by_name, duration, max_effects, fallback_title, min_words=min_words
            )
            if res:
                mode, ai_title, ai_cues = res
                final_cues = explicit_cues if explicit_cues else (ai_cues if max_effects > 0 else [])
                final_mode = f"{mode} + Explicit JS cues" if explicit_cues else mode
                _AI_PLAN_CACHE[cache_sig] = (final_mode, ai_title, final_cues)
                return final_mode, ai_title, final_cues

        compat_specs = (
            ("xAI", "https://api.x.ai/v1/chat/completions", "grok-3-mini", keys["xai"]),
            ("Groq", "https://api.groq.com/openai/v1/chat/completions", "llama-3.3-70b-versatile", keys["groq"]),
            ("OpenRouter", "https://openrouter.ai/api/v1/chat/completions", "google/gemini-3-flash-preview", keys["openrouter"]),
            ("OpenAI", "https://api.openai.com/v1/chat/completions", "gpt-4o-mini", keys["openai"]),
        )
        for prov_name, url, model_name, key_list in compat_specs:
            for k in key_list:
                res = _query_openai_compat_director(
                    prov_name,
                    url,
                    model_name,
                    k,
                    prompt,
                    profiles_by_name,
                    duration,
                    max_effects,
                    fallback_title,
                    min_words=min_words,
                )
                if res:
                    mode, ai_title, ai_cues = res
                    final_cues = explicit_cues if explicit_cues else (ai_cues if max_effects > 0 else [])
                    final_mode = f"{mode} + Explicit JS cues" if explicit_cues else mode
                    _AI_PLAN_CACHE[cache_sig] = (final_mode, ai_title, final_cues)
                    return final_mode, ai_title, final_cues

    if explicit_cues:
        return "Explicit JS cues", fallback_title, explicit_cues

    if catalog and max_effects > 0:
        offline = _select_effects_offline_smart(source, catalog, duration, max_effects)
        if offline:
            return "Offline smart timeline", fallback_title, offline

    return "none", fallback_title, []


def matching_music(html: Path) -> Path | None:
    direct = sorted(
        (
            p for p in INPUT.iterdir()
            if p.is_file() and p.stem.casefold() == html.stem.casefold() and p.suffix.lower() in AUDIO_EXTS
        ),
        key=lambda p: p.name.lower(),
    )
    if direct:
        return direct[0]
    html_files = list(INPUT.glob("*.html"))
    audio_files = [p for p in INPUT.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
    if len(html_files) == 1 and len(audio_files) == 1:
        return audio_files[0]
    return None


# ================= TRUE-4K DETERMINISTIC BROWSER ENGINE =================
def _build_deterministic_4k_script(target_w: int, target_h: int) -> str:
    return f"""(() => {{
      const TARGET_W = {target_w};
      const TARGET_H = {target_h};
      Object.defineProperty(window, 'devicePixelRatio', {{ configurable: true, get: () => 1 }});

      let virtualNow = 0;
      const baseEpoch = Date.now();
      performance.now = () => virtualNow;
      Date.now = () => Math.round(baseEpoch + virtualNow);

      let nextRafId = 1;
      const rafQueue = new Map();
      window.requestAnimationFrame = (cb) => {{
        const id = nextRafId++;
        rafQueue.set(id, cb);
        return id;
      }};
      window.cancelAnimationFrame = (id) => {{
        rafQueue.delete(id);
      }};

      window.__harnessStep = (deltaMs) => {{
        virtualNow += deltaMs;
        try {{
          const anims = document.getAnimations ? document.getAnimations() : [];
          for (const a of anims) a.currentTime = virtualNow;
        }} catch {{}}
        const batch = Array.from(rafQueue.values());
        rafQueue.clear();
        for (const cb of batch) {{
          cb(virtualNow);
        }}
      }};

      const wDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'width');
      const hDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'height');
      const rawGetContext = HTMLCanvasElement.prototype.getContext;
      const rawSetTransform = CanvasRenderingContext2D.prototype.setTransform;
      const rawResetTransform = CanvasRenderingContext2D.prototype.resetTransform;
      const sbDesc = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, 'shadowBlur');
      const sxDesc = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, 'shadowOffsetX');
      const syDesc = Object.getOwnPropertyDescriptor(CanvasRenderingContext2D.prototype, 'shadowOffsetY');

      const logicalW = new WeakMap();
      const logicalH = new WeakMap();
      const ctxToCanvas = new WeakMap();
      const canvasToCtx = new WeakMap();
      const upgraded = new WeakSet();
      let primaryCanvas = null;

      function isStageCanvas(canvas) {{
        if (canvas === primaryCanvas) return true;
        if (!primaryCanvas && canvas && canvas.isConnected) {{
          primaryCanvas = canvas;
          return true;
        }}
        return false;
      }}

      function getScales(canvas) {{
        if (!canvas || !upgraded.has(canvas)) return {{ sx: 1, sy: 1 }};
        const lw = logicalW.get(canvas) || wDesc.get.call(canvas) || 720;
        const lh = logicalH.get(canvas) || hDesc.get.call(canvas) || 1280;
        const sx = TARGET_W / lw;
        const sy = logicalH.has(canvas) ? (TARGET_H / lh) : sx;
        return {{ sx, sy }};
      }}

      function applyBaseScale(canvas) {{
        const ctx = canvasToCtx.get(canvas);
        if (ctx && upgraded.has(canvas)) {{
          const {{ sx, sy }} = getScales(canvas);
          rawSetTransform.call(ctx, sx, 0, 0, sy, 0, 0);
        }}
      }}

      Object.defineProperty(HTMLCanvasElement.prototype, 'width', {{
        configurable: true,
        get() {{
          return logicalW.has(this) ? logicalW.get(this) : wDesc.get.call(this);
        }},
        set(v) {{
          const num = Math.max(1, Number(v) || 1);
          if (isStageCanvas(this)) {{
            logicalW.set(this, num);
            upgraded.add(this);
            wDesc.set.call(this, TARGET_W);
            applyBaseScale(this);
          }} else {{
            wDesc.set.call(this, num);
          }}
        }}
      }});

      Object.defineProperty(HTMLCanvasElement.prototype, 'height', {{
        configurable: true,
        get() {{
          return logicalH.has(this) ? logicalH.get(this) : hDesc.get.call(this);
        }},
        set(v) {{
          const num = Math.max(1, Number(v) || 1);
          if (isStageCanvas(this)) {{
            logicalH.set(this, num);
            upgraded.add(this);
            hDesc.set.call(this, TARGET_H);
            applyBaseScale(this);
          }} else {{
            hDesc.set.call(this, num);
          }}
        }}
      }});

      HTMLCanvasElement.prototype.getContext = function(type, ...rest) {{
        if (type === '2d' && isStageCanvas(this) && !upgraded.has(this)) {{
          const lw = Math.max(1, wDesc.get.call(this) || 300);
          const lh = Math.max(1, hDesc.get.call(this) || 150);
          logicalW.set(this, lw);
          logicalH.set(this, lh);
          upgraded.add(this);
          wDesc.set.call(this, TARGET_W);
          hDesc.set.call(this, TARGET_H);
        }}
        const ctx = rawGetContext.call(this, type, ...rest);
        if (type === '2d' && ctx && !canvasToCtx.has(this)) {{
          canvasToCtx.set(this, ctx);
          ctxToCanvas.set(ctx, this);
          if (upgraded.has(this)) applyBaseScale(this);
        }}
        return ctx;
      }};

      CanvasRenderingContext2D.prototype.setTransform = function(a, b, c, d, e, f) {{
        const canvas = ctxToCanvas.get(this);
        const {{ sx, sy }} = getScales(canvas);
        if (arguments.length === 1 && a && typeof a === 'object') {{
          return rawSetTransform.call(
            this,
            (a.a ?? 1) * sx, (a.b ?? 0) * sy,
            (a.c ?? 0) * sx, (a.d ?? 1) * sy,
            (a.e ?? 0) * sx, (a.f ?? 0) * sy
          );
        }}
        if (arguments.length === 0) {{
          return rawSetTransform.call(this, sx, 0, 0, sy, 0, 0);
        }}
        return rawSetTransform.call(this, a * sx, b * sy, c * sx, d * sy, e * sx, f * sy);
      }};

      if (rawResetTransform) {{
        CanvasRenderingContext2D.prototype.resetTransform = function() {{
          const canvas = ctxToCanvas.get(this);
          const {{ sx, sy }} = getScales(canvas);
          return rawSetTransform.call(this, sx, 0, 0, sy, 0, 0);
        }};
      }}

      if (sbDesc && sbDesc.set && sbDesc.get) {{
        Object.defineProperty(CanvasRenderingContext2D.prototype, 'shadowBlur', {{
          configurable: true,
          get() {{
            const {{ sx }} = getScales(ctxToCanvas.get(this));
            return sbDesc.get.call(this) / sx;
          }},
          set(v) {{
            const {{ sx }} = getScales(ctxToCanvas.get(this));
            sbDesc.set.call(this, (Number(v) || 0) * sx);
          }}
        }});
      }}

      if (sxDesc && sxDesc.set && sxDesc.get) {{
        Object.defineProperty(CanvasRenderingContext2D.prototype, 'shadowOffsetX', {{
          configurable: true,
          get() {{
            const {{ sx }} = getScales(ctxToCanvas.get(this));
            return sxDesc.get.call(this) / sx;
          }},
          set(v) {{
            const {{ sx }} = getScales(ctxToCanvas.get(this));
            sxDesc.set.call(this, (Number(v) || 0) * sx);
          }}
        }});
      }}

      if (syDesc && syDesc.set && syDesc.get) {{
        Object.defineProperty(CanvasRenderingContext2D.prototype, 'shadowOffsetY', {{
          configurable: true,
          get() {{
            const {{ sy }} = getScales(ctxToCanvas.get(this));
            return syDesc.get.call(this) / sy;
          }},
          set(v) {{
            const {{ sy }} = getScales(ctxToCanvas.get(this));
            syDesc.set.call(this, (Number(v) || 0) * sy);
          }}
        }});
      }}
    }})();"""


# ================= STUDIO-GRADE AUDIO MASTERING (PEAK-SYNC + S-CURVE + PAN) =================
def build_studio_audio_filtergraph(
    duration: float,
    effects: list[SfxCue],
    settings: dict[str, Any],
    music_input_idx: int = 1,
) -> str:
    fade = min(float(settings["music_fade_seconds"]), duration / 4)
    music_vol = float(settings["music_volume"])
    global_sfx_vol = float(settings["effect_volume"])
    target_lufs = max(-24.0, min(-9.0, float(settings.get("target_lufs", -14.0))))
    use_ducking = bool(settings.get("sidechain_ducking", True))

    filters: list[str] = [
        f"[{music_input_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
        f"atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS,"
        f"apad=whole_dur={duration:.3f},atrim=start=0:duration={duration:.3f},"
        f"volume={music_vol:.3f},"
        f"afade=t=in:st=0:d={fade:.3f}:curve=qsin,"
        f"afade=t=out:st={max(0.0, duration - fade):.3f}:d={fade:.3f}:curve=qsin[m]"
    ]

    if not effects:
        filters.append(
            f"[m]loudnorm=I={target_lufs:.1f}:TP=-1.0:LRA=11,"
            f"aresample=48000,atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[a]"
        )
        return ";".join(filters)

    sfx_labels: list[str] = []
    for index, cue in enumerate(effects):
        inp_idx = music_input_idx + 1 + index
        prof = cue.profile
        lead = max(0.0, prof.lead_silence - 0.005)

        # Peak-Aligned Sync: pre-roll swell/whoosh/riser sounds so climax hits right on cue.cue_time
        pre_roll = 0.0
        if cue.sync_to_peak and prof.peak_offset >= 0.06:
            pre_roll = min(prof.peak_offset, 2.2, cue.cue_time)
        start_time = max(0.0, cue.cue_time - pre_roll)

        max_avail = max(0.05, duration - start_time)
        desired_dur = cue.clip_duration if cue.clip_duration else prof.active_duration
        active_dur = max(0.05, min(desired_dur, max_avail))

        cal_linear = 10.0 ** (prof.calibration_db / 20.0)
        final_gain = round(cal_linear * cue.ai_volume * global_sfx_vol, 4)

        chain: list[str] = [
            "aformat=sample_rates=48000:channel_layouts=stereo",
            f"atrim=start={lead:.3f}:duration={active_dur:.3f}",
            "asetpts=PTS-STARTPTS",
        ]
        # Clean muddy sub-bass rumble (<65 Hz) on non-impact effects so music bass stays clear
        if prof.category != "impact":
            chain.append("highpass=f=65")

        # Smooth S-Curve (quarter-sine) ease-in & ease-out
        ease_in = 0.030 if (prof.hit_type in ("swell", "loop") and active_dur > 0.20) else 0.006
        chain.append(f"afade=t=in:st=0:d={ease_in:.3f}:curve=qsin")
        is_trimmed_end = (cue.clip_duration is not None) or (active_dur < prof.active_duration - 0.05)
        if is_trimmed_end and active_dur > 0.20:
            fo_dur = min(0.22, active_dur / 3)
            chain.append(f"afade=t=out:st={max(0.0, active_dur - fo_dur):.3f}:d={fo_dur:.3f}:curve=qsin")

        # Subtle spatial stereo panning (-0.32 left .. +0.32 right)
        if abs(cue.pan) >= 0.03:
            g_left = min(1.15, max(0.55, 1.0 - cue.pan * 0.65))
            g_right = min(1.15, max(0.55, 1.0 + cue.pan * 0.65))
            chain.append(f"pan=stereo|c0={g_left:.3f}*c0|c1={g_right:.3f}*c1")

        delay_ms = max(0, round(start_time * 1000))
        if delay_ms > 0:
            chain.append(f"adelay={delay_ms}:all=1")
        chain.append(f"volume={final_gain}")

        filters.append(f"[{inp_idx}:a]{','.join(chain)}[e{index}]")
        sfx_labels.append(f"[e{index}]")

    if len(sfx_labels) == 1:
        filters.append(
            f"{sfx_labels[0]}apad=whole_dur={duration:.3f},"
            f"atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[sfx_bus]"
        )
    else:
        filters.append(
            f"{''.join(sfx_labels)}amix=inputs={len(sfx_labels)}:duration=longest:normalize=0,"
            f"apad=whole_dur={duration:.3f},atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[sfx_bus]"
        )

    if use_ducking:
        filters.append("[sfx_bus]asplit=2[sfx_sc][sfx_mix]")
        filters.append(
            "[m][sfx_sc]sidechaincompress=threshold=0.028:ratio=3.2:attack=12:release=260:makeup=1[m_duck]"
        )
        mix_pair = "[m_duck][sfx_mix]"
    else:
        mix_pair = "[m][sfx_bus]"

    filters.append(
        f"{mix_pair}amix=inputs=2:duration=first:normalize=0,"
        f"loudnorm=I={target_lufs:.1f}:TP=-1.0:LRA=11,"
        f"aresample=48000,atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[a]"
    )
    return ";".join(filters)


def _build_ffmpeg_pipe_command(
    music: Path,
    temp_target: Path,
    duration: float,
    effects: list[SfxCue],
    settings: dict[str, Any],
    video_title: str,
) -> list[str]:
    fps = int(settings["fps"])
    out_w = int(settings["width"])
    out_h = int(settings["height"])

    inputs = [
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "-framerate", str(fps),
        "-i", "-",
        "-i", str(music),
    ]
    for cue in effects:
        inputs += ["-i", str(cue.profile.path)]

    filter_complex = build_studio_audio_filtergraph(duration, effects, settings, music_input_idx=1)
    _, encoder_args = get_video_encoder_args("auto", 18, "medium")
    vf = f"scale={out_w}:{out_h}:flags=lanczos:in_color_matrix=bt601:out_color_matrix=bt709:out_range=tv"

    return [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        *inputs,
        "-filter_complex", filter_complex,
        "-map", "0:v:0",
        "-map", "[a]",
        "-t", f"{duration:.3f}",
        "-r", str(fps),
        "-vf", vf,
        *encoder_args,
        "-ar", "48000",
        "-c:a", "aac",
        "-b:a", "256k",
        "-metadata", f"title={video_title}",
        "-movflags", "+faststart",
        str(temp_target),
    ]


def render_and_export(
    html: Path,
    music: Path,
    target: Path,
    duration: float,
    effects: list[SfxCue],
    settings: dict[str, Any],
    video_title: str,
) -> None:
    capture_w = int(settings.get("capture_width", settings["width"]))
    capture_h = int(settings.get("capture_height", settings["height"]))
    out_w = int(settings["width"])
    out_h = int(settings["height"])
    fps = int(settings["fps"])
    jpeg_quality = max(0.80, min(1.0, float(settings.get("jpeg_quality", 96)) / 100.0))
    total_frames = max(1, round(duration * fps))
    substeps = 1 if fps >= 20 else max(1, math.ceil(30 / max(1, fps)))
    substep_ms = 1000.0 / (fps * substeps)

    temp_target = PROCESSING / f"{target.stem}.tmp.mp4"
    if temp_target.exists():
        temp_target.unlink()

    ffmpeg_cmd = _build_ffmpeg_pipe_command(music, temp_target, duration, effects, settings, video_title)
    proc = subprocess.Popen(ffmpeg_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    stderr_chunks: list[bytes] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk)

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    frames_written = 0
    report_step = max(1, total_frames // 4)
    t_start = time.perf_counter()

    try:
        with sync_playwright() as p:
            logging.info(
                "Starting True-4K render -> %s (canvas %dx%d -> MP4 %dx%d, %d frames @ %dfps)",
                target.name, capture_w, capture_h, out_w, out_h, total_frames, fps,
            )
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--autoplay-policy=no-user-gesture-required",
                    "--use-gl=angle",
                    "--use-angle=d3d11",
                    "--enable-accelerated-2d-canvas",
                    "--enable-gpu-rasterization",
                    "--ignore-gpu-blocklist",
                ],
            )
            try:
                page = browser.new_page(viewport={"width": 720, "height": 1280, "device_scale_factor": 1})

                def write_frame(_source: Any, encoded: str) -> None:
                    nonlocal frames_written
                    if proc.stdin is None:
                        raise RuntimeError("FFmpeg stdin closed unexpectedly")
                    proc.stdin.write(base64.b64decode(encoded))
                    frames_written += 1
                    if frames_written % report_step == 0 or frames_written == total_frames:
                        pct = round(frames_written * 100 / total_frames)
                        elapsed = time.perf_counter() - t_start
                        logging.info(
                            "Progress %s: %d/%d frames (%d%%, %.1fs elapsed)",
                            target.name, frames_written, total_frames, pct, elapsed,
                        )

                page.expose_binding("saveHarnessFrame", write_frame)
                page.add_init_script(_build_deterministic_4k_script(capture_w, capture_h))
                page.goto(html.resolve().as_uri(), wait_until="load", timeout=60000)

                page.evaluate(
                    """async ({totalFrames, substeps, substepMs, jpegQuality}) => {
                      if (document.fonts && document.fonts.ready) {
                        await document.fonts.ready;
                      }
                      if (typeof window.play === 'function') window.play();
                      const canvas = document.querySelector('canvas');
                      if (!canvas) throw new Error('Animation HTML has no canvas element');

                      let pendingSend = Promise.resolve();
                      const captureFrame = () => new Promise((resolve, reject) => {
                        canvas.toBlob(blob => {
                          if (!blob) return reject(new Error('Canvas JPEG capture failed'));
                          blob.arrayBuffer().then(buffer => {
                            const bytes = new Uint8Array(buffer);
                            let binary = '';
                            for (let i = 0; i < bytes.length; i += 0x8000) {
                              binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
                            }
                            const b64 = btoa(binary);
                            pendingSend = pendingSend.then(() => window.saveHarnessFrame(b64));
                            resolve();
                          }).catch(reject);
                        }, 'image/jpeg', jpegQuality);
                      });

                      window.__harnessStep(0);
                      await captureFrame();
                      for (let f = 1; f < totalFrames; f++) {
                        for (let s = 0; s < substeps; s++) {
                          window.__harnessStep(substepMs);
                        }
                        await captureFrame();
                      }
                      await pendingSend;
                    }""",
                    {
                        "totalFrames": total_frames,
                        "substeps": substeps,
                        "substepMs": substep_ms,
                        "jpegQuality": jpeg_quality,
                    },
                )
            finally:
                browser.close()

        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        rc = proc.wait(timeout=120)
        stderr_thread.join(timeout=5)
        if rc != 0:
            err_msg = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg exited with code {rc}: {err_msg[-2000:]}")
        if not temp_target.exists() or temp_target.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg produced an empty output for {target.name}")
        temp_target.replace(target)
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        if temp_target.exists():
            try:
                temp_target.unlink()
            except OSError:
                pass


def _latest_stamp(paths: list[Path]) -> float:
    stamps = [0.0]
    for p in paths:
        try:
            st = p.stat()
            stamps.append(max(st.st_mtime, st.st_ctime))
        except OSError:
            pass
    return round(max(stamps), 3)


def process(html: Path, settings: dict[str, Any]) -> None:
    music = matching_music(html)
    if music is None:
        logging.warning("No unambiguous same-name (or sole) audio file for %s", html.name)
        return
    if not wait_for_file_ready(html) or not wait_for_file_ready(music):
        return

    sfx_files = [p for p in SFX.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
    api_files = (
        [p for p in APIKEY_DIR.iterdir() if p.is_file() and not p.name.startswith(".")]
        if APIKEY_DIR.is_dir()
        else []
    )
    input_stamp = _latest_stamp([html, music, *sfx_files, *api_files])
    html_key = str(html.resolve())
    if FAILED_INPUTS.get(html_key) == input_stamp:
        return

    manifest = _load_manifest()
    prev_entry = manifest.get(html_key)
    if isinstance(prev_entry, dict) and prev_entry.get("stamp") == input_stamp:
        prev_out = OUTPUT / str(prev_entry.get("output_file", ""))
        if prev_out.is_file() and prev_out.stat().st_size > 0:
            return

    if not bool(settings.get("auto_meaningful_name", True)):
        same_target = OUTPUT / f"{html.stem}.mp4"
        if same_target.exists() and same_target.stat().st_size > 0 and same_target.stat().st_mtime >= input_stamp:
            return

    try:
        duration = animation_duration(html)
        source_mode, video_title, effects = plan_title_and_effects(html, duration, settings)
        target = _resolve_output_target(html, video_title, settings, manifest)

        if isinstance(prev_entry, dict) and prev_entry.get("output_file") and prev_entry["output_file"] != target.name:
            old_out = OUTPUT / str(prev_entry["output_file"])
            if old_out.is_file():
                try:
                    old_out.unlink()
                except OSError:
                    pass

        logging.info(
            "Rendering %s -> '%s' with %s (%.2fs, %d SFX via %s)",
            html.name, target.name, music.name, duration, len(effects), source_mode,
        )
        if effects:
            for idx, cue in enumerate(effects, 1):
                extras: list[str] = [f"{cue.profile.calibration_db:+.1f}dB cal"]
                if cue.profile.lead_silence >= 0.04:
                    extras.append(f"lead_trim={cue.profile.lead_silence:.2f}s")
                if cue.sync_to_peak and cue.profile.peak_offset >= 0.06:
                    extras.append(f"peak_sync=-{min(cue.profile.peak_offset, 2.2, cue.cue_time):.2f}s")
                if cue.clip_duration:
                    extras.append(f"clip={cue.clip_duration:.2f}s")
                if abs(cue.pan) >= 0.03:
                    extras.append(f"pan={cue.pan:+.2f}")
                reason_info = f" — {cue.reason}" if cue.reason else ""
                logging.info(
                    "  SFX %d: %5.2fs | vol=%.2f (%s) | %s%s",
                    idx,
                    cue.cue_time,
                    cue.ai_volume,
                    ", ".join(extras),
                    cue.profile.path.name,
                    reason_info,
                )
        else:
            logging.info("  SFX: None selected (check sound_effects/ or cues)")

        render_and_export(html, music, target, duration, effects, settings, target.stem)
        manifest = _load_manifest()
        manifest[html_key] = {
            "stamp": input_stamp,
            "output_file": target.name,
            "title": target.stem,
            "input_html": html.name,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_manifest(manifest)
        FAILED_INPUTS.pop(html_key, None)
        logging.info("Completed True-4K Studio MP4: %s (%d bytes)", target.name, target.stat().st_size)
    except Exception:
        FAILED_INPUTS[html_key] = input_stamp
        logging.exception("Failed processing %s", html.name)


def main() -> None:
    setup()
    lock = SingleInstanceLock(LOGS / "harness.pid")
    if not lock.acquire():
        logging.error("Animation Harness is already running. Stop it first with Stop Bot.bat or Ctrl+C.")
        return
    # Warm up / build permanent AI Audio Listening Catalog on startup so new SFX are ready immediately
    load_sfx_catalog(enable_ai_listening=True)
    logging.info("Animation Harness is watching %s", INPUT)
    print("Animation Harness is running (True-4K + AI Audio Listening Catalog + Studio Mastering). Put HTML and MP3 in input/.")
    try:
        while True:
            settings = load_settings()
            for html in sorted(INPUT.glob("*.html"), key=lambda p: p.name.lower()):
                try:
                    process(html, settings)
                except Exception:
                    logging.exception("Unexpected error for %s", html.name)
            time.sleep(max(1, int(settings["watch_interval_seconds"])))
    except KeyboardInterrupt:
        logging.info("Animation Harness stopped.")
    finally:
        lock.release()


if __name__ == "__main__":
    main()
