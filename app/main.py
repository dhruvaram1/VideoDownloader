"""FastAPI backend for Shiva KV's Video Downloader."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import inspect
import os
from pathlib import Path
import secrets
import time
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel
from starlette.background import BackgroundTask

from app.media import (
    MediaError,
    cleanup_stale_temp_dirs,
    download_mp4,
    inspect_media,
    remove_temp_dir,
)
from app.security import (
    URLValidationError,
    fetch_following_safe_redirects,
    validate_public_url,
)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

MAX_THUMBNAIL_BYTES = 5 * 1024 * 1024
PREPARED_TTL_SECONDS = 300


@dataclass
class PreparedFile:
    file_path: Path
    filename: str
    temp_dir: Path
    created_at: float


_PREPARED_FILES: dict[str, PreparedFile] = {}


def _purge_expired_prepared() -> None:
    now = time.time()
    expired = [
        token
        for token, entry in _PREPARED_FILES.items()
        if (now - entry.created_at) > PREPARED_TTL_SECONDS
    ]
    for token in expired:
        entry = _PREPARED_FILES.pop(token, None)
        if entry:
            remove_temp_dir(entry.temp_dir)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cleanup_stale_temp_dirs()
    yield
    for token in list(_PREPARED_FILES.keys()):
        entry = _PREPARED_FILES.pop(token, None)
        if entry:
            remove_temp_dir(entry.temp_dir)
    cleanup_stale_temp_dirs()


_fastapi_kwargs: dict = {
    "title": "Shiva KV's Video Downloader",
    "lifespan": lifespan,
}
if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
    _fastapi_kwargs["telemetry"] = {
        "tracing": False,
        "metrics": False,
        "logs": False,
        "operation_spans": False,
        "auto_configure": False,
    }

app = FastAPI(**_fastapi_kwargs)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class FetchRequest(BaseModel):
    url: str


class PrepareRequest(BaseModel):
    url: str
    option: str


@app.exception_handler(URLValidationError)
async def url_validation_error_handler(_request, exc: URLValidationError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(MediaError)
async def media_error_handler(_request, exc: MediaError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": exc.message})


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.post("/api/fetch")
async def fetch_video(payload: FetchRequest) -> dict:
    media = await inspect_media(payload.url)
    thumbnail_proxy = (
        f"/api/thumbnail?url={quote(media.thumbnail_url, safe='')}"
        if media.thumbnail_url
        else None
    )
    return {
        "source": media.source,
        "source_label": media.source_label,
        "url": media.url,
        "title": media.title,
        "thumbnail": thumbnail_proxy,
        "duration": media.duration,
        "download_mode": "stream" if os.environ.get("VERCEL") else "prepare",
        "options": [
            {
                "key": choice.key,
                "label": choice.label,
                "format": "MP4",
                "filesize": choice.filesize,
            }
            for choice in media.choices.values()
        ],
    }


def _is_ios_user_agent(user_agent: str | None) -> bool:
    """Return True for iOS/iPadOS browsers that require H.264 or hvc1-tagged HEVC in MP4."""
    ua = (user_agent or "").lower()
    return any(token in ua for token in ("iphone", "ipad", "ipod"))


@app.post("/api/prepare")
async def prepare_download(payload: PrepareRequest, request: Request) -> dict:
    _purge_expired_prepared()
    prefer_ios = _is_ios_user_agent(request.headers.get("user-agent"))
    file_path, filename, temp_dir = await download_mp4(
        payload.url,
        payload.option,
        prefer_ios_h264=prefer_ios,
    )
    token = secrets.token_urlsafe(24)
    _PREPARED_FILES[token] = PreparedFile(
        file_path=file_path,
        filename=filename,
        temp_dir=temp_dir,
        created_at=time.time(),
    )
    return {
        "file_url": f"/api/file/{token}",
        "filename": filename,
    }


@app.get("/api/file/{token}")
async def serve_prepared_file(token: str) -> FileResponse:
    _purge_expired_prepared()
    entry = _PREPARED_FILES.pop(token, None)
    if entry is None or not entry.file_path.is_file():
        raise HTTPException(status_code=404, detail="Download link has expired. Please try again.")
    return FileResponse(
        path=str(entry.file_path),
        media_type="video/mp4",
        filename=entry.filename,
        background=BackgroundTask(remove_temp_dir, entry.temp_dir),
    )


@app.get("/api/download")
async def direct_download(
    request: Request,
    url: str = Query(..., min_length=1),
    option: str = Query(..., min_length=1),
) -> StreamingResponse:
    prefer_ios = _is_ios_user_agent(request.headers.get("user-agent"))
    file_path, filename, temp_dir = await download_mp4(
        url,
        option,
        prefer_ios_h264=prefer_ios,
    )

    def iter_file():
        try:
            with file_path.open("rb") as handle:
                while chunk := handle.read(65536):
                    yield chunk
        finally:
            remove_temp_dir(temp_dir)

    ascii_name = filename.encode("ascii", "ignore").decode("ascii").replace('"', "") or "video.mp4"
    encoded_name = quote(filename, safe="")
    headers = {
        "Content-Disposition": f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}',
        "Content-Length": str(file_path.stat().st_size),
    }
    return StreamingResponse(
        iter_file(),
        media_type="video/mp4",
        headers=headers,
    )


@app.get("/api/thumbnail")
async def proxy_thumbnail(url: str = Query(..., min_length=1)) -> Response:
    validated_url, _ = validate_public_url(url)
    headers = {"User-Agent": "UniversalVideoDownloader/1.0"}
    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            resp, _final_url = await fetch_following_safe_redirects(
                client,
                "GET",
                validated_url,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail="Could not load thumbnail.") from exc

        try:
            if resp.status_code >= 400:
                raise HTTPException(status_code=404, detail="Thumbnail unavailable.")
            content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            if not content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail="Invalid thumbnail content type.")
            content_length = resp.headers.get("content-length")
            if content_length and content_length.isdigit() and int(content_length) > MAX_THUMBNAIL_BYTES:
                raise HTTPException(status_code=413, detail="Thumbnail is too large.")

            data = await resp.aread()
            if len(data) > MAX_THUMBNAIL_BYTES:
                raise HTTPException(status_code=413, detail="Thumbnail is too large.")
        finally:
            await resp.aclose()

    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=300"},
    )
