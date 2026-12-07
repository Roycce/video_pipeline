
"""
Stream Auto Cutter — FFmpeg Handler.

Low-level wrapper around FFmpeg / FFprobe: building commands, running
processes with real-time progress parsing, and bitrate calculations.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# Hide console window on Windows
_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


class FFmpegError(RuntimeError):
    """Raised when an FFmpeg process exits with a non-zero code."""


class CancelledError(RuntimeError):
    """Raised when the user cancels processing."""


@dataclass
class ProgressInfo:
    """Extended progress data emitted during FFmpeg processing."""
    percent: float = 0.0
    speed: float = 0.0        # e.g. 2.4 means 2.4x realtime
    current_time: float = 0.0  # seconds of output processed so far


def _resolve_binary(name: str) -> str:
    """
    Locate an FFmpeg binary (*name* = ``'ffmpeg'`` or ``'ffprobe'``).

    Search order:
    1. PyInstaller ``_MEIPASS`` temp dir (frozen one-file build).
    2. Next to the running executable / script.
    3. ``ffmpeg/`` sub-folder next to the executable.
    4. System ``PATH`` (fallback).
    """
    exe = f"{name}.exe" if sys.platform == "win32" else name

    # 1. PyInstaller bundle
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / exe
        if p.is_file():
            return str(p)

    # 2. Next to executable / script
    if getattr(sys, "frozen", False):
        base = Path(sys.executable).parent
    else:
        base = Path(__file__).parent
    p = base / exe
    if p.is_file():
        return str(p)

    # 3. ffmpeg/ sub-folder
    p = base / "ffmpeg" / exe
    if p.is_file():
        return str(p)

    # 4. System PATH
    which_path = shutil.which(exe) or shutil.which(name)
    if which_path:
        return which_path

    return exe


def get_ffmpeg_path() -> str:
    """Return the resolved path to the ``ffmpeg`` binary."""
    return _resolve_binary("ffmpeg")


def get_ffprobe_path() -> str:
    """Return the resolved path to the ``ffprobe`` binary."""
    return _resolve_binary("ffprobe")


class FFmpegHandler:
    """Builds and executes FFmpeg / FFprobe commands."""

    # Cache for auto-detected non-transparent crop of image logos:
    # (abs_path, mtime_ns, size) -> "crop=w:h:x:y," or ""
    _logo_crop_cache: dict[tuple[str, int, int], str] = {}
    _logo_crop_lock = threading.Lock()

    def _detect_logo_crop(self, path: str) -> str:
        """
        Detect non-transparent bounding box of an image logo using FFmpeg
        ``alphaextract + cropdetect`` so transparent margins don't shift
        corner placement. Returns ``"crop=w:h:x:y,"`` or ``""`` on fallback.
        """
        try:
            p = Path(path).resolve()
            st = p.stat()
            cache_key = (str(p), st.st_mtime_ns, st.st_size)
        except OSError:
            return ""

        with self._logo_crop_lock:
            if cache_key in self._logo_crop_cache:
                return self._logo_crop_cache[cache_key]

        crop_filter = ""
        try:
            cmd = [
                get_ffmpeg_path(), "-v", "info",
                "-i", str(p),
                "-vf", "format=rgba,alphaextract,cropdetect=limit=1:round=2:skip=0",
                "-frames:v", "1",
                "-f", "null", "-",
            ]
            result = subprocess.run(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                creationflags=_CREATION_FLAGS,
            )
            matches = re.findall(r"crop=(\d+):(\d+):(\d+):(\d+)", result.stderr or "")
            if matches:
                w, h, x, y = (int(v) for v in matches[-1])
                if w > 0 and h > 0:
                    crop_filter = f"crop={w}:{h}:{x}:{y},"
        except Exception:
            crop_filter = ""

        with self._logo_crop_lock:
            self._logo_crop_cache[cache_key] = crop_filter
        return crop_filter

    # ------------------------------------------------------------------
    # Probing
    # ------------------------------------------------------------------

    def probe_video(self, path: str | Path) -> dict:
        """
        Return metadata for a media file.

        Keys returned:
            duration   – float, seconds
            width      – int
            height     – int
            fps        – float
            has_audio  – bool
            video_codec – str
        """
        abs_path = str(Path(path).resolve())
        cmd = [
            get_ffprobe_path(), "-loglevel", "error",
            "-print_format", "json",
            "-show_format", "-show_streams",
            abs_path,
        ]
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_CREATION_FLAGS,
        )
        if result.returncode != 0:
            raise FFmpegError(f"ffprobe failed for {abs_path}:\n{result.stderr[:1000]}")

        if not result.stdout or not result.stdout.strip():
            err_msg = result.stderr.strip() if result.stderr else "empty output"
            raise FFmpegError(f"ffprobe returned no metadata for {abs_path}:\n{err_msg[:1000]}")

        try:
            data = json.loads(result.stdout)
        except Exception as err:
            raise FFmpegError(f"Failed to parse ffprobe JSON output for {abs_path}: {err}\nOutput: {result.stdout[:500]}")

        # --- video stream ---
        video = next(
            (s for s in data.get("streams", []) if s.get("codec_type") == "video"),
            None,
        )
        if video is None:
            raise FFmpegError(f"No video stream found in {path}")

        width = int(video.get("width", 0))
        height = int(video.get("height", 0))
        video_codec = video.get("codec_name", "unknown")

        # fps
        fps = 0.0
        r_frame_rate = video.get("r_frame_rate", "0/1")
        if "/" in r_frame_rate:
            num, den = r_frame_rate.split("/")
            if int(den) > 0:
                fps = round(int(num) / int(den), 3)

        # duration — prefer format.duration, fall back to stream
        duration = float(data.get("format", {}).get("duration", 0))
        if duration == 0:
            duration = float(video.get("duration", 0))

        # --- audio stream ---
        audio = next(
            (s for s in data.get("streams", []) if s.get("codec_type") == "audio"),
            None,
        )

        return {
            "duration": duration,
            "width": width,
            "height": height,
            "fps": fps,
            "has_audio": audio is not None,
            "video_codec": video_codec,
        }

    # ------------------------------------------------------------------
    # Bitrate calculation
    # ------------------------------------------------------------------

    @staticmethod
    def calculate_bitrate(
        target_size_mb: float,
        duration_sec: float,
        audio_bitrate_kbps: int = 128,
    ) -> int:
        """
        Return video bitrate (kbps) required to hit *target_size_mb*
        for the given duration and audio bitrate.
        """
        target_bits = target_size_mb * 1024 * 1024 * 8          # MB → bits
        audio_bits = audio_bitrate_kbps * 1000 * duration_sec   # kbps → bits
        video_bits = target_bits - audio_bits
        if video_bits <= 0:
            video_bits = target_bits * 0.85                     # safety floor
        return max(500, int(video_bits / duration_sec / 1000))

    # ------------------------------------------------------------------
    # Command builders
    # ------------------------------------------------------------------

    def build_split_command(
        self,
        input_path: str,
        start_sec: float,
        duration_sec: float,
        output_path: str,
    ) -> list[str]:
        """Stream-copy split (instant, keyframe-aligned)."""
        return [
            get_ffmpeg_path(), "-y",
            "-ss", f"{start_sec:.3f}",
            "-i", str(input_path),
            "-t", f"{duration_sec:.3f}",
            "-c", "copy",
            "-avoid_negative_ts", "make_zero",
            str(output_path),
        ]

    def build_processing_command(
        self,
        *,
        segment_path: str,
        output_path: str,
        settings: dict,
        intro_path: str | None = None,
        outro_path: str | None = None,
        segment_duration: float = 960.0,
        target_w: int = 1920,
        target_h: int = 1080,
        target_fps: str | None = None,
        intro_duration: float = 0.0,
        outro_duration: float = 0.0,
        start_sec: float | None = None,
        segment_has_audio: bool = True,
        intro_has_audio: bool = True,
        outro_has_audio: bool = True,
    ) -> list[str]:
        """
        Build a single FFmpeg command that combines:
        concat (intro + segment + outro) → scale/fps → logo overlay → encode.
        If start_sec is provided, seeking is done directly on the input stream.
        """
        # ---- logos / sound overlays (filter out entries without a path) ----
        logos: list[dict] = []
        if settings.get("logo_enabled", False):
            logos = [l for l in settings.get("logos", []) if l.get("path")]

        sound_overlays: list[dict] = []
        if settings.get("sound_overlay_enabled", False):
            sound_overlays = [s for s in settings.get("sound_overlays", []) if s.get("path")]

        needs_concat = bool(intro_path or outro_path)
        needs_logo = bool(logos)
        needs_scale = settings.get("resolution", "source") != "source"
        needs_fps = target_fps is not None
        needs_shorts = settings.get("shorts_enabled", False)
        needs_sound = bool(sound_overlays)
        needs_filter = needs_concat or needs_logo or needs_scale or needs_fps or needs_shorts or needs_sound
        stream_copy = not needs_filter and not settings.get("file_size_limit_enabled")

        # ---- hardware decoding (input option: applies only to the next -i) ----
        hw_args: list[str] = []
        if not stream_copy:
            codec = settings.get("codec", "h264_nvenc")
            if "nvenc" in codec:
                hw_args = ["-hwaccel", "cuda"]
            elif "qsv" in codec:
                hw_args = ["-hwaccel", "qsv"]
            elif "videotoolbox" in codec:
                hw_args = ["-hwaccel", "videotoolbox"]

        # ---- inputs ----
        inputs: list[str] = []
        idx = 0
        indices: dict[str, int] = {}

        if intro_path:
            inputs += ["-i", str(intro_path)]
            indices["intro"] = idx
            idx += 1

        inputs += hw_args
        if start_sec is not None:
            inputs += ["-ss", f"{start_sec:.3f}", "-t", f"{segment_duration:.3f}", "-i", str(segment_path)]
        else:
            inputs += ["-i", str(segment_path)]
        indices["segment"] = idx
        idx += 1

        if outro_path:
            inputs += ["-i", str(outro_path)]
            indices["outro"] = idx
            idx += 1

        logo_inputs: list[tuple[dict, int]] = []
        for logo in logos:
            if logo.get("type") == "video_chromakey":
                inputs += ["-stream_loop", "-1"]
            # image logo: single frame, held by overlay eof_action=repeat
            inputs += ["-i", str(logo["path"])]
            logo_inputs.append((logo, idx))
            idx += 1

        # ---- sound overlay inputs ----
        sound_inputs: list[tuple[dict, int]] = []
        for sov in sound_overlays:
            if sov.get("loop", False):
                inputs += ["-stream_loop", "-1"]
            inputs += ["-i", str(sov["path"])]
            sound_inputs.append((sov, idx))
            idx += 1

        # ---- total output duration (for bitrate calc) ----
        total_output_duration = segment_duration + intro_duration + outro_duration

        # ---- instant stream copy path (no filter & no bitrate restriction) ----
        if stream_copy:
            cmd = [get_ffmpeg_path(), "-y"] + inputs + ["-c", "copy", str(output_path)]
            return cmd

        # ---- simple encoding path (no filtergraph) ----
        if not needs_filter:
            cmd = [get_ffmpeg_path(), "-y"] + inputs
            cmd += self._encoding_args(settings, total_output_duration)
            cmd.append(str(output_path))
            return cmd

        # ---- complex filtergraph ----
        filters: list[str] = []
        video_out = ""
        audio_out = ""
        audio_labeled = False

        # build fps suffix
        fps_suffix = f",fps={target_fps}" if needs_fps else ""

        if needs_concat:
            # normalise every concat input to identical resolution / fps / pixfmt
            concat_v_labels = []
            concat_a_labels = []
            has_audio_map = {
                "intro": intro_has_audio,
                "segment": segment_has_audio,
                "outro": outro_has_audio,
            }
            dur_map = {
                "intro": intro_duration,
                "segment": segment_duration,
                "outro": outro_duration,
            }
            for key in ("intro", "segment", "outro"):
                if key not in indices:
                    continue
                i = indices[key]
                vl = f"v{key}"
                al = f"a{key}"
                filters.append(
                    f"[{i}:v]scale={target_w}:{target_h}:flags=bicubic"
                    f":force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,"
                    f"format=yuv420p,setsar=1{fps_suffix}[{vl}]"
                )
                if has_audio_map[key]:
                    filters.append(
                        f"[{i}:a]aresample=44100,"
                        f"aformat=sample_fmts=fltp:channel_layouts=stereo[{al}]"
                    )
                else:
                    # no audio track — substitute silence of the same length
                    filters.append(
                        f"anullsrc=r=44100:cl=stereo,atrim=duration={dur_map[key]:.3f},"
                        f"aformat=sample_fmts=fltp:channel_layouts=stereo[{al}]"
                    )
                concat_v_labels.append(vl)
                concat_a_labels.append(al)

            n = len(concat_v_labels)
            interleaved = "".join(
                f"[{v}][{a}]"
                for v, a in zip(concat_v_labels, concat_a_labels)
            )
            filters.append(
                f"{interleaved}concat=n={n}:v=1:a=1[concatv][concata]"
            )
            video_out = "concatv"
            audio_out = "concata"
            audio_labeled = True
        else:
            # single segment — optional scale / fps
            si = indices["segment"]
            if needs_scale or needs_fps:
                filters.append(
                    f"[{si}:v]scale={target_w}:{target_h}:flags=bicubic"
                    f":force_original_aspect_ratio=decrease,"
                    f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,"
                    f"format=yuv420p,setsar=1{fps_suffix}[vprocessed]"
                )
                video_out = "vprocessed"
            else:
                video_out = f"{si}:v"
            if segment_has_audio:
                audio_out = f"{si}:a"
            else:
                audio_out = ""  # no audio track at all
            audio_labeled = False

        # ---- logo overlay ----
        if needs_logo:
            # if video_out is a direct reference, wrap it with null so we can chain
            if ":" in video_out:
                filters.append(f"[{video_out}]null[vbase]")
                video_out = "vbase"

            for i, (logo, li) in enumerate(logo_inputs):
                logo_size_pct = logo.get("size", 15) / 100.0
                logo_opacity = logo.get("opacity", 80) / 100.0
                position = logo.get("position", "top_right")
                display = logo.get("display", "full")

                margin = 20
                pos_map = {
                    "top_left": (str(margin), str(margin)),
                    "top_right": (f"W-w-{margin}", str(margin)),
                    "bottom_left": (str(margin), f"H-h-{margin}"),
                    "bottom_right": (f"W-w-{margin}", f"H-h-{margin}"),
                    "center": (f"(W-w)/2", f"(H-h)/2"),
                }
                ox, oy = pos_map.get(position, pos_map["top_right"])

                # enable expression
                enable = ""
                if display == "first_n":
                    t = logo.get("time_end", 10)
                    enable = f":enable='between(t,0,{t})'"
                elif display == "last_n":
                    t = logo.get("time_start", 10)
                    start_t = max(0, total_output_duration - t)
                    enable = f":enable='gte(t,{start_t:.1f})'"
                elif display == "custom":
                    ts = logo.get("time_start", 0)
                    te = logo.get("time_end", 10)
                    enable = f":enable='between(t,{ts},{te})'"
                elif display == "segment_only":
                    # только основной сегмент — без интро и аутро
                    t_start = intro_duration
                    t_end = intro_duration + segment_duration
                    enable = f":enable='between(t,{t_start:.3f},{t_end:.3f})'"


                logo_w = max(32, int(target_w * logo_size_pct))
                logo_lbl = f"logo{i}"
                
                angle = logo.get("angle", 0)
                rotate_filter = f"rotate={angle}*PI/180:c=none," if angle != 0 else ""

                if logo.get("type") == "video_chromakey":
                    color_str = logo.get("color", "Green")
                    if "Blue" in color_str:
                        ckey = "0x0000FF"
                    elif "Black" in color_str:
                        ckey = "0x000000"
                    else:
                        ckey = "0x00FF00"
                        
                    filters.append(
                        f"[{li}:v]colorkey={ckey}:0.3:0.15,format=rgba,"
                        f"scale={logo_w}:-1,{rotate_filter}"
                        f"colorchannelmixer=aa={logo_opacity:.2f}[{logo_lbl}]"
                    )
                else:
                    crop_filter = self._detect_logo_crop(str(logo["path"]))
                    filters.append(
                        f"[{li}:v]format=rgba,{crop_filter}"
                        f"scale={logo_w}:-1,{rotate_filter}"
                        f"colorchannelmixer=aa={logo_opacity:.2f}[{logo_lbl}]"
                    )

                next_out = f"outv{i}"
                is_last = (i == len(logo_inputs) - 1)
                fmt = ",format=yuv420p" if is_last else ""
                # image: one frame, repeat it; looped chromakey video: pass
                eof = "pass" if logo.get("type") == "video_chromakey" else "repeat"

                filters.append(
                    f"[{video_out}][{logo_lbl}]overlay={ox}:{oy}:eof_action={eof}{enable}{fmt}[{next_out}]"
                )
                video_out = next_out
        else:
            # no logo, but we might still need to ensure yuv420p if other filters were used
            if ":" not in video_out:
                filters.append(f"[{video_out}]format=yuv420p[outv]")
                video_out = "outv"

        # ---- shorts / vertical video ----
        if needs_shorts:
            fit = settings.get("shorts_fit", "blur_sides")
            res = settings.get("shorts_resolution", "1080x1920")
            try:
                sw, sh = (int(v) for v in res.split("x"))
            except Exception:
                sw, sh = 1080, 1920

            if fit == "crop_center":
                filters.append(
                    f"[{video_out}]scale={sw}:{sh}:force_original_aspect_ratio=increase,"
                    f"crop={sw}:{sh},format=yuv420p[vshorts]"
                )
            elif fit == "black_bars":
                filters.append(
                    f"[{video_out}]scale={sw}:{sh}:force_original_aspect_ratio=decrease,"
                    f"pad={sw}:{sh}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[vshorts]"
                )
            else:  # blur_sides (default)
                # background: Fast Downsample Blur (8x downscale -> light blur -> upscale)
                # ~15-20x faster than full-resolution boxblur=20:5
                bw = max(64, sw // 8)
                bh = max(64, sh // 8)
                # a filter output label can be consumed only once — split it
                filters.append(f"[{video_out}]split=2[vsh_bg][vsh_fg]")
                filters.append(
                    f"[vsh_bg]scale={sw}:{sh}:force_original_aspect_ratio=increase,"
                    f"crop={sw}:{sh},"
                    f"scale={bw}:{bh}:flags=fast_bilinear,"
                    f"boxblur=3:1,"
                    f"scale={sw}:{sh}:flags=bicubic[vbg]"
                )
                # foreground: fit inside, keep aspect
                filters.append(
                    f"[vsh_fg]scale={sw}:{sh}:force_original_aspect_ratio=decrease[vfg]"
                )
                filters.append(
                    f"[vbg][vfg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[vshorts]"
                )
            video_out = "vshorts"

        # ---- sound overlay (amix) ----
        if needs_sound:
            # wrap audio ref if needed
            if not audio_out:
                # stream has no audio — mix overlays over silence
                filters.append(
                    f"anullsrc=r=44100:cl=stereo,atrim=duration={total_output_duration:.3f}[amain]"
                )
                audio_out = "amain"
                audio_labeled = True
            elif not audio_labeled:
                filters.append(f"[{audio_out}]acopy[amain]")
                audio_out = "amain"
                audio_labeled = True

            current_audio = audio_out
            for i, (sov, si) in enumerate(sound_inputs):
                delay_ms = int(sov.get("start_sec", 0) * 1000)
                vol = float(sov.get("volume", 0.8))
                next_audio = f"amixed{i}"
                # adelay shifts overlay to desired timestamp; amix blends with original
                filters.append(
                    f"[{si}:a]adelay={delay_ms}|{delay_ms},"
                    f"aformat=sample_fmts=fltp:channel_layouts=stereo[sov{i}]"
                )
                filters.append(
                    f"[{current_audio}][sov{i}]amix=inputs=2:duration=first:normalize=0:"
                    f"weights='1 {vol:.2f}'[{next_audio}]"
                )
                current_audio = next_audio
            audio_out = current_audio

        # ---- assemble command ----
        cmd = [get_ffmpeg_path(), "-y"] + inputs
        cmd += ["-filter_complex", ";".join(filters)]

        # map video
        if ":" in video_out:
            cmd += ["-map", video_out]
        else:
            cmd += ["-map", f"[{video_out}]"]

        # map audio (skip entirely if there is none)
        if audio_labeled:
            cmd += ["-map", f"[{audio_out}]"]
        elif audio_out:
            cmd += ["-map", audio_out]

        cmd += self._encoding_args(settings, total_output_duration)
        cmd.append(str(output_path))
        return cmd

    # ------------------------------------------------------------------
    # Encoding helpers
    # ------------------------------------------------------------------

    _GPU_CODECS = (
        "h264_nvenc", "hevc_nvenc",
        "h264_qsv", "hevc_qsv",
        "h264_amf", "hevc_amf",
        "h264_videotoolbox", "hevc_videotoolbox",
    )

    def resolve_codec(self, codec: str) -> tuple[str, bool]:
        """
        Return ``(usable_codec, fell_back)``. If *codec* is a GPU encoder
        that is not available on this machine, the CPU equivalent is returned
        and ``fell_back`` is True.
        """
        if codec not in self._GPU_CODECS:
            return codec, False
        from gpu_detector import detect_available_encoders
        avail = detect_available_encoders(get_ffmpeg_path())
        if avail.get(codec, False):
            return codec, False
        fallback = "libx265" if ("hevc" in codec or "265" in codec) else "libx264"
        return fallback, True

    def _encoding_args(self, settings: dict, duration: float) -> list[str]:
        """Return the encoding portion of an FFmpeg command."""
        args: list[str] = ["-threads", "0"]
        # codec availability is resolved once per stream (see resolve_codec)
        codec = settings.get("codec", "h264_nvenc")
        args += ["-c:v", codec]

        if settings.get("file_size_limit_enabled") and settings.get("file_size_limit_mb"):
            br = self.calculate_bitrate(
                settings["file_size_limit_mb"],
                duration,
                settings.get("audio_bitrate", 128),
            )
            if "nvenc" in codec:
                args += ["-b:v", f"{br}k",
                         "-maxrate", f"{int(br * 1.5)}k",
                         "-bufsize", f"{int(br * 2)}k",
                         "-preset", "p2"]
            elif "qsv" in codec:
                args += ["-b:v", f"{br}k",
                         "-maxrate", f"{int(br * 1.5)}k",
                         "-bufsize", f"{int(br * 2)}k",
                         "-preset", "veryfast"]
            elif "amf" in codec:
                args += ["-b:v", f"{br}k",
                         "-maxrate", f"{int(br * 1.5)}k",
                         "-bufsize", f"{int(br * 2)}k",
                         "-quality", "speed"]
            elif "videotoolbox" in codec:
                args += ["-b:v", f"{br}k"]
            else:
                args += ["-b:v", f"{br}k",
                         "-maxrate", f"{int(br * 1.5)}k",
                         "-bufsize", f"{int(br * 2)}k",
                         "-preset", "veryfast"]
        else:
            if "nvenc" in codec:
                args += ["-preset", "p2", "-tune", "hq", "-rc", "vbr", "-cq", "23", "-b:v", "0"]
            elif "qsv" in codec:
                args += ["-preset", "veryfast", "-global_quality", "23"]
            elif "amf" in codec:
                args += ["-quality", "speed", "-rc", "cqp", "-qp_i", "23", "-qp_p", "23"]
            elif "videotoolbox" in codec:
                if "hevc" in codec or "265" in codec:
                    args += ["-q:v", "65", "-tag:v", "hvc1"]
                else:
                    args += ["-q:v", "65"]
            else:
                args += ["-crf", "22", "-preset", "veryfast"]

        audio_br = settings.get("audio_bitrate", 128)
        args += ["-c:a", "aac", "-b:a", f"{audio_br}k"]
        return args

    # ------------------------------------------------------------------
    # Runner
    # ------------------------------------------------------------------

    def run_command(
        self,
        cmd: list[str],
        total_duration: float | None = None,
        progress_callback: Callable[[ProgressInfo], None] | None = None,
        cancel_event: threading.Event | None = None,
        abort_event: threading.Event | None = None,
    ) -> None:
        """
        Execute an FFmpeg command.

        A watcher thread polls *cancel_event* / *abort_event* every 0.2 s and
        terminates FFmpeg as soon as either is set, raising CancelledError.

        If *total_duration* and *progress_callback* are provided the method
        uses ``-progress pipe:1`` to report real-time progress via
        :class:`ProgressInfo` (percent, speed, current_time).
        """
        cmd = list(cmd)  # copy
        use_progress = bool(progress_callback and total_duration and total_duration > 0)
        if use_progress:
            # insert progress flags right after the binary name
            cmd = [cmd[0], "-progress", "pipe:1", "-nostats"] + cmd[1:]

        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_CREATION_FLAGS,
        )

        # drain stderr in a background thread to avoid deadlocks
        stderr_lines: list[str] = []

        def _drain_stderr():
            assert process.stderr is not None
            for raw_line in iter(process.stderr.readline, b""):
                stderr_lines.append(raw_line.decode("utf-8", errors="replace"))

        err_thread = threading.Thread(target=_drain_stderr, daemon=True)
        err_thread.start()

        # watch for cancellation independently of FFmpeg's output
        stop_events = [e for e in (cancel_event, abort_event) if e is not None]
        cancelled = threading.Event()

        def _watch_cancel():
            while process.poll() is None:
                if any(e.is_set() for e in stop_events):
                    cancelled.set()
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                    return
                time.sleep(0.2)

        watch_thread = None
        if stop_events:
            watch_thread = threading.Thread(target=_watch_cancel, daemon=True)
            watch_thread.start()

        try:
            if use_progress:
                assert process.stdout is not None
                current_time = 0.0
                current_speed = 0.0
                for raw_line in iter(process.stdout.readline, b""):
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("out_time="):
                        time_str = line.split("=", 1)[1]
                        parsed = self._parse_time(time_str)
                        if parsed is not None:
                            current_time = parsed
                    elif line.startswith("speed="):
                        speed_str = line.split("=", 1)[1].strip().rstrip("x")
                        try:
                            current_speed = float(speed_str)
                        except (ValueError, TypeError):
                            current_speed = 0.0
                    elif line.startswith("progress="):
                        # end-of-chunk marker — emit progress
                        if total_duration > 0:
                            pct = min(100.0, current_time / total_duration * 100)
                            progress_callback(ProgressInfo(
                                percent=pct,
                                speed=current_speed,
                                current_time=current_time,
                            ))
            else:
                if process.stdout:
                    process.stdout.read()

            process.wait()
        except Exception:
            process.kill()
            process.wait()
            raise
        finally:
            if watch_thread is not None:
                watch_thread.join(timeout=15)
            err_thread.join(timeout=5)

        if cancelled.is_set():
            raise CancelledError("Обработка отменена")

        if process.returncode != 0:
            tail = "".join(stderr_lines[-30:])
            raise FFmpegError(
                f"FFmpeg exited with code {process.returncode}:\n{tail}"
            )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_time(time_str: str) -> float | None:
        """Parse ``HH:MM:SS.micro`` into seconds."""
        m = re.match(r"(\d+):(\d+):(\d+\.?\d*)", time_str)
        if not m:
            return None
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)
