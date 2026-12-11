"""
YouTube downloader module using yt-dlp with native asyncio subprocesses.

Highlights:
- Subprocess output is drained with communicate(), so a chatty yt-dlp can never deadlock on a full pipe.
- Output files are discovered deterministically (``--print after_move:filepath``), not by globbing mtimes.
- Cancelling is non-blocking: the process group gets SIGTERM, then SIGKILL after a grace period.
- Each yt-dlp run uses a private copy of cookies.txt, so parallel runs can't corrupt the shared file.
"""

import asyncio
import contextlib
import glob
import json
import logging
import os
import shutil
import signal
import tempfile
import time
from pathlib import Path
from typing import Optional, Dict, Any, List, Callable, Tuple

from config import (
    FFMPEG_PATH,
    COOKIES_PATH,
    QUALITY_OPTIONS,
    MAX_UPLOAD_BYTES,
    MAX_UPLOAD_MB,
    MAX_CONCURRENT_DOWNLOADS,
)
from utils import get_user_download_dir

logger = logging.getLogger(__name__)

# Single source of truth for quality formats (previously a second, divergent table lived here).
FORMAT_STRINGS = QUALITY_OPTIONS
DEFAULT_QUALITY = "720p"

INFO_TIMEOUT = 45
PLAYLIST_TIMEOUT = 90
SEARCH_TIMEOUT = 45
KILL_GRACE_SECONDS = 5

# Limits how many yt-dlp downloads run at once (replaces the old 4-worker thread pool).
_download_slots = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)

active_processes: Dict[int, "asyncio.subprocess.Process"] = {}


class FileTooLarge(Exception):
    """Downloaded file exceeds the Telegram upload limit."""

    def __init__(self, size: int):
        self.size = size
        super().__init__(f"File is {size} bytes, limit is {MAX_UPLOAD_BYTES}")


# ==================== Process control ====================

def _cleanup_temp_files(user_id: int) -> None:
    try:
        user_dir = get_user_download_dir(user_id)
        if not user_dir.exists():
            return

        for temp_file in user_dir.iterdir():
            if temp_file.suffix.lower() in ('.part', '.ytdl'):
                try:
                    temp_file.unlink()
                    logger.info(f"Deleted temp file: {temp_file}")
                except FileNotFoundError:
                    pass
                except Exception as del_err:
                    logger.warning(f"Could not delete temp file {temp_file}: {del_err}")
    except Exception as e:
        logger.warning(f"Could not clean temp files for user {user_id}: {e}")


def _signal_group(proc, sig) -> None:
    """Send a signal to the process group (start_new_session => pgid == pid)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


def _sigkill_if_alive(proc) -> None:
    if proc.returncode is None:
        logger.warning(f"Process {proc.pid} ignored SIGTERM - sending SIGKILL")
        _signal_group(proc, signal.SIGKILL)


async def _terminate(proc, grace: float = KILL_GRACE_SECONDS) -> None:
    """Terminate a process group and reap it."""
    if proc.returncode is not None:
        return
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except asyncio.TimeoutError:
        _signal_group(proc, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await proc.wait()


def kill_user_process(user_id: int) -> bool:
    """
    Non-blocking kill: signals the process group and schedules a SIGKILL fallback.
    The coroutine awaiting the process reaps it and removes temp files.
    """
    proc = active_processes.get(user_id)
    if proc is None or proc.returncode is not None:
        _cleanup_temp_files(user_id)
        return False

    _signal_group(proc, signal.SIGTERM)
    logger.info(f"Sent SIGTERM to process group for user {user_id} (pid={proc.pid})")
    with contextlib.suppress(RuntimeError):  # no running loop (called from a plain thread)
        asyncio.get_running_loop().call_later(KILL_GRACE_SECONDS, _sigkill_if_alive, proc)
    return True


def cancel_download(user_id: int) -> bool:
    killed = kill_user_process(user_id)
    _cleanup_temp_files(user_id)
    return killed


def is_process_active(user_id: int) -> bool:
    proc = active_processes.get(user_id)
    if proc is None:
        return False
    if proc.returncode is None:
        return True
    active_processes.pop(user_id, None)
    return False


async def _run_capture(cmd: List[str], timeout: float) -> Tuple[str, str, int]:
    """Run a short yt-dlp command (info/search/playlist) with a timeout."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except Exception as e:
        return "", str(e), 1

    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        await _terminate(proc)
        return "", "Timeout", 1
    except asyncio.CancelledError:
        await _terminate(proc)
        raise
    return out.decode('utf-8', errors='ignore'), err.decode('utf-8', errors='ignore'), proc.returncode


async def _run_process(
    cmd: List[str],
    user_id: int,
    cwd: str,
    downloader: "YouTubeDownloader",
) -> Tuple[str, str, int]:
    """Run a long download. Returns (stdout, stderr, returncode); returncode -1 means cancelled."""
    async with _download_slots:
        if downloader.cancelled:
            return "", "cancelled", -1

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                start_new_session=True,
            )
        except Exception as e:
            return "", str(e), 1

        active_processes[user_id] = proc
        logger.info(f"Started yt-dlp pid={proc.pid} for user {user_id}")

        # A cancel that arrived while the process was starting up.
        if downloader.cancelled:
            await _terminate(proc)

        try:
            out, err = await proc.communicate()  # drains both pipes: no deadlock
        except asyncio.CancelledError:
            await _terminate(proc)
            _cleanup_temp_files(user_id)
            raise
        finally:
            if active_processes.get(user_id) is proc:
                active_processes.pop(user_id, None)

    if downloader.cancelled:
        _cleanup_temp_files(user_id)
        return "", "cancelled", -1

    return out.decode('utf-8', errors='ignore'), err.decode('utf-8', errors='ignore'), proc.returncode


# ==================== Helpers ====================

def clean_text(text: str) -> str:
    if not text:
        return "Unknown"
    text = str(text)
    replacements = {
        '؟': '?', '،': ',', '؛': ';',
        '\u201c': '"', '\u201d': '"',
        '\u2018': "'", '\u2019': "'",
        '\u2026': '...'
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    text = ''.join(c for c in text if c == '\n' or c == '\t' or ord(c) >= 32)
    return text.strip() or "Unknown"


class VideoMetadata:
    def __init__(self):
        self.title: str = ""
        self.duration: int = 0
        self.width: int = 1280
        self.height: int = 720
        self.thumbnail_url: str = ""
        self.thumbnail_path: Optional[Path] = None
        self.video_path: Optional[Path] = None
        self.audio_path: Optional[Path] = None
        self.filesize: int = 0
        self.uploader: str = ""
        self.video_id: str = ""
        self.url: str = ""


def _safe_title(title: str) -> str:
    return "".join(c for c in (title or "")[:50] if c.isalnum() or c in ' -_').strip() or "video"


class YouTubeDownloader:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.download_dir = get_user_download_dir(user_id)
        self.cancelled = False
        self._tmp_cookie_files: List[Path] = []

    def cancel(self) -> bool:
        self.cancelled = True
        return cancel_download(self.user_id)

    def is_cancelled(self) -> bool:
        return self.cancelled

    # ---------- housekeeping ----------

    def _clean_download_dir(self) -> None:
        """Explicitly wipe this user's media (no longer called automatically before downloads)."""
        extensions = ['.mp4', '.mkv', '.webm', '.mov', '.jpg', '.png', '.webp', '.mp3', '.m4a', '.opus', '.part', '.ytdl']
        for file in self.download_dir.iterdir():
            if file.suffix.lower() in extensions:
                try:
                    file.unlink()
                    logger.info(f"Cleaned: {file.name}")
                except Exception:
                    pass

    def _remove_by_base(self, base: str) -> None:
        """Delete only the files that belong to one download (same base name)."""
        for file in self.download_dir.glob(f"{glob.escape(base)}*"):
            with contextlib.suppress(OSError):
                file.unlink()

    def _private_cookie_copy(self) -> Optional[Path]:
        """yt-dlp rewrites its cookie jar on exit; give every run its own copy."""
        if not COOKIES_PATH.exists():
            return None
        try:
            fd, name = tempfile.mkstemp(prefix=f"ytdlp_cookies_{self.user_id}_", suffix=".txt")
            os.close(fd)
            shutil.copyfile(COOKIES_PATH, name)
            path = Path(name)
            self._tmp_cookie_files.append(path)
            return path
        except OSError as e:
            logger.warning(f"Could not copy cookies, using shared file: {e}")
            return COOKIES_PATH

    def _release_tmp(self) -> None:
        while self._tmp_cookie_files:
            with contextlib.suppress(OSError):
                self._tmp_cookie_files.pop().unlink()

    def _get_base_cmd(self, playlist: bool = False) -> List[str]:
        cmd = [
            "yt-dlp",
            "--js-runtimes", "node",
            "--remote-components", "ejs:github",
            "--no-warnings",
        ]
        if not playlist:
            cmd.append("--no-playlist")
        if FFMPEG_PATH and FFMPEG_PATH != "ffmpeg":
            cmd.extend(["--ffmpeg-location", FFMPEG_PATH])
        cookie = self._private_cookie_copy()
        if cookie:
            cmd.extend(["--cookies", str(cookie)])
        return cmd

    def _printed_path(self, stdout: str) -> Optional[Path]:
        """Last line printed by ``--print after_move:filepath`` that exists on disk."""
        for line in reversed([l.strip() for l in stdout.splitlines() if l.strip()]):
            candidate = Path(line)
            if candidate.is_file():
                return candidate
        return None

    def _find_output(self, base: str, extensions: Tuple[str, ...]) -> Optional[Path]:
        for ext in extensions:
            candidate = self.download_dir / f"{base}{ext}"
            if candidate.is_file():
                return candidate
        return None

    async def _shrink_thumbnail(self, path: Path) -> None:
        """Telegram wants thumbnails as JPEG, <=200 KB, <=320 px. Best effort via ffmpeg."""
        tmp = path.with_name(path.stem + "_tg.jpg")
        try:
            proc = await asyncio.create_subprocess_exec(
                FFMPEG_PATH, "-y", "-loglevel", "error", "-i", str(path),
                "-vf", "scale='min(320,iw)':-2", "-q:v", "5", str(tmp),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 20)
            if proc.returncode == 0 and tmp.exists():
                os.replace(tmp, path)
        except Exception as e:
            logger.debug(f"Thumbnail shrink skipped: {e}")
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink()

    # ---------- info ----------

    async def get_video_info(self, url: str) -> Optional[Dict[str, Any]]:
        if self.cancelled:
            return None

        try:
            cmd = self._get_base_cmd()
            cmd.extend(["--dump-json", "--no-download", url])
            stdout, stderr, code = await _run_capture(cmd, INFO_TIMEOUT)
        finally:
            self._release_tmp()

        if code == 0 and stdout.strip():
            for line in stdout.splitlines():
                if line.strip():
                    try:
                        return json.loads(line)
                    except ValueError:
                        break
        return None

    async def get_video_metadata(self, url: str) -> Optional[VideoMetadata]:
        info = await self.get_video_info(url)
        if not info:
            return None

        metadata = VideoMetadata()
        metadata.url = url
        metadata.title = clean_text(info.get('title', 'Unknown'))
        metadata.duration = int(info.get('duration', 0) or 0)
        metadata.width = int(info.get('width', 1280) or 1280)
        metadata.height = int(info.get('height', 720) or 720)
        metadata.uploader = clean_text(info.get('uploader', 'Unknown'))
        metadata.video_id = info.get('id', '') or ''

        thumbnails = info.get('thumbnails', [])
        if thumbnails:
            best_thumb = max(
                thumbnails,
                key=lambda x: (x.get('width', 0) or 0) * (x.get('height', 0) or 0),
            )
            metadata.thumbnail_url = best_thumb.get('url', '')
        else:
            metadata.thumbnail_url = info.get('thumbnail', '') or ''

        return metadata

    async def get_playlist_info(self, url: str) -> Optional[Dict[str, Any]]:
        if self.cancelled:
            return None

        try:
            cmd = self._get_base_cmd(playlist=True)
            cmd.extend(["--flat-playlist", "--dump-json", url])
            stdout, stderr, code = await _run_capture(cmd, PLAYLIST_TIMEOUT)
        finally:
            self._release_tmp()

        if code != 0 or not stdout.strip():
            return None

        entries: List[Dict[str, Any]] = []
        playlist_title = None
        playlist_uploader = None

        for line in stdout.strip().split('\n'):
            if not line.strip():
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get('_type') == 'playlist':
                playlist_title = data.get('title')
                playlist_uploader = data.get('uploader')
            else:
                entries.append(data)

        # --flat-playlist --dump-json emits one JSON per entry and normally no playlist object;
        # the playlist info is carried by each entry instead.
        if entries:
            first = entries[0]
            playlist_title = playlist_title or first.get('playlist_title') or first.get('playlist')
            playlist_uploader = (
                playlist_uploader or first.get('playlist_uploader') or first.get('playlist_channel')
            )

        return {
            'title': clean_text(playlist_title or 'Playlist'),
            'entries': entries,
            'uploader': clean_text(playlist_uploader or 'Unknown'),
        }

    async def search_videos(self, query: str, max_results: int = 5) -> List[Dict[str, Any]]:
        """Search YouTube. Returns dicts with id, title, uploader, duration and url."""
        query = " ".join((query or "").split())
        if not query or self.cancelled:
            return []

        try:
            cmd = self._get_base_cmd(playlist=True)
            cmd.extend(["--flat-playlist", "--dump-json", f"ytsearch{int(max_results)}:{query}"])
            stdout, stderr, code = await _run_capture(cmd, SEARCH_TIMEOUT)
        finally:
            self._release_tmp()

        results: List[Dict[str, Any]] = []
        for line in stdout.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            video_id = entry.get('id')
            if not video_id:
                continue
            url = entry.get('url') or entry.get('webpage_url') or f"https://www.youtube.com/watch?v={video_id}"
            results.append({
                'id': video_id,
                'title': clean_text(entry.get('title')),
                'uploader': clean_text(entry.get('uploader') or entry.get('channel')),
                'duration': int(entry.get('duration') or 0),
                'url': url,
            })

        if not results and code != 0:
            raise Exception((stderr or "search failed").strip()[:200])
        return results[:max_results]

    # ---------- downloads ----------

    async def _prepare(self, url: str) -> Tuple[VideoMetadata, str]:
        metadata = await self.get_video_metadata(url)
        if not metadata:
            metadata = VideoMetadata()
            metadata.url = url
            metadata.title = "Unknown"
            metadata.video_id = str(int(time.time()))
        video_id = metadata.video_id or str(int(time.time()))
        metadata.video_id = video_id
        return metadata, f"{_safe_title(metadata.title)}_{video_id}"

    def _enforce_size(self, path: Path, metadata: VideoMetadata, base: str) -> None:
        metadata.filesize = path.stat().st_size
        if metadata.filesize > MAX_UPLOAD_BYTES:
            self._remove_by_base(base)
            raise FileTooLarge(metadata.filesize)

    async def download_video_with_metadata(
        self, url: str, quality: str = DEFAULT_QUALITY, progress_callback: Optional[Callable] = None
    ) -> Optional[VideoMetadata]:
        if self.cancelled:
            return None

        metadata, base = await self._prepare(url)
        if self.cancelled:
            return None

        format_string = FORMAT_STRINGS.get(quality, FORMAT_STRINGS[DEFAULT_QUALITY])
        output_template = str(self.download_dir / f"{base}.%(ext)s")

        try:
            cmd = self._get_base_cmd()
            cmd.extend([
                "-f", format_string,
                "-o", output_template,
                "--merge-output-format", "mp4",
                "--write-thumbnail", "--convert-thumbnails", "jpg",
                "--no-progress",
                "--print", "after_move:filepath", "--no-simulate",
                url,
            ])
            logger.info(f"Downloading: {metadata.title}  quality={quality}")
            stdout, stderr, code = await _run_process(cmd, self.user_id, str(self.download_dir), self)
        finally:
            self._release_tmp()

        if self.cancelled or code == -1:
            self._remove_by_base(base)
            return None

        if code != 0:
            raise Exception(stderr or stdout)

        video_path = self._printed_path(stdout) or self._find_output(base, (".mp4", ".mkv", ".webm"))
        if not video_path:
            raise Exception("No video file found after download")

        metadata.video_path = video_path
        self._enforce_size(video_path, metadata, base)

        thumb = self.download_dir / f"{base}.jpg"
        if thumb.is_file():
            await self._shrink_thumbnail(thumb)
            metadata.thumbnail_path = thumb

        return metadata

    async def download_audio_with_metadata(
        self, url: str, progress_callback: Optional[Callable] = None
    ) -> Optional[VideoMetadata]:
        """Download audio as MP3. The result is stored in ``metadata.audio_path``."""
        if self.cancelled:
            return None

        metadata, base = await self._prepare(url)
        if self.cancelled:
            return None

        output_template = str(self.download_dir / f"{base}.%(ext)s")

        try:
            cmd = self._get_base_cmd()
            cmd.extend([
                "-f", "bestaudio/best",
                "-o", output_template,
                "-x",
                "--audio-format", "mp3",
                "--audio-quality", "0",
                "--no-progress",
                "--print", "after_move:filepath", "--no-simulate",
                url,
            ])
            stdout, stderr, code = await _run_process(cmd, self.user_id, str(self.download_dir), self)
        finally:
            self._release_tmp()

        if self.cancelled or code == -1:
            self._remove_by_base(base)
            return None

        if code != 0:
            raise Exception(stderr or stdout)

        audio_path = self._printed_path(stdout) or self._find_output(base, (".mp3", ".m4a", ".opus"))
        if not audio_path:
            raise Exception("No audio file found after download")

        metadata.audio_path = audio_path
        self._enforce_size(audio_path, metadata, base)
        return metadata

    async def download_audio(self, url: str, progress_callback: Optional[Callable] = None) -> Optional[Path]:
        """Backward-compatible wrapper returning only the audio path."""
        metadata = await self.download_audio_with_metadata(url, progress_callback)
        return metadata.audio_path if metadata else None

    async def download_thumbnail(self, url: str) -> Optional[VideoMetadata]:
        """Download the video's thumbnail as a full-size JPEG into ``metadata.thumbnail_path``."""
        if self.cancelled:
            return None

        metadata, base = await self._prepare(url)
        if self.cancelled:
            return None

        output_template = str(self.download_dir / f"{base}.%(ext)s")

        try:
            cmd = self._get_base_cmd()
            cmd.extend([
                "--skip-download",
                "--write-thumbnail", "--convert-thumbnails", "jpg",
                "-o", output_template,
                url,
            ])
            stdout, stderr, code = await _run_process(cmd, self.user_id, str(self.download_dir), self)
        finally:
            self._release_tmp()

        if self.cancelled or code == -1:
            self._remove_by_base(base)
            return None

        if code != 0:
            raise Exception(stderr or stdout)

        thumb = self._find_output(base, (".jpg", ".jpeg", ".png", ".webp"))
        if not thumb:
            raise Exception("No thumbnail found for this video")

        metadata.thumbnail_path = thumb
        metadata.filesize = thumb.stat().st_size
        return metadata


def get_error_message(exception: Exception) -> str:
    if isinstance(exception, FileTooLarge):
        return f"❌ File is too large for Telegram (limit {MAX_UPLOAD_MB} MB). Try a lower quality."

    error_str = str(exception).lower()

    if 'cancel' in error_str:
        return "🛑 Download was cancelled."
    if 'private video' in error_str:
        return "❌ This video is private."
    if any(p in error_str for p in ('confirm your age', 'age-restricted', 'age restricted', 'inappropriate for some users')):
        return "❌ This video is age-restricted."
    if any(p in error_str for p in ('not available in your country', 'geo restrict', 'geo-restrict', 'blocked it in your country')):
        return "❌ Video not available in this region."
    if 'copyright' in error_str:
        return "❌ Video removed due to copyright."
    if any(p in error_str for p in ("not a bot", 'sign in to confirm')):
        return "❌ YouTube is blocking. Update cookies!"
    if any(p in error_str for p in ('page needs to be reloaded', 'cookies are no longer valid')):
        return "❌ Session expired. Update cookies!"
    if 'video unavailable' in error_str or 'is unavailable' in error_str or 'has been removed' in error_str:
        return "❌ This video is unavailable."
    if 'ffmpeg' in error_str or 'postprocessing' in error_str or 'conversion' in error_str:
        return "❌ Video conversion failed. Try different quality."
    return f"❌ Download failed: {str(exception)[:80]}"
