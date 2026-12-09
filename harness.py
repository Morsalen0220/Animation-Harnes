from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright


ROOT = Path(__file__).resolve().parent
LEGACY_ROOT = ROOT.parent / "Custom-Harness"
if LEGACY_ROOT.is_dir():
    sys.path.insert(0, str(LEGACY_ROOT))
else:
    # Keep a verbatim copy of the shared helper so a GitHub clone can run standalone.
    sys.path.insert(0, str(ROOT / "legacy_support"))
from media_utils import (  # Reuse existing harness utilities; keep behavior consistent.
    SingleInstanceLock,
    get_video_encoder_args,
    setup_rotating_logging,
    wait_for_file_ready,
)

INPUT = ROOT / "input"
SFX = ROOT / "sound_effects"
PROCESSING = ROOT / "processing"
OUTPUT = ROOT / "output"
COMPLETED = ROOT / "completed"
FAILED = ROOT / "failed"
LOGS = ROOT / "logs"
SETTINGS = json.loads((ROOT / "settings.json").read_text(encoding="utf-8"))
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi"}
AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".aac"}
FAILED_INPUTS: dict[str, float] = {}


def setup() -> None:
    for folder in (INPUT, SFX, PROCESSING, OUTPUT, COMPLETED, FAILED, LOGS, ROOT / "apikey"):
        folder.mkdir(parents=True, exist_ok=True)
    setup_rotating_logging(LOGS / "harness.log")


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def animation_duration(path: Path) -> float:
    source = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"\bDURATION\s*=\s*(\d+(?:\.\d+)?)", source)
    return max(1.0, float(match.group(1))) if match else 30.0


def select_effects(html: Path) -> list[tuple[Path, float]]:
    """Match descriptive effect filenames to explicit JS cue timestamps."""
    source = html.read_text(encoding="utf-8", errors="replace")
    cue_times = {name.lower(): float(sec) for name, sec in re.findall(
        r"cue\.([A-Za-z_$][\w$]*)\s*&&\s*t\s*>=\s*(\d+(?:\.\d+)?)", source
    )}
    if not cue_times:
        cue_times = {name.lower(): float(sec) for name, sec in re.findall(
            r"!cue\.([A-Za-z_$][\w$]*)[^\n]{0,100}?t\s*>=\s*(\d+(?:\.\d+)?)", source
        )}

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
    available = sorted((p for p in SFX.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS), key=lambda p: p.name.lower())
    selected: list[tuple[Path, float]] = []
    used: set[Path] = set()
    for cue, sec in cue_times.items():
        terms = semantic.get(cue, aliases.get(cue, (cue,)))
        match = next((p for p in available if p not in used and any(term in p.stem.lower() for term in terms)), None)
        if match:
            selected.append((match, sec))
            used.add(match)
        if len(selected) >= int(SETTINGS["max_sound_effects"]):
            break
    return selected


def matching_music(html: Path) -> Path | None:
    direct = [p for p in INPUT.iterdir() if p.is_file() and p.stem.casefold() == html.stem.casefold() and p.suffix.lower() in AUDIO_EXTS]
    if direct:
        return direct[0]
    html_files = list(INPUT.glob("*.html"))
    audio_files = [p for p in INPUT.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
    if len(html_files) == 1 and len(audio_files) == 1:
        return audio_files[0]
    return None


def capture(html: Path, webm: Path, duration: float) -> None:
    width = int(SETTINGS.get("capture_width", 720))
    height = int(SETTINGS.get("capture_height", 1280))
    fps = int(SETTINGS["fps"])
    scale = width / 720
    viewport = {"width": width, "height": height, "device_scale_factor": 1}
    with sync_playwright() as p:
        logging.info("Starting Chrome for %s", html.name)
        browser = p.chromium.launch(channel="chrome", headless=True, args=["--autoplay-policy=no-user-gesture-required"])
        page = browser.new_page(viewport=viewport, accept_downloads=True)
        output_stream = webm.open("wb")
        def write_chunk(_source, encoded: str) -> None:
            output_stream.write(base64.b64decode(encoded))
            output_stream.flush()

        page.expose_binding("saveHarnessChunk", write_chunk)
        # Scale canvas backing stores and drawing transforms while preserving the HTML's CSS layout.
        page.add_init_script(f"""(() => {{
          const scale = {scale};
          const desc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'width');
          Object.defineProperty(HTMLCanvasElement.prototype, 'width', {{
            configurable: true, get() {{ return desc.get.call(this); }},
            set(v) {{ desc.set.call(this, Math.round(v * scale)); }}
          }});
          const heightDesc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'height');
          Object.defineProperty(HTMLCanvasElement.prototype, 'height', {{
            configurable: true, get() {{ return heightDesc.get.call(this); }},
            set(v) {{ heightDesc.set.call(this, Math.round(v * scale)); }}
          }});
          const set = CanvasRenderingContext2D.prototype.setTransform;
          CanvasRenderingContext2D.prototype.setTransform = function(a,b,c,d,e,f) {{
            return set.call(this,a*scale,b*scale,c*scale,d*scale,e*scale,f*scale);
          }};
        }})();""")
        page.goto(html.resolve().as_uri(), wait_until="load", timeout=60000)
        logging.info("HTML loaded; starting canvas capture")
        page.evaluate("""async ({fps, duration}) => {
          if (typeof window.play === 'function') window.play();
          const canvas = document.querySelector('canvas');
          if (!canvas) throw new Error('Animation HTML has no canvas element');
          const stream = canvas.captureStream(fps);
          const recorder = new MediaRecorder(stream, {mimeType: 'video/webm;codecs=vp9'});
          window.__harnessWrites = [];
          recorder.ondataavailable = event => {
            if (!event.data.size) return;
            const write = event.data.arrayBuffer().then(buffer => {
              const bytes = new Uint8Array(buffer);
              let binary = '';
              for (let i = 0; i < bytes.length; i += 0x8000) {
                binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
              }
              return window.saveHarnessChunk(btoa(binary));
            });
            window.__harnessWrites.push(write);
          };
          window.__harnessDone = new Promise(resolve => { recorder.onstop = resolve; });
          recorder.start(1000);
          window.__harnessRecorder = recorder;
          window.__harnessStopMs = duration * 1000;
        }""", {"fps": fps, "duration": duration})
        logging.info("Recording animation for %.2f seconds", duration)
        page.wait_for_timeout(round(duration * 1000))
        logging.info("Recording ended; collecting WebM")
        page.evaluate("""async () => {
          window.__harnessRecorder.stop();
          await window.__harnessDone;
          await Promise.all(window.__harnessWrites);
        }""")
        output_stream.close()
        logging.info("Canvas capture saved (%d bytes)", webm.stat().st_size)
        browser.close()


def mix_and_export(webm: Path, music: Path, target: Path, duration: float, effects: list[tuple[Path, float]]) -> None:
    inputs = ["-i", str(webm), "-i", str(music)]
    for effect, cue_time in effects:
        inputs += ["-itsoffset", f"{cue_time:.3f}", "-i", str(effect)]
    fade = min(float(SETTINGS["music_fade_seconds"]), duration / 4)
    filters = [
        f"[1:a]atrim=start=0:duration={duration:.3f},asetpts=PTS-STARTPTS,apad=whole_dur={duration:.3f},atrim=duration={duration:.3f},volume={SETTINGS['music_volume']},afade=t=in:st=0:d={fade:.3f},afade=t=out:st={max(0.0,duration-fade):.3f}:d={fade:.3f}[m]"
    ]
    labels = ["[m]"]
    for index in range(len(effects)):
        input_index = index + 2
        filters.append(f"[{input_index}:a]volume={SETTINGS['effect_volume']}[e{index}]")
        labels.append(f"[e{index}]")
    filters.append(f"{''.join(labels)}amix=inputs={len(labels)}:duration=first:normalize=0,alimiter=limit=0.95[a]")
    _, encoder_args = get_video_encoder_args("auto", 18, "medium")
    command = [*inputs, "-filter_complex", ";".join(filters), "-map", "0:v:0", "-map", "[a]",
               "-t", f"{duration:.3f}", "-r", str(SETTINGS["fps"]), "-vf", f"scale={SETTINGS['width']}:{SETTINGS['height']}:flags=lanczos",
               *encoder_args, "-c:a", "aac", "-b:a", "256k", "-movflags", "+faststart", str(target)]
    ffmpeg(*command)


def process(html: Path) -> None:
    music = matching_music(html)
    if music is None:
        logging.warning("No unambiguous same-name (or sole) audio file for %s", html.name)
        return
    if not wait_for_file_ready(html) or not wait_for_file_ready(music):
        return
    input_stamp = max(html.stat().st_mtime, music.stat().st_mtime)
    if FAILED_INPUTS.get(str(html.resolve())) == input_stamp:
        return
    target = OUTPUT / f"{html.stem}.mp4"
    relevant_inputs = [html, music, *[p for p in SFX.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXTS]]
    if target.exists() and target.stat().st_mtime >= max(p.stat().st_mtime for p in relevant_inputs):
        return
    webm = PROCESSING / f"{html.stem}.webm"
    try:
        duration = animation_duration(html)
        effects = select_effects(html)
        logging.info("Rendering %s with %s (%.2f sec, %d matched effects)", html.name, music.name, duration, len(effects))
        capture(html, webm, duration)
        mix_and_export(webm, music, target, duration, effects)
        logging.info("Completed: %s", target.name)
    except Exception:
        FAILED_INPUTS[str(html.resolve())] = input_stamp
        logging.exception("Failed processing %s", html.name)


def main() -> None:
    setup()
    lock = SingleInstanceLock(LOGS / "harness.pid")
    if not lock.acquire():
        logging.error("Animation Harness is already running.")
        return
    logging.info("Animation Harness is watching %s", INPUT)
    print("Animation Harness is running. Put HTML and its MP3 in input/.")
    try:
        while True:
            for html in sorted(INPUT.glob("*.html"), key=lambda p: p.name.lower()):
                try:
                    process(html)
                except Exception:
                    logging.exception("Unexpected error for %s", html.name)
            time.sleep(max(1, int(SETTINGS["watch_interval_seconds"])))
    except KeyboardInterrupt:
        logging.info("Animation Harness stopped.")
    finally:
        lock.release()


if __name__ == "__main__":
    main()
