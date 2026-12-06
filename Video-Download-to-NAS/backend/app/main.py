from fastapi import FastAPI, Depends, HTTPException, status, BackgroundTasks, Request, Response, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from typing import Optional
import uuid
import os
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

from .models import UserLogin, DownloadRequest, FileInfo, Token, DownloadStatus, FileRenameRequest, FileMemoUpdate
from .database import init_db, get_db, User, DownloadedFile, SessionLocal, engine, SystemSetting
from .auth import (
    authenticate_user,
    create_access_token,
    get_current_user,
    init_default_user,
    verify_token
)
from .local_login import enforce_local_login_access, enforce_local_login_role
from .settings_helper import get_bool_setting
from .downloader import DOWNLOADS_DIR, download_video, get_active_downloads_for_user, get_download_status, request_download_cancel
from .playlist_helper import check_user_storage_quota, cleanup_stale_tmp_dirs
from .permissions import check_permission
from .download_rate_limit import DownloadRateLimiter, enforce_download_rate_limit
from .routers import users, settings, share_links, public_board, sso, sso_admin, api_tokens, telegram_bot, role_permissions, version, admin_metadata
from .websocket_manager import manager as ws_manager
from .library_sync import sync_user_library, sync_all_libraries

# 로그인과 다운로드 요청 제한기는 서로 다른 정책을 사용한다.
limiter = Limiter(key_func=get_remote_address, default_limits=["60/minute"])
download_rate_limiter = DownloadRateLimiter()
app = FastAPI(title="Video Download to NAS API", version="1.1.9")  # Updated by update_version.sh during build
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Include routers
app.include_router(users.router)
app.include_router(settings.router)
app.include_router(share_links.router)
app.include_router(public_board.router)
app.include_router(sso.router)
app.include_router(sso_admin.router)
app.include_router(api_tokens.router)
app.include_router(telegram_bot.router)
app.include_router(role_permissions.router)
app.include_router(version.router)
app.include_router(admin_metadata.router)


# === Thumbnail Endpoint ===

@app.get("/api/thumbnail/{file_id}")
@limiter.exempt
async def get_thumbnail(
    file_id: int,
    token: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Get thumbnail for a file"""
    import logging
    logger = logging.getLogger(__name__)
    
    # Verify token if provided
    current_user = None
    if token:
        try:
            from .auth import verify_token
            current_user = verify_token(token, db)
        except:
            pass
    
    # Get file info
    query = db.query(DownloadedFile).filter(DownloadedFile.id == file_id)
    if current_user:
        query = query.filter(DownloadedFile.user_id == current_user.id)
    
    file_info = query.first()
    
    if not file_info:
        logger.error(f"File {file_id} not found")
        raise HTTPException(status_code=404, detail="File not found")
    
    if not file_info.thumbnail:
        logger.error(f"File {file_id} has no thumbnail in DB")
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    
    logger.info(f"File {file_id} thumbnail: {file_info.thumbnail}")
    
    # If thumbnail is a URL (external), redirect to it
    if file_info.thumbnail.startswith('http'):
        logger.info(f"Redirecting to external thumbnail: {file_info.thumbnail}")
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=file_info.thumbnail)
    
    # Otherwise, serve local thumbnail file
    thumbnail_path = Path("/app/downloads") / file_info.thumbnail
    logger.info(f"Serving local thumbnail: {thumbnail_path}")
    
    if not thumbnail_path.exists():
        logger.error(f"Thumbnail file not found: {thumbnail_path}")
        raise HTTPException(status_code=404, detail=f"Thumbnail file not found: {thumbnail_path}")
    
    # Determine media type based on extension
    ext = thumbnail_path.suffix.lower()
    media_type = 'image/jpeg'
    if ext == '.webp':
        media_type = 'image/webp'
    elif ext == '.png':
        media_type = 'image/png'
    
    return FileResponse(
        path=thumbnail_path,
        media_type=media_type
    )


# === Library Sync Endpoints ===

@app.post("/api/admin/sync-library")
async def sync_library(
    user_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Sync library by scanning download folders (super_admin only)"""
    if current_user.role != 'super_admin':
        raise HTTPException(status_code=403, detail="Only super_admin can sync library")
    
    try:
        if user_id:
            # Sync specific user
            user = db.query(User).filter(User.id == user_id).first()
            if not user:
                raise HTTPException(status_code=404, detail="User not found")
            
            result = await sync_user_library(db, user.id, user.username)
        else:
            # Sync all users
            result = await sync_all_libraries(db)
        
        return {
            "status": "success",
            "results": result
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# CORS middleware - configurable via environment variable
allowed_origins = os.getenv("ALLOWED_ORIGINS", "*")
if allowed_origins == "*":
    origins_list = ["*"]
else:
    origins_list = [origin.strip() for origin in allowed_origins.split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "X-RateLimit-Limit",
        "X-RateLimit-Remaining",
        "X-RateLimit-Reset",
        "Retry-After",
    ],
)

# Initialize database on startup
@app.on_event("startup")
async def startup_event():
    from .migrations import migrate_sso_schema, init_sso_settings, migrate_api_tokens_schema, migrate_telegram_bots_schema, migrate_role_permissions_schema, migrate_user_approval_schema
    from .sso.scheduler import start_scheduler
    from .telegram.bot_manager import bot_manager
    
    # Display legal notice
    print("=" * 70)
    print("⚠️  Video Download to NAS - Legal Notice")
    print("=" * 70)
    print("")
    print("This software is a TOOL for personal media archiving.")
    print("")
    print("✅ Legitimate uses:")
    print("   - Backing up your own content")
    print("   - Creative Commons licensed content")
    print("   - Public domain materials")
    print("   - Educational Fair Use")
    print("")
    print("❌ You are responsible for:")
    print("   - Copyright law compliance")
    print("   - Respecting platform Terms of Service")
    print("   - Using only for legal purposes")
    print("")
    print("The developer is NOT responsible for user actions.")
    print("By using this software, you accept full responsibility.")
    print("")
    print("=" * 70)
    print("")
    
    init_db()
    db = next(get_db())

    # 이전 버전이 소수로 저장한 길이는 라이브러리 응답 전에 정수 초로 보정한다.
    try:
        from .migrations import migrate_downloaded_file_duration_values
        result = migrate_downloaded_file_duration_values(db)
        print(
            "✅ Downloaded file duration normalization completed: "
            f"{result['normalized_count']} files updated"
        )
    except Exception as e:
        logger.error(f"Downloaded file duration normalization error: {e}")
        print(f"⚠️  Downloaded file duration normalization warning: {e}")

    # Run SSO schema migration
    try:
        migrate_sso_schema(db)
        init_sso_settings(db)
        print("✅ SSO schema migration completed")
    except Exception as e:
        logger.error(f"SSO migration error: {e}")
        print(f"⚠️  SSO migration warning: {e}")
    
    # Run API tokens schema migration
    try:
        migrate_api_tokens_schema(db)
        print("✅ API tokens schema migration completed")
    except Exception as e:
        logger.error(f"API tokens migration error: {e}")
        print(f"⚠️  API tokens migration warning: {e}")
    
    # Run Telegram bots schema migration
    try:
        migrate_telegram_bots_schema(db)
        print("✅ Telegram bots schema migration completed")
    except Exception as e:
        logger.error(f"Telegram bots migration error: {e}")
        print(f"⚠️  Telegram bots migration warning: {e}")
    
    # Run role permissions schema migration
    try:
        migrate_role_permissions_schema(db)
        print("✅ Role permissions schema migration completed")
    except Exception as e:
        logger.error(f"Role permissions migration error: {e}")
        print(f"⚠️  Role permissions migration warning: {e}")
    
    # Run user approval schema migration
    try:
        migrate_user_approval_schema(db)
        print("✅ User approval schema migration completed")
    except Exception as e:
        logger.error(f"User approval migration error: {e}")
        print(f"⚠️  User approval migration warning: {e}")
    
    # Run folder organization schema migration
    try:
        from .migrations import migrate_folder_organization_schema
        migrate_folder_organization_schema(db)
        print("✅ Folder organization schema migration completed")
    except Exception as e:
        logger.error(f"Folder organization migration error: {e}")
        print(f"⚠️  Folder organization migration warning: {e}")
    
    # Run thumbnail migration to local files
    try:
        from .migrations import migrate_thumbnails_to_local
        result = migrate_thumbnails_to_local(db)
        print(f"✅ Thumbnail migration completed: {result['migrated_count']} files migrated")
    except Exception as e:
        logger.error(f"Thumbnail migration error: {e}")
        print(f"⚠️  Thumbnail migration warning: {e}")
    
    # Clear display_name for deleted users to prevent nickname conflicts
    try:
        from .migrations import migrate_clear_deleted_user_display_names
        result = migrate_clear_deleted_user_display_names(db)
        print(f"✅ Deleted user display name cleanup completed: {result['cleared_count']} users cleared")
    except Exception as e:
        logger.error(f"Deleted user display name cleanup error: {e}")
        print(f"⚠️  Deleted user display name cleanup warning: {e}")
    
    # Run video metadata schema migration
    try:
        from .migrations import migrate_video_metadata_schema
        result = migrate_video_metadata_schema(db)
        print(f"✅ Video metadata schema migration completed: {result['added_columns']} columns added")
    except Exception as e:
        logger.error(f"Video metadata migration error: {e}")
        print(f"⚠️  Video metadata migration warning: {e}")

    # Run subtitle settings schema migration
    try:
        from .migrations import migrate_subtitle_settings_schema
        result = migrate_subtitle_settings_schema(db)
        print(f"✅ Subtitle settings schema migration completed: {result['added_columns']} columns added")
    except Exception as e:
        logger.error(f"Subtitle settings migration error: {e}")
        print(f"⚠️  Subtitle settings migration warning: {e}")

    # Run memo & description schema migration
    try:
        from .migrations import migrate_memo_and_description_schema
        result = migrate_memo_and_description_schema(db)
        print(f"✅ Memo & description schema migration completed: {result['added_columns']} columns added")
    except Exception as e:
        logger.error(f"Memo & description migration error: {e}")
        print(f"⚠️  Memo & description migration warning: {e}")

    # Run playlist & mix policy schema migration
    try:
        from .migrations import migrate_playlist_and_mix_policy_schema
        result = migrate_playlist_and_mix_policy_schema(db)
        print(f"✅ Playlist & mix policy migration completed: {result['added_columns']} columns added")
    except Exception as e:
        logger.error(f"Playlist & mix policy migration error: {e}")
        print(f"⚠️  Playlist & mix policy migration warning: {e}")

    # Cleanup stale .vdtn-tmp directories left from previous crashes/restarts
    try:
        removed_tmp = cleanup_stale_tmp_dirs(DOWNLOADS_DIR)
        print(f"✅ Stale .vdtn-tmp cleanup completed: {removed_tmp} items removed")
    except Exception as e:
        logger.error(f"Stale .vdtn-tmp cleanup error: {e}")
        print(f"⚠️  Stale .vdtn-tmp cleanup warning: {e}")
    
    # Start SSO state cleanup scheduler
    try:
        start_scheduler()
        print("✅ SSO state cleanup scheduler started")
    except Exception as e:
        logger.error(f"Failed to start SSO scheduler: {e}")
        print(f"⚠️  SSO scheduler warning: {e}")
    
    # Start Telegram bots
    telegram_bot_enabled = os.getenv("TELEGRAM_BOT_ENABLED", "false").lower() == "true"
    telegram_bot_auto_start = os.getenv("TELEGRAM_BOT_AUTO_START", "false").lower() == "true"
    
    if telegram_bot_enabled and telegram_bot_auto_start:
        try:
            await bot_manager.start_all_bots(db)
            print("✅ Telegram bots started")
        except Exception as e:
            logger.error(f"Failed to start Telegram bots: {e}")
            print(f"⚠️  Telegram bots startup warning: {e}")
    
    db.close()
    print("✅ Database initialized")
    print("✅ Server ready")

@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup on application shutdown"""
    from .sso.scheduler import stop_scheduler
    from .telegram.bot_manager import bot_manager
    
    try:
        stop_scheduler()
        print("✅ SSO state cleanup scheduler stopped")
    except Exception as e:
        logger.error(f"Failed to stop SSO scheduler: {e}")
    
    try:
        await bot_manager.stop_all_bots()
        print("✅ Telegram bots stopped")
    except Exception as e:
        logger.error(f"Failed to stop Telegram bots: {e}")

@app.get("/")
async def root():
    return {
        "message": "Video Download to NAS API",
        "version": "1.1.9",
        "status": "running",
        "legal_notice": "This software is a tool for legitimate media archiving. Users are responsible for compliance with copyright laws and platform terms of service.",
        "documentation": {
            "terms": "/api/legal/terms",
            "privacy": "/api/legal/privacy",
            "license": "/api/legal/license"
        }
    }

# === Legal Document Endpoints ===

@app.get("/api/legal/terms")
async def get_terms_of_service():
    """Get Terms of Service"""
    try:
        terms_path = Path("/app/TERMS_OF_SERVICE.md")
        if terms_path.exists():
            with open(terms_path, "r", encoding="utf-8") as f:
                content = f.read()
            return {"content": content, "format": "markdown"}
        else:
            return {
                "content": "Terms of Service document not available. Please refer to the project repository.",
                "format": "text"
            }
    except Exception as e:
        logger.error(f"Error reading terms of service: {e}")
        return {"content": "Error loading terms of service", "format": "text"}

@app.get("/api/legal/privacy")
async def get_privacy_policy():
    """Get Privacy Policy"""
    try:
        privacy_path = Path("/app/PRIVACY_POLICY.md")
        if privacy_path.exists():
            with open(privacy_path, "r", encoding="utf-8") as f:
                content = f.read()
            return {"content": content, "format": "markdown"}
        else:
            return {
                "content": "Privacy Policy document not available. Please refer to the project repository.",
                "format": "text"
            }
    except Exception as e:
        logger.error(f"Error reading privacy policy: {e}")
        return {"content": "Error loading privacy policy", "format": "text"}

@app.get("/api/legal/license")
async def get_license():
    """Get License information"""
    try:
        license_path = Path("/app/LICENSE")
        if license_path.exists():
            with open(license_path, "r", encoding="utf-8") as f:
                content = f.read()
            return {"content": content, "format": "text"}
        else:
            return {
                "content": "License document not available. Please refer to the project repository.",
                "format": "text"
            }
    except Exception as e:
        logger.error(f"Error reading license: {e}")
        return {"content": "Error loading license", "format": "text"}

# === Authentication Endpoints ===

@app.post("/api/login", response_model=Token)
@limiter.limit("5/minute")
async def login(request: Request, user_login: UserLogin, db: Session = Depends(get_db)):
    """Login endpoint with rate limiting"""
    local_login_enabled = get_bool_setting(db, "local_login_enabled", True)
    enforce_local_login_access(request, local_login_enabled)

    user = authenticate_user(db, user_login.id, user_login.pw)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password"
        )
    
    enforce_local_login_role(user, local_login_enabled)

    access_token = create_access_token(data={"sub": user.username})
    return {"access_token": access_token, "token_type": "bearer"}

# === Extension Compatible Endpoint ===

@app.post("/rest")
async def rest_download(
    request: Request,
    body: DownloadRequest,
    background_tasks: BackgroundTasks,
    response: Response,
    db: Session = Depends(get_db)
):
    """
    Extension-compatible endpoint
    Supports both token and username/password authentication
    
    Authentication priority:
    1. Authorization header (Bearer token)
    2. body.token field
    3. body.id + body.pw (username/password)
    """
    from .auth import authenticate_with_token
    
    user = None
    auth_method = None
    
    # 1. Check Authorization header (Bearer token)
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        token = auth_header.replace('Bearer ', '').strip()
        user = authenticate_with_token(db, token)
        if user:
            auth_method = "token (header)"
            logger.info(f"REST API: Token authentication (header) successful for user {user.username}")
    
    # 2. Check body.token field
    if not user and body.token:
        user = authenticate_with_token(db, body.token)
        if user:
            auth_method = "token (body)"
            logger.info(f"REST API: Token authentication (body) successful for user {user.username}")
    
    # 3. Fallback to username/password
    if not user and body.id and body.pw:
        local_login_enabled = get_bool_setting(db, "local_login_enabled", True)
        enforce_local_login_access(request, local_login_enabled)
        user = authenticate_user(db, body.id, body.pw)
        if user:
            enforce_local_login_role(user, local_login_enabled)
            auth_method = "password"
            logger.info(f"REST API: Password authentication successful for user {user.username}")
    
    # 4. Authentication failed
    if not user:
        logger.warning(f"REST API: Authentication failed - no valid credentials provided")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials or token"
        )
    
    logger.info(f"REST API authentication successful: user={user.username}, user_id={user.id}, method={auth_method}")

    if not check_permission(user, "can_download_to_nas", db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to download to NAS"
        )

    quota_check = check_user_storage_quota(db, user)
    if not quota_check["allowed"]:
        used_gb = quota_check["used_bytes"] / (1024 ** 3)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Storage quota exceeded ({used_gb:.2f}GB / {quota_check['quota_gb']}GB)"
        )

    enforce_download_rate_limit(
        response,
        db,
        user,
        download_rate_limiter,
    )

    # Generate download ID
    download_id = str(uuid.uuid4())

    # Start download in background
    background_tasks.add_task(
        download_video,
        body.url,
        body.resolution,
        download_id,
        db,
        user.id,
        ws_manager,
        body.filename,
        download_rate_limiter
    )
    
    logger.info(f"REST API download started: download_id={download_id}, user={user.username}")

    return {
        "status": "success",
        "message": "Download started",
        "download_id": download_id
    }

# === Download Management Endpoints ===

@app.post("/api/download", response_model=dict)
async def start_download(
    request: Request,
    body: DownloadRequest,
    background_tasks: BackgroundTasks,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Start a new download (requires authentication token)"""
    if not check_permission(current_user, "can_download_to_nas", db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to download to NAS"
        )

    quota_check = check_user_storage_quota(db, current_user)
    if not quota_check["allowed"]:
        used_gb = quota_check["used_bytes"] / (1024 ** 3)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Storage quota exceeded ({used_gb:.2f}GB / {quota_check['quota_gb']}GB)"
        )

    enforce_download_rate_limit(
        response,
        db,
        current_user,
        download_rate_limiter,
    )

    download_id = str(uuid.uuid4())

    background_tasks.add_task(
        download_video,
        body.url,
        body.resolution,
        download_id,
        db,
        current_user.id,
        ws_manager,
        body.filename,
        download_rate_limiter
    )

    return {
        "status": "success",
        "message": "Download started",
        "download_id": download_id
    }

@app.post("/api/download/{download_id}/cancel")
async def cancel_download(
    download_id: str,
    current_user: User = Depends(get_current_user)
):
    """진행 중이거나 대기 중인 다운로드를 즉시 중단한다."""
    result = request_download_cancel(
        download_id,
        user_id=current_user.id,
        is_super_admin=(current_user.role == "super_admin"),
    )
    if not result["ok"]:
        if result["code"] == "not_found":
            raise HTTPException(status_code=404, detail=result["message"])
        if result["code"] == "forbidden":
            raise HTTPException(status_code=403, detail=result["message"])
        raise HTTPException(status_code=400, detail=result["message"])
    return {"status": "cancelling", "message": result["message"], "download_id": download_id}

@app.get("/api/download/status/{download_id}", response_model=DownloadStatus)
async def check_download_status(
    download_id: str,
    current_user: User = Depends(get_current_user)
):
    """Check download progress"""
    status = get_download_status(download_id)
    if not status:
        raise HTTPException(status_code=404, detail="Download not found")

    return {
        "id": download_id,
        **status
    }

# === Library Management Endpoints ===

@app.get("/api/library", response_model=list[FileInfo])
async def get_library(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get all downloaded files for current user (legacy endpoint)"""
    files = db.query(DownloadedFile)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .order_by(DownloadedFile.created_at.desc())\
        .all()

    return files

@app.get("/api/library/search")
async def search_library(
    page: int = 1,
    page_size: int = 20,
    search: Optional[str] = None,
    file_type: Optional[str] = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Search and filter library with pagination"""
    from sqlalchemy import or_, desc, asc
    
    # Base query
    query = db.query(DownloadedFile).filter(DownloadedFile.user_id == current_user.id)
    
    # Apply search filter
    if search:
        search_pattern = f"%{search}%"
        query = query.filter(
            or_(
                DownloadedFile.filename.ilike(search_pattern),
                DownloadedFile.original_url.ilike(search_pattern)
            )
        )
    
    # Apply file type filter
    if file_type:
        query = query.filter(DownloadedFile.file_type == file_type)
    
    # Get total count
    total = query.count()
    
    # Apply sorting
    sort_column = getattr(DownloadedFile, sort_by, DownloadedFile.created_at)
    if sort_order == "desc":
        query = query.order_by(desc(sort_column))
    else:
        query = query.order_by(asc(sort_column))
    
    # Apply pagination
    offset = (page - 1) * page_size
    files = query.offset(offset).limit(page_size).all()
    
    total_pages = (total + page_size - 1) // page_size
    
    return {
        "items": files,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages
    }

@app.get("/api/file/{file_id}")
async def get_file(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Download a file"""
    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()

    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")

    # file_info.filename is now relative path: username/filename.ext
    file_path = Path("/app/downloads") / file_info.filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")

    # Return only the actual filename, not the path
    actual_filename = Path(file_info.filename).name
    return FileResponse(
        path=file_path,
        filename=actual_filename,
        media_type='application/octet-stream'
    )

@app.get("/api/file/{file_id}/subtitle")
async def get_file_subtitle(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """자막 파일을 브라우저 <track> 호환 WebVTT 형식으로 변환하여 반환한다."""
    from .subtitle_helper import srt_to_webvtt
    from .downloader import SUBTITLE_EXTENSIONS

    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()

    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")

    file_path = Path("/app/downloads") / file_info.filename
    if file_info.file_type != "subtitle" and file_path.suffix.lower() not in SUBTITLE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Not a subtitle file")

    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Subtitle file not found on disk")

    vtt_content = srt_to_webvtt(file_path.read_bytes())
    return Response(
        content=vtt_content,
        media_type="text/vtt; charset=utf-8",
        headers={"Cache-Control": "private, max-age=300"},
    )

@app.delete("/api/file/{file_id}")
async def delete_file(
    file_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a file"""
    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()

    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")

    # Delete from disk (file_info.filename is relative path: username/filename.ext)
    file_path = Path("/app/downloads") / file_info.filename
    if file_path.exists():
        file_path.unlink()
    
    # Delete thumbnail if exists
    if file_info.thumbnail:
        # thumbnail이 URL이 아닌 경우 (로컬 파일)
        if not file_info.thumbnail.startswith('http'):
            # DB에 저장된 thumbnail 경로 사용
            thumbnail_path = Path("/app/downloads") / file_info.thumbnail
            if thumbnail_path.exists():
                thumbnail_path.unlink()
                logger.info(f"Deleted thumbnail: {thumbnail_path}")
        
        # 추가로 동일한 이름의 다른 썸네일 확장자도 확인
        base_name = file_path.stem
        for ext in ['.webp', '.jpg', '.png']:
            thumb_path = file_path.parent / f"{base_name}{ext}"
            if thumb_path.exists():
                thumb_path.unlink()
                logger.info(f"Deleted additional thumbnail: {thumb_path}")

    # Delete from database
    db.delete(file_info)
    db.commit()

    return {"status": "success", "message": "File deleted"}


@app.patch("/api/file/{file_id}/rename")
async def rename_file(
    file_id: int,
    rename_request: FileRenameRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Rename a file
    
    Validates new filename to prevent:
    - Path traversal attacks
    - Invalid characters
    - Duplicate filenames
    
    Preserves file extension automatically.
    """
    import re
    
    # Get file info
    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()

    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")
    
    # Extract new filename from request
    new_filename = rename_request.new_filename.strip()
    if not new_filename:
        raise HTTPException(status_code=400, detail="Filename cannot be empty")
    
    # Check for path traversal attempts
    if '..' in new_filename or '/' in new_filename or '\\' in new_filename:
        raise HTTPException(status_code=400, detail="Invalid filename: path traversal not allowed")
    
    # Sanitize filename (remove invalid characters)
    invalid_chars = r'[<>:"|?*\x00-\x1f]'
    new_filename = re.sub(invalid_chars, '', new_filename)
    
    if not new_filename:
        raise HTTPException(status_code=400, detail="Filename contains only invalid characters")
    
    # Get current file path
    old_file_path = Path("/app/downloads") / file_info.filename
    
    # Extract directory and extension from old filename
    old_dir = old_file_path.parent
    old_ext = old_file_path.suffix
    
    # Ensure new filename has the same extension
    if not new_filename.endswith(old_ext):
        new_filename = new_filename + old_ext
    
    # Create new file path
    new_file_path = old_dir / new_filename
    
    # Check if new filename already exists
    if new_file_path.exists() and new_file_path != old_file_path:
        raise HTTPException(status_code=400, detail="A file with this name already exists")
    
    # Save old video stem BEFORE renaming (needed for thumbnail rename)
    old_video_stem = old_file_path.stem
    old_video_dir = old_file_path.parent
    
    # Rename physical file
    if old_file_path.exists():
        try:
            old_file_path.rename(new_file_path)
        except Exception as e:
            logger.error(f"Failed to rename file: {e}")
            raise HTTPException(status_code=500, detail=f"Failed to rename file: {str(e)}")
    else:
        raise HTTPException(status_code=404, detail="Physical file not found")
    
    # Rename thumbnail if it exists
    print(f"[THUMBNAIL RENAME] Checking thumbnail for file {file_info.id}: thumbnail='{file_info.thumbnail}'", flush=True)
    logger.info(f"Checking thumbnail for file {file_info.id}: thumbnail='{file_info.thumbnail}'")
    if file_info.thumbnail:
        # Thumbnail path is stored as relative path in DB
        old_thumbnail_path = Path("/app/downloads") / file_info.thumbnail
        print(f"[THUMBNAIL RENAME] Thumbnail path from DB: {old_thumbnail_path}", flush=True)
        logger.info(f"Thumbnail path from DB: {old_thumbnail_path}")
        
        # Check if thumbnail exists at the DB path
        thumbnail_found = False
        if not file_info.thumbnail.startswith(('http://', 'https://')) and old_thumbnail_path.exists():
            thumbnail_found = True
            logger.info(f"Thumbnail found at DB path: {old_thumbnail_path}")
        
        # If not found at DB path, search in the same directory as the video file
        if not thumbnail_found and not file_info.thumbnail.startswith(('http://', 'https://')):
            logger.warning(f"Thumbnail not found at DB path: {old_thumbnail_path}, searching in video directory...")
            
            # Search for thumbnail files with common patterns using OLD video name
            for pattern in [f"{old_video_stem}_thumb.*", f"{old_video_stem}.*"]:
                for thumb_file in old_video_dir.glob(pattern):
                    # Skip the video file itself
                    if thumb_file.suffix.lower() in ['.jpg', '.jpeg', '.webp', '.png', '.gif']:
                        old_thumbnail_path = thumb_file
                        thumbnail_found = True
                        logger.info(f"Found thumbnail file: {old_thumbnail_path}")
                        break
                if thumbnail_found:
                    break
        
        # Only rename if thumbnail was found
        if thumbnail_found and old_thumbnail_path.exists():
            # Get the old thumbnail filename and extension
            old_thumbnail_name = old_thumbnail_path.name
            thumbnail_ext = old_thumbnail_path.suffix
            
            # Try to detect thumbnail naming pattern and preserve it
            # Pattern 1: {video_name}_thumb.{ext} (generated thumbnails)
            # Pattern 2: {video_name}.{ext} (yt-dlp downloaded thumbnails)
            
            # Create new thumbnail filename based on new video name
            if "_thumb" in old_thumbnail_name:
                # Generated thumbnail pattern
                new_thumbnail_name = new_file_path.stem + "_thumb" + thumbnail_ext
            else:
                # Downloaded thumbnail pattern - keep same extension
                new_thumbnail_name = new_file_path.stem + thumbnail_ext
            
            new_thumbnail_path = new_file_path.parent / new_thumbnail_name
            logger.info(f"Attempting to rename thumbnail: {old_thumbnail_path} -> {new_thumbnail_path}")
            
            try:
                old_thumbnail_path.rename(new_thumbnail_path)
                # Update thumbnail path in database
                new_thumbnail_relative = str(new_thumbnail_path.relative_to(Path("/app/downloads")))
                file_info.thumbnail = new_thumbnail_relative
                logger.info(f"✅ Successfully renamed thumbnail: {old_thumbnail_path} -> {new_thumbnail_path}")
            except Exception as e:
                logger.error(f"❌ Failed to rename thumbnail: {e}", exc_info=True)
                # Don't fail the whole operation if thumbnail rename fails
        elif not file_info.thumbnail.startswith(('http://', 'https://')) and not old_thumbnail_path.exists():
            # Thumbnail file doesn't exist, but DB has a path - try to find it with different extensions
            logger.warning(f"Thumbnail file not found at expected path: {old_thumbnail_path}")
            # Try common thumbnail extensions
            thumbnail_extensions = ['.jpg', '.jpeg', '.webp', '.png', '.gif']
            # Use the old_video_stem that was saved BEFORE renaming the video file
            
            for ext in thumbnail_extensions:
                # Try with _thumb suffix
                potential_thumb = old_video_dir / f"{old_video_stem}_thumb{ext}"
                if potential_thumb.exists():
                    try:
                        new_thumbnail_name = new_file_path.stem + "_thumb" + ext
                        new_thumbnail_path = new_file_path.parent / new_thumbnail_name
                        potential_thumb.rename(new_thumbnail_path)
                        new_thumbnail_relative = str(new_thumbnail_path.relative_to(Path("/app/downloads")))
                        file_info.thumbnail = new_thumbnail_relative
                        logger.info(f"Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}")
                        break
                    except Exception as e:
                        logger.warning(f"Failed to rename found thumbnail: {e}")
                
                # Try without _thumb suffix
                potential_thumb = old_video_dir / f"{old_video_stem}{ext}"
                if potential_thumb.exists():
                    try:
                        new_thumbnail_name = new_file_path.stem + ext
                        new_thumbnail_path = new_file_path.parent / new_thumbnail_name
                        potential_thumb.rename(new_thumbnail_path)
                        new_thumbnail_relative = str(new_thumbnail_path.relative_to(Path("/app/downloads")))
                        file_info.thumbnail = new_thumbnail_relative
                        logger.info(f"Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}")
                        break
                    except Exception as e:
                        logger.warning(f"Failed to rename found thumbnail: {e}")
    else:
        # No thumbnail in DB, search file system
        print(f"[THUMBNAIL RENAME] No thumbnail in DB, searching file system...", flush=True)
        logger.info(f"No thumbnail in DB, searching file system for thumbnails...")
        thumbnail_extensions = ['.jpg', '.jpeg', '.webp', '.png', '.gif']
        for ext in thumbnail_extensions:
            # Try with _thumb suffix (직접 생성한 썸네일)
            potential_thumb = old_video_dir / f"{old_video_stem}_thumb{ext}"
            if potential_thumb.exists():
                try:
                    new_thumbnail_name = new_file_path.stem + "_thumb" + ext
                    new_thumbnail_path = new_file_path.parent / new_thumbnail_name
                    potential_thumb.rename(new_thumbnail_path)
                    new_thumbnail_relative = str(new_thumbnail_path.relative_to(Path("/app/downloads")))
                    file_info.thumbnail = new_thumbnail_relative
                    print(f"[THUMBNAIL RENAME] Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}", flush=True)
                    logger.info(f"Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}")
                    break
                except Exception as e:
                    logger.warning(f"Failed to rename found thumbnail: {e}")
            # Try without _thumb suffix (다운로드된 썸네일)
            potential_thumb = old_video_dir / f"{old_video_stem}{ext}"
            if potential_thumb.exists():
                try:
                    new_thumbnail_name = new_file_path.stem + ext
                    new_thumbnail_path = new_file_path.parent / new_thumbnail_name
                    potential_thumb.rename(new_thumbnail_path)
                    new_thumbnail_relative = str(new_thumbnail_path.relative_to(Path("/app/downloads")))
                    file_info.thumbnail = new_thumbnail_relative
                    print(f"[THUMBNAIL RENAME] Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}", flush=True)
                    logger.info(f"Found and renamed thumbnail: {potential_thumb} -> {new_thumbnail_path}")
                    break
                except Exception as e:
                    logger.warning(f"Failed to rename found thumbnail: {e}")
    
    # Update database
    # filename is relative path: username/folder/filename.ext
    new_relative_path = str(new_file_path.relative_to(Path("/app/downloads")))
    file_info.filename = new_relative_path
    db.commit()
    db.refresh(file_info)
    
    return {
        "status": "success",
        "message": "File renamed successfully",
        "new_filename": new_filename,
        "file": {
            "id": file_info.id,
            "filename": file_info.filename
        }
    }

@app.patch("/api/file/{file_id}/memo")
async def update_file_memo(
    file_id: int,
    memo_update: FileMemoUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """파일의 통합 메모/설명을 저장하거나 비운다."""
    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()

    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")

    cleaned = (memo_update.memo or "").strip()
    file_info.memo = cleaned[:10000] if cleaned else None
    db.commit()
    db.refresh(file_info)

    return {
        "status": "success",
        "file_id": file_info.id,
        "memo": file_info.memo,
    }


# === File Sharing Endpoints ===

@app.post("/api/share")
async def create_share_link(
    file_id: int,
    expires_in_hours: int = 24,
    password: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Create a shareable link for a file"""
    from datetime import timedelta
    from .database import ShareToken
    from .auth import get_password_hash
    import secrets
    
    # Verify file ownership
    file_info = db.query(DownloadedFile)\
        .filter(DownloadedFile.id == file_id)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()
    
    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")
    
    # Generate unique token
    token = secrets.token_urlsafe(32)
    expires_at = datetime.now() + timedelta(hours=expires_in_hours)
    
    # Hash password if provided
    password_hash = get_password_hash(password) if password else None
    
    # Create share token
    share_token = ShareToken(
        token=token,
        file_id=file_id,
        password_hash=password_hash,
        expires_at=expires_at
    )
    db.add(share_token)
    db.commit()
    
    return {
        "token": token,
        "url": f"/api/share/{token}",
        "expires_at": expires_at
    }

@app.get("/api/share/{token}")
async def get_shared_file(
    token: str,
    password: Optional[str] = None,
    db: Session = Depends(get_db)
):
    """Download a shared file"""
    from .database import ShareToken
    from .auth import verify_password
    
    # Find share token
    share = db.query(ShareToken).filter(ShareToken.token == token).first()
    
    if not share:
        raise HTTPException(status_code=404, detail="Share link not found")
    
    # Check expiration
    if share.expires_at < datetime.now():
        raise HTTPException(status_code=410, detail="Share link has expired")
    
    # Check password if required
    if share.password_hash:
        if not password or not verify_password(password, share.password_hash):
            raise HTTPException(status_code=401, detail="Invalid password")
    
    # Get file info
    file_info = db.query(DownloadedFile).filter(DownloadedFile.id == share.file_id).first()
    
    if not file_info:
        raise HTTPException(status_code=404, detail="File not found")
    
    file_path = Path("/app/downloads") / file_info.filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found on disk")
    
    return FileResponse(
        path=file_path,
        filename=file_info.filename,
        media_type='application/octet-stream'
    )

@app.delete("/api/share/{token}")
async def delete_share_link(
    token: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Delete a share link"""
    from .database import ShareToken
    
    share = db.query(ShareToken)\
        .join(DownloadedFile)\
        .filter(ShareToken.token == token)\
        .filter(DownloadedFile.user_id == current_user.id)\
        .first()
    
    if not share:
        raise HTTPException(status_code=404, detail="Share link not found")
    
    db.delete(share)
    db.commit()
    
    return {"status": "success", "message": "Share link deleted"}

# === WebSocket Endpoint ===

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str = None):
    """
    WebSocket endpoint for real-time download updates.
    Uses short-lived DB connections for authentication only.
    Requires JWT token as query parameter: /ws?token=<jwt_token>
    """
    if not token:
        await websocket.close(code=1008, reason="Missing authentication token")
        return
    
    # Acquire DB connection only for authentication
    db = SessionLocal()
    try:
        # Verify JWT token
        payload = verify_token(token)
        username = payload.get("sub")
        
        if not username:
            await websocket.close(code=1008, reason="Invalid token")
            return
        
        # Get user from database
        user = db.query(User).filter(User.username == username).first()
        if not user:
            await websocket.close(code=1008, reason="User not found")
            return
        
        user_id = user.id
        
    except Exception as e:
        logger.error(f"WebSocket authentication error: {e}")
        # Log pool statistics for debugging (if available)
        try:
            if hasattr(engine.pool, 'status'):
                pool_status = engine.pool.status()
                logger.error(f"DB Pool status: {pool_status}")
        except Exception as pool_error:
            logger.debug(f"Pool status not available: {pool_error}")
        await websocket.close(code=1008, reason="Authentication failed")
        return
    finally:
        # CRITICAL: Release DB connection immediately after auth
        db.close()
    
    # Now proceed with WebSocket connection (no DB session held)
    await ws_manager.connect(websocket, user_id)
    
    try:
        # 재접속/새로고침 직후 현재 진행·대기 중인 다운로드 목록을 즉시 동기화한다.
        for active_dl in get_active_downloads_for_user(user_id):
            await ws_manager.send_download_started(
                user_id,
                active_dl['download_id'],
                active_dl['url'],
                active_dl['resolution'],
                active_dl['filename'],
            )
            await ws_manager.send_progress(
                user_id,
                active_dl['download_id'],
                {
                    'progress': active_dl['progress'],
                    'speed': active_dl['speed'],
                    'eta': active_dl['eta'],
                    'filename': active_dl['filename'],
                    'status': active_dl['status'],
                    'cancelling': active_dl['cancelling'],
                },
            )
        # Keep connection alive with ping/pong
        while True:
            # Wait for messages from client (ping/pong)
            data = await websocket.receive_text()
            
            # Echo back for heartbeat
            if data == "ping":
                await websocket.send_text("pong")
    
    except Exception as e:
        logger.error(f"WebSocket error for user {user_id}: {e}")
    
    finally:
        # Clean up connection (현재 활성 소켓과 일치할 때만 제거)
        ws_manager.disconnect(user_id, websocket)

# === Admin Monitoring Endpoints ===

@app.get("/api/admin/websocket/stats")
async def get_websocket_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get WebSocket connection statistics (admin only)"""
    if current_user.role not in ['admin', 'super_admin']:
        raise HTTPException(status_code=403, detail="Admin access required")
    
    stats = ws_manager.get_stats()
    
    # Add database pool statistics (if available)
    try:
        pool_info = {
            "pool_class": engine.pool.__class__.__name__
        }
        
        # Only get detailed stats if pool supports it
        if hasattr(engine.pool, 'status'):
            pool_info.update({
                "status": engine.pool.status(),
                "size": engine.pool.size(),
                "checked_in": engine.pool.checkedin(),
                "checked_out": engine.pool.checkedout(),
                "overflow": engine.pool.overflow(),
                "total_connections": engine.pool.checkedin() + engine.pool.checkedout()
            })
        else:
            pool_info["note"] = "Pool statistics not available for this pool type"
    except Exception as e:
        logger.error(f"Error getting pool stats: {e}")
        pool_info = {"error": str(e)}
    
    return {
        "websocket": stats,
        "database_pool": pool_info
    }

# === Health Check ===

@app.get("/health")
async def health_check():
    return {"status": "healthy"}
