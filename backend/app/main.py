"""FastAPI application for Guest Ambient Mode."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlsplit

import segno
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .config import Settings
from .picker import PickerAuthError, PickerError
from .proxy import MediaNotFound, MediaUpstreamError
from .service import GuestAmbientService, UploadError, size_label
from .store import STATUS_AWAITING_PICKER, STATUS_EMPTY, STATUS_SHARING, STATUS_WAITING_SELECTION
from .webdav import WRITE_METHODS, WebDAV

log = logging.getLogger("guest_ambient")

COOKIE_NAME = "gam_session"
VERSION = "1.0.0"
WEBDAV_METHODS = ["OPTIONS", "GET", "HEAD", "PROPFIND", "PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK", "POST"]
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}


def create_app(
    settings: Optional[Settings] = None,
    service: Optional[GuestAmbientService] = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    service = service or GuestAmbientService(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.enable_background_tasks:
            await service.start_background()
        try:
            yield
        finally:
            await service.aclose()

    app = FastAPI(title="Guest Ambient Mode", version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.service = service

    frontend = Path(settings.frontend_dir)
    static_dir = frontend / "static"
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # -- helpers -----------------------------------------------------------
    def guest_token(request: Request) -> Optional[str]:
        return request.headers.get("x-guest-token") or request.cookies.get(COOKIE_NAME)

    def client_ip(request: Request) -> str:
        ip = ""
        if settings.trust_proxy_headers:
            xff = request.headers.get("x-forwarded-for", "")
            if xff:
                ip = xff.split(",")[0].strip()
        if not ip and request.client:
            ip = request.client.host
        if ip.startswith("::ffff:"):
            ip = ip[len("::ffff:"):]
        return ip or "0.0.0.0"

    def set_session_cookie(response: Response, token: str, secure: bool) -> None:
        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="lax",
            # Secure follows the origin the guest is actually on: the LAN
            # portal may be plain http while the OAuth callback is https.
            secure=secure,
            path="/",
        )

    def clear_session_cookie(response: Response) -> None:
        response.delete_cookie(COOKIE_NAME, path="/")

    def state_payload(session) -> dict:
        state = service.guest_state(session)
        state["oauth_configured"] = bool(settings.google_client_id and settings.google_client_secret)
        state["public_base_url"] = settings.portal_url
        if session.status == STATUS_SHARING:
            state["auth_url"] = None
        else:
            state["auth_url"] = service.auth_url(session)
        state["picker_url"] = session.picker_uri if session.status in (STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION) else None
        state["qr_url"] = "/qr?format=svg"
        state["upload_enabled"] = settings.upload_enabled
        state["upload_max_file_bytes"] = settings.upload_max_file_bytes
        state["upload_max_items"] = settings.upload_max_items
        return state

    async def resolve_guest(request: Request):
        return service.store.by_token(guest_token(request))

    async def read_json(request: Request) -> dict:
        try:
            data = await request.json()
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    # -- middleware --------------------------------------------------------
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        path = request.url.path
        if settings.split_origin:
            pub_host = urlsplit(settings.public_base_url).hostname or ""
            if (request.url.hostname or "") == pub_host and path not in ("/auth/callback", "/healthz"):
                # A tunnel/funnel hostname must only serve the OAuth callback;
                # the guest portal, TV feed and WebDAV stay on the LAN origin.
                blocked = JSONResponse({"error": "not_found"}, status_code=404)
                blocked.headers["Cache-Control"] = "no-store"
                blocked.headers["X-Content-Type-Options"] = "nosniff"
                return blocked
        if (
            path.startswith("/api/")
            or path in ("/", "/tv", "/qr", "/healthz")
            or path.startswith("/auth/")
            or path.startswith("/webdav")
        ):
            response.headers.setdefault("Cache-Control", "no-store")
        if path in ("/", "/tv"):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self'; "
                "script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
            )
        return response

    # -- pages -------------------------------------------------------------
    @app.get("/", include_in_schema=False)
    async def guest_page():
        return FileResponse(frontend / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/tv", include_in_schema=False)
    async def tv_page():
        return FileResponse(frontend / "tv.html", media_type="text/html; charset=utf-8")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok", "version": VERSION, "sharing_guests": len(service.store.sharing_sessions())}

    @app.get("/qr")
    async def qr_code(format: str = "svg", scale: int = 8):
        fmt = (format or "svg").lower()
        scale = max(2, min(int(scale or 8), 20))
        qr = segno.make(settings.portal_url, error="m")
        if fmt == "png":
            buf = io.BytesIO()
            qr.save(buf, kind="png", scale=scale, border=2, dark="#0b0d10", light="#ffffff")
            return Response(
                buf.getvalue(),
                media_type="image/png",
                headers={"Cache-Control": "no-store", "Content-Disposition": "inline; filename=qr.png"},
            )
        # Full standalone SVG (includes xmlns) so it also works as <img src="/qr">.
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=scale, border=2, dark="#0b0d10", light="#ffffff", xmldecl=False)
        return Response(
            buf.getvalue(),
            media_type="image/svg+xml",
            headers={"Cache-Control": "no-store"},
        )

    # -- guest API ---------------------------------------------------------
    @app.post("/api/session")
    async def create_session(request: Request):
        body = await read_json(request)
        token = guest_token(request)
        session = await service.onboard(
            ip=client_ip(request),
            mac=None,
            display_name=body.get("display_name"),
            existing_token=token,
        )
        payload = state_payload(session)
        payload["token"] = session.token
        resp = JSONResponse(payload)
        set_session_cookie(resp, session.token, request.url.scheme == "https")
        return resp

    @app.get("/api/session")
    async def get_session(request: Request):
        session = await resolve_guest(request)
        if session is None:
            return JSONResponse(
                {
                    "status": "none",
                    "oauth_configured": bool(settings.google_client_id and settings.google_client_secret),
                    "upload_enabled": settings.upload_enabled,
                    "upload_max_file_bytes": settings.upload_max_file_bytes,
                    "upload_max_items": settings.upload_max_items,
                }
            )
        if session.status in (STATUS_AWAITING_PICKER, STATUS_WAITING_SELECTION):
            session = await service.poll_picker(session)
        payload = state_payload(session)
        resp = JSONResponse(payload)
        if session.token:
            set_session_cookie(resp, session.token, request.url.scheme == "https")
        return resp

    @app.patch("/api/session")
    async def update_session(request: Request):
        session = await resolve_guest(request)
        if session is None:
            return JSONResponse({"error": "no_session"}, status_code=404)
        body = await read_json(request)
        if "display_name" in body:
            session = service.set_display_name(session, str(body.get("display_name") or ""))
        return JSONResponse(state_payload(session))

    @app.post("/api/session/upload")
    async def upload_photo(request: Request, filename: str = "photo.jpg"):
        """Raw-body upload of one photo. Bytes are kept in RAM only."""
        if not settings.upload_enabled:
            return JSONResponse({"error": "Direct photo uploads are disabled."}, status_code=403)
        session = await resolve_guest(request)
        if session is None:
            return JSONResponse({"error": "Start a session first by scanning the QR code again."}, status_code=404)
        limit = settings.upload_max_file_bytes
        too_large = f"Photo is too large (max {size_label(limit)})."
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > limit:
            return JSONResponse({"error": too_large}, status_code=413)
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > limit:
                return JSONResponse({"error": too_large}, status_code=413)
            buf.extend(chunk)
        try:
            fresh = service.upload_media(session, filename, bytes(buf))
        except UploadError as exc:
            return JSONResponse({"error": str(exc)}, status_code=exc.status_code)
        resp = JSONResponse(state_payload(fresh))
        set_session_cookie(resp, fresh.token, request.url.scheme == "https")
        return resp

    @app.post("/api/session/leave")
    async def leave_session(request: Request):
        session = await resolve_guest(request)
        if session is not None:
            await service.revoke(session.id, "left")
        resp = JSONResponse({"ok": True, "status": "none"})
        clear_session_cookie(resp)
        return resp

    @app.post("/api/session/picker")
    async def restart_picker(request: Request):
        session = await resolve_guest(request)
        if session is None:
            return JSONResponse({"error": "no_session"}, status_code=404)
        if not session.access_token and not session.refresh_token:
            return JSONResponse({"auth_url": service.auth_url(session)})
        try:
            uri = await service.new_picker_session(session)
        except PickerAuthError:
            return JSONResponse({"auth_url": service.auth_url(session)})
        except PickerError as exc:
            return JSONResponse({"error": "picker_unavailable", "detail": str(exc)}, status_code=502)
        return JSONResponse({"picker_uri": uri})

    # -- OAuth -------------------------------------------------------------
    @app.get("/auth/google")
    async def auth_google(request: Request):
        token = request.query_params.get("state") or guest_token(request)
        session = service.store.by_token(token)
        if session is None:
            return JSONResponse({"error": "no_session"}, status_code=400)
        if not settings.google_client_id or not settings.google_client_secret:
            return HTMLResponse(
                "<h1>Google OAuth is not configured</h1><p>Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.</p>",
                status_code=503,
            )
        return RedirectResponse(service.auth_url(session), status_code=302)

    @app.get("/auth/callback")
    async def auth_callback(request: Request):
        err = request.query_params.get("error")
        state = request.query_params.get("state") or ""
        code = request.query_params.get("code") or ""
        if err:
            return HTMLResponse(
                _simple_page("Sign-in cancelled", "Google sign-in was cancelled. Return to the portal and try again."),
                status_code=400,
            )
        session = service.store.by_token(state)
        if session is None or not code:
            return HTMLResponse(
                _simple_page("Session expired", "This sign-in link is no longer valid. Scan the QR code on the TV again."),
                status_code=400,
            )
        try:
            picker_uri = await service.handle_oauth_callback(code, state)
        except PickerError as exc:
            log.warning("OAuth callback failed: %s", exc)
            return HTMLResponse(
                _simple_page("Could not connect to Google Photos", "Please return to the portal and try again."),
                status_code=502,
            )
        if not picker_uri:
            return HTMLResponse(_simple_page("Session expired", "Please start again from the portal."), status_code=400)
        # Hand the guest back to the portal origin (often the Pi's LAN address
        # while this callback ran on an HTTPS tunnel host) with a single-use code.
        return_code = service.store.issue_return_code(session.id)
        dest = settings.portal_url + "/auth/return?code=" + quote(return_code)
        return RedirectResponse(dest, status_code=302)

    @app.get("/auth/return")
    async def auth_return(request: Request, code: str = ""):
        session = service.store.redeem_return_code(code)
        if session is None:
            return HTMLResponse(
                _simple_page("Session expired", "This sign-in link is no longer valid. Scan the QR code on the TV again."),
                status_code=400,
            )
        resp = RedirectResponse("/", status_code=302)
        set_session_cookie(resp, session.token, request.url.scheme == "https")
        return resp

    # -- TV API ------------------------------------------------------------
    @app.get("/api/tv/bootstrap")
    async def tv_bootstrap():
        return JSONResponse(
            {
                "guests": service.snapshot_guests(),
                "fallback": service.fallback_items(),
                "config": {
                    "slide_seconds": settings.slide_seconds,
                    "qr_url": "/qr?format=svg",
                    "events_url": "/api/events",
                    "public_base_url": settings.public_base_url,
                },
            }
        )

    @app.get("/api/events")
    async def events(request: Request):
        queue = service.bus.subscribe()

        async def stream():
            try:
                hello = {
                    "type": "snapshot",
                    "guests": service.snapshot_guests(),
                    "config": {
                        "slide_seconds": settings.slide_seconds,
                        "qr_url": "/qr?format=svg",
                        "public_base_url": settings.portal_url,
                    },
                }
                yield f"data: {_dumps(hello)}\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {_dumps(event)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                service.bus.unsubscribe(queue)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # -- Media proxy -------------------------------------------------------
    @app.get("/api/media/{guest_id}/{item_id}")
    async def guest_media(guest_id: str, item_id: str, w: int = 1920):
        try:
            image = await service.proxy.fetch_image(guest_id, item_id, width=w)
        except MediaNotFound:
            return JSONResponse({"error": "not_found"}, status_code=404, headers={"Cache-Control": "no-store"})
        except MediaUpstreamError as exc:
            return JSONResponse({"error": "upstream_unavailable", "status": exc.status}, status_code=502)
        return Response(
            image.data,
            media_type=image.content_type,
            headers={
                "Cache-Control": "no-store",
                "ETag": image.etag,
                "Content-Length": str(image.size),
            },
        )

    @app.get("/media/fallback/{name}")
    async def fallback_media(name: str):
        base = Path(settings.fallback_media_dir).resolve()
        candidate = (base / name).resolve()
        if (
            "/" in name
            or "\\" in name
            or candidate.parent != base
            or candidate.suffix.lower() not in IMAGE_EXTS
            or not candidate.is_file()
        ):
            return JSONResponse({"error": "not_found"}, status_code=404)
        return FileResponse(
            candidate,
            media_type=_mime_for(candidate.suffix.lower()),
            headers={"Cache-Control": "no-store"},
        )

    # -- Virtual WebDAV ----------------------------------------------------
    dav = WebDAV(service, settings)

    async def webdav_endpoint(request: Request, path: str = ""):
        method = request.method.upper()
        if method == "OPTIONS":
            return dav.options()
        if method == "PROPFIND":
            return dav.propfind(path, request.headers.get("depth", "1"))
        if method in ("GET", "HEAD"):
            try:
                width = int(request.query_params.get("w", "1920") or "1920")
            except ValueError:
                width = 1920
            return await dav.get(path, method=method, width=width)
        if method in WRITE_METHODS:
            return Response(
                "Read-only WebDAV endpoint",
                status_code=405,
                headers={"Allow": "OPTIONS, GET, HEAD, PROPFIND"},
                media_type="text/plain",
            )
        return Response("Method Not Allowed", status_code=405)

    app.add_api_route("/webdav", webdav_endpoint, methods=WEBDAV_METHODS, include_in_schema=False)
    app.add_api_route("/webdav/{path:path}", webdav_endpoint, methods=WEBDAV_METHODS, include_in_schema=False)

    return app


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _mime_for(suffix: str) -> str:
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
    }.get(suffix, "application/octet-stream")


def _simple_page(title: str, message: str) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
 body {{ margin:0; min-height:100vh; display:grid; place-items:center; background:#0b0d10; color:#e8eaed;
        font-family: ui-sans-serif, system-ui, -apple-system, sans-serif; }}
 main {{ max-width:22rem; padding:2rem 1.5rem; text-align:center; }}
 h1 {{ font-size:1.15rem; margin:0 0 .6rem; }} p {{ color:#9aa0a6; font-size:.9rem; line-height:1.55; }}
 a {{ color:#8ab4f8; text-decoration:none; }}
</style></head>
<body><main><h1>{title}</h1><p>{message}</p><p><a href="/">Back to the portal</a></p></main></body></html>"""


app = create_app()
