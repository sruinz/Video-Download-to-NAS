import yt_dlp
import os
import asyncio
import logging
import re
import shutil
import time
from typing import Dict, Optional
from datetime import datetime
from pathlib import Path
from weakref import WeakKeyDictionary
from sqlalchemy.orm import Session
from .database import DownloadedFile
from .download_rate_limit import resolve_download_rate_limit
from .playlist_helper import check_user_storage_quota, resolve_playlist_policy
from .subtitle_helper import (
    build_companion_subtitle_filename,
    normalize_subtitle_format,
    parse_subtitle_languages,
)

DOWNLOADS_DIR = "/app/downloads"
os.makedirs(DOWNLOADS_DIR, exist_ok=True)

# Global download status tracker
download_status: Dict[str, dict] = {}
cancelled_downloads: set[str] = set()
_progress_last_ws_emit: Dict[str, float] = {}
_progress_last_tg_emit: Dict[str, float] = {}
WS_PROGRESS_INTERVAL = 0.5
TG_PROGRESS_INTERVAL = 4.0

RATE_LIMIT_RETRY_DELAYS = (30, 60)
_download_execution_locks = WeakKeyDictionary()
VIDEO_EXTENSIONS = frozenset({
    '.mp4', '.mkv', '.webm', '.avi', '.mov', '.flv', '.3gp', '.m4v',
    '.mpg', '.mpeg', '.ts', '.m2ts', '.f4v', '.ogv',
})
AUDIO_EXTENSIONS = frozenset({
    '.mp3', '.m4a', '.opus', '.ogg', '.wav', '.flac', '.aac', '.wma',
    '.alac', '.aiff',
})
SUBTITLE_EXTENSIONS = frozenset({
    '.srt', '.vtt', '.ass', '.ssa', '.lrc', '.ttml', '.dfxp', '.srv1',
    '.srv2', '.srv3', '.json3',
})
COMPLETED_DOWNLOAD_EXTENSIONS = (
    VIDEO_EXTENSIONS | AUDIO_EXTENSIONS | SUBTITLE_EXTENSIONS
)


class DownloadCancelledError(Exception):
    """사용자 요청으로 다운로드가 중단되었을 때 발생하는 예외."""


def is_download_cancelled(download_id: str) -> bool:
    """해당 download_id에 취소 요청이 등록되었는지 반환한다."""
    return download_id in cancelled_downloads


def request_download_cancel(
    download_id: str,
    user_id: Optional[int] = None,
    is_super_admin: bool = False,
) -> dict:
    """진행 중이거나 대기 중인 다운로드에 취소 플래그를 등록한다."""
    status = download_status.get(download_id)
    if not status:
        return {"ok": False, "code": "not_found", "message": "진행 중인 다운로드를 찾을 수 없습니다."}

    owner_id = status.get("user_id")
    if not is_super_admin and user_id is not None and owner_id is not None and owner_id != user_id:
        return {"ok": False, "code": "forbidden", "message": "본인의 다운로드만 취소할 수 있습니다."}

    if status.get("status") in ("completed", "failed", "cancelled"):
        return {
            "ok": False,
            "code": "already_finished",
            "message": "이미 종료된 다운로드입니다.",
        }

    cancelled_downloads.add(download_id)
    status["cancelling"] = True
    return {"ok": True, "code": "cancelling", "message": "다운로드 취소를 요청했습니다."}


def _cleanup_progress_tracking(download_id: str):
    """완료/중단된 작업의 진행률 스로틀링 및 취소 추적 메모리를 정리한다."""
    _progress_last_ws_emit.pop(download_id, None)
    _progress_last_tg_emit.pop(download_id, None)
    cancelled_downloads.discard(download_id)


def _duration_in_seconds(value) -> Optional[int]:
    """추출기가 반환한 길이를 라이브러리의 정수 초 단위로 정리한다."""
    if value is None:
        return None

    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _get_download_execution_lock() -> asyncio.Lock:
    """현재 이벤트 루프에서 실제 다운로드를 하나씩 실행하는 잠금을 반환한다."""
    loop = asyncio.get_running_loop()
    execution_lock = _download_execution_locks.get(loop)
    if execution_lock is None:
        execution_lock = asyncio.Lock()
        _download_execution_locks[loop] = execution_lock
    return execution_lock


async def _sleep_with_cancel(download_id: str, seconds: float) -> bool:
    """대기 중에도 취소 요청을 0.5초 단위로 감지한다. 취소되면 True 반환."""
    remaining = max(0.0, float(seconds))
    while remaining > 0:
        if is_download_cancelled(download_id):
            return True
        step = min(0.5, remaining)
        await asyncio.sleep(step)
        remaining -= step
    return is_download_cancelled(download_id)


async def _download_with_rate_limit_retry(
    loop,
    ydl_opts: dict,
    url: str,
    download_id: str,
    logger,
) -> dict:
    """원본 서버의 429 응답만 정해진 간격으로 재시도한다."""
    retry_index = 0
    while True:
        if is_download_cancelled(download_id):
            raise DownloadCancelledError("사용자에 의해 다운로드가 취소되었습니다.")
        try:
            return await loop.run_in_executor(
                None,
                lambda: _download_with_ydl(ydl_opts, url),
            )
        except DownloadCancelledError:
            raise
        except Exception as error:
            if "429" not in str(error) or retry_index >= len(RATE_LIMIT_RETRY_DELAYS):
                raise

            delay = RATE_LIMIT_RETRY_DELAYS[retry_index]
            retry_index += 1
            download_status[download_id].update({
                'status': 'pending',
                'progress': 0.0,
                'error': f'원본 서버 요청 제한으로 {delay}초 후 재시도합니다.',
            })
            logger.warning(
                "Source rate limit for %s; retry %s/%s in %s seconds",
                download_id,
                retry_index,
                len(RATE_LIMIT_RETRY_DELAYS),
                delay,
            )
            if await _sleep_with_cancel(download_id, delay):
                raise DownloadCancelledError("사용자에 의해 다운로드가 취소되었습니다.")
            download_status[download_id].update({
                'status': 'downloading',
                'error': None,
            })


def _is_suspicious_requested_filename(requested_filename: str) -> bool:
    """URL 형태이거나 비정상적인 요청 파일명인지 검사한다."""
    trimmed = str(requested_filename).strip()
    if not trimmed:
        return True
    if trimmed.startswith(('http://', 'https://', 'rtmp://', 'blob:')) or '://' in trimmed:
        return True
    if 'watch?v=' in trimmed or 'watch_v=' in trimmed or trimmed.startswith('?'):
        return True
    if trimmed.lower() in ('videoplayback', 'playlist', 'manifest', 'video', 'audio', 'master'):
        return True
    if re.match(r'^[a-zA-Z0-9_-]{11}$', trimmed):
        return True
    return False


def _safe_output_filename(
    requested_filename: Optional[str],
    fallback_filename: str,
    extension: str,
) -> str:
    """요청 파일명을 단일 안전한 파일명으로 정리한다."""
    raw_name = requested_filename
    if not raw_name or _is_suspicious_requested_filename(raw_name):
        raw_name = fallback_filename

    basename = str(raw_name).replace('\\', '/').rsplit('/', 1)[-1]
    stem = Path(basename).stem if Path(basename).suffix else basename
    stem = re.sub(r'[/\\:*?"<>|]', '_', stem).strip(' ._')
    if not stem or _is_suspicious_requested_filename(stem):
        fallback_basename = str(fallback_filename).replace('\\', '/').rsplit('/', 1)[-1]
        stem = Path(fallback_basename).stem if Path(fallback_basename).suffix else fallback_basename
        stem = re.sub(r'[/\\:*?"<>|]', '_', stem).strip(' ._') or 'download'
    return f"{stem[:180]}{extension}"


def _available_output_path(
    output_dir: str,
    filename: str,
    download_id: str,
) -> Path:
    """기존 파일을 덮어쓰지 않는 최종 경로를 반환한다."""
    output_path = Path(output_dir) / filename
    if not output_path.exists():
        return output_path

    suffix = output_path.suffix
    stem = output_path.stem
    candidate = output_path.with_name(f"{stem} ({download_id[:8]}){suffix}")
    sequence = 2
    while candidate.exists():
        candidate = output_path.with_name(
            f"{stem} ({download_id[:8]}-{sequence}){suffix}"
        )
        sequence += 1
    return candidate


def _move_download_to_output(
    source_path: str,
    output_dir: str,
    requested_filename: Optional[str],
    download_id: str,
) -> str:
    """격리된 작업 파일과 썸네일을 사용자 다운로드 폴더로 이동한다."""
    source = Path(source_path)
    filename = _safe_output_filename(
        requested_filename,
        source.name,
        source.suffix,
    )
    destination = _available_output_path(output_dir, filename, download_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)

    source_stem = source.with_suffix('')
    for thumbnail_extension in ['.webp', '.jpg', '.jpeg', '.png', '.gif']:
        source_thumbnail = Path(f"{source_stem}{thumbnail_extension}")
        if not source_thumbnail.exists():
            continue
        destination_thumbnail = destination.with_suffix(thumbnail_extension)
        if destination_thumbnail.exists():
            destination_thumbnail = destination.with_name(
                f"{destination.stem}_{download_id[:8]}{thumbnail_extension}"
            )
        source_thumbnail.replace(destination_thumbnail)
        break

    return str(destination)


def _collect_download_outputs(
    staging_dir: str,
    preferred_filename: str,
    expected_extension: str,
) -> list[Path]:
    """완료된 실제 결과 파일을 주 결과부터 결정적인 순서로 반환한다."""
    staging_root = Path(staging_dir)
    expected_extension = expected_extension.lower()
    preferred_path = Path(preferred_filename)
    output_paths = sorted(
        path
        for path in staging_root.rglob('*')
        if path.is_file()
        and path.suffix.lower() in COMPLETED_DOWNLOAD_EXTENSIONS
    )

    if not output_paths:
        raise FileNotFoundError(
            '완료된 다운로드 결과 파일을 찾을 수 없습니다.'
        )

    output_paths.sort(
        key=lambda path: (
            path != preferred_path,
            path.suffix.lower() != expected_extension,
            str(path),
        )
    )

    return output_paths


def get_resolution_priority(resolution: str) -> int:
    """Get priority value for resolution (higher is better)"""
    priority_map = {
        'best': 9999,
        '2160p': 2160,
        '1440p': 1440,
        '1080p': 1080,
        '720p': 720,
        '480p': 480,
        '360p': 360,
        '240p': 240,
        '144p': 144,
    }
    return priority_map.get(resolution, 0)


def parse_resolution(resolution: str) -> dict:
    """Parse resolution string into yt-dlp format options"""

    # Audio formats
    if resolution.startswith('audio-'):
        audio_format = resolution.split('-')[1]
        return {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': audio_format,
                'preferredquality': '192',
            }],
            'file_type': 'audio'
        }

    # Subtitle formats
    if resolution.startswith('srt') or resolution.startswith('vtt'):
        parts = resolution.split('|')
        subtitle_format = parts[0]
        language = parts[1] if len(parts) > 1 else 'en'
        return {
            'skip_download': True,
            'writesubtitles': True,
            'writeautomaticsub': True,
            'subtitleslangs': [language],
            'subtitlesformat': subtitle_format,
            'file_type': 'subtitle'
        }

    # Video formats
    format_map = {
        'best': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        '2160p': 'bestvideo[height<=2160][ext=mp4]+bestaudio[ext=m4a]/best[height<=2160]',
        '1440p': 'bestvideo[height<=1440][ext=mp4]+bestaudio[ext=m4a]/best[height<=1440]',
        '1080p': 'bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080]',
        '720p': 'bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720]',
        '480p': 'bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/best[height<=480]',
        '360p': 'bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/best[height<=360]',
        '240p': 'bestvideo[height<=240][ext=mp4]+bestaudio[ext=m4a]/best[height<=240]',
        '144p': 'bestvideo[height<=144][ext=mp4]+bestaudio[ext=m4a]/best[height<=144]',
    }

    return {
        'format': format_map.get(resolution, format_map['best']),
        'file_type': 'video'
    }


def progress_hook(
    d: dict,
    download_id: str,
    user_id: int = None,
    ws_manager=None,
    event_loop=None,
    telegram_notifier=None,
    item_prefix: str = "",
    is_playlist_item: bool = False,
):
    """Hook to track download progress and send throttled WebSocket/Telegram updates"""
    # 취소 요청이 들어온 경우 즉시 yt-dlp 실행을 중단시킨다.
    if is_download_cancelled(download_id):
        raise DownloadCancelledError("사용자에 의해 다운로드가 취소되었습니다.")

    # 영상/오디오 다운로드 중 동반 자막 파일(.srt/.vtt 등)의 진행 이벤트는
    # 본 영상 완료 상태로 오인되지 않도록 무시한다.
    hook_filename = d.get('filename', '')
    hook_ext = Path(hook_filename).suffix.lower() if hook_filename else ''
    expected_file_type = download_status.get(download_id, {}).get('file_type')
    if expected_file_type in ('video', 'audio') and hook_ext in SUBTITLE_EXTENSIONS:
        return

    if d['status'] == 'downloading':
        downloaded = d.get('downloaded_bytes', 0) or 0
        total = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
        progress = None
        if total > 0:
            progress = min(100.0, (downloaded / total) * 100)
        else:
            frag_idx = d.get('fragment_index')
            frag_cnt = d.get('fragment_count')
            if frag_idx is not None and frag_cnt and frag_cnt > 0:
                progress = min(100.0, (float(frag_idx) / float(frag_cnt)) * 100)

        if progress is not None:
            speed = d.get('speed', 0)
            eta = d.get('eta', 0)
            base_name = os.path.basename(hook_filename) if hook_filename else ''
            display_name = f"{item_prefix}{base_name}" if item_prefix else base_name

            download_status[download_id] = {
                **download_status.get(download_id, {}),
                'status': 'downloading',
                'progress': progress,
                'speed': speed,
                'eta': eta,
                'filename': hook_filename,
                'display_filename': display_name,
                'error': None
            }

            now = time.monotonic()

            # WebSocket 진행률 스로틀링 (0.5초 간격 또는 완료 직전)
            if ws_manager and user_id and event_loop:
                last_ws = _progress_last_ws_emit.get(download_id, 0.0)
                if (now - last_ws >= WS_PROGRESS_INTERVAL) or progress >= 99.9:
                    _progress_last_ws_emit[download_id] = now
                    try:
                        asyncio.run_coroutine_threadsafe(
                            ws_manager.send_progress(user_id, download_id, {
                                'progress': round(progress, 2),
                                'speed': speed or 0,
                                'eta': eta or 0,
                                'filename': display_name,
                                'status': 'downloading'
                            }),
                            event_loop
                        )
                    except Exception:
                        pass

            # Telegram 진행률 스로틀링 (4초 간격 - Flood Control 및 코루틴 폭주 방지)
            if telegram_notifier and user_id and event_loop:
                current_status = download_status.get(download_id, {})
                if current_status.get('status') == 'completed':
                    return

                last_tg = _progress_last_tg_emit.get(download_id, 0.0)
                if now - last_tg >= TG_PROGRESS_INTERVAL:
                    _progress_last_tg_emit[download_id] = now
                    try:
                        asyncio.run_coroutine_threadsafe(
                            telegram_notifier.send_download_progress_notification(
                                user_id=user_id,
                                download_id=download_id,
                                filename=display_name,
                                progress=progress,
                                speed=speed,
                                eta=eta
                            ),
                            event_loop
                        )
                    except Exception:
                        pass

    elif d['status'] == 'finished':
        if is_playlist_item:
            # 재생목록 내 개별 항목 완료 시 전체 상태를 completed로 덮어쓰지 않는다.
            if download_id in download_status:
                download_status[download_id].update({
                    'progress': 100.0,
                    'filename': hook_filename,
                    'error': None
                })
            return

        if download_id in download_status:
            download_status[download_id].update({
                'status': 'completed',
                'progress': 100.0,
                'filename': hook_filename,
                'error': None
            })
        else:
            download_status[download_id] = {
                'status': 'completed',
                'progress': 100.0,
                'filename': hook_filename,
                'error': None
            }


def _extract_playlist_entries(url: str, proxy_url: Optional[str], max_items: int) -> list[dict]:
    """재생목록/믹스 URL에서 다운로드할 개별 항목 URL 목록만 가볍게 추출한다."""
    extract_opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': 'in_playlist',
        'skip_download': True,
        'noplaylist': False,
        'yes_playlist': True,
        'ignoreerrors': True,
    }
    if proxy_url:
        extract_opts['proxy'] = proxy_url
    if max_items and max_items > 0:
        extract_opts['playlistend'] = max_items

    with yt_dlp.YoutubeDL(extract_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not info:
        return []

    raw_entries = info.get('entries')
    if not raw_entries:
        return []

    entries = []
    for entry in raw_entries:
        if not entry:
            continue
        item_url = entry.get('webpage_url') or entry.get('url')
        if not item_url:
            continue
        if not str(item_url).startswith(('http://', 'https://')):
            # YouTube flat extractor는 11자 video id를 url에 반환한다.
            item_url = f"https://www.youtube.com/watch?v={item_url}"
        entries.append({
            'url': item_url,
            'title': entry.get('title') or '',
        })
        if max_items and max_items > 0 and len(entries) >= max_items:
            break

    return entries


async def _finalize_downloaded_item(
    staging_dir: str,
    user_download_dir: str,
    result: dict,
    expected_extension: str,
    requested_filename: Optional[str],
    download_id: str,
    item_url: str,
    file_type: str,
    db: Session,
    user,
    user_id: int,
) -> tuple[DownloadedFile, str, str, Optional[int]]:
    """격리 폴더의 결과 파일을 즉시 최종 폴더로 이동하고 DB에 등록한다."""
    output_paths = _collect_download_outputs(
        staging_dir,
        result['filename'],
        expected_extension,
    )
    non_subtitle_outputs = [
        path for path in output_paths
        if path.suffix.lower() not in SUBTITLE_EXTENSIONS
    ]
    is_single_media_with_subtitles = (
        len(non_subtitle_outputs) == 1
        and output_paths[0].suffix.lower() not in SUBTITLE_EXTENSIONS
    )

    moved_paths = []
    if is_single_media_with_subtitles:
        primary_source = output_paths[0]
        primary_moved = _move_download_to_output(
            str(primary_source),
            user_download_dir,
            requested_filename,
            download_id,
        )
        moved_paths.append(primary_moved)
        primary_dest_stem = Path(primary_moved).stem

        for companion_path in output_paths[1:]:
            if companion_path.suffix.lower() in SUBTITLE_EXTENSIONS:
                companion_requested = build_companion_subtitle_filename(
                    companion_path.name,
                    primary_source.stem,
                    primary_dest_stem,
                )
            else:
                companion_requested = None
            moved_paths.append(
                _move_download_to_output(
                    str(companion_path),
                    user_download_dir,
                    companion_requested,
                    download_id,
                )
            )
    else:
        output_filename = requested_filename if len(output_paths) == 1 else None
        moved_paths = [
            _move_download_to_output(
                str(output_path),
                user_download_dir,
                output_filename,
                download_id,
            )
            for output_path in output_paths
        ]

    full_path = moved_paths[0]
    result['filename'] = full_path
    relative_path = os.path.relpath(full_path, DOWNLOADS_DIR)
    file_extension = Path(full_path).suffix.lower()

    actual_file_type = file_type
    if file_extension in AUDIO_EXTENSIONS:
        actual_file_type = 'audio'
    elif file_extension in VIDEO_EXTENSIONS:
        actual_file_type = 'video'
    elif file_extension in SUBTITLE_EXTENSIONS:
        actual_file_type = 'subtitle'

    actual_file_size = (
        os.path.getsize(full_path)
        if os.path.exists(full_path)
        else result.get('filesize')
    )

    # 중복 방지 검사
    if actual_file_type == 'subtitle':
        existing_file = db.query(DownloadedFile).filter(
            DownloadedFile.filename == relative_path,
            DownloadedFile.user_id == user_id
        ).first()
        should_update = existing_file is not None
    else:
        existing_file = db.query(DownloadedFile).filter(
            DownloadedFile.original_url == item_url,
            DownloadedFile.user_id == user_id,
            DownloadedFile.file_type == actual_file_type
        ).first()
        should_update = False
        if existing_file:
            existing_ext = os.path.splitext(existing_file.filename)[1].lower()
            if existing_ext == file_extension:
                should_update = True

    if actual_file_type == 'subtitle':
        thumbnail_value = None
        duration_value = None
        metadata = {}
    else:
        local_thumbnail = None
        video_stem = os.path.splitext(full_path)[0]
        for thumb_ext in ('.webp', '.jpg', '.jpeg', '.png', '.gif'):
            potential_thumb = video_stem + thumb_ext
            if os.path.exists(potential_thumb):
                local_thumbnail = os.path.relpath(potential_thumb, DOWNLOADS_DIR)
                break

        thumbnail_value = local_thumbnail if local_thumbnail else result.get('thumbnail')
        duration_value = _duration_in_seconds(result.get('duration'))
        metadata = result.get('metadata', {})

    auto_memo_value = None
    if (
        actual_file_type != 'subtitle'
        and user
        and getattr(user, 'auto_save_description', 0)
        and result.get('description')
    ):
        normalized_desc = str(result.get('description')).strip()
        if normalized_desc:
            auto_memo_value = normalized_desc[:10000]

    if should_update:
        existing_file.filename = relative_path
        existing_file.file_type = actual_file_type
        existing_file.file_size = actual_file_size
        existing_file.thumbnail = thumbnail_value
        existing_file.duration = duration_value
        existing_file.resolution = metadata.get('resolution')
        existing_file.video_codec = metadata.get('video_codec')
        existing_file.audio_codec = metadata.get('audio_codec')
        existing_file.bitrate = metadata.get('bitrate')
        existing_file.framerate = metadata.get('framerate')
        if auto_memo_value and not existing_file.memo:
            existing_file.memo = auto_memo_value
        file_info = existing_file
    else:
        file_info = DownloadedFile(
            filename=relative_path,
            original_url=item_url,
            file_type=actual_file_type,
            file_size=actual_file_size,
            thumbnail=thumbnail_value,
            duration=duration_value,
            resolution=metadata.get('resolution'),
            video_codec=metadata.get('video_codec'),
            audio_codec=metadata.get('audio_codec'),
            bitrate=metadata.get('bitrate'),
            framerate=metadata.get('framerate'),
            memo=auto_memo_value,
            user_id=user_id
        )
        db.add(file_info)

    # 동반 자막 파일 개별 등록
    for companion_moved_path in moved_paths[1:]:
        companion_ext = Path(companion_moved_path).suffix.lower()
        if companion_ext not in SUBTITLE_EXTENSIONS:
            continue
        companion_relative = os.path.relpath(companion_moved_path, DOWNLOADS_DIR)
        companion_size = (
            os.path.getsize(companion_moved_path)
            if os.path.exists(companion_moved_path)
            else None
        )
        existing_subtitle = db.query(DownloadedFile).filter(
            DownloadedFile.filename == companion_relative,
            DownloadedFile.user_id == user_id
        ).first()
        if existing_subtitle:
            existing_subtitle.original_url = item_url
            existing_subtitle.file_type = 'subtitle'
            existing_subtitle.file_size = companion_size
            existing_subtitle.thumbnail = None
            existing_subtitle.duration = None
        else:
            db.add(DownloadedFile(
                filename=companion_relative,
                original_url=item_url,
                file_type='subtitle',
                file_size=companion_size,
                thumbnail=None,
                duration=None,
                user_id=user_id
            ))

    db.commit()
    db.refresh(file_info)

    # 썸네일 없을 시 FFmpeg 폴백 생성
    if actual_file_type == 'video' and not file_info.thumbnail:
        try:
            thumbnail_path = await generate_video_thumbnail(full_path, user_download_dir)
            if thumbnail_path:
                file_info.thumbnail = os.path.relpath(thumbnail_path, DOWNLOADS_DIR)
                db.commit()
                db.refresh(file_info)
        except Exception:
            pass

    return file_info, full_path, relative_path, actual_file_size


def _remove_staging_dir(staging_dir: Optional[str]):
    """단일 임시 작업 디렉토리와 비어 있는 .vdtn-tmp 루트를 정리한다."""
    if not staging_dir:
        return
    shutil.rmtree(staging_dir, ignore_errors=True)
    staging_root = Path(staging_dir).parent
    try:
        staging_root.rmdir()
    except OSError:
        pass


async def download_video(
    url: str,
    resolution: str,
    download_id: str,
    db: Session,
    user_id: int,
    ws_manager=None,
    requested_filename: Optional[str] = None,
    rate_limiter=None,
) -> dict:
    """Download video (or playlist/mix per 3-tier policy) using yt-dlp"""
    from .database import User
    from .telegram.notifications import notification_manager
    from .path_helper import get_user_download_path

    logger = logging.getLogger(__name__)
    logger.info(f"Starting download: {download_id} for user {user_id}, URL: {url}, Resolution: {resolution}")

    staging_dir = None
    cleanup_staging = True

    try:
        download_status[download_id] = {
            'status': 'pending',
            'progress': 0.0,
            'filename': None,
            'display_filename': 'Preparing download...',
            'url': url,
            'resolution': resolution,
            'speed': 0,
            'eta': 0,
            'error': None,
            'user_id': user_id,
            'cancelling': False,
        }

        user = db.query(User).filter(User.id == user_id).first()
        username = user.username if user else f"user_{user_id}"

        # 1) 3계층 재생목록/믹스 정책 판정
        policy = resolve_playlist_policy(db, user, url)
        if policy['mode'] == 'blocked':
            raise ValueError(policy['reason'] or "재생목록 다운로드 권한이 없습니다.")

        # 2) 시작 전 저장 용량 한도 검사 (super_admin 및 0=무제한 면제)
        quota_check = check_user_storage_quota(db, user)
        if not quota_check['allowed']:
            used_gb = quota_check['used_bytes'] / (1024 ** 3)
            raise ValueError(
                f"저장 용량 한도({quota_check['quota_gb']}GB)를 초과했습니다. "
                f"(현재 사용량: {used_gb:.2f}GB)"
            )

        relative_download_path = get_user_download_path(db, user_id, username, url)
        user_download_dir = os.path.join(DOWNLOADS_DIR, relative_download_path)
        Path(user_download_dir).mkdir(parents=True, exist_ok=True)

        options = parse_resolution(resolution)
        file_type = options.pop('file_type', 'video')
        download_status[download_id]['file_type'] = file_type

        expected_extension = '.mp4'
        if resolution.startswith('audio-'):
            expected_extension = f".{resolution.split('-')[1]}"
        elif resolution.startswith('srt') or resolution.startswith('vtt'):
            expected_extension = f".{resolution.split('|')[0]}"

        loop = asyncio.get_event_loop()
        is_subtitle_only = file_type == 'subtitle'

        # 공통 자막 자동 동시 다운로드 옵션 준비
        base_extra_opts = {}
        if file_type == 'video' and user and getattr(user, 'auto_download_subtitles', 0):
            subtitle_langs = parse_subtitle_languages(
                getattr(user, 'subtitle_languages', 'ko,en')
            )
            if subtitle_langs:
                subtitle_fmt = normalize_subtitle_format(
                    getattr(user, 'subtitle_format', 'srt')
                )
                include_auto = bool(
                    1 if getattr(user, 'subtitle_include_auto', 1) is None else getattr(user, 'subtitle_include_auto', 1)
                )
                base_extra_opts['writesubtitles'] = True
                base_extra_opts['writeautomaticsub'] = include_auto
                base_extra_opts['subtitleslangs'] = subtitle_langs
                base_extra_opts['subtitlesformat'] = f'{subtitle_fmt}/vtt/srt/best'
                if len(subtitle_langs) > 1:
                    base_extra_opts['sleep_interval_subtitles'] = 2
                postprocessors = list(options.get('postprocessors', []))
                postprocessors.append({
                    'key': 'FFmpegSubtitlesConvertor',
                    'format': subtitle_fmt,
                })
                base_extra_opts['postprocessors'] = postprocessors

        proxy_url = os.getenv('PROXY')
        if proxy_url:
            base_extra_opts['proxy'] = proxy_url

        execution_lock = _get_download_execution_lock()

        # === 분기 A: 재생목록 / YouTube 자동 믹스 항목별 분해 실행 ===
        if policy['mode'] in ('playlist', 'mix'):
            download_status[download_id]['status'] = 'downloading'
            if ws_manager:
                try:
                    await ws_manager.send_download_started(
                        user_id,
                        download_id,
                        url,
                        resolution,
                        "Preparing playlist..."
                    )
                except Exception:
                    pass

            entries = await loop.run_in_executor(
                None,
                lambda: _extract_playlist_entries(url, proxy_url, policy['max_items']),
            )

            if is_download_cancelled(download_id):
                raise DownloadCancelledError("사용자에 의해 다운로드가 취소되었습니다.")

            if not entries:
                # 항목을 펼치지 못하면 단일 영상으로 폴백 시도
                entries = [{'url': url, 'title': ''}]

            total_items = len(entries)
            completed_files: list[DownloadedFile] = []
            failed_items = 0
            stop_reason: Optional[str] = None
            was_cancelled = False

            for idx, entry in enumerate(entries, start=1):
                if is_download_cancelled(download_id):
                    was_cancelled = True
                    stop_reason = "사용자에 의해 중단되었습니다."
                    break

                # 항목마다 용량 제한 재검사
                item_quota = check_user_storage_quota(db, user)
                if not item_quota['allowed']:
                    stop_reason = f"저장 용량 한도({item_quota['quota_gb']}GB) 도달로 중단되었습니다."
                    break

                # 2번째 항목부터 요청 제한(Rate Limit) 1회씩 차감
                if idx > 1 and rate_limiter is not None and user is not None:
                    limit = resolve_download_rate_limit(db, user)
                    if limit > 0:
                        while True:
                            decision = rate_limiter.check(user.id, limit)
                            if decision.allowed:
                                break
                            if policy['rate_limit_behavior'] == 'wait':
                                wait_sec = max(1, int(decision.retry_after))
                                download_status[download_id].update({
                                    'status': 'downloading',
                                    'error': f'요청 제한 대기로 {wait_sec}초 후 [{idx}/{total_items}] 이어서 진행합니다.',
                                })
                                if ws_manager:
                                    try:
                                        await ws_manager.send_progress(user_id, download_id, {
                                            'progress': 0.0,
                                            'speed': 0,
                                            'eta': wait_sec,
                                            'filename': f"[{idx}/{total_items}] 요청 제한 대기 중 ({wait_sec}초)...",
                                            'status': 'downloading',
                                        })
                                    except Exception:
                                        pass
                                if await _sleep_with_cancel(download_id, wait_sec):
                                    was_cancelled = True
                                    stop_reason = "사용자에 의해 중단되었습니다."
                                    break
                            else:
                                stop_reason = f"분당 요청 제한({decision.limit}/분) 도달로 중단되었습니다."
                                break
                        if was_cancelled or stop_reason:
                            break

                item_url = entry['url']
                item_prefix = f"[{idx}/{total_items}] "
                item_staging_dir = os.path.join(user_download_dir, '.vdtn-tmp', f"{download_id}_{idx}")
                Path(item_staging_dir).mkdir(parents=True, exist_ok=True)

                item_ydl_opts = {
                    'outtmpl': os.path.join(item_staging_dir, '%(title)s.%(ext)s'),
                    'progress_hooks': [
                        lambda d, p=item_prefix: progress_hook(
                            d,
                            download_id,
                            user_id,
                            ws_manager,
                            loop,
                            notification_manager,
                            item_prefix=p,
                            is_playlist_item=True,
                        )
                    ],
                    'writethumbnail': not is_subtitle_only,
                    'embedthumbnail': not is_subtitle_only,
                    'noplaylist': True,
                    'yes_playlist': False,
                    **options,
                    **base_extra_opts,
                }

                try:
                    # 영상 1개 단위로 락을 획득/해제하여 타 사용자의 단건 요청이 끼어들 수 있게 한다.
                    async with execution_lock:
                        if is_download_cancelled(download_id):
                            was_cancelled = True
                            stop_reason = "사용자에 의해 중단되었습니다."
                            break
                        result = await _download_with_rate_limit_retry(
                            loop,
                            item_ydl_opts,
                            item_url,
                            download_id,
                            logger,
                        )
                        file_info, _full_path, rel_path, actual_size = await _finalize_downloaded_item(
                            staging_dir=item_staging_dir,
                            user_download_dir=user_download_dir,
                            result=result,
                            expected_extension=expected_extension,
                            requested_filename=None,
                            download_id=f"{download_id}-{idx}",
                            item_url=item_url,
                            file_type=file_type,
                            db=db,
                            user=user,
                            user_id=user_id,
                        )
                        completed_files.append(file_info)

                    if ws_manager and hasattr(ws_manager, 'send_download_item_completed'):
                        try:
                            await ws_manager.send_download_item_completed(
                                user_id,
                                download_id,
                                os.path.basename(rel_path),
                                file_info.id,
                                actual_size or 0,
                                idx,
                                total_items,
                            )
                        except Exception:
                            pass
                except DownloadCancelledError:
                    was_cancelled = True
                    stop_reason = "사용자에 의해 중단되었습니다."
                    break
                except Exception as item_err:
                    failed_items += 1
                    logger.warning(
                        "Playlist item %s/%s failed for %s (%s): %s",
                        idx,
                        total_items,
                        download_id,
                        item_url,
                        item_err,
                    )
                finally:
                    _remove_staging_dir(item_staging_dir)

                # 다른 대기 작업에 이벤트 루프·락 양보
                await asyncio.sleep(0.05)

            completed_count = len(completed_files)

            if was_cancelled or (stop_reason and completed_count > 0):
                summary_msg = stop_reason or "다운로드가 중단되었습니다."
                download_status[download_id].update({
                    'status': 'cancelled' if was_cancelled else 'completed',
                    'progress': 100.0 if not was_cancelled else download_status[download_id].get('progress', 0.0),
                    'filename': f"{completed_count}/{total_items}개 완료 ({summary_msg})",
                    'error': summary_msg if not was_cancelled else None,
                })
                if ws_manager:
                    try:
                        if hasattr(ws_manager, 'send_download_cancelled'):
                            await ws_manager.send_download_cancelled(
                                user_id,
                                download_id,
                                f"{completed_count}/{total_items}개 완료 — {summary_msg}",
                                completed_count=completed_count,
                            )
                    except Exception:
                        pass
                if hasattr(notification_manager, 'send_download_cancelled_notification'):
                    try:
                        await notification_manager.send_download_cancelled_notification(
                            user_id=user_id,
                            download_id=download_id,
                            reason=summary_msg,
                            completed_count=completed_count,
                        )
                    except Exception:
                        pass
                return {
                    'status': 'cancelled' if was_cancelled else 'partial',
                    'completed_count': completed_count,
                    'total_items': total_items,
                    'message': summary_msg,
                }

            if completed_count == 0:
                raise RuntimeError(stop_reason or "재생목록에서 다운로드된 항목이 없습니다.")

            last_file = completed_files[-1]
            summary_label = f"{completed_count}/{total_items}개 항목 완료"
            if failed_items > 0:
                summary_label += f" ({failed_items}개 실패)"

            download_status[download_id].update({
                'status': 'completed',
                'progress': 100.0,
                'filename': summary_label,
                'error': None,
            })

            if ws_manager:
                try:
                    await ws_manager.send_download_completed(
                        user_id,
                        download_id,
                        summary_label,
                        last_file.id,
                        sum(f.file_size or 0 for f in completed_files),
                    )
                except Exception:
                    pass

            if not download_status[download_id].get('telegram_notified'):
                try:
                    await notification_manager.send_download_complete_notification(
                        user_id=user_id,
                        filename=summary_label,
                        file_size=sum(f.file_size or 0 for f in completed_files),
                        download_id=download_id,
                    )
                    download_status[download_id]['telegram_notified'] = True
                except Exception:
                    pass

            return {
                'status': 'success',
                'completed_count': completed_count,
                'total_items': total_items,
                'failed_items': failed_items,
                'file_id': last_file.id,
            }

        # === 분기 B: 단일 영상 다운로드 (기본 및 안전 폴백) ===
        staging_dir = os.path.join(user_download_dir, '.vdtn-tmp', download_id)
        Path(staging_dir).mkdir(parents=True, exist_ok=True)

        ydl_opts = {
            'outtmpl': os.path.join(staging_dir, '%(title)s.%(ext)s'),
            'progress_hooks': [lambda d: progress_hook(d, download_id, user_id, ws_manager, loop, notification_manager)],
            'writethumbnail': not is_subtitle_only,
            'embedthumbnail': not is_subtitle_only,
            'noplaylist': True,
            'yes_playlist': False,
            **options,
            **base_extra_opts,
        }

        async with execution_lock:
            if is_download_cancelled(download_id):
                raise DownloadCancelledError("사용자에 의해 다운로드가 취소되었습니다.")

            download_status[download_id]['status'] = 'downloading'

            if ws_manager:
                try:
                    await ws_manager.send_download_started(
                        user_id,
                        download_id,
                        url,
                        resolution,
                        "Preparing download..."
                    )
                except Exception:
                    pass

            # 실행 스레드가 예기치 않게 실패·취소돼도 이미 완료된 파일은 보존한다.
            cleanup_staging = False
            result = await _download_with_rate_limit_retry(
                loop,
                ydl_opts,
                url,
                download_id,
                logger,
            )

        file_info, full_path, relative_path, actual_file_size = await _finalize_downloaded_item(
            staging_dir=staging_dir,
            user_download_dir=user_download_dir,
            result=result,
            expected_extension=expected_extension,
            requested_filename=requested_filename,
            download_id=download_id,
            item_url=url,
            file_type=file_type,
            db=db,
            user=user,
            user_id=user_id,
        )
        cleanup_staging = True

        download_status[download_id]['status'] = 'completed'
        download_status[download_id]['filename'] = relative_path

        if ws_manager:
            try:
                await ws_manager.send_download_completed(
                    user_id,
                    download_id,
                    os.path.basename(relative_path),
                    file_info.id,
                    actual_file_size or 0
                )
            except Exception:
                pass

        if not download_status[download_id].get('telegram_notified'):
            try:
                await notification_manager.send_download_complete_notification(
                    user_id=user_id,
                    filename=os.path.basename(relative_path),
                    file_size=actual_file_size or 0,
                    download_id=download_id
                )
                download_status[download_id]['telegram_notified'] = True
            except Exception:
                pass

        return {
            'status': 'success',
            'filename': full_path,
            'file_id': file_info.id
        }

    except DownloadCancelledError as cancel_err:
        # 사용자 취소 요청 시 미완성 임시 폴더는 깨끗이 정리한다.
        cleanup_staging = True
        cancel_msg = str(cancel_err) or "사용자에 의해 다운로드가 취소되었습니다."
        download_status[download_id] = {
            **download_status.get(download_id, {}),
            'status': 'cancelled',
            'error': cancel_msg,
        }
        if ws_manager and hasattr(ws_manager, 'send_download_cancelled'):
            try:
                await ws_manager.send_download_cancelled(
                    user_id,
                    download_id,
                    cancel_msg,
                    completed_count=0,
                )
            except Exception:
                pass
        if hasattr(notification_manager, 'send_download_cancelled_notification'):
            try:
                await notification_manager.send_download_cancelled_notification(
                    user_id=user_id,
                    download_id=download_id,
                    reason=cancel_msg,
                    completed_count=0,
                )
            except Exception:
                pass
        return {
            'status': 'cancelled',
            'message': cancel_msg,
        }

    except Exception as e:
        error_str = str(e)
        download_status[download_id] = {
            **download_status.get(download_id, {}),
            'status': 'failed',
            'progress': 0.0,
            'filename': None,
            'error': error_str
        }

        error_type = 'unknown'
        if 'network' in error_str.lower() or 'connection' in error_str.lower():
            error_type = 'network'
        elif 'url' in error_str.lower() or 'invalid' in error_str.lower():
            error_type = 'invalid_url'
        elif 'geo' in error_str.lower() or 'region' in error_str.lower() or 'country' in error_str.lower():
            error_type = 'geo_restriction'

        if ws_manager:
            try:
                await ws_manager.send_download_failed(
                    user_id,
                    download_id,
                    error_str,
                    error_type
                )
            except Exception:
                pass

        if hasattr(notification_manager, 'send_download_failed_notification'):
            try:
                await notification_manager.send_download_failed_notification(
                    user_id=user_id,
                    url=url,
                    error_message=error_str,
                    download_id=download_id
                )
            except Exception:
                pass

        return {
            'status': 'error',
            'message': error_str
        }
    finally:
        _cleanup_progress_tracking(download_id)
        if staging_dir and cleanup_staging:
            _remove_staging_dir(staging_dir)


def _create_youtube_dl(ydl_opts: dict):
    """영상+자막 동시 다운로드 시 자막 실패(예: YouTube 429)로 영상 다운로드가 중단되지 않는 YoutubeDL 인스턴스를 생성한다."""
    base_cls = yt_dlp.YoutubeDL
    is_co_download = (
        not ydl_opts.get('skip_download')
        and (ydl_opts.get('writesubtitles') or ydl_opts.get('writeautomaticsub'))
    )
    if not is_co_download or not isinstance(base_cls, type):
        return base_cls(ydl_opts)

    class _ResilientSubtitleYoutubeDL(base_cls):
        def _write_subtitles(self, info_dict, filename):
            original_ignore = self.params.get('ignoreerrors', False)
            try:
                self.params['ignoreerrors'] = True
                return super()._write_subtitles(info_dict, filename)
            finally:
                self.params['ignoreerrors'] = original_ignore

    return _ResilientSubtitleYoutubeDL(ydl_opts)


def _download_with_ydl(ydl_opts: dict, url: str) -> dict:
    """Helper function to run yt-dlp download"""
    with _create_youtube_dl(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        expected_filename = ydl.prepare_filename(info)

        actual_filename = expected_filename
        if not os.path.exists(expected_filename):
            base_path = Path(expected_filename).with_suffix('')
            for ext in ['.mp3', '.m4a', '.opus', '.ogg', '.wav', '.flac', '.aac']:
                test_path = str(base_path) + ext
                if os.path.exists(test_path):
                    actual_filename = test_path
                    break

        filesize = None
        if os.path.exists(actual_filename):
            filesize = os.path.getsize(actual_filename)

        metadata = {}
        if info.get('height'):
            metadata['resolution'] = f"{info.get('height')}p"

        if info.get('vcodec') and info.get('vcodec') != 'none':
            vcodec = info.get('vcodec')
            if 'avc' in vcodec.lower() or 'h264' in vcodec.lower():
                metadata['video_codec'] = 'h264'
            elif 'vp9' in vcodec.lower():
                metadata['video_codec'] = 'vp9'
            elif 'av01' in vcodec.lower() or 'av1' in vcodec.lower():
                metadata['video_codec'] = 'av1'
            elif 'hevc' in vcodec.lower() or 'h265' in vcodec.lower():
                metadata['video_codec'] = 'h265'
            else:
                metadata['video_codec'] = vcodec.split('.')[0]

        if info.get('acodec') and info.get('acodec') != 'none':
            acodec = info.get('acodec')
            if 'mp4a' in acodec.lower():
                metadata['audio_codec'] = 'aac'
            elif 'opus' in acodec.lower():
                metadata['audio_codec'] = 'opus'
            elif 'mp3' in acodec.lower():
                metadata['audio_codec'] = 'mp3'
            elif 'vorbis' in acodec.lower():
                metadata['audio_codec'] = 'vorbis'
            else:
                metadata['audio_codec'] = acodec.split('.')[0]

        if info.get('tbr'):
            metadata['bitrate'] = f"{int(info.get('tbr'))}k"

        if info.get('fps'):
            metadata['framerate'] = str(int(info.get('fps')))

        return {
            'filename': actual_filename,
            'filesize': filesize,
            'thumbnail': info.get('thumbnail'),
            'duration': info.get('duration'),
            'title': info.get('title'),
            'description': info.get('description'),
            'metadata': metadata
        }


async def generate_video_thumbnail(video_path: str, output_dir: str) -> Optional[str]:
    """Generate thumbnail from video file using FFmpeg"""
    import subprocess

    try:
        video_name = Path(video_path).stem
        thumbnail_path = os.path.join(output_dir, f"{video_name}_thumb.jpg")

        if os.path.exists(thumbnail_path):
            return thumbnail_path

        cmd = [
            'ffmpeg',
            '-i', video_path,
            '-ss', '00:00:01',
            '-vframes', '1',
            '-q:v', '2',
            '-y',
            thumbnail_path
        ]

        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                cmd,
                capture_output=True,
                timeout=30
            )
        )

        if result.returncode == 0 and os.path.exists(thumbnail_path):
            return thumbnail_path
        return None

    except Exception:
        return None


def get_download_status(download_id: str) -> Optional[dict]:
    """Get current download status"""
    return download_status.get(download_id)


def get_active_downloads_for_user(user_id: int) -> list[dict]:
    """WebSocket 재접속/새로고침 시 클라이언트에 동기화할 진행·대기 중 다운로드 목록을 반환한다."""
    active = []
    for dl_id, info in list(download_status.items()):
        if info.get('user_id') != user_id:
            continue
        if info.get('status') not in ('pending', 'downloading'):
            continue
        raw_filename = info.get('display_filename') or (
            os.path.basename(info['filename']) if info.get('filename') else 'Preparing download...'
        )
        active.append({
            'download_id': dl_id,
            'url': info.get('url', ''),
            'resolution': info.get('resolution', ''),
            'filename': raw_filename,
            'progress': round(float(info.get('progress') or 0.0), 2),
            'speed': info.get('speed') or 0,
            'eta': info.get('eta') or 0,
            'status': info.get('status', 'downloading'),
            'cancelling': bool(info.get('cancelling', False)),
        })
    return active
