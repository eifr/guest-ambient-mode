"""Read-only virtual WebDAV exposing active guest photos.

Layout (one collection level so Aerial Views' recursive listing finds files):
    /webdav/                          -> collection (self)
    /webdav/<guest-slug>/             -> collection per sharing guest
    /webdav/<guest-slug>/<nn-name>.jpg -> image streamed via the RAM proxy

Aerial Views (WebDAV source) lists with PROPFIND Depth: 1, recurses into
collections, sorts by modified time and derives media type from the file URL
extension. We therefore emit standard DAV:multistatus XML, RFC1123 lastmodified
and .jpg/.png/.webp suffixes. All write methods return 405.
"""
from __future__ import annotations

import email.utils
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote
from xml.etree import ElementTree as ET

from starlette.responses import Response

from .config import Settings
from .proxy import MediaNotFound, MediaUpstreamError
from .service import GuestAmbientService
from .store import MediaItem

DAV_NS = "DAV:"
ET.register_namespace("D", DAV_NS)

_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
}
WRITE_METHODS = ("PUT", "DELETE", "MKCOL", "MOVE", "COPY", "PROPPATCH", "LOCK", "UNLOCK", "POST")


def _q(tag: str) -> str:
    return f"{{{DAV_NS}}}{tag}"


def _slug_base(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return base[:24] or "guest"


def guest_slug(session) -> str:
    return f"{_slug_base(session.display_name)}-{session.id[:6]}"


def photo_filename(index: int, item: MediaItem) -> str:
    raw = item.filename or "photo"
    raw = raw.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    stem, dot, ext = raw.rpartition(".")
    if not dot:
        stem, ext = raw, ""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:48] or "photo"
    ext = "." + ext.lower() if ext else ""
    if ext not in _IMAGE_EXTS:
        ext = _MIME_EXT.get((item.mime_type or "").lower(), ".jpg")
    return f"{index + 1:02d}-{stem}{ext}"


def _http_date(ts: float) -> str:
    return email.utils.formatdate(ts, usegmt=True)


def _iso_date(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _href(*segments: str, collection: bool = False) -> str:
    encoded = "/".join(quote(seg, safe="") for seg in segments if seg)
    href = "/webdav" + ("/" + encoded if encoded else "/")
    if collection and not href.endswith("/"):
        href += "/"
    return href


@dataclass
class Resolved:
    kind: str  # "root" | "guest" | "file"
    href: str
    display_name: str
    guest: Optional[object] = None
    item: Optional[MediaItem] = None
    filename: Optional[str] = None
    mtime: float = 0.0


class WebDAV:
    def __init__(self, service: GuestAmbientService, settings: Settings):
        self.service = service
        self.settings = settings

    # -- path resolution ---------------------------------------------------
    def _sessions(self):
        return self.service.store.sharing_sessions()

    def resolve(self, raw_path: str) -> Optional[Resolved]:
        segments = [s for s in raw_path.split("/") if s not in ("", ".")]
        if any(s == ".." for s in segments):
            return None
        if not segments:
            return Resolved(
                kind="root",
                href=_href(collection=True),
                display_name="webdav",
                mtime=time.time(),
            )
        slug = segments[0]
        for session in self._sessions():
            if guest_slug(session) != slug:
                continue
            if len(segments) == 1:
                return Resolved(
                    kind="guest",
                    href=_href(slug, collection=True),
                    display_name=session.display_name,
                    guest=session,
                    mtime=session.media_fetched_at or session.created_at,
                )
            if len(segments) == 2:
                wanted = segments[1]
                for idx, item in enumerate(session.media):
                    fname = photo_filename(idx, item)
                    if fname == wanted:
                        return Resolved(
                            kind="file",
                            href=_href(slug, fname, collection=False),
                            display_name=Path_stem(item.filename) or fname,
                            guest=session,
                            item=item,
                            filename=fname,
                            mtime=session.media_fetched_at or session.created_at,
                        )
            return None
        return None

    # -- PROPFIND ----------------------------------------------------------
    def _self_children(self, resolved: Resolved) -> list[Resolved]:
        if resolved.kind == "root":
            return [
                Resolved(
                    kind="guest",
                    href=_href(guest_slug(s), collection=True),
                    display_name=s.display_name,
                    guest=s,
                    mtime=s.media_fetched_at or s.created_at,
                )
                for s in self._sessions()
            ]
        if resolved.kind == "guest" and resolved.guest is not None:
            session = resolved.guest
            slug = guest_slug(session)
            out = []
            for idx, item in enumerate(session.media):
                fname = photo_filename(idx, item)
                out.append(
                    Resolved(
                        kind="file",
                        href=_href(slug, fname, collection=False),
                        display_name=Path_stem(item.filename) or fname,
                        guest=session,
                        item=item,
                        filename=fname,
                        mtime=session.media_fetched_at or session.created_at,
                    )
                )
            return out
        return []

    def _append_response(self, parent: ET.Element, res: Resolved) -> None:
        resp = ET.SubElement(parent, _q("response"))
        href = ET.SubElement(resp, _q("href"))
        href.text = res.href
        propstat = ET.SubElement(resp, _q("propstat"))
        prop = ET.SubElement(propstat, _q("prop"))
        displayname = ET.SubElement(prop, _q("displayname"))
        displayname.text = res.display_name
        resourcetype = ET.SubElement(prop, _q("resourcetype"))
        if res.kind in ("root", "guest"):
            ET.SubElement(resourcetype, _q("collection"))
            ET.SubElement(prop, _q("getlastmodified")).text = _http_date(res.mtime)
            ET.SubElement(prop, _q("creationdate")).text = _iso_date(res.mtime)
            ET.SubElement(prop, _q("getcontenttype")).text = "httpd/unix-directory"
            ET.SubElement(prop, _q("getetag")).text = f'"{res.kind}-{abs(hash(res.href)) % 10**10}"'
        else:
            ET.SubElement(prop, _q("getlastmodified")).text = _http_date(res.mtime)
            ET.SubElement(prop, _q("creationdate")).text = _iso_date(res.mtime)
            item = res.item
            assert item is not None
            ET.SubElement(prop, _q("getcontenttype")).text = item.mime_type or "image/jpeg"
            if item.size is not None:
                ET.SubElement(prop, _q("getcontentlength")).text = str(item.size)
            ET.SubElement(prop, _q("getetag")).text = f'"{item.id}"'
        status = ET.SubElement(propstat, _q("status"))
        status.text = "HTTP/1.1 200 OK"

    def propfind(self, raw_path: str, depth: str = "1") -> Response:
        resolved = self.resolve(raw_path)
        if resolved is None:
            return Response("Not Found", status_code=404, media_type="text/plain")
        depth = (depth or "1").strip().lower()
        if depth not in ("0", "1", "infinity"):
            depth = "1"

        multistatus = ET.Element(_q("multistatus"))
        self._append_response(multistatus, resolved)
        if depth != "0":
            children = self._self_children(resolved)
            for child in children:
                self._append_response(multistatus, child)
            if depth == "infinity":
                for child in children:
                    if child.kind == "guest":
                        for leaf in self._self_children(child):
                            self._append_response(multistatus, leaf)

        xml = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(multistatus, encoding="utf-8")
        return Response(xml, status_code=207, media_type="application/xml; charset=utf-8")

    # -- GET / HEAD --------------------------------------------------------
    async def get(self, raw_path: str, method: str = "GET", width: int = 1920) -> Response:
        resolved = self.resolve(raw_path)
        if resolved is None:
            return Response("Not Found", status_code=404, media_type="text/plain")
        if resolved.kind != "file" or resolved.item is None or resolved.guest is None:
            return Response(
                "Method Not Allowed", status_code=405,
                headers={"Allow": "OPTIONS, PROPFIND"},
                media_type="text/plain",
            )
        try:
            image = await self.service.proxy.fetch_image(
                resolved.guest.id, resolved.item.id, width=width
            )
        except MediaNotFound:
            return Response("Not Found", status_code=404, media_type="text/plain")
        except MediaUpstreamError as exc:
            return Response(f"Upstream error: {exc}", status_code=502, media_type="text/plain")
        headers = {
            "ETag": image.etag,
            "Last-Modified": _http_date(resolved.mtime),
            "Cache-Control": "no-store",
            "Accept-Ranges": "none",
        }
        if method == "HEAD":
            headers["Content-Length"] = str(image.size)
            return Response(b"", status_code=200, media_type=image.content_type, headers=headers)
        return Response(image.data, status_code=200, media_type=image.content_type, headers=headers)

    def options(self) -> Response:
        return Response(
            b"",
            status_code=200,
            headers={
                "DAV": "1",
                "MS-Author-Via": "DAV",
                "Allow": "OPTIONS, GET, HEAD, PROPFIND",
            },
        )


def Path_stem(filename: Optional[str]) -> str:
    if not filename:
        return ""
    name = filename.rsplit("/", 1)[-1]
    stem, dot, _ = name.rpartition(".")
    return stem if dot else name


def handle_webdav(service: GuestAmbientService, settings: Settings, method: str, path: str, headers) -> Response:
    dav = WebDAV(service, settings)
    if method == "OPTIONS":
        return dav.options()
    if method == "PROPFIND":
        depth = headers.get("depth", "1")
        return dav.propfind(path, depth)
    if method in ("GET", "HEAD"):
        return dav.get(path, method=method)  # type: ignore[arg-type]  # async handled by caller
    if method in WRITE_METHODS:
        return Response(
            "Read-only WebDAV endpoint",
            status_code=405,
            headers={"Allow": "OPTIONS, GET, HEAD, PROPFIND"},
            media_type="text/plain",
        )
    return Response("Method Not Allowed", status_code=405)
