import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

try:
    import yt_dlp  # noqa: F401
except ModuleNotFoundError:
    sys.modules["yt_dlp"] = SimpleNamespace(YoutubeDL=None)

with patch("os.makedirs"):
    from app import downloader
from app.database import Base, DownloadedFile, RolePermissions, SystemSetting, User
from app.download_rate_limit import DownloadRateLimiter
from app.migrations import migrate_playlist_and_mix_policy_schema
from app.playlist_helper import (
    check_user_storage_quota,
    classify_download_url,
    cleanup_stale_tmp_dirs,
    resolve_playlist_policy,
)


@pytest.fixture
def test_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    try:
        # 기본 시스템 설정 및 역할 권한 초기화
        defaults = {
            "allow_playlist_download": "true",
            "allow_mix_download": "false",
            "max_playlist_items": "20",
            "max_mix_items": "10",
            "playlist_rate_limit_behavior": "stop",
            "rate_limit_super_admin": "0",
            "rate_limit_admin": "120",
            "rate_limit_user": "60",
            "rate_limit_guest": "30",
        }
        for k, v in defaults.items():
            session.add(SystemSetting(key=k, value=v))
        session.add_all([
            RolePermissions(role="super_admin", can_download_playlist=1, can_download_mix=1),
            RolePermissions(role="admin", can_download_playlist=0, can_download_mix=0),
            RolePermissions(role="user", can_download_playlist=0, can_download_mix=0),
            RolePermissions(role="guest", can_download_playlist=0, can_download_mix=0),
        ])
        session.commit()
        yield session
    finally:
        session.close()


def _install_fake_notifications(monkeypatch):
    async def noop(**_kwargs):
        return True

    notification_manager = SimpleNamespace(
        send_download_complete_notification=noop,
        send_download_failed_notification=noop,
        send_download_cancelled_notification=noop,
        send_download_progress_notification=noop,
    )
    monkeypatch.setitem(
        sys.modules,
        "app.telegram.notifications",
        SimpleNamespace(notification_manager=notification_manager),
    )


def test_URL_분류가_단일영상_재생목록_자동믹스_HLS를_정확히_구분한다():
    assert classify_download_url("https://www.youtube.com/watch?v=0qGNqMTzayc")["kind"] == "single"

    mix = classify_download_url("https://www.youtube.com/watch?v=0qGNqMTzayc&list=RD0qGNqMTzayc")
    assert mix["kind"] == "mix"
    assert mix["has_single_video"] is True

    pl_with_video = classify_download_url("https://www.youtube.com/watch?v=abc12345678&list=PL12345")
    assert pl_with_video["kind"] == "playlist"
    assert pl_with_video["has_single_video"] is True

    pure_pl = classify_download_url("https://www.youtube.com/playlist?list=PL12345")
    assert pure_pl["kind"] == "playlist"
    assert pure_pl["has_single_video"] is False

    # HLS 스트림 경로의 playlist.m3u8을 재생목록으로 오인하지 않는다.
    hls = classify_download_url("https://cdn.example.com/hls/stream/playlist.m3u8")
    assert hls["kind"] == "single"


def test_3계층_정책과_슈퍼관리자만_무제한_규칙이_정확히_동작한다(test_db):
    super_admin = User(
        username="root",
        hashed_password="x",
        role="super_admin",
        download_playlist_enabled=0,
        download_mix_enabled=0,
    )
    admin = User(
        username="mgr",
        hashed_password="x",
        role="admin",
        download_playlist_enabled=1,
        download_mix_enabled=1,
        can_download_playlist=1,
        can_download_mix=1,
    )
    normal = User(
        username="user1",
        hashed_password="x",
        role="user",
        download_playlist_enabled=1,
        download_mix_enabled=1,
    )
    test_db.add_all([super_admin, admin, normal])
    test_db.commit()

    mix_url = "https://www.youtube.com/watch?v=0qGNqMTzayc&list=RD0qGNqMTzayc"
    pl_url = "https://www.youtube.com/watch?v=abc12345678&list=PL99999"
    pure_pl_url = "https://www.youtube.com/playlist?list=PL99999"

    # 슈퍼관리자라도 개인 토글 OFF면 실수 방지로 단일 영상만 다운로드
    assert resolve_playlist_policy(test_db, super_admin, pl_url)["mode"] == "single"
    assert resolve_playlist_policy(test_db, super_admin, mix_url)["mode"] == "single"

    # 슈퍼관리자 개인 토글 ON + 시스템 전역 ON이면 max_items=0(무제한)
    super_admin.download_playlist_enabled = 1
    super_admin.download_mix_enabled = 1
    test_db.query(SystemSetting).filter_by(key="allow_mix_download").first().value = "true"
    test_db.commit()

    sa_pl = resolve_playlist_policy(test_db, super_admin, pl_url)
    sa_mix = resolve_playlist_policy(test_db, super_admin, mix_url)
    assert sa_pl["mode"] == "playlist" and sa_pl["max_items"] == 0
    assert sa_mix["mode"] == "mix" and sa_mix["max_items"] == 0

    # admin은 무제한이 아니라 시스템 상한(20 / 10) 적용
    adm_pl = resolve_playlist_policy(test_db, admin, pl_url)
    adm_mix = resolve_playlist_policy(test_db, admin, mix_url)
    assert adm_pl["mode"] == "playlist" and adm_pl["max_items"] == 20
    assert adm_mix["mode"] == "mix" and adm_mix["max_items"] == 10

    # 권한 없는 일반 사용자는 watch+list는 single 폴백, 순수 playlist URL은 blocked
    assert resolve_playlist_policy(test_db, normal, pl_url)["mode"] == "single"
    assert resolve_playlist_policy(test_db, normal, pure_pl_url)["mode"] == "blocked"


def test_재생목록_믹스_마이그레이션은_기존_DB에_멱등하게_적용된다():
    engine = create_engine("sqlite:///:memory:")
    session = sessionmaker(bind=engine)()
    try:
        session.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, role TEXT)"))
        session.execute(text("""
            CREATE TABLE role_permissions (
                id INTEGER PRIMARY KEY,
                role TEXT UNIQUE,
                can_download_to_nas INTEGER DEFAULT 1
            )
        """))
        session.execute(text("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT)"))
        session.execute(text("INSERT INTO role_permissions (role) VALUES ('super_admin'), ('admin'), ('user'), ('guest')"))
        session.commit()

        first = migrate_playlist_and_mix_policy_schema(session)
        assert first["success"] is True
        assert first["added_columns"] == 6

        # 재실행 시 멱등성 보장
        second = migrate_playlist_and_mix_policy_schema(session)
        assert second["success"] is True
        assert second["added_columns"] == 0

        rows = dict(session.execute(text("SELECT role, can_download_playlist FROM role_permissions")).fetchall())
        assert rows == {"super_admin": 1, "admin": 0, "user": 0, "guest": 0}
        mix_rows = dict(session.execute(text("SELECT role, can_download_mix FROM role_permissions")).fetchall())
        assert mix_rows == {"super_admin": 1, "admin": 0, "user": 0, "guest": 0}
    finally:
        session.close()


def test_재생목록은_항목별로_즉시_이동되고_모든_영상이_DB에_개별_등록된다(
    tmp_path,
    monkeypatch,
    test_db,
):
    monkeypatch.setattr(downloader, "DOWNLOADS_DIR", str(tmp_path))
    _install_fake_notifications(monkeypatch)

    user = User(
        username="collector",
        hashed_password="x",
        role="super_admin",
        folder_organization_mode="root",
        download_playlist_enabled=1,
    )
    test_db.add(user)
    test_db.commit()
    test_db.refresh(user)

    monkeypatch.setattr(
        downloader,
        "_extract_playlist_entries",
        lambda _url, _proxy, _max: [
            {"url": "https://www.youtube.com/watch?v=vid00000001", "title": "Song 1"},
            {"url": "https://www.youtube.com/watch?v=vid00000002", "title": "Song 2"},
            {"url": "https://www.youtube.com/watch?v=vid00000003", "title": "Song 3"},
        ],
    )

    observed_files_during_run = []

    def fake_download(ydl_opts, item_url):
        # 이전 항목이 이미 최종 폴더에 옮겨져 있는지 확인
        if item_url.endswith("vid00000002"):
            observed_files_during_run.append((tmp_path / "collector" / "Song 1.mp4").exists())
        num = item_url[-1]
        out_path = Path(
            ydl_opts["outtmpl"].replace("%(title)s", f"Song {num}").replace("%(ext)s", "mp4")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(f"video-{num}".encode())
        return {
            "filename": str(out_path),
            "filesize": 7,
            "thumbnail": None,
            "duration": 100 + int(num),
            "title": f"Song {num}",
            "metadata": {"resolution": "1080p"},
        }

    monkeypatch.setattr(downloader, "_download_with_ydl", fake_download)

    result = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/playlist?list=PLTEST123",
            "best",
            "pl-job-1",
            test_db,
            user.id,
        )
    )

    assert result["status"] == "success"
    assert result["completed_count"] == 3
    # 2번째 항목 시작 시 이미 1번째 항목이 최종 폴더로 즉시 이동되어 있어야 한다!
    assert observed_files_during_run == [True]
    records = test_db.query(DownloadedFile).filter_by(user_id=user.id).order_by(DownloadedFile.id).all()
    assert [r.filename for r in records] == [
        "collector/Song 1.mp4",
        "collector/Song 2.mp4",
        "collector/Song 3.mp4",
    ]
    assert not (tmp_path / "collector" / ".vdtn-tmp").exists()


def test_용량_제한_초과시_단건_차단_및_재생목록_중간_중단이_동작한다(
    tmp_path,
    monkeypatch,
    test_db,
):
    monkeypatch.setattr(downloader, "DOWNLOADS_DIR", str(tmp_path))
    _install_fake_notifications(monkeypatch)

    user = User(
        username="limited",
        hashed_password="x",
        role="user",
        storage_quota_gb=1,
        folder_organization_mode="root",
        can_download_playlist=1,
        download_playlist_enabled=1,
    )
    test_db.add(user)
    test_db.commit()
    test_db.refresh(user)

    # 1GB - 100바이트 이미 사용 중인 상태
    existing = DownloadedFile(
        filename="limited/old.mp4",
        original_url="https://example.com/old",
        file_type="video",
        file_size=(1024 ** 3) - 100,
        user_id=user.id,
    )
    test_db.add(existing)
    test_db.commit()

    monkeypatch.setattr(
        downloader,
        "_extract_playlist_entries",
        lambda _url, _proxy, _max: [
            {"url": "https://www.youtube.com/watch?v=q0000000001", "title": "Q1"},
            {"url": "https://www.youtube.com/watch?v=q0000000002", "title": "Q2"},
        ],
    )

    def fake_download(ydl_opts, item_url):
        num = item_url[-1]
        out_path = Path(
            ydl_opts["outtmpl"].replace("%(title)s", f"Q{num}").replace("%(ext)s", "mp4")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"x" * 200)  # 200B 추가로 1GB 한도 초과!
        return {
            "filename": str(out_path),
            "filesize": 200,
            "thumbnail": None,
            "duration": 10,
            "title": f"Q{num}",
            "metadata": {},
        }

    monkeypatch.setattr(downloader, "_download_with_ydl", fake_download)

    # 1번째 완료 직후 1GB 초과되어 2번째 항목 시작 전 중단되어야 한다.
    res = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/playlist?list=PLQUOTA",
            "best",
            "pl-quota-1",
            test_db,
            user.id,
        )
    )
    assert res["status"] == "partial"
    assert res["completed_count"] == 1
    assert check_user_storage_quota(test_db, user)["allowed"] is False

    # 이후 단건 다운로드도 즉시 차단되어야 한다.
    res_single = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/watch?v=q0000000003",
            "best",
            "single-quota-1",
            test_db,
            user.id,
        )
    )
    assert res_single["status"] == "error"
    assert "저장 용량 한도" in res_single["message"]


def test_재생목록_요청제한_도달시_stop_및_wait_모드가_각각_정확히_동작한다(
    tmp_path,
    monkeypatch,
    test_db,
):
    monkeypatch.setattr(downloader, "DOWNLOADS_DIR", str(tmp_path))
    _install_fake_notifications(monkeypatch)

    user = User(
        username="rateuser",
        hashed_password="x",
        role="user",
        storage_quota_gb=10,
        custom_rate_limit=1,  # 분당 1회 제한
        folder_organization_mode="root",
        can_download_playlist=1,
        download_playlist_enabled=1,
    )
    test_db.add(user)
    test_db.commit()
    test_db.refresh(user)

    monkeypatch.setattr(
        downloader,
        "_extract_playlist_entries",
        lambda _url, _proxy, _max: [
            {"url": "https://www.youtube.com/watch?v=r0000000001", "title": "R1"},
            {"url": "https://www.youtube.com/watch?v=r0000000002", "title": "R2"},
        ],
    )

    def fake_download(ydl_opts, item_url):
        num = item_url[-1]
        out_path = Path(
            ydl_opts["outtmpl"].replace("%(title)s", f"R{num}").replace("%(ext)s", "mp4")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"ok")
        return {
            "filename": str(out_path),
            "filesize": 2,
            "thumbnail": None,
            "duration": 5,
            "title": f"R{num}",
            "metadata": {},
        }

    monkeypatch.setattr(downloader, "_download_with_ydl", fake_download)

    # 1) 기본 'stop' 모드: HTTP 요청 시 1회 소비된 상태에서 2번째 항목이 차단 → 1개만 완료 후 중단
    limiter_stop = DownloadRateLimiter(window_seconds=60)
    assert limiter_stop.check(user.id, 1).allowed is True
    res_stop = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/playlist?list=PLRATE1",
            "best",
            "pl-rate-stop",
            test_db,
            user.id,
            rate_limiter=limiter_stop,
        )
    )
    assert res_stop["status"] == "partial"
    assert res_stop["completed_count"] == 1
    assert "요청 제한" in res_stop["message"]

    # 2) 'wait' 모드: 짧은 window(0.2초) 후 대기 재개하여 2개 모두 완료
    test_db.query(SystemSetting).filter_by(key="playlist_rate_limit_behavior").first().value = "wait"
    test_db.commit()
    limiter_wait = DownloadRateLimiter(window_seconds=0.2)
    assert limiter_wait.check(user.id, 1).allowed is True
    res_wait = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/playlist?list=PLRATE2",
            "best",
            "pl-rate-wait",
            test_db,
            user.id,
            rate_limiter=limiter_wait,
        )
    )
    assert res_wait["status"] == "success"
    assert res_wait["completed_count"] == 2


def test_진행중인_재생목록_취소시_즉시_중단되고_이미_완료된_항목은_보존된다(
    tmp_path,
    monkeypatch,
    test_db,
):
    monkeypatch.setattr(downloader, "DOWNLOADS_DIR", str(tmp_path))
    _install_fake_notifications(monkeypatch)

    user = User(
        username="canceller",
        hashed_password="x",
        role="super_admin",
        folder_organization_mode="root",
        download_playlist_enabled=1,
    )
    test_db.add(user)
    test_db.commit()
    test_db.refresh(user)

    monkeypatch.setattr(
        downloader,
        "_extract_playlist_entries",
        lambda _url, _proxy, _max: [
            {"url": "https://www.youtube.com/watch?v=c0000000001", "title": "C1"},
            {"url": "https://www.youtube.com/watch?v=c0000000002", "title": "C2"},
            {"url": "https://www.youtube.com/watch?v=c0000000003", "title": "C3"},
        ],
    )

    def fake_download(ydl_opts, item_url):
        num = item_url[-1]
        out_path = Path(
            ydl_opts["outtmpl"].replace("%(title)s", f"C{num}").replace("%(ext)s", "mp4")
        )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(b"done")
        # 1번째 항목 직후 취소 요청 시뮬레이션
        if num == "1":
            cancel_res = downloader.request_download_cancel("pl-cancel-1", user_id=user.id)
            assert cancel_res["ok"] is True
        return {
            "filename": str(out_path),
            "filesize": 4,
            "thumbnail": None,
            "duration": 5,
            "title": f"C{num}",
            "metadata": {},
        }

    monkeypatch.setattr(downloader, "_download_with_ydl", fake_download)

    res = asyncio.run(
        downloader.download_video(
            "https://www.youtube.com/playlist?list=PLCANCEL",
            "best",
            "pl-cancel-1",
            test_db,
            user.id,
        )
    )
    assert res["status"] == "cancelled"
    assert res["completed_count"] == 1
    assert (tmp_path / "canceller" / "C1.mp4").exists()
    assert not (tmp_path / "canceller" / "C2.mp4").exists()
    assert not (tmp_path / "canceller" / ".vdtn-tmp").exists()


def test_서버_시작시_고아_vdtn_tmp_폴더만_정리하고_완료된_파일은_보존한다(tmp_path):
    user_dir = tmp_path / "creamsue" / "youtube" / "2026-12-06"
    tmp_job = user_dir / ".vdtn-tmp" / "feea4972-orphan"
    tmp_job.mkdir(parents=True)
    (tmp_job / "partial.mp4").write_bytes(b"orphan")
    (user_dir / "valid.mp4").write_bytes(b"keep-me")

    removed = cleanup_stale_tmp_dirs(str(tmp_path))
    assert removed == 1
    assert not (user_dir / ".vdtn-tmp").exists()
    assert (user_dir / "valid.mp4").read_bytes() == b"keep-me"


def test_WebSocket_연결_교체시_이전_소켓의_disconnect가_새_연결을_삭제하지_않는다():
    from app.websocket_manager import ConnectionManager

    class FakeWS:
        def __init__(self, name):
            self.name = name
            self.accepted = False
            self.closed = False

        async def accept(self):
            self.accepted = True

        async def close(self, code=1000, reason=""):
            self.closed = True

    mgr = ConnectionManager()
    ws_old = FakeWS("old")
    ws_new = FakeWS("new")

    async def scenario():
        await mgr.connect(ws_old, 1)
        await mgr.connect(ws_new, 1)
        assert ws_old.closed is True
        assert mgr.active_connections[1] is ws_new
        # 닫힌 이전 소켓의 finally에서 disconnect(1, ws_old)가 호출돼도 새 소켓은 유지되어야 한다!
        mgr.disconnect(1, ws_old)
        assert mgr.active_connections.get(1) is ws_new
        # 실제 새 소켓이 끊길 때만 제거된다.
        mgr.disconnect(1, ws_new)
        assert 1 not in mgr.active_connections

    asyncio.run(scenario())


def test_HLS_fragment_진행률과_재접속_활성_다운로드_목록_조회가_정상_동작한다():
    dl_id = "hls-sync-test-1"
    downloader.download_status[dl_id] = {
        "status": "downloading",
        "progress": 0.0,
        "filename": None,
        "display_filename": "Preparing download...",
        "url": "https://www.youtube.com/watch?v=EuU4iADkBYE",
        "resolution": "best",
        "speed": 0,
        "eta": 0,
        "error": None,
        "user_id": 77,
        "cancelling": False,
        "file_type": "video",
    }
    try:
        # total_bytes가 0인 HLS 초기 구간에서도 fragment 비율로 진행률을 계산한다.
        downloader.progress_hook(
            {
                "status": "downloading",
                "downloaded_bytes": 1024,
                "total_bytes": 0,
                "fragment_index": 50,
                "fragment_count": 200,
                "speed": 500000,
                "eta": 30,
                "filename": "/app/downloads/test/hls_video.mp4",
            },
            dl_id,
            user_id=77,
        )
        active = downloader.get_active_downloads_for_user(77)
        assert len(active) == 1
        assert active[0]["download_id"] == dl_id
        assert active[0]["progress"] == 25.0
        assert active[0]["filename"] == "hls_video.mp4"
    finally:
        downloader.download_status.pop(dl_id, None)
        downloader._cleanup_progress_tracking(dl_id)
