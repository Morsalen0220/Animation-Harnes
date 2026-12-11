# d:\herness\Animation-Harness\Animation-Harnes-main\harness.py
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
LEGACY_ROOT = (
    (ROOT.parent / "Custom-Harness")
    if (ROOT.parent / "Custom-Harness").is_dir()
    else (ROOT.parent.parent / "Custom-Harness")
)
if LEGACY_ROOT.is_dir():
    sys.path.insert(0, str(LEGACY_ROOT))
else:
    # Keep a standalone copy of the shared helper so a GitHub clone can run directly.
    sys.path.insert(0, str(ROOT / "legacy_support"))
from media_utils import (  # Reuse existing harness utilities; keep behavior consistent.
    SingleInstanceLock,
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
SFX_PROBE_VERSION = 2
MANIFEST_PATH = OUTPUT / ".rendered_manifest.json"
LEGACY_MANIFEST_PATH = LOGS / "rendered_manifest.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "width": 2160,
    "height": 3840,
    "capture_width": 2160,
    "capture_height": 3840,
    "capture_format": "png",
    "jpeg_quality": 100,
    "fps": 60,
    "video_bitrate_mbps": 38,
    "keyframe_interval_seconds": 1.0,
    "color_grade": "cinema",
    "audio_bitrate_kbps": 320,
    "auto_meaningful_name": True,
    "min_title_words": 9,
    "target_lufs": -14.0,
    "sidechain_ducking": True,
    "max_sound_effects": 5,
    "music_volume": 0.55,
    "effect_volume": 0.68,
    "music_fade_seconds": 1.2,
    "watch_interval_seconds": 3,
}
_LAST_VALID_SETTINGS: dict[str, Any] = dict(DEFAULT_SETTINGS)

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".aac"}
MAX_SINGLE_SFX_SECONDS = 25.0
REFERENCE_SFX_PEAK_DB = -6.5
AI_LISTEN_BATCH_SIZE = 15

FAILED_INPUTS: dict[str, float] = {}
_AI_PLAN_CACHE: dict[str, tuple[str, str, list[SfxCue]]] = {}
_REJECTED_GEMINI_KEYS: set[str] = set()
_GEMINI_KEY_CURSOR: int = 0


def _mask_api_key(key: str) -> str:
    return f"{key[:9]}...{key[-4:]}" if len(key) > 14 else "***"

GEMINI_LISTEN_MODELS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("gemini-flash-lite-latest", {}),
    ("gemini-2.5-flash", {}),
    ("gemini-3-flash-preview", {"thinkingLevel": "MINIMAL"}),
)

GEMINI_MODELS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("gemini-3-flash-preview", {"thinkingLevel": "LOW"}),
    ("gemini-2.5-flash", {}),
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
    single_hit_dur: float | None = None
    category: str = "general"
    hit_type: str = "instant"
    usable: bool = True
    mood: str = ""
    description: str = ""
    ai_listened: bool = False

    @property
    def active_duration(self) -> float:
        raw_active = max(0.05, self.duration - self.lead_silence)
        if self.single_hit_dur is not None and self.hit_type != "loop":
            raw_active = min(raw_active, max(0.12, self.single_hit_dur))
        return round(raw_active, 2)

    @property
    def calibration_db(self) -> float:
        return max(-14.0, min(12.0, round(REFERENCE_SFX_PEAK_DB - self.max_db, 2)))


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


def _probe_audio_duration(audio_path: Path | None) -> float | None:
    if audio_path is None or not audio_path.is_file():
        return None
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        val = float((res.stdout or "").strip())
        if 1.0 <= val <= 600.0:
            return round(val, 3)
    except Exception:
        pass
    return None


def animation_duration(path: Path, music: Path | None = None) -> float:
    source = path.read_text(encoding="utf-8", errors="replace")
    sec_patterns = (
        r"\b(?:DURATION|TOTAL_DURATION|VIDEO_DURATION|DURATION_SEC|DURATION_SECONDS|LOOP_DURATION|TOTAL_SECONDS|TOTAL_TIME)\s*=\s*(\d+(?:\.\d+)?)",
    )
    for pat in sec_patterns:
        match = re.search(pat, source)
        if match:
            val = float(match.group(1))
            if val >= 500.0:
                return max(1.0, round(val / 1000.0, 3))
            return max(1.0, val)

    ms_match = re.search(r"\b(?:DURATION_MS|TOTAL_MS|LOOP_MS|VIDEO_MS)\s*=\s*(\d+(?:\.\d+)?)", source)
    if ms_match:
        return max(1.0, round(float(ms_match.group(1)) / 1000.0, 3))

    stem_match = re.search(r"(?:^|[_\-\s])(\d{1,3})s(?:[_\-\s]|$)", path.stem, flags=re.IGNORECASE)
    if stem_match:
        return max(1.0, float(stem_match.group(1)))

    music_dur = _probe_audio_duration(music)
    if music_dur is not None:
        return max(1.0, music_dur)

    return 30.0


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

    caption_match = re.search(r"\bCAPTIONS\s*=\s*\[(.*?)\]", source, flags=re.DOTALL)
    if caption_match:
        for cap in re.findall(r'["\']([^"\']{6,80})["\']', caption_match.group(1)):
            clean_cap = " ".join(cap.split())
            if clean_cap and clean_cap.casefold() not in " ".join(parts).casefold():
                parts.append(clean_cap)
            if len(" ".join(parts).split()) >= min_words:
                break

    if len(" ".join(parts).split()) < min_words:
        for txt in re.findall(r'fillText\(\s*["\']([^"\']{8,60})["\']', source):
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
    key_dirs = [APIKEY_DIR]
    legacy_key_dir = LEGACY_ROOT / "apikey"
    if legacy_key_dir.is_dir() and legacy_key_dir.resolve() != APIKEY_DIR.resolve():
        key_dirs.append(legacy_key_dir)

    claimed: set[str] = set()
    for key_dir in key_dirs:
        if not key_dir.is_dir():
            continue
        for file_path in sorted(key_dir.iterdir(), key=lambda p: p.name.lower()):
            if not file_path.is_file() or file_path.name.startswith("."):
                continue
            try:
                raw_text = file_path.read_text(encoding="utf-8-sig", errors="replace")
            except OSError:
                continue

            active_lines = [
                ln.strip()
                for ln in raw_text.splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            text = "\n".join(active_lines)
            if not text:
                continue

            for key in re.findall(r"AIza[0-9A-Za-z_-]{25,}", text):
                if key not in found["gemini"] and key not in _REJECTED_GEMINI_KEYS:
                    found["gemini"].append(key)
                claimed.add(key)
            for key in re.findall(r"AQ\.[0-9A-Za-z._-]{25,}", text):
                if key not in found["gemini"] and key not in _REJECTED_GEMINI_KEYS:
                    found["gemini"].append(key)
                claimed.add(key)
            for key in re.findall(r"xai-[0-9A-Za-z_-]{20,}", text):
                if key not in found["xai"]:
                    found["xai"].append(key)
                claimed.add(key)
            for key in re.findall(r"gsk_[0-9A-Za-z_-]{20,}", text):
                if key not in found["groq"]:
                    found["groq"].append(key)
                claimed.add(key)
            for key in re.findall(r"sk-or-[0-9A-Za-z_-]{20,}", text):
                if key not in found["openrouter"]:
                    found["openrouter"].append(key)
                claimed.add(key)
            for key in re.findall(r"sk-(?!or-|ant-)[0-9A-Za-z_-]{20,}", text):
                if key not in found["openai"]:
                    found["openai"].append(key)
                claimed.add(key)

            for raw_tok in re.split(r"[,;\s]+", text):
                tok = raw_tok.strip().strip("\"'")
                if "=" in tok and not tok.startswith(("AIza", "AQ.")):
                    tok = tok.split("=", 1)[1].strip().strip("\"'")
                if (
                    len(tok) >= 24
                    and tok not in claimed
                    and not tok.startswith(("sk-ant-", "http://", "https://"))
                    and re.fullmatch(r"[0-9A-Za-z._-]+", tok)
                ):
                    if tok not in found["gemini"] and tok not in _REJECTED_GEMINI_KEYS:
                        found["gemini"].append(tok)
                    claimed.add(tok)

    return found


def _probe_single_sfx_pcm(path: Path) -> dict[str, Any]:
    """
    Fast PCM 16kHz mono measurement of:
      - duration, peak dB, RMS dB
      - relative-dB leading silence (immune to -42dB YouTube/room background hiss)
      - single-hit isolation (trims multi-variation SFX pack files before hit #2)
      - climax peak offset within the active first hit
    """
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
            return {
                "probe_ver": SFX_PROBE_VERSION,
                "duration": 1.0,
                "max_db": -6.0,
                "mean_db": -18.0,
                "lead_silence": 0.0,
                "peak_offset": 0.0,
                "single_hit_dur": None,
            }

        samples = array.array("h")
        samples.frombytes(raw[:n_bytes])
        if sys.byteorder != "little":
            samples.byteswap()

        n_samples = len(samples)
        dur = round(n_samples / sr, 3)
        if dur > MAX_SINGLE_SFX_SECONDS:
            return {
                "probe_ver": SFX_PROBE_VERSION,
                "duration": dur,
                "max_db": 0.0,
                "mean_db": -14.0,
                "lead_silence": 0.0,
                "peak_offset": 0.0,
                "single_hit_dur": None,
            }

        n_wins = max(1, n_samples // win)
        win_peaks: list[int] = []
        win_rms_sq: list[float] = []
        overall_peak = 1
        total_sq = 0.0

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
            win_peaks.append(w_peak)
            win_rms_sq.append(w_sq / len(chunk))

        onset_thresh = max(260, int(overall_peak * (10.0 ** (-28.0 / 20.0))))
        lead_win = next((i for i, pk in enumerate(win_peaks) if pk >= onset_thresh), 0)
        start_w = max(0, lead_win - 1)
        lead_sil = round(start_w * 0.020, 3)
        if lead_sil >= dur - 0.05:
            lead_sil = 0.0
            start_w = 0

        single_hit_dur: float | None = None
        hit_high_thresh = max(520, int(overall_peak * (10.0 ** (-8.5 / 20.0))))
        valley_thresh = min(int(32768 * (10.0 ** (-24.0 / 20.0))), int(overall_peak * (10.0 ** (-17.0 / 20.0))))
        first_loud_w = next((w for w in range(start_w, n_wins) if win_peaks[w] >= hit_high_thresh), None)
        valley_end_w: int | None = None
        if first_loud_w is not None and dur >= 0.85:
            w = first_loud_w + 3
            while w < n_wins - 4:
                if all(win_peaks[w + k] <= valley_thresh for k in range(4)):
                    second_hit_w = next(
                        (j for j in range(w + 4, n_wins) if win_peaks[j] >= hit_high_thresh),
                        None,
                    )
                    if second_hit_w is not None:
                        valley_end_w = w + 2
                        cand_dur = round((valley_end_w - start_w) * 0.020, 3)
                        if cand_dur >= 0.14:
                            single_hit_dur = cand_dur
                    break
                w += 1

        search_limit = valley_end_w if valley_end_w is not None else min(n_wins, start_w + 250)
        end_w = max(start_w + 1, min(n_wins, search_limit))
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
            "probe_ver": SFX_PROBE_VERSION,
            "duration": dur,
            "max_db": max_db,
            "mean_db": mean_db,
            "lead_silence": lead_sil,
            "peak_offset": peak_offset,
            "single_hit_dur": single_hit_dur,
        }
    except Exception:
        return {
            "probe_ver": SFX_PROBE_VERSION,
            "duration": 1.5,
            "max_db": -6.0,
            "mean_db": -18.0,
            "lead_silence": 0.0,
            "peak_offset": 0.0,
            "single_hit_dur": None,
        }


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
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            gen_cfg: dict[str, Any] = {"responseMimeType": "application/json", "temperature": 0.1}
            if thinking_cfg:
                gen_cfg["thinkingConfig"] = thinking_cfg
            payload = json.dumps({"contents": [{"parts": parts}], "generationConfig": gen_cfg}).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                method="POST",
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
                    _REJECTED_GEMINI_KEYS.add(api_key)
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
        if (
            not isinstance(rec, dict)
            or rec.get("sig") != sig
            or "peak_offset" not in rec
            or rec.get("probe_ver") != SFX_PROBE_VERSION
        ):
            to_probe.append(p)

    db_dirty = False
    if to_probe:
        logging.info("Measuring acoustic peaks, true onset & single-hit bounds for %d sound effect(s)...", len(to_probe))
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
                for start_i in range(0, total_to_listen, AI_LISTEN_BATCH_SIZE):
                    global _GEMINI_KEY_CURSOR
                    if start_i > 0:
                        time.sleep(1.2)
                    batch = encoded_pairs[start_i : start_i + AI_LISTEN_BATCH_SIZE]
                    heard: dict[str, dict[str, Any]] = {}
                    active_gkeys = [k for k in gemini_keys if k not in _REJECTED_GEMINI_KEYS]
                    if not active_gkeys:
                        break
                    for offset in range(len(active_gkeys)):
                        idx = (_GEMINI_KEY_CURSOR + offset) % len(active_gkeys)
                        gkey = active_gkeys[idx]
                        heard = _listen_batch_with_gemini(gkey, batch)
                        if heard:
                            _GEMINI_KEY_CURSOR = idx + 1
                            break
                    if not heard:
                        logging.warning("AI listening paused early; remaining files will retry next run.")
                        break
                    for fname, ai_meta in heard.items():
                        if fname in db:
                            db[fname].update(ai_meta)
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
        raw_shd = rec.get("single_hit_dur")
        shd = float(raw_shd) if isinstance(raw_shd, (int, float)) else None
        profiles.append(
            SfxProfile(
                path=p,
                duration=dur,
                max_db=float(rec.get("max_db", -6.0)),
                mean_db=float(rec.get("mean_db", -18.0)),
                lead_silence=float(rec.get("lead_silence", 0.0)),
                peak_offset=float(rec.get("peak_offset", 0.0)),
                single_hit_dur=shd,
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
def _extract_story_and_timeline_digest(source: str, max_chars: int = 42000) -> str:
    """
    Build a high-precision code & global-timeline digest for the AI Sound Director,
    converting every scene-relative local timestamp (`localT = t - 6.0`, `snapLocal = 3.5`,
    `localT >= 0.85`, `smoothstep(3.3, 5.2, localT)`) into explicit `EXACT_GLOBAL_SEC` notes.
    """
    no_style = re.sub(r"<style\b[^>]*>.*?</style>", "", source, flags=re.IGNORECASE | re.DOTALL)
    skip_re = re.compile(
        r"^\s*ctx\.(?:moveTo|lineTo|bezierCurveTo|quadraticCurveTo|arc|arcTo|ellipse|rect|beginPath|closePath|stroke|fill|save|restore|clip|strokeStyle|fillStyle|lineWidth|shadowColor|shadowBlur|globalAlpha)\b"
        r"|^\s*\w+\.addColorStop\("
        r"|^\s*(?:lThigh|rThigh|lShin|rShin|lUpperA|rUpperA|lForeA|rForeA)\s*="
    )
    func_decl_re = re.compile(r"^\s*function\s+(\w+)\s*\(")
    local_offset_re = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*t\s*-\s*(\d+(?:\.\d+)?)\b")
    local_zero_re = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*t\s*;")
    local_const_re = re.compile(r"^\s*(?:const|let)\s+([A-Za-z_]\w*)\s*=\s*(\d+(?:\.\d+)?)\s*;")
    non_time_const_re = re.compile(
        r"(?:x|y|w|h|r|radius|scale|alpha|speed|spd|len|width|height|size|count|step|idx|ang|rot|phase|aura|color|rgb|mix)$",
        re.IGNORECASE,
    )

    kept: list[str] = []
    current_base: float | None = None
    current_var = ""
    scene_vars: dict[str, float] = {}

    for idx, line in enumerate(no_style.splitlines(), 1):
        stripped = line.strip()
        if not stripped or skip_re.match(stripped):
            continue

        m_fn = func_decl_re.match(stripped)
        if m_fn:
            current_base = None
            current_var = ""
            scene_vars = {}

        m_off = local_offset_re.search(stripped)
        m_zero = local_zero_re.search(stripped) if not m_off else None
        if m_off:
            current_var = m_off.group(1)
            current_base = float(m_off.group(2))
            scene_vars = {}
            stripped += f"  /* SCENE_START = {current_base:.2f}s; global_sec = {current_base:.2f} + {current_var} */"
        elif m_zero:
            current_var = m_zero.group(1)
            current_base = 0.0
            scene_vars = {}
            stripped += f"  /* SCENE_START = 0.00s; global_sec = {current_var} */"
        elif current_var and current_base is not None:
            notes: list[str] = []
            m_lc = local_const_re.match(stripped)
            if m_lc:
                vname, vval_s = m_lc.group(1), m_lc.group(2)
                vval = float(vval_s)
                if 0.0 < vval <= 20.0 and not non_time_const_re.search(vname):
                    scene_vars[vname] = vval
                    notes.append(f"{vname} -> EXACT_GLOBAL_SEC = {current_base + vval:.2f}s")

            m_rel = re.search(rf"\b(\w+)\s*=\s*{re.escape(current_var)}\s*-\s*(\d+(?:\.\d+)?)\b", stripped)
            if m_rel:
                sub_val = float(m_rel.group(2))
                notes.append(f"EXACT_GLOBAL_SEC = {current_base + sub_val:.2f}s")

            for cmp_m in re.finditer(
                rf"\b{re.escape(current_var)}\s*(?:>=|>|<=|<|===|==)\s*([A-Za-z_]\w*|\d+(?:\.\d+)?)\b",
                stripped,
            ):
                tok = cmp_m.group(1)
                val = scene_vars.get(tok) if not tok[0].isdigit() else float(tok)
                if val is not None and 0.0 <= val <= 20.0:
                    g_sec = f"{current_base + val:.2f}s"
                    if g_sec not in " ".join(notes):
                        notes.append(f"EXACT_GLOBAL_SEC = {g_sec}")

            m_ss = re.search(
                rf"smoothstep\(\s*(\d+(?:\.\d+)?)\s*,\s*(\d+(?:\.\d+)?)\s*,\s*{re.escape(current_var)}\s*\)",
                stripped,
            )
            if m_ss:
                s1, s2 = float(m_ss.group(1)), float(m_ss.group(2))
                notes.append(f"EXACT_GLOBAL_RANGE = {current_base + s1:.2f}s..{current_base + s2:.2f}s")

            if notes:
                stripped += f"  /* {'; '.join(notes)} */"

        kept.append(f"L{idx}: {stripped}")

    digest = "\n".join(kept)
    if len(digest) <= max_chars:
        return digest
    head = digest[:6000]
    tail = digest[-(max_chars - 6050) :]
    return f"{head}\n...\n{tail}"


def _effective_max_sfx(duration: float, settings: dict[str, Any]) -> int:
    configured = max(0, int(settings["max_sound_effects"]))
    if configured == 0:
        return 0
    if duration >= 25.0:
        return min(7, max(configured, 6))
    return configured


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
    min_cues = min(max_effects, 3 if duration < 22.0 else 5)

    return (
        "You are an Academy-level film sound designer syncing sound effects to a frame-accurate HTML5 Canvas animation.\n"
        "TARGET BALANCE (MEDIUM-CLEAR): Background music is playing, and every sound effect must match the EXACT physical "
        "object, environment, and timestamp seen on screen — never random or mismatched sounds.\n\n"
        f"Analyze the HTML5 Canvas animation below (total duration = {duration:.2f} seconds) and return:\n"
        f"1) `video_title`: A meaningful, natural English story title containing AT LEAST {min_words} WORDS "
        f"({min_words} to {max_words} words, Title Case, plain words without punctuation or .mp4) capturing the "
        "video's core topic, emotion, or life lesson — e.g.:\n"
        "   'Letting Go Of Past Weight Allows You To Rise And Shine'\n"
        "   'True Love Always Needs Equal Effort From Both Partners Every Day'\n"
        f"   CRITICAL: `video_title` MUST have {min_words} or more separate words! No technical words (Stickman, 15s, 30s, Canvas, HTML).\n"
        f"2) `cues`: Between {min_cues} and {max_effects} frame-accurate, physically matching sound effects from AVAILABLE_SFX_CATALOG "
        "covering the true visual action events across the entire video.\n\n"
        "STRICT VISUAL-TO-AUDIO SYNC RULES:\n"
        "- MATCH PHYSICAL REALITY & ENVIRONMENT: Choose sounds that literally match the material and setting on screen! "
        "For example: underwater bubbles/waves for underwater sinking or swimming (`bubbling water`, `Underwater_Wave`, "
        "`Water_bubbles_Whoosh`); heavy thud/dirt fall when landing on ground/seabed; metallic/chain impact or break when "
        "chains snap (`dark impact 1 (chain)`, `chains rattle`, `dark impact 4 (metallic)`); water splash/bubble whoosh when "
        "breaking a water surface; magical chime/shimmer when golden aura/stars/hearts glow; fire crackle ONLY when actual fire "
        "is drawn; typing ONLY for typewriter text; NEVER put anime sword fights, gun clicks, or generic loud whooshes on calm "
        "fade-ins or caption text!\n"
        "- SYNC TO REAL ACTION TIMESTAMPS (`EXACT_GLOBAL_SEC`), NOT CAPTION FADES: Ignore helper functions like `drawCaption()` "
        "or black fade-in (`0.0s–0.7s`). Anchor every cue to an exact visual action timestamp (`SCENE_START + local_event_time`, "
        "annotated in comments as `EXACT_GLOBAL_SEC`). Distribute cues across all scenes of the animation, spaced at least 1.5s apart.\n"
        "- NO LONG DRONES OR HARSH NOISE: Avoid 6+ second dark horror drones (`brain damage.mp3`), memes, screams, or static. "
        "For ambient/looping textures (`bubbling water`, `fire`, `typing`), set `clip_sec` between `1.8` and `3.0` seconds.\n"
        f"- Every `sec` MUST satisfy 0.30 <= sec < {max(0.4, duration - 0.25):.2f}. Leading silence is already trimmed.\n"
        "- Copy `file` VERBATIM (only the exact filename before ` | `, including extension) from AVAILABLE_SFX_CATALOG.\n"
        "- Set `sync_to_peak`: `true` ONLY when `hit_type` is `swell` (e.g. a rising bubble-whoosh or riser building up so its peak "
        "hits right at `sec`, such as water surface breach or shockwave); set `false` for `instant` impacts/clicks/chimes and `loop` textures.\n"
        "- Set `volume` (0.55 to 0.85): 0.55-0.65 for ambient water/typing/fire textures, 0.65-0.75 for chimes/sparkles/whooshes, "
        "and 0.78-0.85 for key physical impacts, chain breaks, and surface splashes.\n"
        "- Set `pan` (-0.18 to +0.18): subtle stereo placement matching character X position, or 0.0 for center.\n\n"
        "Return ONLY valid JSON:\n"
        "{\n"
        '  "video_title": "Minimum Nine Words Meaningful English Video Story Title Here Today",\n'
        '  "cues": [\n'
        '    {"sec": 6.85, "file": "exact_name.wav", "volume": 0.76, "clip_sec": null, "sync_to_peak": false, "pan": -0.05, "reason": "hero lands on seabed"}\n'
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
        if prof is None or not prof.usable or prof.path in used:
            continue
        try:
            sec = float(item.get("sec", -1))
        except (TypeError, ValueError):
            continue
        if sec < 0.0 or sec >= duration - 0.08:
            continue

        try:
            ai_vol = max(0.48, min(0.88, float(item.get("volume", 0.68))))
        except (TypeError, ValueError):
            ai_vol = 0.68

        if any(abs(sec - existing.cue_time) < 1.2 for existing in cues):
            continue

        try:
            pan = max(-0.32, min(0.32, float(item.get("pan", 0.0))))
        except (TypeError, ValueError):
            pan = 0.0

        req_sync = bool(item.get("sync_to_peak", False))
        if prof.hit_type == "loop":
            sync_peak = False
        elif prof.hit_type == "swell":
            sync_peak = req_sync or prof.category in ("whoosh", "riser")
        else:
            sync_peak = req_sync and prof.category in ("whoosh", "riser") and prof.peak_offset <= 0.85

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


def _query_gemini_director_pool(
    gemini_keys: list[str],
    prompt: str,
    profiles_by_name: dict[str, SfxProfile],
    duration: float,
    max_effects: int,
    fallback_title: str,
    min_words: int = 9,
) -> tuple[str, str, list[SfxCue]] | None:
    """
    Query Gemini Sound Director using round-robin rotation across all newline/comma-separated keys
    in `apikey/*.txt`. Immediately fails over to the next key on HTTP 401/403/429/503 without stalling.
    """
    global _GEMINI_KEY_CURSOR
    last_err = ""

    for sweep in range(2):
        active_keys = [k for k in gemini_keys if k not in _REJECTED_GEMINI_KEYS]
        if not active_keys:
            return None

        saw_transient = False
        n_keys = len(active_keys)
        start_cursor = _GEMINI_KEY_CURSOR

        for model, thinking_cfg in GEMINI_MODELS:
            active_keys = [k for k in gemini_keys if k not in _REJECTED_GEMINI_KEYS]
            if not active_keys:
                return None
            n_keys = len(active_keys)

            for offset in range(n_keys):
                k_idx = (start_cursor + offset) % n_keys
                api_key = active_keys[k_idx]
                if api_key in _REJECTED_GEMINI_KEYS:
                    continue
                masked = _mask_api_key(api_key)
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                gen_cfg: dict[str, Any] = {"responseMimeType": "application/json", "temperature": 0.1}
                if thinking_cfg:
                    gen_cfg["thinkingConfig"] = thinking_cfg
                payload = json.dumps(
                    {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": gen_cfg}
                ).encode("utf-8")
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=45) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought"))
                    if not text:
                        continue
                    title, cues = _parse_director_ai_json(
                        text, profiles_by_name, duration, max_effects, fallback_title, min_words=min_words
                    )
                    if cues:
                        rem = [k for k in gemini_keys if k not in _REJECTED_GEMINI_KEYS]
                        _GEMINI_KEY_CURSOR = ((rem.index(api_key) + 1) % len(rem)) if (rem and api_key in rem) else 0
                        return f"AI ({model} | key {masked})", title, cues
                except urllib.error.HTTPError as exc:
                    err_body = ""
                    try:
                        err_json = json.loads(exc.read().decode("utf-8", errors="replace"))
                        err_body = str(err_json.get("error", {}).get("message", ""))[:180]
                    except Exception:
                        err_body = ""
                    last_err = f"{model} [{masked}] HTTP {exc.code}: {err_body}"
                    if exc.code in (401, 403) or (exc.code == 400 and "api key" in err_body.lower()):
                        _REJECTED_GEMINI_KEYS.add(api_key)
                        logging.warning(
                            "Skipping rejected Gemini key (%s, HTTP %d)%s",
                            masked,
                            exc.code,
                            f": {err_body}" if err_body else ".",
                        )
                        continue
                    if exc.code in (429, 500, 502, 503, 504):
                        saw_transient = True
                        logging.info(
                            "Gemini key (%s) hit HTTP %d on %s; rotating to next key...",
                            masked,
                            exc.code,
                            model,
                        )
                        continue
                except Exception as exc:
                    saw_transient = True
                    last_err = f"{model} [{masked}] {type(exc).__name__}: {exc}"
                    logging.debug("Gemini request error (%s): %s", masked, last_err)
                    continue

        if sweep == 0 and saw_transient and any(k not in _REJECTED_GEMINI_KEYS for k in gemini_keys):
            logging.info("All active Gemini keys busy/rate-limited; waiting 8s before retry sweep...")
            time.sleep(8)

    if last_err:
        logging.warning("Gemini Sound Director unavailable across all keys (%s).", last_err)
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
            "User-Agent": "AnimationHarness/4.3",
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
        if cues:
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
    """Scene-aware offline fallback that resolves `localT = t - base` and matches physical actions."""
    usable_cat = [p for p in catalog if p.usable] or catalog
    rules: list[tuple[str, tuple[str, ...], tuple[str, ...], str | None, float, float | None, bool]] = [
        ("chain / metallic break", ("snap", "chain", "shatter", "cage"), ("dark impact 1 (chain)", "dark impact 4 (metallic)", "chains rattle", "glass break 01"), None, 0.82, None, False),
        ("water splash / breach", ("splash", "breach", "foam"), ("water_bubbles_whoosh", "underwater_wave", "water magic"), None, 0.78, None, True),
        ("underwater bubbles", ("underwater", "swim_bubbles", "seabed"), ("bubbling water", "underwater_wave"), None, 0.58, 2.4, False),
        ("ground / seabed landing", ("silt", "landing", "impact", "smash", "crash", "explode"), ("body fall on dirt", "another impact", "01 boom"), "impact", 0.78, None, False),
        ("speech bubble", ("drawspeechbubble", "speech"), ("ui-pop", "notification 01", "notification 02"), "ui_pop", 0.64, None, False),
        ("typewriter text", ("typewriter", "fulltext.slice"), ("typewriter", "keyboard typing", "tuping"), "typing", 0.52, 2.2, False),
        ("fire flare", ("flare", "campfire", "fireintensity"), ("debris crackle", "burning fire", "crackle"), "fire", 0.66, 2.5, False),
        ("golden aura / sparkle", ("goldmix", "golden_motes", "drawheart", "hearts", "sparkle", "shine"), ("01 magic wand", "anime shine", "bell chimes", "shimmer"), "chime_sparkle", 0.66, None, False),
    ]

    func_blocks = re.split(r"(?=^\s*function\s+\w+\s*\()", source, flags=re.MULTILINE)
    time_hits: list[tuple[float, str]] = []

    for block in func_blocks:
        fn_m = re.match(r"^\s*function\s+(\w+)\s*\(", block)
        fn_name = fn_m.group(1).lower() if fn_m else ""
        if any(skip_fn in fn_name for skip_fn in ("drawcaption", "drawvignette", "drawstickman", "mulberry")):
            continue

        m_base = re.search(r"\b(?:const|let|var)\s+(\w+)\s*=\s*t\s*-\s*(\d+(?:\.\d+)?)\b", block)
        m_zero = re.search(r"\b(?:const|let|var)\s+(\w+)\s*=\s*t\s*;", block) if not m_base else None
        if m_base:
            t_var, base_sec = m_base.group(1), float(m_base.group(2))
        elif m_zero:
            t_var, base_sec = m_zero.group(1), 0.0
        else:
            t_var, base_sec = "t", 0.0

        local_consts: dict[str, float] = {}
        for cm in re.finditer(r"\b(?:const|let)\s+([A-Za-z_]\w*)\s*=\s*(\d+(?:\.\d+)?)\s*;", block):
            val = float(cm.group(2))
            if 0.0 < val <= 20.0:
                local_consts[cm.group(1)] = val

        if "render" in fn_name and base_sec >= 0.0:
            time_hits.append((max(0.6, base_sec + 0.6), block[:500].lower()))

        for m in re.finditer(
            rf"(?:\b{re.escape(t_var)}\s*(?:>=|>|===)\s*([A-Za-z_]\w*|\d+(?:\.\d+)?)|smoothstep\(\s*(\d+(?:\.\d+)?)\s*,[^)]*?,\s*{re.escape(t_var)}\s*\))",
            block,
        ):
            tok = m.group(1) or m.group(2)
            if not tok:
                continue
            local_val = local_consts.get(tok) if not tok[0].isdigit() else float(tok)
            if local_val is None:
                continue
            g_sec = base_sec + local_val
            if 0.35 <= g_sec < duration - 0.25:
                s_i = max(0, m.start() - 160)
                e_i = min(len(block), m.end() + 260)
                time_hits.append((g_sec, block[s_i:e_i].lower()))

    cues: list[SfxCue] = []
    used_files: set[Path] = set()
    used_times: list[float] = []

    for sec, window in sorted(time_hits, key=lambda item: item[0]):
        if any(abs(sec - prev) < 1.4 for prev in used_times):
            continue
        for label, triggers, file_terms, cat_name, vol, default_clip, peak_sync in rules:
            if not any(tok in window for tok in triggers):
                continue
            chosen = next(
                (
                    prof for prof in usable_cat
                    if prof.path not in used_files
                    and any(term in prof.path.stem.lower() for term in file_terms)
                ),
                None,
            )
            if chosen is None and cat_name:
                chosen = next(
                    (prof for prof in usable_cat if prof.path not in used_files and prof.category == cat_name),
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
                        sync_to_peak=(peak_sync and chosen.hit_type == "swell"),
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
        cat_sig = "\n".join(f"{p.path.name}:{p.ai_listened}:{p.usable}:{p.lead_silence}:{p.active_duration}" for p in catalog)
        cache_sig = hashlib.sha256(
            (source + "\0" + cat_sig + f"\0{max_effects}\0{duration:.2f}\0{min_words}").encode(
                "utf-8", errors="replace"
            )
        ).hexdigest()
        if cache_sig in _AI_PLAN_CACHE:
            cached_mode, cached_title, cached_cues = _AI_PLAN_CACHE[cache_sig]
            return f"{cached_mode} [cached]", cached_title, list(cached_cues)

        prompt = _build_director_ai_prompt(source, duration, max_effects, catalog, min_words=min_words)

        if keys["gemini"]:
            res = _query_gemini_director_pool(
                keys["gemini"], prompt, profiles_by_name, duration, max_effects, fallback_title, min_words=min_words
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

      let nextTimerId = 1;
      const timers = new Map();
      window.setTimeout = (fn, delay = 0, ...args) => {{
        const id = nextTimerId++;
        timers.set(id, {{ fn, due: virtualNow + Math.max(0, Number(delay) || 0), interval: null, args }});
        return id;
      }};
      window.clearTimeout = (id) => {{ timers.delete(id); }};
      window.setInterval = (fn, delay = 0, ...args) => {{
        const id = nextTimerId++;
        const iv = Math.max(1, Number(delay) || 16);
        timers.set(id, {{ fn, due: virtualNow + iv, interval: iv, args }});
        return id;
      }};
      window.clearInterval = (id) => {{ timers.delete(id); }};

      window.__harnessStep = (deltaMs) => {{
        virtualNow += deltaMs;
        for (const [id, t] of Array.from(timers.entries())) {{
          if (!timers.has(id)) continue;
          if (t.due <= virtualNow + 1e-6) {{
            if (t.interval !== null) {{
              t.due += t.interval;
            }} else {{
              timers.delete(id);
            }}
            try {{
              if (typeof t.fn === 'function') t.fn(...t.args);
            }} catch {{}}
          }}
        }}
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


# ================= STUDIO-GRADE AUDIO MASTERING (FULL-DURATION BED + PEAK-SYNC) =================
def build_studio_audio_filtergraph(
    duration: float,
    effects: list[SfxCue],
    settings: dict[str, Any],
    music_input_idx: int = 1,
) -> str:
    fade = min(float(settings["music_fade_seconds"]), duration / 4)
    tail_fade = min(0.55, fade, duration / 10)
    music_vol = float(settings["music_volume"])
    global_sfx_vol = float(settings["effect_volume"])
    target_lufs = max(-24.0, min(-9.0, float(settings.get("target_lufs", -14.0))))
    use_ducking = bool(settings.get("sidechain_ducking", True))

    filters: list[str] = [
        f"anullsrc=r=48000:cl=stereo,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS[m_bed]",
        f"[{music_input_idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,"
        f"atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[m_raw]",
        f"[m_bed][m_raw]amix=inputs=2:duration=first:normalize=0,"
        f"atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS,"
        f"volume={music_vol:.3f},"
        f"afade=t=in:st=0:d={fade:.3f}:curve=qsin,"
        f"afade=t=out:st={max(0.0, duration - fade):.3f}:d={fade:.3f}:curve=qsin[m]",
    ]

    if not effects:
        filters.append(
            f"[m]apad=pad_dur=3.5,"
            f"loudnorm=I={target_lufs:.1f}:TP=-1.0:LRA=11,"
            f"aresample=48000,atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=out:st={max(0.0, duration - tail_fade):.3f}:d={tail_fade:.3f}:curve=qsin[a]"
        )
        return ";".join(filters)

    filters.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{duration:.3f},asetpts=PTS-STARTPTS[sfx_bed]")
    sfx_labels: list[str] = []
    for index, cue in enumerate(effects):
        inp_idx = music_input_idx + 1 + index
        prof = cue.profile
        lead = max(0.0, prof.lead_silence - 0.005)
        extra_trim = 0.0

        pre_roll = 0.0
        if cue.sync_to_peak and prof.peak_offset >= 0.06:
            target_offset = min(prof.peak_offset, max(0.06, prof.active_duration - 0.08))
            pre_roll = min(target_offset, 2.2, cue.cue_time)
            if target_offset > pre_roll + 0.02:
                extra_trim = min(target_offset - pre_roll, max(0.0, prof.active_duration - 0.18))
        elif not cue.sync_to_peak and prof.hit_type == "instant" and 0.10 <= prof.peak_offset <= 0.42:
            pre_roll = min(prof.peak_offset * 0.8, 0.22, cue.cue_time)

        start_time = max(0.0, cue.cue_time - pre_roll)
        trim_start = lead + extra_trim
        avail_in_clip = max(0.08, prof.active_duration - extra_trim)

        max_avail = max(0.05, duration - start_time)
        raw_desired = min(cue.clip_duration, 3.4) if cue.clip_duration else min(avail_in_clip, 3.4)
        active_dur = max(0.05, min(raw_desired, avail_in_clip, max_avail))

        cal_linear = 10.0 ** (prof.calibration_db / 20.0)
        final_gain = round(cal_linear * cue.ai_volume * global_sfx_vol, 4)

        chain: list[str] = [
            "aformat=sample_rates=48000:channel_layouts=stereo",
            f"atrim=start={trim_start:.3f}:duration={active_dur:.3f}",
            "asetpts=PTS-STARTPTS",
        ]
        if prof.category != "impact":
            chain.append("highpass=f=60")

        ease_in = 0.030 if ((prof.hit_type in ("swell", "loop") or extra_trim > 0.02) and active_dur > 0.25) else 0.006
        chain.append(f"afade=t=in:st=0:d={ease_in:.3f}:curve=qsin")
        is_trimmed_end = (
            (cue.clip_duration is not None)
            or (prof.single_hit_dur is not None)
            or (active_dur < avail_in_clip - 0.05)
        )
        if is_trimmed_end and active_dur > 0.20:
            fo_dur = min(0.24, active_dur / 3)
            chain.append(f"afade=t=out:st={max(0.0, active_dur - fo_dur):.3f}:d={fo_dur:.3f}:curve=qsin")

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

    filters.append(
        f"[sfx_bed]{''.join(sfx_labels)}amix=inputs={len(sfx_labels) + 1}:duration=first:normalize=0,"
        f"atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS[sfx_bus]"
    )

    if use_ducking:
        filters.append("[sfx_bus]asplit=2[sfx_sc][sfx_mix]")
        filters.append(
            "[m][sfx_sc]sidechaincompress=threshold=0.045:ratio=1.8:attack=14:release=220:makeup=1[m_duck]"
        )
        mix_pair = "[m_duck][sfx_mix]"
    else:
        mix_pair = "[m][sfx_bus]"

    filters.append(
        f"{mix_pair}amix=inputs=2:duration=first:normalize=0,"
        f"apad=pad_dur=3.5,"
        f"loudnorm=I={target_lufs:.1f}:TP=-1.0:LRA=11,"
        f"aresample=48000,atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS,"
        f"afade=t=out:st={max(0.0, duration - tail_fade):.3f}:d={tail_fade:.3f}:curve=qsin[a]"
    )
    return ";".join(filters)


# ================= STUDIO 4K ANIMATION COLOR GRADING & MASTER VIDEO ENCODING =================
def _build_animation_color_grade_vf(preset: str, scale_part: str, use_png: bool) -> str:
    """
    Studio 4K Animation Color Grading & Color Correction pipeline (re-engineered from Custom-Harness's
    `_build_enhancement_filters` specifically for glowing dark-canvas 4K 60fps animations):
      - Runs RGB tone curves, cinematic split-toning (`colorbalance`), and `vibrance` in full RGB precision
        before BT.709 YUV conversion (zero extra colorspace round-trips when capturing lossless PNG).
      - Anchors pure OLED black (`0/0`, `brightness=0.0`) so dark backgrounds never turn milky grey, while
        blooming mid-glows & highlights, sharpening vector lines (`cas`), adding precomputed optical depth
        (`vignette:eval=init`), and applying anti-banding micro-dither (`noise`) for Facebook & YouTube.
    Presets: 'cinema' (default), 'vivid', 'neon', 'natural', 'off'.
    """
    mode = (preset or "cinema").strip().lower()
    dither_tail = "format=yuv420p,noise=c0s=2:c1s=1:c2s=1:allf=t+u"

    if mode == "off":
        return f"{scale_part},{dither_tail}"

    rgb_prefix = "" if use_png else "format=gbrp,"

    if mode == "vivid":
        return (
            f"{rgb_prefix}"
            "curves=all='0/0 0.07/0.052 0.24/0.215 0.50/0.575 0.80/0.895 1/1',"
            "colorbalance=rs=-0.018:gs=0.004:bs=0.028:rm=0.024:gm=0.008:bm=-0.015:rh=0.018:gh=0.008:bh=-0.012,"
            "vibrance=intensity=0.36:rbal=1.08:gbal=1.02:bbal=1.10,"
            f"{scale_part},"
            "eq=contrast=1.10:saturation=1.22:brightness=0.0:gamma=0.95,"
            "cas=strength=0.52,"
            "vignette=angle=PI/6.2:mode=forward:eval=init,"
            f"{dither_tail}"
        )

    if mode == "neon":
        return (
            f"{rgb_prefix}"
            "curves=all='0/0 0.08/0.055 0.25/0.22 0.52/0.59 0.80/0.90 1/1',"
            "colorbalance=rs=-0.020:gs=0.006:bs=0.032:rm=0.010:gm=0.012:bm=0.016:rh=0.016:gh=0.010:bh=0.012,"
            "vibrance=intensity=0.40:rbal=1.06:gbal=1.04:bbal=1.14,"
            f"{scale_part},"
            "eq=contrast=1.11:saturation=1.24:brightness=0.0:gamma=0.94,"
            "cas=strength=0.50,"
            "vignette=angle=PI/6.2:mode=forward:eval=init,"
            f"{dither_tail}"
        )

    if mode == "natural":
        return (
            f"{rgb_prefix}"
            "curves=all='0/0 0.22/0.21 0.50/0.53 0.78/0.81 1/1',"
            "vibrance=intensity=0.14,"
            f"{scale_part},"
            "eq=contrast=1.04:saturation=1.08:brightness=0.0:gamma=0.98,"
            "cas=strength=0.32,"
            f"{dither_tail}"
        )

    # Default: 'cinema' — Deep Midnight-Sapphire Shadows + Luminous Golden/Cyan Glow + Crisp 4K CAS Clarity
    return (
        f"{rgb_prefix}"
        "curves=all='0/0 0.07/0.058 0.24/0.225 0.52/0.575 0.82/0.885 1/1',"
        "colorbalance=rs=-0.014:gs=0.002:bs=0.022:rm=0.016:gm=0.006:bm=-0.010:rh=0.012:gh=0.006:bh=-0.008,"
        "vibrance=intensity=0.26:rbal=1.05:gbal=1.00:bbal=1.08,"
        f"{scale_part},"
        "eq=contrast=1.07:saturation=1.14:brightness=0.0:gamma=0.96,"
        "cas=strength=0.45,"
        "vignette=angle=PI/6.5:mode=forward:eval=init,"
        f"{dither_tail}"
    )


def _build_master_4k_video_args(settings: dict[str, Any]) -> tuple[str, str, list[str]]:
    """
    Return (pipe_vcodec, vf_chain, libx264_master_args) engineered for YouTube 4K60 & Facebook HD/4K:
      - Lossless RGB24 `png` pipe capture + Studio 4K Animation Color Grading (`color_grade`).
      - High-bitrate `libx264` High@L5.2 VBR (~38 Mbps @ 60fps) instead of low-bitrate GPU CQP.
      - Dark-scene Adaptive Quantization (`aq-mode=3:aq-strength=1.20`) + perceptual micro-dither.
      - Strict 1-second GOP (`-g 60 -keyint_min 60`) matching Facebook & YouTube chunk-transcode specs.
    """
    fps = max(1, int(settings["fps"]))
    out_w = int(settings["width"])
    out_h = int(settings["height"])
    cap_fmt = str(settings.get("capture_format", "png")).strip().lower()
    use_png = cap_fmt != "jpeg"
    pipe_vcodec = "png" if use_png else "mjpeg"

    target_mbps = max(12.0, min(80.0, float(settings.get("video_bitrate_mbps", 38.0))))
    min_mbps = round(target_mbps * 0.80, 1)
    max_mbps = round(target_mbps * 1.28, 1)
    buf_mbps = round(target_mbps * 1.90, 1)

    kf_sec = max(0.5, min(4.0, float(settings.get("keyframe_interval_seconds", 1.0))))
    gop = max(15, round(fps * kf_sec))

    if use_png:
        scale_part = (
            f"scale={out_w}:{out_h}:flags=lanczos+accurate_rnd+full_chroma_int:"
            "out_color_matrix=bt709:out_range=tv"
        )
    else:
        scale_part = (
            f"scale={out_w}:{out_h}:flags=lanczos+accurate_rnd+full_chroma_int:"
            "in_color_matrix=bt601:out_color_matrix=bt709:out_range=tv"
        )

    grade_preset = str(settings.get("color_grade") or settings.get("video_enhance") or "cinema")
    vf = _build_animation_color_grade_vf(grade_preset, scale_part, use_png=use_png)

    x264_params = (
        f"aq-mode=3:aq-strength=1.20:psy-rd=1.05,0.15:deblock=-1,-1:"
        f"keyint={gop}:min-keyint={gop}:scenecut=40:nal-hrd=vbr:force-cfr=1"
    )
    encoder_args = [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-b:v", f"{target_mbps:g}M",
        "-minrate", f"{min_mbps:g}M",
        "-maxrate", f"{max_mbps:g}M",
        "-bufsize", f"{buf_mbps:g}M",
        "-x264-params", x264_params,
        "-profile:v", "high",
        "-level:v", "5.2",
        "-g", str(gop),
        "-keyint_min", str(gop),
        "-bf", "2",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-colorspace", "bt709",
        "-color_range", "tv",
    ]
    return pipe_vcodec, vf, encoder_args


def _build_ffmpeg_pipe_command(
    music: Path,
    temp_target: Path,
    duration: float,
    effects: list[SfxCue],
    settings: dict[str, Any],
    video_title: str,
) -> list[str]:
    fps = int(settings["fps"])
    audio_kbps = max(192, min(320, int(settings.get("audio_bitrate_kbps", 320))))
    pipe_vcodec, vf, encoder_args = _build_master_4k_video_args(settings)

    inputs = [
        "-f", "image2pipe",
        "-vcodec", pipe_vcodec,
        "-framerate", str(fps),
        "-i", "-",
        "-i", str(music),
    ]
    for cue in effects:
        inputs += ["-i", str(cue.profile.path)]

    filter_complex = build_studio_audio_filtergraph(duration, effects, settings, music_input_idx=1)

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
        "-b:a", f"{audio_kbps}k",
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
) -> Path:
    capture_w = int(settings.get("capture_width", settings["width"]))
    capture_h = int(settings.get("capture_height", settings["height"]))
    out_w = int(settings["width"])
    out_h = int(settings["height"])
    fps = int(settings["fps"])
    cap_fmt = str(settings.get("capture_format", "png")).strip().lower()
    mime_type = "image/png" if cap_fmt != "jpeg" else "image/jpeg"
    jpeg_quality = max(0.85, min(1.0, float(settings.get("jpeg_quality", 100)) / 100.0))
    target_mbps = float(settings.get("video_bitrate_mbps", 38.0))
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
    report_step = max(1, total_frames // 10)
    t_start = time.perf_counter()
    final_target = target

    try:
        with sync_playwright() as p:
            grade_preset = str(settings.get("color_grade") or settings.get("video_enhance") or "cinema")
            logging.info(
                "Starting Master True-4K render -> %s (canvas %dx%d [%s, grade=%s] -> MP4 %dx%d @ %.0f Mbps libx264, %d frames @ %dfps)",
                target.name, capture_w, capture_h, mime_type, grade_preset, out_w, out_h, target_mbps, total_frames, fps,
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
                        eta = max(0.0, (elapsed / max(1, frames_written)) * (total_frames - frames_written))
                        logging.info(
                            "Progress %s: %d/%d frames (%d%%, %.1fs elapsed, ETA ~%.0fs)",
                            target.name, frames_written, total_frames, pct, elapsed, eta,
                        )

                page.expose_binding("saveHarnessFrame", write_frame)
                page.add_init_script(_build_deterministic_4k_script(capture_w, capture_h))
                page.goto(html.resolve().as_uri(), wait_until="load", timeout=60000)

                page.evaluate(
                    """async ({totalFrames, substeps, substepMs, mimeType, jpegQuality}) => {
                      if (document.fonts && document.fonts.ready) {
                        await document.fonts.ready;
                      }
                      if (typeof window.play === 'function') window.play();
                      const canvas = document.querySelector('canvas');
                      if (!canvas) throw new Error('Animation HTML has no canvas element');

                      let pendingSend = Promise.resolve();
                      const captureFrame = () => new Promise((resolve, reject) => {
                        canvas.toBlob(blob => {
                          if (!blob) return reject(new Error('Canvas frame capture failed'));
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
                        }, mimeType, jpegQuality);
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
                        "mimeType": mime_type,
                        "jpegQuality": jpeg_quality,
                    },
                )
            finally:
                browser.close()

        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
        rc = proc.wait(timeout=300)
        stderr_thread.join(timeout=5)
        if rc != 0:
            err_msg = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"FFmpeg exited with code {rc}: {err_msg[-2000:]}")
        if not temp_target.exists() or temp_target.stat().st_size == 0:
            raise RuntimeError(f"FFmpeg produced an empty output for {target.name}")

        placed = False
        for _ in range(3):
            try:
                temp_target.replace(final_target)
                placed = True
                break
            except PermissionError:
                time.sleep(0.6)
        if not placed:
            alt_idx = 2
            while True:
                alt_candidate = OUTPUT / f"{target.stem} ({alt_idx}).mp4"
                if not alt_candidate.exists():
                    temp_target.replace(alt_candidate)
                    final_target = alt_candidate
                    logging.warning(
                        "Target '%s' was open/locked in another program; saved completed render as '%s'.",
                        target.name,
                        final_target.name,
                    )
                    break
                alt_idx += 1
        return final_target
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


def _compute_pair_content_hash(html: Path, music: Path) -> str:
    """
    Compute a deterministic SHA-256 fingerprint of the actual HTML source + audio bytes.
    Prevents rendering the same video twice even when copied/renamed in `input/` or when
    unrelated project files change, while keeping original files untouched in `input/`.
    """
    h = hashlib.sha256()
    html_norm = html.read_bytes().replace(b"\r\n", b"\n").strip()
    h.update(html_norm)
    h.update(b"\0")
    with music.open("rb") as mf:
        while True:
            chunk = mf.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def process(html: Path, settings: dict[str, Any]) -> None:
    music = matching_music(html)
    if music is None:
        logging.warning("No unambiguous same-name (or sole) audio file for %s", html.name)
        return
    if not wait_for_file_ready(html) or not wait_for_file_ready(music):
        return

    content_hash = _compute_pair_content_hash(html, music)
    pair_stamp = _latest_stamp([html, music])
    html_key = str(html.resolve())
    if FAILED_INPUTS.get(html_key) == content_hash:
        return

    manifest = _load_manifest()
    prev_entry = manifest.get(html_key)

    # 1) Already rendered this exact file & content and output MP4 still exists -> skip silently
    if isinstance(prev_entry, dict):
        prev_out_name = str(prev_entry.get("output_file", ""))
        prev_out = OUTPUT / prev_out_name if prev_out_name else None
        if prev_out is not None and prev_out.is_file() and prev_out.stat().st_size > 0:
            if prev_entry.get("content_hash") == content_hash:
                return
            if "content_hash" not in prev_entry:
                prev_entry["content_hash"] = content_hash
                manifest[html_key] = prev_entry
                _save_manifest(manifest)
                return

    # 2) Identical HTML+MP3 content already rendered under ANY other filename in input/ -> skip duplicate render!
    for other_key, entry in list(manifest.items()):
        if other_key == html_key or not isinstance(entry, dict):
            continue
        out_name = str(entry.get("output_file", ""))
        if not out_name:
            continue
        existing_mp4 = OUTPUT / out_name
        if not (existing_mp4.is_file() and existing_mp4.stat().st_size > 0):
            continue

        entry_hash = entry.get("content_hash")
        if not entry_hash:
            other_html = Path(other_key)
            if other_html.is_file():
                other_music = matching_music(other_html)
                if other_music is not None and other_music.is_file():
                    try:
                        entry_hash = _compute_pair_content_hash(other_html, other_music)
                        entry["content_hash"] = entry_hash
                        manifest[other_key] = entry
                    except OSError:
                        entry_hash = None

        if entry_hash == content_hash:
            manifest[html_key] = {
                "stamp": pair_stamp,
                "content_hash": content_hash,
                "output_file": existing_mp4.name,
                "title": existing_mp4.stem,
                "input_html": html.name,
                "duplicate_of": entry.get("input_html", other_key),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            _save_manifest(manifest)
            logging.info(
                "Skipping duplicate video %s — identical animation+audio already rendered as '%s'.",
                html.name,
                existing_mp4.name,
            )
            return

    if not bool(settings.get("auto_meaningful_name", True)):
        same_target = OUTPUT / f"{html.stem}.mp4"
        if same_target.exists() and same_target.stat().st_size > 0 and same_target.stat().st_mtime >= pair_stamp:
            return

    try:
        duration = animation_duration(html, music=music)
        source_mode, video_title, effects = plan_title_and_effects(html, duration, settings)
        target = _resolve_output_target(html, video_title, settings, manifest)

        if isinstance(prev_entry, dict) and prev_entry.get("output_file") and prev_entry["output_file"] != target.name:
            old_out = OUTPUT / str(prev_entry["output_file"])
            still_shared = any(
                k != html_key and isinstance(v, dict) and v.get("output_file") == prev_entry["output_file"]
                for k, v in manifest.items()
            )
            if old_out.is_file() and not still_shared:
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
                if cue.profile.single_hit_dur is not None and cue.profile.hit_type != "loop":
                    extras.append(f"1hit={cue.profile.active_duration:.2f}s")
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

        saved_target = render_and_export(html, music, target, duration, effects, settings, target.stem)
        manifest = _load_manifest()
        manifest[html_key] = {
            "stamp": pair_stamp,
            "content_hash": content_hash,
            "output_file": saved_target.name,
            "title": saved_target.stem,
            "input_html": html.name,
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _save_manifest(manifest)
        FAILED_INPUTS.pop(html_key, None)
        size_mb = saved_target.stat().st_size / (1024 * 1024)
        logging.info("Completed Master True-4K Studio MP4: %s (%.2f MB)", saved_target.name, size_mb)
    except Exception:
        FAILED_INPUTS[html_key] = content_hash
        logging.exception("Failed processing %s", html.name)


def main() -> None:
    setup()
    lock = SingleInstanceLock(LOGS / "harness.pid")
    if not lock.acquire():
        logging.error("Animation Harness is already running. Stop it first with Stop Bot.bat or Ctrl+C.")
        return
    load_sfx_catalog(enable_ai_listening=True)
    logging.info("Animation Harness is watching %s", INPUT)
    print("Animation Harness is running (Master True-4K 60fps 38Mbps Lossless-PNG + AI Sound Design). Put HTML and MP3 in input/.")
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
