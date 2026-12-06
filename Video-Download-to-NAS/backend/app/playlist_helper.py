"""재생목록·자동 믹스 URL 분류, 3계층 정책 판정, 용량 제한 검사 및 임시 폴더 정리 유틸리티."""

from pathlib import Path
import shutil
from typing import Optional
from urllib.parse import parse_qs, urlparse

from sqlalchemy import func
from sqlalchemy.orm import Session

from .database import DownloadedFile, RolePermissions, User
from .settings_helper import get_bool_setting, get_setting


_FALLBACK_PLAYLIST_ROLE_DEFAULTS = {
    "super_admin": {"can_download_playlist": True, "can_download_mix": True},
    "admin": {"can_download_playlist": False, "can_download_mix": False},
    "user": {"can_download_playlist": False, "can_download_mix": False},
    "guest": {"can_download_playlist": False, "can_download_mix": False},
}


def has_user_permission(user: Optional[User], permission_name: str, db: Optional[Session] = None) -> bool:
    """auth/jose 의존성 없이 사용자 권한(super_admin -> 개별 1/2 -> role_permissions -> 기본값)을 판정한다."""
    if not user:
        return False
    role = getattr(user, "role", "user")
    if role == "super_admin":
        return True

    explicit = getattr(user, permission_name, 0)
    if explicit == 1:
        return True
    if explicit == 2:
        return False

    if db is not None:
        role_perms = db.query(RolePermissions).filter(RolePermissions.role == role).first()
        if role_perms is not None:
            return getattr(role_perms, permission_name, 0) == 1

    return _FALLBACK_PLAYLIST_ROLE_DEFAULTS.get(role, {}).get(permission_name, False)


YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtu.be",
})


def _safe_non_negative_int(value, fallback: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed >= 0 else fallback


def is_youtube_mix_list_id(list_id: Optional[str]) -> bool:
    """YouTube 자동 생성 믹스(라디오) 목록 ID인지 판별한다."""
    if not list_id:
        return False
    normalized = str(list_id).strip().upper()
    # YouTube 자동 믹스: RD..., RDMM..., RDEM..., RDAMVM..., RDCLAK..., RDQM... 등
    return normalized.startswith("RD")


def classify_download_url(url: str) -> dict:
    """다운로드 URL을 single / playlist / mix로 분류하고 단일 영상 포함 여부를 반환한다."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").strip("/")
    query = parse_qs(parsed.query)

    list_ids = query.get("list") or []
    list_id = list_ids[0].strip() if list_ids and list_ids[0] else None
    video_ids = query.get("v") or []
    video_id = video_ids[0].strip() if video_ids and video_ids[0] else None

    is_youtube = host in YOUTUBE_HOSTS or host.endswith(".youtube.com")

    if is_youtube:
        path_lower = path.lower()
        is_pure_playlist_path = path_lower == "playlist" or path_lower.startswith("playlist/")
        has_single_video = bool(video_id) or (
            host in ("youtu.be", "www.youtu.be") and bool(path)
        ) or path_lower.startswith(("shorts/", "live/", "embed/", "v/"))
        if is_pure_playlist_path:
            has_single_video = False

        if list_id:
            if is_youtube_mix_list_id(list_id):
                return {
                    "kind": "mix",
                    "has_single_video": has_single_video,
                    "list_id": list_id,
                    "is_youtube": True,
                }
            return {
                "kind": "playlist",
                "has_single_video": has_single_video,
                "list_id": list_id,
                "is_youtube": True,
            }

        if is_pure_playlist_path:
            return {
                "kind": "playlist",
                "has_single_video": False,
                "list_id": None,
                "is_youtube": True,
            }

        return {
            "kind": "single",
            "has_single_video": True,
            "list_id": None,
            "is_youtube": True,
        }

    # 비-YouTube 사이트: HLS(playlist.m3u8 등) 오인 방지를 위해 명확한 재생목록 패턴만 분류
    path_lower = path.lower()
    if list_id or any(seg in f"/{path_lower}/" for seg in ("/sets/", "/mylist/", "/lists/")):
        return {
            "kind": "playlist",
            "has_single_video": bool(video_id),
            "list_id": list_id,
            "is_youtube": False,
        }

    return {
        "kind": "single",
        "has_single_video": True,
        "list_id": None,
        "is_youtube": False,
    }


def get_playlist_system_settings(db: Session) -> dict:
    """관리자 시스템 설정에서 재생목록·자동 믹스 정책을 조회한다."""
    behavior = (get_setting(db, "playlist_rate_limit_behavior", "stop") or "stop").strip().lower()
    if behavior not in ("stop", "wait"):
        behavior = "stop"

    return {
        "allow_playlist_download": get_bool_setting(db, "allow_playlist_download", True),
        "allow_mix_download": get_bool_setting(db, "allow_mix_download", False),
        "max_playlist_items": _safe_non_negative_int(get_setting(db, "max_playlist_items", "20"), 20),
        "max_mix_items": _safe_non_negative_int(get_setting(db, "max_mix_items", "10"), 10),
        "playlist_rate_limit_behavior": behavior,
    }


def resolve_playlist_policy(db: Session, user: Optional[User], url: str) -> dict:
    """
    URL과 3계층 설정(관리자 시스템 설정 + 역할/사용자 권한 + 개인 저장 설정)을 종합해
    실제 다운로드 모드(single / playlist / mix / blocked)와 최대 항목 수(0=무제한)를 결정한다.
    """
    classified = classify_download_url(url)
    kind = classified["kind"]
    has_single_video = classified["has_single_video"]
    sys_cfg = get_playlist_system_settings(db)
    is_super_admin = bool(user and getattr(user, "role", None) == "super_admin")

    if kind == "single":
        return {
            "mode": "single",
            "url_kind": "single",
            "max_items": 1,
            "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
            "is_super_admin": is_super_admin,
            "reason": None,
        }

    if kind == "mix":
        system_enabled = sys_cfg["allow_mix_download"]
        has_permission = has_user_permission(user, "can_download_mix", db)
        user_enabled = bool(user and getattr(user, "download_mix_enabled", 0))
        configured_max = sys_cfg["max_mix_items"]

        if system_enabled and has_permission and user_enabled:
            return {
                "mode": "mix",
                "url_kind": "mix",
                "max_items": 0 if is_super_admin else configured_max,
                "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
                "is_super_admin": is_super_admin,
                "reason": None,
            }

        if not system_enabled:
            reason = "YouTube 자동 믹스 전체 다운로드가 서버 관리자 설정에서 비활성화되어 있습니다."
        elif not has_permission:
            reason = "YouTube 자동 믹스 전체 다운로드 권한이 없습니다."
        else:
            reason = "계정 저장 설정에서 'YouTube 자동 믹스 전체 다운로드' 옵션이 꺼져 있습니다."

        if has_single_video:
            return {
                "mode": "single",
                "url_kind": "mix",
                "max_items": 1,
                "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
                "is_super_admin": is_super_admin,
                "reason": reason,
            }

        return {
            "mode": "blocked",
            "url_kind": "mix",
            "max_items": 0,
            "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
            "is_super_admin": is_super_admin,
            "reason": reason,
        }

    # kind == "playlist"
    system_enabled = sys_cfg["allow_playlist_download"]
    has_permission = has_user_permission(user, "can_download_playlist", db)
    user_enabled = bool(user and getattr(user, "download_playlist_enabled", 0))
    configured_max = sys_cfg["max_playlist_items"]

    if system_enabled and has_permission and user_enabled:
        return {
            "mode": "playlist",
            "url_kind": "playlist",
            "max_items": 0 if is_super_admin else configured_max,
            "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
            "is_super_admin": is_super_admin,
            "reason": None,
        }

    if not system_enabled:
        reason = "재생목록 전체 다운로드가 서버 관리자 설정에서 비활성화되어 있습니다."
    elif not has_permission:
        reason = "재생목록 전체 다운로드 권한이 없습니다."
    else:
        reason = "계정 저장 설정에서 '재생목록 전체 다운로드' 옵션이 꺼져 있습니다."

    if has_single_video:
        return {
            "mode": "single",
            "url_kind": "playlist",
            "max_items": 1,
            "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
            "is_super_admin": is_super_admin,
            "reason": reason,
        }

    return {
        "mode": "blocked",
        "url_kind": "playlist",
        "max_items": 0,
        "rate_limit_behavior": sys_cfg["playlist_rate_limit_behavior"],
        "is_super_admin": is_super_admin,
        "reason": reason,
    }


def get_user_storage_usage_bytes(db: Session, user_id: int) -> int:
    """사용자가 현재 점유 중인 총 저장 용량(바이트)을 계산한다."""
    total = (
        db.query(func.coalesce(func.sum(DownloadedFile.file_size), 0))
        .filter(DownloadedFile.user_id == user_id)
        .scalar()
    )
    return int(total or 0)


def check_user_storage_quota(db: Session, user: Optional[User]) -> dict:
    """
    사용자의 저장 용량 한도를 검사한다.
    super_admin이거나 storage_quota_gb <= 0인 경우 무제한으로 허용한다.
    """
    if not user:
        return {
            "allowed": True,
            "unlimited": True,
            "used_bytes": 0,
            "quota_bytes": 0,
            "quota_gb": 0,
        }

    if getattr(user, "role", None) == "super_admin":
        used = get_user_storage_usage_bytes(db, user.id)
        return {
            "allowed": True,
            "unlimited": True,
            "used_bytes": used,
            "quota_bytes": 0,
            "quota_gb": getattr(user, "storage_quota_gb", 0) or 0,
        }

    quota_gb = _safe_non_negative_int(getattr(user, "storage_quota_gb", 0), 0)
    used = get_user_storage_usage_bytes(db, user.id)

    if quota_gb <= 0:
        return {
            "allowed": True,
            "unlimited": True,
            "used_bytes": used,
            "quota_bytes": 0,
            "quota_gb": 0,
        }

    quota_bytes = quota_gb * (1024 ** 3)
    return {
        "allowed": used < quota_bytes,
        "unlimited": False,
        "used_bytes": used,
        "quota_bytes": quota_bytes,
        "quota_gb": quota_gb,
    }


def cleanup_stale_tmp_dirs(downloads_dir: str) -> int:
    """서버 시작 시 이전 비정상 종료로 남은 모든 .vdtn-tmp 잔여 임시 디렉토리를 정리한다."""
    root = Path(downloads_dir)
    if not root.exists():
        return 0

    removed_count = 0
    for tmp_dir in list(root.rglob(".vdtn-tmp")):
        if not tmp_dir.is_dir():
            continue
        for child in list(tmp_dir.iterdir()):
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed_count += 1
            except OSError:
                continue
        try:
            tmp_dir.rmdir()
        except OSError:
            pass

    return removed_count
