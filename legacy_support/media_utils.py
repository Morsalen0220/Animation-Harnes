"""FFmpeg, logging, process locking, and file handling helpers."""
import logging
import os
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

_DETECTED_ENCODER_CACHE: dict[str, tuple[str, list[str]]] = {}


# ================= TIME & PATH HELPERS =================
def format_srt_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    millis = int((seconds - int(seconds)) * 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def format_ass_time(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    hrs = int(seconds // 3600)
    mins = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int((seconds - int(seconds)) * 100)
    return f"{hrs:d}:{mins:02d}:{secs:02d}.{centis:02d}"


def escape_ffmpeg_path(path: Path) -> str:
    """Escape path characters that break FFmpeg filtergraph single-quoted paths."""
    raw = path.as_posix()
    raw = raw.replace("\\", "\\\\")
    raw = raw.replace(":", "\\:")
    raw = raw.replace("'", "\\'")
    raw = raw.replace("[", "\\[").replace("]", "\\]")
    raw = raw.replace(",", "\\,").replace(";", "\\;")
    return raw


def build_atempo_chain(factor: float) -> str:
    """Build a valid FFmpeg atempo filter chain for any positive tempo factor."""
    factor = max(0.25, min(4.0, float(factor)))
    stages = []
    remaining = factor
    while remaining > 2.0:
        stages.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5:
        stages.append("atempo=0.5")
        remaining /= 0.5
    stages.append(f"atempo={remaining:.5f}")
    return ",".join(stages)


# ================= MEDIA PROBE HELPERS =================
def get_video_duration(video_path: Path) -> float:
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return max(1.0, float(res.stdout.strip()))
    except Exception:
        return 15.0


def get_video_dimensions(video_path: Path) -> tuple[int, int]:
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=s=x:p=0",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        parts = res.stdout.strip().splitlines()[0].split("x")
        return max(64, int(parts[0])), max(64, int(parts[1]))
    except Exception:
        return 1920, 1080


PRELEVELED_AUDIO_TAG = "borno_preleveled_v1"
SMART_TRIMMED_TAG = "borno_smarttrimmed_v1"


def has_audio_stream(video_path: Path) -> bool:
    """Return True if the media file contains at least one audio stream."""
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "a:0",
            "-show_entries", "stream=codec_type",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return "audio" in res.stdout.lower()
    except Exception:
        return False


def _get_format_comment(video_path: Path) -> str:
    try:
        cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format_tags=comment",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return (res.stdout or "").strip().lower()
    except Exception:
        return ""


def is_preleveled_clip(video_path: Path) -> bool:
    """Return True if clip_pipeline already applied gentle pre-leveling to this clip."""
    return PRELEVELED_AUDIO_TAG in _get_format_comment(video_path)


def is_smart_trimmed_clip(video_path: Path) -> bool:
    """Return True if silence and no-person intervals were already trimmed out of this clip."""
    return SMART_TRIMMED_TAG in _get_format_comment(video_path)


def stitch_video_intervals(
    input_video: Path,
    output_video: Path,
    keep_intervals: list[tuple[float, float]],
    encoder_args: list[str],
    audio_filter: str = "",
    audio_bitrate: str = "320k",
    metadata_args: list[str] | None = None,
    timeout: int = 300,
) -> None:
    """
    Cut and seamlessly concatenate multiple (start_sec, end_sec) active intervals from `input_video`
    into `output_video` with 14ms micro-fades on splice boundaries to prevent any audio click/pop.
    """
    valid = [(float(s), float(e)) for s, e in keep_intervals if float(e) - float(s) >= 0.12]
    if not valid:
        raise ValueError("No valid intervals provided to stitch_video_intervals.")

    fast_ss = max(0.0, valid[0][0] - 5.0)
    has_aud = has_audio_stream(input_video)
    filter_script = output_video.with_name(f"{output_video.stem}.trimfilter.txt")

    try:
        if len(valid) == 1:
            rel_s = max(0.0, valid[0][0] - fast_ss)
            seg_dur = valid[0][1] - valid[0][0]
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{fast_ss:.3f}", "-i", str(input_video),
                "-ss", f"{rel_s:.3f}", "-t", f"{seg_dur:.3f}",
                "-map", "0:v:0",
            ]
            if has_aud:
                cmd.extend(["-map", "0:a:0"])
            cmd.extend(encoder_args)
            if has_aud:
                if audio_filter:
                    cmd.extend(["-af", audio_filter])
                cmd.extend(["-ar", "48000", "-c:a", "aac", "-b:a", audio_bitrate])
            if metadata_args:
                cmd.extend(metadata_args)
            cmd.extend(["-movflags", "+faststart", str(output_video)])
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if res.returncode != 0:
                raise RuntimeError(f"FFmpeg single-interval trim failed: {res.stderr[-2000:]}")
            return

        parts = []
        concat_inputs = []
        n_segs = len(valid)
        for idx, (abs_s, abs_e) in enumerate(valid):
            rs = max(0.0, abs_s - fast_ss)
            re_t = max(rs + 0.10, abs_e - fast_ss)
            seg_len = re_t - rs
            parts.append(
                f"[0:v]trim=start={rs:.4f}:end={re_t:.4f},setpts=PTS-STARTPTS[v{idx}]"
            )
            if has_aud:
                fade_chain = []
                if idx > 0:
                    fade_chain.append("afade=t=in:st=0:d=0.014")
                if idx < n_segs - 1 and seg_len > 0.04:
                    fade_chain.append(f"afade=t=out:st={max(0.0, seg_len - 0.014):.4f}:d=0.014")
                extra_f = ("," + ",".join(fade_chain)) if fade_chain else ""
                parts.append(
                    f"[0:a]atrim=start={rs:.4f}:end={re_t:.4f},asetpts=PTS-STARTPTS{extra_f}[a{idx}]"
                )
                concat_inputs.append(f"[v{idx}][a{idx}]")
            else:
                concat_inputs.append(f"[v{idx}]")

        if has_aud:
            if audio_filter:
                parts.append(
                    f"{''.join(concat_inputs)}concat=n={n_segs}:v=1:a=1[vout][acat];"
                    f"[acat]{audio_filter}[aout]"
                )
            else:
                parts.append(f"{''.join(concat_inputs)}concat=n={n_segs}:v=1:a=1[vout][aout]")
        else:
            parts.append(f"{''.join(concat_inputs)}concat=n={n_segs}:v=1:a=0[vout]")

        filter_script.write_text(";".join(parts), encoding="utf-8")
        cmd = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{fast_ss:.3f}", "-i", str(input_video),
            "-filter_complex_script", str(filter_script),
            "-map", "[vout]",
        ]
        if has_aud:
            cmd.extend(["-map", "[aout]"])
        cmd.extend(encoder_args)
        if has_aud:
            cmd.extend(["-ar", "48000", "-c:a", "aac", "-b:a", audio_bitrate])
        if metadata_args:
            cmd.extend(metadata_args)
        cmd.extend(["-movflags", "+faststart", str(output_video)])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg multi-interval stitch failed: {res.stderr[-2000:]}")
    finally:
        if filter_script.exists():
            filter_script.unlink()


def _probe_encoder_works(encoder_name: str) -> bool:
    """Run a tiny 1-frame null encode to verify hardware encoder availability."""
    try:
        cmd = [
            "ffmpeg", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.04:r=25",
            "-frames:v", "1", "-c:v", encoder_name, "-pix_fmt", "yuv420p",
            "-f", "null", "-",
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=8)
        return res.returncode == 0
    except Exception:
        return False


def get_video_encoder_args(preferred: str, crf: int, preset: str) -> tuple[str, list[str]]:
    """Return (encoder_name, ffmpeg_codec_args), probing hardware encoders if requested."""
    key = f"{preferred}:{crf}:{preset}"
    if key in _DETECTED_ENCODER_CACHE:
        return _DETECTED_ENCODER_CACHE[key]

    pref = (preferred or "auto").strip().lower()
    candidates = []
    if pref == "nvenc":
        candidates = ["h264_nvenc"]
    elif pref == "qsv":
        candidates = ["h264_qsv"]
    elif pref == "amf":
        candidates = ["h264_amf"]
    elif pref == "auto":
        candidates = ["h264_nvenc", "h264_qsv", "h264_amf"]

    bt709_tags = [
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-colorspace", "bt709",
    ]
    for enc in candidates:
        if _probe_encoder_works(enc):
            if enc == "h264_nvenc":
                args = [
                    "-c:v", "h264_nvenc", "-preset", "p6", "-tune", "hq", "-profile:v", "high",
                    "-rc", "vbr", "-cq", str(crf), "-b:v", "0", "-pix_fmt", "yuv420p", *bt709_tags,
                ]
            elif enc == "h264_qsv":
                args = [
                    "-c:v", "h264_qsv", "-preset", "veryslow", "-profile:v", "high",
                    "-global_quality", str(crf), "-pix_fmt", "yuv420p", *bt709_tags,
                ]
            else:
                args = [
                    "-c:v", "h264_amf", "-quality", "quality", "-profile:v", "high",
                    "-rc", "cqp", "-qp_i", str(crf), "-qp_p", str(crf), "-qp_b", str(crf),
                    "-pix_fmt", "yuv420p", *bt709_tags,
                ]
            _DETECTED_ENCODER_CACHE[key] = (enc, args)
            return enc, args

    cpu_args = [
        "-c:v", "libx264", "-preset", str(preset), "-crf", str(crf),
        "-profile:v", "high", "-pix_fmt", "yuv420p", *bt709_tags,
    ]
    _DETECTED_ENCODER_CACHE[key] = ("libx264", cpu_args)
    return "libx264", cpu_args


# ================= FILE READINESS, LOGGING & LOCKING =================
def wait_for_file_ready(filepath: Path, timeout: int = 30) -> bool:
    last_size = -1
    for _ in range(timeout):
        try:
            current_size = filepath.stat().st_size
            if current_size == last_size and current_size > 0:
                with open(filepath, "rb"):
                    return True
            last_size = current_size
        except (PermissionError, FileNotFoundError):
            pass
        time.sleep(1)
    return False


def setup_rotating_logging(log_file: Path, max_bytes: int = 5 * 1024 * 1024, backup_count: int = 3) -> None:
    """Configure UTF-8 console + rotating file logging."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    file_handler = RotatingFileHandler(
        log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
    )
    stream_handler = logging.StreamHandler(sys.stdout)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[file_handler, stream_handler],
        force=True,
    )


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            res = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=5,
            )
            return f'"{pid}"' in res.stdout
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class SingleInstanceLock:
    """Prevent duplicate harness processes via a PID lockfile."""

    def __init__(self, pid_file: Path):
        self.pid_file = pid_file
        self._acquired = False

    def acquire(self) -> bool:
        self.pid_file.parent.mkdir(parents=True, exist_ok=True)
        if self.pid_file.exists():
            try:
                old_pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                if old_pid != os.getpid() and _is_pid_running(old_pid):
                    return False
            except (ValueError, OSError):
                pass
        self.pid_file.write_text(str(os.getpid()), encoding="utf-8")
        self._acquired = True
        return True

    def release(self) -> None:
        if self._acquired and self.pid_file.exists():
            try:
                current = self.pid_file.read_text(encoding="utf-8").strip()
                if current == str(os.getpid()):
                    self.pid_file.unlink()
            except OSError:
                pass
        self._acquired = False

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError(
                f"Another instance is already running (lock file: {self.pid_file}). "
                "Stop it first using Stop Bot.bat or Ctrl+C."
            )
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
