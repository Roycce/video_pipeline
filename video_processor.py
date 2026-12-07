"""
Stream Auto Cutter — Video Processor.

High-level processing pipeline for a single stream:
probe → split into segments → for each segment: concat + overlay + encode.
"""

from __future__ import annotations

import math
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Callable

from ffmpeg_handler import FFmpegHandler, ProgressInfo, CancelledError


class VideoProcessor:
    """
    Processes one stream file through the full pipeline.

    This is a plain class (not a QObject) — the caller (QueueManager)
    provides callbacks for progress, logging, and cancellation.
    """

    def __init__(self, ffmpeg: FFmpegHandler):
        self._ffmpeg = ffmpeg
        # caches for intro / outro probes (same files across segments)
        self._intro_info: dict | None = None
        self._outro_info: dict | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process_stream(
        self,
        stream_path: str,
        settings: dict,
        progress_callback: Callable[[int, int, float, float], None] | None = None,
        cancel_event: threading.Event | None = None,
        pause_check: Callable[[], bool] | None = None,
        log_callback: Callable[[str], None] | None = None,
    ) -> None:
        """
        Full pipeline for *stream_path*.

        Parameters
        ----------
        progress_callback(segment_idx, total_segments, percent, speed)
            Called repeatedly during encoding with current segment index,
            total number of segments, 0-100 % progress for that segment,
            and current encoding speed (e.g. 2.4 = 2.4x realtime).
        cancel_event
            A ``threading.Event`` — if set, processing stops ASAP.
        pause_check()
            Returns ``True`` while paused. Checked between segments.
        log_callback(message)
            Receives human-readable log messages.
        """

        def _log(msg: str) -> None:
            if log_callback:
                log_callback(msg)

        # 1. Probe source
        _log(f"Анализ: {Path(stream_path).name}")
        source_info = self._ffmpeg.probe_video(stream_path)
        total_duration = source_info["duration"]
        _log(
            f"  Длительность: {self._fmt_time(total_duration)}, "
            f"{source_info['width']}×{source_info['height']}, "
            f"{source_info['fps']} fps"
        )

        # 1b. Resolve codec once: warn loudly if the GPU encoder is unavailable
        codec = settings.get("codec", "h264_nvenc")
        resolved_codec, fell_back = self._ffmpeg.resolve_codec(codec)
        if fell_back:
            _log(f"  ⚠ Кодек {codec} недоступен, кодирую на CPU ({resolved_codec}). "
                 f"Обнови драйвер видеокарты.")
        settings = dict(settings)
        settings["codec"] = resolved_codec

        # 2. Resolve intro / outro
        intro_path = self._resolve_asset(settings, "intro")
        outro_path = self._resolve_asset(settings, "outro")

        intro_dur = 0.0
        outro_dur = 0.0
        intro_has_audio = True
        outro_has_audio = True
        if intro_path:
            self._intro_info = self._ffmpeg.probe_video(intro_path)
            intro_dur = self._intro_info["duration"]
            intro_has_audio = self._intro_info.get("has_audio", True)
            _log(f"  Интро: {intro_dur:.1f} сек" + ("" if intro_has_audio else " (без звука)"))
        if outro_path:
            self._outro_info = self._ffmpeg.probe_video(outro_path)
            outro_dur = self._outro_info["duration"]
            outro_has_audio = self._outro_info.get("has_audio", True)
            _log(f"  Аутро: {outro_dur:.1f} сек" + ("" if outro_has_audio else " (без звука)"))
        segment_has_audio = source_info.get("has_audio", True)
        if not segment_has_audio:
            _log("  ⚠ В стриме нет звуковой дорожки")

        # 3. Calculate segments
        seg_min = settings.get("segment_duration_min", 16)
        seg_sec = seg_min * 60
        segments = self.calculate_segments(total_duration, seg_sec)
        n_segments = len(segments)
        _log(f"  Нарезка на {n_segments} частей по ~{seg_min} мин")

        # 4. Resolve target resolution / fps
        target_w, target_h = self._resolve_resolution(settings, source_info)
        target_fps = self._resolve_fps(settings, source_info)

        # 5. Prepare output directory
        source_dir = Path(stream_path).parent
        output_dir = source_dir / settings.get("output_subfolder", "output")
        output_dir.mkdir(parents=True, exist_ok=True)

        stem = Path(stream_path).stem
        skip_existing = settings.get("skip_existing_parts", True)
        max_workers = max(1, int(settings.get("parallel_workers", 2)))
        _log(f"  Режим кодирования: {max_workers} параллельных поток{'а' if max_workers < 5 else 'ов'}")

        # 6. Process segments in parallel (Zero-Disk Temp)
        lock = threading.Lock()
        abort = threading.Event()  # set when any segment fails
        progress_state: dict[int, dict[str, float]] = {
            i: {"pct": 0.0, "speed": 0.0} for i in range(n_segments)
        }

        def _report_progress(active_idx: int):
            with lock:
                total_pct = sum(s["pct"] for s in progress_state.values()) / n_segments
                total_speed = sum(s["speed"] for s in progress_state.values() if s["pct"] < 100.0)
            if progress_callback:
                progress_callback(active_idx, n_segments, total_pct, total_speed)

        def _process_one_segment(seg_idx: int, start: float, dur: float):
            self._wait_if_paused(pause_check, cancel_event)
            if (cancel_event and cancel_event.is_set()) or abort.is_set():
                return

            part_num = seg_idx + 1
            out_path = output_dir / f"{stem}_part{part_num:02d}.mp4"
            tmp_path = output_dir / f"{stem}_part{part_num:02d}.tmp.mp4"

            if skip_existing and self._is_valid_output(out_path):
                with lock:
                    progress_state[seg_idx]["pct"] = 100.0
                    progress_state[seg_idx]["speed"] = 0.0
                _report_progress(seg_idx)
                _log(f"  ⏭ Часть {part_num}/{n_segments} уже готова — пропуск ({out_path.name})")
                return

            tmp_path.unlink(missing_ok=True)
            _log(f"▶ Сегмент {part_num}/{n_segments}  "
                 f"[{self._fmt_time(start)} → {self._fmt_time(start + dur)}]")

            total_out_dur = dur + intro_dur + outro_dur

            proc_cmd = self._ffmpeg.build_processing_command(
                segment_path=str(stream_path),
                output_path=str(tmp_path),
                settings=settings,
                intro_path=intro_path,
                outro_path=outro_path,
                segment_duration=dur,
                target_w=target_w,
                target_h=target_h,
                target_fps=str(target_fps) if target_fps else None,
                intro_duration=intro_dur,
                outro_duration=outro_dur,
                start_sec=start,
                segment_has_audio=segment_has_audio,
                intro_has_audio=intro_has_audio,
                outro_has_audio=outro_has_audio,
            )

            def _on_progress(info: ProgressInfo):
                with lock:
                    progress_state[seg_idx]["pct"] = info.percent
                    progress_state[seg_idx]["speed"] = info.speed
                _report_progress(seg_idx)

            try:
                self._ffmpeg.run_command(
                    proc_cmd,
                    total_duration=total_out_dur,
                    progress_callback=_on_progress,
                    cancel_event=cancel_event,
                    abort_event=abort,
                )
                tmp_path.replace(out_path)
            except BaseException:
                # remove only the half-written temp file; keep intact finished parts
                tmp_path.unlink(missing_ok=True)
                raise

            with lock:
                progress_state[seg_idx]["pct"] = 100.0
                progress_state[seg_idx]["speed"] = 0.0
            _report_progress(seg_idx)
            _log(f"  ✓ Часть {part_num} готова → {out_path.name}")

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(_process_one_segment, seg_idx, start, dur): seg_idx
                for seg_idx, (start, dur) in enumerate(segments)
            }
            first_error: BaseException | None = None
            for future in as_completed(futures):
                if cancel_event and cancel_event.is_set():
                    for f in futures:
                        f.cancel()
                try:
                    future.result()
                except CancelledError:
                    pass  # cancelled by user or aborted due to another segment's error
                except Exception as e:
                    if first_error is None:
                        first_error = e
                        abort.set()
                        for f in futures:
                            f.cancel()

        if first_error is not None:
            raise first_error

        if cancel_event and cancel_event.is_set():
            _log("⏹ Обработка отменена")
            return

        _log(f"✅ {Path(stream_path).name} — обработка завершена "
             f"({n_segments} частей)")

    def _is_valid_output(self, path: Path) -> bool:
        """Return True if *path* is an existing, non-empty, probeable video file."""
        try:
            if not path.is_file() or path.stat().st_size < 1024:
                return False
            info = self._ffmpeg.probe_video(path)
            return info.get("duration", 0) > 0 and info.get("width", 0) > 0
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def calculate_segments(
        total_duration: float, segment_duration: float
    ) -> list[tuple[float, float]]:
        """
        Return list of (start_sec, duration_sec) for each segment.
        If the last segment is shorter than segment_duration, its start
        time is shifted backwards to overlap, ensuring all segments are
        exactly segment_duration (unless total_duration < segment_duration).
        """
        if segment_duration <= 0:
            segment_duration = 960
            
        if total_duration <= segment_duration:
            return [(0.0, total_duration)]
            
        n = max(1, math.ceil(total_duration / segment_duration))
        segments = []
        for i in range(n):
            start = i * segment_duration
            dur = min(segment_duration, total_duration - start)
            
            # overlap last segment to make it exactly segment_duration
            if i == n - 1 and dur < segment_duration:
                start = max(0.0, total_duration - segment_duration)
                dur = segment_duration
                
            if dur > 0:
                segments.append((start, dur))
        return segments

    @staticmethod
    def _resolve_resolution(settings: dict, info: dict) -> tuple[int, int]:
        res = settings.get("resolution", "source")
        if res == "source":
            return info["width"], info["height"]
        if res == "custom":
            return (
                settings.get("custom_resolution_w", 1920),
                settings.get("custom_resolution_h", 1080),
            )
        parts = res.split("x")
        if len(parts) == 2:
            return int(parts[0]), int(parts[1])
        return info["width"], info["height"]

    @staticmethod
    def _resolve_fps(settings: dict, info: dict) -> float | None:
        fps = settings.get("fps", "source")
        if fps == "source":
            return None
        try:
            return float(fps)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _resolve_asset(settings: dict, kind: str) -> str | None:
        """Return path to intro/outro/logo if enabled and file exists."""
        enabled = settings.get(f"{kind}_enabled", False)
        path = settings.get(f"{kind}_path", "")
        if enabled and path and Path(path).is_file():
            return path
        return None

    @staticmethod
    def _wait_if_paused(
        pause_check: Callable[[], bool] | None,
        cancel_event: threading.Event | None,
    ) -> None:
        """Block while paused, checking for cancellation."""
        if not pause_check:
            return
        import time
        while pause_check():
            if cancel_event and cancel_event.is_set():
                return
            time.sleep(0.2)

    @staticmethod
    def _fmt_time(seconds: float) -> str:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        if h:
            return f"{h}:{m:02d}:{s:02d}"
        return f"{m}:{s:02d}"
