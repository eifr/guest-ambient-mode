# Fallback media

Drop local `jpg`, `jpeg`, `png`, `webp`, `gif` or `bmp` images here. They play
as the ambient slideshow when no guest is sharing, with the "Share your photos"
QR card in the corner.

These are YOUR files on disk — guest photos are never written here. The server
scans the folder on each `/api/tv/bootstrap` request; keep it modest on a Pi 3B
(e.g. 10–30 curated images, downscaled to 1080p/1440p).

Inside Docker this folder is mounted read-only at `/data/fallback_media`.
