# Guest Ambient Mode

Self-hosted, privacy-first "guest ambient mode": when friends join your Wi-Fi
they scan a QR code on the living-room TV, pick a few photos (straight from
their phone's photo picker, or in Google's native Photos Picker UI), and those
photos slide across the TV screensaver while they hang out. The moment a guest leaves the network (or taps **Stop sharing**),
their session, tokens, photo links and cached bytes vanish from memory and the
TV drops their slides.

Designed for a **Raspberry Pi 3 Model B (1 GB RAM, ARMv8)** and **Android TV /
Google TV**, with no heavy headless browser and no permanent storage of guest
photos.

- **Guest landing page** (`/`) — mobile-first, local, no CDN dependencies
- **Phone photo picker upload** — guests can pick photos from their own camera
  roll with no Google sign-in at all (`<input type="file" multiple>` → raw
  upload to `/api/session/upload`); uploads stay in RAM only and are wiped on
  leave/disconnect just like Picker photos. Google Photos stays available as a
  secondary option; the portal works even without Google OAuth configured
- **Google Photos Picker API (optional)** — OAuth scope
  `https://www.googleapis.com/auth/photospicker.mediaitems.readonly` (never the
  deprecated `photoslibrary.readonly`); only needed when guests choose Google
  Photos instead of uploading from their phone
- **LAN presence daemon** — `ip neigh` + ping sweeps, 30 s interval,
  3-minute grace period for phone Wi-Fi sleep
- **TV ambient player** (`/tv`) — full-screen slideshow with crossfades, Ken
  Burns, optional "Shared by Alex" attribution, clock, idle QR card, burn-in
  pixel shifting, instant SSE additions/removals
- **Virtual read-only WebDAV** (`/webdav/`) — stream active guest photos straight
  into **Aerial Views** alongside its 4K aerial videos; no custom APK required
- **Optional DreamService wrapper** (`/tv-dreamservice`) — tiny Kotlin Android TV
  screensaver WebView if you want the `/tv` player as the native Daydream
- **Zero persistence** — sessions live in a thread-safe in-memory store; images
  stream Google → RAM (bounded LRU/TTL cache) → TV; nothing touches disk
- **100 automated tests** — unit, HTTP integration, and Gherkin BDD scenarios

---

## Architecture

```
                       guest's phone (on Wi-Fi)
                              │  scan QR → https://photos.home.arpa/…
                              ▼
   ┌────────────────────────────────────────────────────────────────────┐
   │  Raspberry Pi 3B  (Docker host-network, or systemd)                │
   │                                                                    │
   │  FastAPI app  (single uvicorn worker, RAM only)                    │
   │   ├─ /                 guest landing + onboarding (cookie token)   │
   │   ├─ /auth/google → /auth/callback                                 │
   │   │       └─ OAuth 2.0 + Photos Picker API (sessions / mediaItems) │
   │   ├─ /api/session/upload  phone photo picker → RAM (no disk)      │
   │   ├─ /api/session, /api/session/leave, /api/session/picker         │
   │   ├─ /api/events       SSE snapshots + guest_removed to TV         │
   │   ├─ /api/media/…      RAM image proxy / direct RAM bytes          │
   │   ├─ /tv               kiosk slideshow player                      │
   │   ├─ /webdav/…         virtual read-only WebDAV (PROPFIND/GET)     │
   │   ├─ /qr              SVG/PNG QR of GUEST_PORTAL_URL               │
   │   └─ PresenceMonitor   ip neigh + ping every 30 s, 180 s grace     │
   │                                                                    │
   │  in-memory: GuestStore (tokens, baseUrls, media) + ByteCache (≤24MB)│
   └──────────┬──────────────────────────────┬──────────────────────────┘
              │ big-screen /tv (browser or   │ WebDAV (read-only)
              │ optional DreamService app)    │
              ▼                               ▼
     Android TV / Google TV  ──  /tv kiosk  or  Aerial Views screensaver
```

**Ephemeral-by-design details**

- Guest tokens, OAuth access/refresh tokens, Picker session ids and photo
  `baseUrl`s exist only as Python objects in RAM.
- Photo bytes go Google → Python `bytes` → bounded `ByteCache`
  (`MEDIA_CACHE_MAX_BYTES`, default 24 MB; `MEDIA_CACHE_TTL_SECONDS`, default
  300 s) → TV. Direct phone uploads sit once in `MediaItem.data` (bounded per
  guest by `UPLOAD_MAX_GUEST_BYTES`, default 40 MB, and `UPLOAD_MAX_ITEMS`) and
  stream straight to the TV/WebDAV. There is no disk cache, no `tempfile`, no
  SQLite file.
- Google Picker `baseUrl`s expire after about 60 minutes. The server re-lists
  media items before that (`BASEURL_REFRESH_SECONDS=3000`, i.e. 50 min) and also
  reactively on upstream `403/404/410`; an upstream `401` triggers a refresh
  token grant and retry.
- On grace-period expiry or the **Stop sharing** button the server, in this
  order: pops the session from every index, scrubs its fields, clears every
  cached byte for that guest, publishes `guest_removed` + an empty snapshot to
  the TV SSE stream, and best-effort `DELETE`s the remote Picker session.
- Images are served with `Cache-Control: no-store`; the optional DreamService
  WebView additionally uses `LOAD_NO_CACHE`.

> **Honest caveat:** "RAM only" is only as strong as the host's swap config. On
> a Pi with a swap file, pages could in theory be swapped out; disable swap or
> use zram if you want a strict guarantee. Python cannot reliably zero immutable
> string buffers; the wipe is dropping every reference plus a best-effort
> scrub, not a cryptographic memory wipe.

---

## Repository layout

```
.
├── backend/
│   ├── app/
│   │   ├── main.py        FastAPI routes, OAuth callback, SSE, QR, media proxy routes
│   │   ├── service.py     onboarding → picker → sharing → revoke orchestration
│   │   ├── store.py       in-memory GuestStore/GuestSession + wipe logic
│   │   ├── presence.py    ARP/ping presence monitor + grace-period state machine
│   │   ├── proxy.py       Picker client + RAM ByteCache + token/baseUrl refresh
│   │   ├── picker.py      Google OAuth + Photos Picker API HTTP client
│   │   ├── webdav.py      read-only WebDAV (PROPFIND/GET/HEAD/OPTIONS)
│   │   ├── events.py      in-process pub/sub feeding TV SSE
│   │   └── config.py      env-driven Settings
│   ├── tests/
│   │   ├── features/      Gherkin specs (picker, presence wipe, WebDAV)
│   │   └── test_*.py      unit + ASGI integration + pytest-bdd suites
│   ├── requirements.txt
│   └── requirements-dev.txt
├── frontend/
│   ├── index.html         guest mobile landing page
│   ├── tv.html            full-screen TV ambient player
│   └── static/{css,js}/   guest + TV styling and logic (no external assets)
├── tv-dreamservice/       optional Kotlin Android TV DreamService wrapper
├── deploy/
│   ├── systemd/           guest-ambient.service
│   ├── scripts/           install-systemd.sh, setup-dnsmasq.sh
│   ├── dnsmasq/           guest-ambient.conf
│   └── caddy/             Caddyfile.example (HTTPS reverse proxy)
├── fallback_media/        drop curated local slides here (README only in git)
├── Dockerfile
├── docker-compose.yml
├── .env.example
└── README.md
```

---

## Google Cloud Console setup

You need one Google Cloud project with the **Photos Picker API** enabled.

1. **Create / select a project** at <https://console.cloud.google.com/>.
2. **Enable the Photos Picker API:** APIs & Services → Library → search
   "Photos Picker API" → **Enable**.
   (Do not enable the old Photos Library API for this app; its
   `photoslibrary.readonly` scope is deprecated and is not used here.)
3. **Configure the OAuth consent screen** (APIs & Services → OAuth consent
   screen):
   - User type: **External** (unless you use Google Workspace Internal).
   - App name, support email, developer email.
   - Scopes: add `https://www.googleapis.com/auth/photospicker.mediaitems.readonly`.
   - While the app is in **Testing**, only accounts listed under **Test users**
     can authorise it, and Google expires their refresh tokens after **7 days**
     (guests will need to sign in again after a week). For a household that is
     usually fine: add your own/frequent guests' Google accounts as test users
     and re-auth weekly. For arbitrary guests, publish the app (sensitive-scope
     verification may be required by Google).
4. **Create the OAuth client:** APIs & Services → Credentials → Create
   credentials → OAuth client ID → Application type **Web application**.
   - **Authorized redirect URI:** `https://YOUR_HOST/auth/callback`
     — exactly `${PUBLIC_BASE_URL}/auth/callback` (scheme, host, port and path
     must match character for character; no trailing slash surprises).
   - Changes can take from a few minutes up to a few hours to propagate; a
     `redirect_uri_mismatch` shortly after editing is normal.
5. Put the client id and secret into `.env`:
   ```dotenv
   GOOGLE_CLIENT_ID=....apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=GOCSPX-...
   PUBLIC_BASE_URL=https://photos.example.com
   ```
   `PUBLIC_BASE_URL` is also what `/qr` encodes and what the guest's phone
   opens.

### HTTPS for OAuth (important)

Google's redirect-URI rules (checked December 2026) say:

- Redirect URIs **must use `https://`** (only `localhost`/`127.0.0.1` are
  exempt).
- Hosts **cannot be raw IP addresses** (localhost exempt).
- Hostnames must be under a public suffix; wildcards/userinfo/fragments are
  rejected.

So `http://192.168.1.50:8000/auth/callback`,
`http://photos.home.arpa/auth/callback` (no publicly trusted cert is possible
for `home.arpa`) and plain-HTTP `nip.io`/`sslip.io` URLs **will not work** as
Google OAuth redirect URIs, even though those hostnames are handy for LAN
access. Pick one of these:

**Option A — your own domain + DNS-01 certificate + split-horizon DNS
(recommended, stays on LAN):**

1. Use a subdomain you control, e.g. `photos.example.com`. You do **not** need
   to publish its IP address publicly.
2. Issue a Let's Encrypt certificate via **DNS-01** (HTTP-01 cannot work for a
   private IP), e.g. Certbot with a DNS plugin:
   ```bash
   sudo certbot certonly --dns-cloudflare \
     --dns-cloudflare-credentials /etc/letsencrypt/cloudflare.ini \
     -d photos.example.com
   ```
   (Caddy's `caddy-dns` plugins or acme.sh work too.)
3. Map the name to the Pi inside the LAN with dnsmasq:
   ```conf
   address=/photos.example.com/192.168.1.50
   ```
   (See `deploy/dnsmasq/guest-ambient.conf` and
   `deploy/scripts/setup-dnsmasq.sh`. Make sure guests actually use this DNS —
   router DHCP DNS → Pi/Pi-hole, or router custom DNS entry.)
4. Terminate TLS on the Pi with Caddy using
   `deploy/caddy/Caddyfile.example` (reverse proxy to `127.0.0.1:8000`).
5. Set `PUBLIC_BASE_URL=https://photos.example.com` and add
   `https://photos.example.com/auth/callback` in Google Cloud Console.

**Option B — HTTPS tunnel for the OAuth callback only (Tailscale Funnel /
Cloudflare Tunnel / ngrok):**

Set `PUBLIC_BASE_URL` to the tunnel URL (e.g. `https://my-pi.tailnet.ts.net`)
and add `${PUBLIC_BASE_URL}/auth/callback` as the redirect URI. Also set
`GUEST_PORTAL_URL` to the Pi's LAN address (e.g. `http://192.168.8.243:8000`);
it defaults to `PUBLIC_BASE_URL` when omitted.

How split-origin mode works:

- The QR code and guest portal use `GUEST_PORTAL_URL` on the LAN, so the
  presence monitor sees each guest's real LAN IP/MAC and ARP/ping auto-purge
  keeps working. (Requests proxied through a tunnel all appear to come from the
  proxy, so serving the portal via the tunnel would break Wi-Fi-departure
  detection.)
- "Choose photos from Google Photos" still starts OAuth with
  `redirect_uri=${PUBLIC_BASE_URL}/auth/callback`. Google returns the phone to
  the HTTPS tunnel host; the backend exchanges the code, creates the Picker
  session, and redirects to `${GUEST_PORTAL_URL}/auth/return?code=<one-time
  code>` so the session cookie is issued on the LAN origin. The code is
  single-use and expires after 2 minutes; the long-lived session token never
  appears in a URL.
- While the two origins differ, the tunnel host deliberately returns `404` for
  everything except `/auth/callback` and `/healthz`. `/tv`, `/api/events`,
  `/api/tv/bootstrap`, `/api/media`, `/webdav`, `/` and `/api/session` remain
  reachable only on the LAN origin, so a public tunnel URL cannot be used to
  watch the TV feed or download shared photos.
- The tunnel must reach the Pi on port 8000 (for Tailscale Funnel:
  `tailscale funnel --bg 8000`; enabling Funnel requires HTTPS certificates +
  Funnel in the tailnet admin console). Guest phones need normal internet
  access for the Google sign-in hop; everything else stays on the LAN.

**Option C — local dev/test only:**

`PUBLIC_BASE_URL=http://localhost:8000` is accepted by Google. Use it on the Pi
itself, or `adb reverse tcp:8000 tcp:8000` on a USB-connected Android phone so
the phone's `localhost:8000` reaches the Pi.

**LAN-only friendly names (no OAuth):** `photos.home.arpa` / `welcome.home.arpa`
work great for `http://photos.home.arpa:8000` bookmarks, WebDAV and printed QR
codes when OAuth is handled via Option A's hostname. (The built-in QR always
encodes `PUBLIC_BASE_URL`; change it there if your OAuth hostname differs from
your LAN landing hostname.)

---

## Quick start (Raspberry Pi 3B)

Assumes Raspberry Pi OS (32-bit or 64-bit) and Docker + Compose plugin.

```bash
git clone <this-repo> ~/guest-ambient-mode
cd ~/guest-ambient-mode
cp .env.example .env
nano .env            # GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, PUBLIC_BASE_URL

# Optional fallback slideshow images (anything jpg/png/webp)
cp ~/wallpapers/*.jpg fallback_media/

docker compose up -d --build
docker compose logs -f guest-ambient
```

Open on the TV browser or TV screen:

- TV player: `http://<pi-ip>:8000/tv`
- Guest landing page: `http://<pi-ip>:8000/`
- QR code: `http://<pi-ip>:8000/qr` (SVG; `?format=png&scale=8` for PNG)
- Health: `http://<pi-ip>:8000/healthz`

The compose file uses `network_mode: host` (required so the container sees real
LAN client IPs and the host ARP table), `cap_add: [NET_RAW]` for ICMP probes,
`mem_limit: 256m`, and mounts `./fallback_media` read-only. The
`python:3.12-slim-bookworm` base is multi-arch: building natively on a 32-bit Pi
gives `linux/arm/v7`, on 64-bit gives `linux/arm64`. To cross-build from an x86
machine:

```bash
docker buildx build --platform linux/arm/v7,linux/arm64 -t guest-ambient-mode:multi .
```

### Without Docker (systemd fallback)

```bash
sudo ./deploy/scripts/install-systemd.sh
sudo nano /etc/guest-ambient/guest-ambient.env   # fill in Google creds / URL
sudo systemctl restart guest-ambient
systemctl status guest-ambient
```

The unit installs to `/opt/guest-ambient`, runs as the `guest-ambient` user
with `CAP_NET_RAW` only, `MemoryMax=250M`, and a strict read-only filesystem
(`ProtectSystem=strict`, `ProtectHome=true`) since the app never writes files.
Requires `python3-venv`, `iproute2`, `iputils-ping`, `rsync`.

---

## How guests use it

1. TV is idle → shows the QR card (corner over fallback slides, or centre hero).
2. Guest scans with the phone camera → opens `GUEST_PORTAL_URL` (the LAN
   landing page; defaults to `PUBLIC_BASE_URL`).
3. Optional name ("Your name on screen") → choose how to share:
   - **Choose photos from this phone** (default, no sign-in) — opens the
     phone's native photo picker; selected photos upload straight to the Pi
     and are served from RAM. JPEG, PNG, WebP, GIF and BMP are accepted; the
     server sniffs magic bytes and enforces the per-file / per-guest limits.
     iPhone HEIC is usually converted to JPEG by Safari's picker; if an upload
     is rejected, pick "Most Compatible" or a JPEG/PNG.
   - **Use Google Photos instead** — Google sign-in/consent (Photos Picker
     scope only) → returned to the portal, which offers **Open Google Photos
     picker** (opens Google's picker in a new tab) → pick photos → **Done** →
     return to the portal tab, which picks up the selection automatically.
4. The server adds the photos to the guest session in RAM and pushes an SSE
   `snapshot` to the TV; photos start playing with "Shared by Alex"
   attribution. Guests can add more from either source at any time.
5. Guest taps **Stop sharing and leave now**, or simply leaves the Wi-Fi:
   - manual stop = immediate wipe;
   - Wi-Fi departure = after `DISCONNECT_GRACE_SECONDS` (default 180 s) of
     not being visible in ARP/ping sweeps (30 s polls), the daemon purges the
     session, clears cached bytes, deletes the remote Picker session, and sends
     `guest_removed` + an empty snapshot to the TV, which cuts the slide
     immediately.

Multiple guests can share at once; each gets their own collection and
attribution. A guest returning to the portal within the grace period keeps
their slideshow. Each device gets an HttpOnly, SameSite=Lax session cookie;
onboarding from the same IP without the cookie replaces the old session.

---

## Android TV screensaver integration

### Path 1 (recommended): zero-code Aerial Views + WebDAV

[Aerial Views](https://github.com/theothernt/AerialViews) (v1.8.6+) has a
built-in WebDAV source and does **not** cache images locally, so guest photos
stream on demand from the Pi and disappear as soon as the guest is purged.

**Pi side** — WebDAV is already live (read-only) at:

```
http://<pi-ip>:8000/webdav/
```

Layout:

```
/webdav/                       (collection, lists sharing guests)
/webdav/alex-3f9a1c/           (collection per sharing guest, slug = name-id6)
/webdav/alex-3f9a1c/01-beach.jpg
/webdav/alex-3f9a1c/02-sunset.png
```

Only `OPTIONS`, `PROPFIND`, `GET`, `HEAD` are allowed (`PUT`, `DELETE`, `MKCOL`,
etc. return `405`). `PROPFIND` returns `207 Multi-Status` XML with `href`,
`displayname`, `resourcetype`, `getcontenttype`, `getlastmodified`, and
`getcontentlength` (once the photo has been streamed at least once; size is not
known before the first fetch). Files always carry an image extension because
Aerial Views infers media type from the URL. No auth is required — it is LAN-open
by design (read-only, ephemeral). If you want to protect it, put it behind a
reverse proxy with Basic auth, but note Aerial Views sends credentials from its
source settings.

**TV side (Aerial Views settings — labels vary slightly by version):**

1. Install Aerial Views from Google Play / the GitHub APK.
2. Settings → Sources → enable **WebDAV**; set:
   - Scheme: `http`
   - Hostname: `<pi-ip>:8000` (if there is a separate port field, split it)
   - Path / folder: `webdav`
   - Username / password: empty
   - Enable **photos** (and videos if you also store videos there; this
     endpoint only serves photos)
   - Enable **search subfolders** so the per-guest collections are traversed
   - Tap **Test connection** — you should see the media count summary.
3. In Playlists, enable WebDAV and disable the online photo/video sources you
   don't want. Keep your 4K aerial videos enabled — guest photos sit alongside
   them. Set a short playlist refresh interval if your version offers one, so
   newly joined guests are picked up quickly.
4. Set Aerial Views as the default screensaver over ADB (Android TV 12+ hides
   third-party screensavers in the UI). On your computer:

   ```bash
   adb connect <tv-ip>:5555
   adb shell settings put secure screensaver_components \
     com.neilturner.aerialviews/.ui.screensaver.DreamActivity

   # Verify (the command above prints nothing, this must echo the component)
   adb shell settings get secure screensaver_components

   # Optional: screensaver start delay in ms (6 min minimum on Android TV 12+)
   adb shell settings put system screen_off_timeout 600000
   ```

   - **Chromecast with Google TV (Android TV 14+):** port 5555 may be random;
     use Developer options → Wireless debugging → *Pair device with pairing
     code*, then `adb pair <ip>:<port>` and `adb connect <ip>:<port>`.
   - **Fire TV / Fire OS 7.6+:** also run
     ```bash
     adb shell settings put secure screensaver_default_component \
       com.neilturner.aerialviews/.ui.screensaver.DreamActivity
     adb shell settings put secure contextual_screen_off_timeout 300000
     adb shell settings put secure screensaver_enabled 1
     ```
     Fire OS 8.x: also `adb shell settings put secure amazon_ambient_enabled 0`
     then reboot.
   - **TCL Google TV:** allow auto-launch for Aerial Views in Safety Guard →
     Permission Shield → Auto Launch Permission, or
     `adb shell appops set com.neilturner.aerialviews AUTO_START allow`
     (`APP_AUTO_START` on Android TV 13 and lower).
   - Revert: delete/overwrite `screensaver_components` from Settings or ADB.

6. **How "instant" is removal here?** The WebDAV file 404s the moment the guest
   is purged, but Aerial Views builds a playlist and refreshes it on its own
   schedule, so it may keep trying dead entries in a cached list until the next
   refresh. If you need guaranteed instant drops with SSE and the built-in
   attribution/QR/host-clock UI, use the `/tv` player (Path 2 or a TV browser).

### Path 2: `/tv` ambient player (browser or minimal DreamService)

Without any extra app, point the TV's browser (or a kiosk browser app) at
`http://<pi-ip>:8000/tv`.

For a native Android Daydream screensaver, `tv-dreamservice/` contains a
dependency-free Kotlin wrapper (`WebView` with cache disabled + lifecycle
cleanup) around `/tv`:

```bash
cd tv-dreamservice
./gradlew -PtvUrl=http://192.168.1.50:8000/tv assembleDebug
adb connect <tv-ip>:5555
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell settings put secure screensaver_components \
  dev.guestambient.dream/.AmbientDreamService
```

It requires JDK 17 + Android SDK Platform 34 to build (an SDK is not bundled
here; no Gradle wrapper jar is committed — generate one with
`gradle wrapper --gradle-version 8.7` or open the folder in Android Studio).
See `tv-dreamservice/README.md` for details.

**TV player features (`/tv`):**

- Full-screen, hardware-accelerated crossfades (1.4 s) and subtle Ken Burns
  zoom, alternating direction each slide
- Guest attribution "Shared by Alex" with one blue status dot; local clock top
  right; status is text+dot, never colored pills
- SSE (`/api/events`) pushes snapshots on joins/changes; `guest_removed` cuts
  that guest's slide immediately (fast 0.3 s fade) and drops them from the queue
- Idle: plays `FALLBACK_MEDIA_DIR` images with a QR card in the corner; with no
  fallback images shows a centred QR hero ("Share your photos with the TV")
- Burn-in protection: whole stage pixel-shifts every 3 minutes, scrim and
  overlays fade when idle
- No external fonts, JS or CSS — everything is served from the Pi

---

## Captive portal / network trigger helper

See `deploy/dnsmasq/guest-ambient.conf` and
`deploy/scripts/setup-dnsmasq.sh`:

```bash
sudo ./deploy/scripts/setup-dnsmasq.sh 192.168.1.50 photos.home.arpa
```

This writes an `address=/photos.home.arpa/192.168.1.50` rule into
`/etc/dnsmasq.d/guest-ambient.conf`, validates it with `dnsmasq --test`, and
restarts dnsmasq/Pi-hole. Use it as a friendly entry point
(`http://photos.home.arpa:8000`) for QR codes/printed signs, or as the
split-horizon mapping for Option A's OAuth hostname.

**About true captive-portal interception:** Android/iOS automatically probe
HTTPS endpoints (`connectivitycheck.gstatic.com`, `captive.apple.com`) with
certificate pinning, so silently hijacking those to show a splash screen means
TLS interception with a CA installed on every guest phone — not practical and
bad for guest privacy. Practical triggers instead:

1. **QR on the TV when idle** (primary; one tap, `/qr` is printable too), and
2. **friendly DNS names** via Pi-hole/dnsmasq or your router's custom DNS
   (point the guest SSID's DNS at the Pi), and
3. if your router/AP supports a **captive portal splash URL**, point it at your
   HTTPS landing page (many consumer routers let you set a custom splash URL
   without TLS interception of OS probes).

Guest Wi-Fi notes: disable AP/client isolation so the Pi can ARP/ping guests;
give the Pi a static lease; if the Pi is wired and guests are on Wi-Fi on the
same subnet, ARP still works — across VLANs/subnets it will not without extra
config. Phone MAC randomization is harmless: sessions are keyed by the secret
portal token and learned IP/MAC, not by a fixed MAC.

---

## Configuration reference (`.env`)

| Variable | Default | Purpose |
|---|---|---|
| `GOOGLE_CLIENT_ID` | — | OAuth Web client id (only needed for the Google Photos option; direct phone uploads work without it) |
| `GOOGLE_CLIENT_SECRET` | — | OAuth Web client secret |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | OAuth origin (HTTPS required by Google); redirect URI is `${PUBLIC_BASE_URL}/auth/callback` |
| `GUEST_PORTAL_URL` | `PUBLIC_BASE_URL` | URL guests' phones open (LAN portal); encoded in `/qr`. Set to the Pi's LAN URL when using a tunnel for OAuth — the tunnel host then serves only `/auth/callback` + `/healthz` |
| `PRESENCE_POLL_INTERVAL` | `30` | Seconds between presence sweeps |
| `DISCONNECT_GRACE_SECONDS` | `180` | Absence time before a guest is purged |
| `PRESENCE_PROBE_TIMEOUT` | `1.0` | Per-IP ping timeout (s) |
| `FALLBACK_MEDIA_DIR` | `./fallback_media` | Local images shown when no guest shares |
| `BASEURL_REFRESH_SECONDS` | `3000` | Refresh Picker `baseUrl`s after 50 min (they expire ~60 min) |
| `MEDIA_CACHE_TTL_SECONDS` | `300` | RAM cache entry lifetime |
| `MEDIA_CACHE_MAX_BYTES` | `25165824` (24 MB) | Hard RAM cache cap; LRU eviction |
| `MAX_IMAGE_BYTES` | `8388608` (8 MB) | Reject larger upstream images |
| `UPLOAD_ENABLED` | `1` | Allow direct phone photo uploads (no Google account) |
| `UPLOAD_MAX_FILE_BYTES` | `8388608` (8 MB) | Max size of one uploaded photo |
| `UPLOAD_MAX_GUEST_BYTES` | `41943040` (40 MB) | Max total uploaded bytes in RAM per guest |
| `UPLOAD_MAX_ITEMS` | `60` | Max photos (Picker + uploads) per guest session |
| `PICKER_POLL_INTERVAL` | `3` | Min seconds between Picker session polls per guest |
| `ACCESS_TOKEN_REFRESH_MARGIN_SECONDS` | `120` | Refresh access token this early |
| `SLIDE_SECONDS` | `12` | Slide duration in the TV player |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Listen address |
| `ENABLE_BACKGROUND_TASKS` | `1` | Run presence + picker maintenance loops (disable in tests) |
| `TRUST_PROXY_HEADERS` | `0` | Honour `X-Forwarded-For` (only behind a local reverse proxy) |
| `FRONTEND_DIR` | repo `frontend/` | Static frontend location (set in Docker/systemd) |
| `LOG_LEVEL` | `info` | Uvicorn log level |

---

## HTTP API & endpoints

| Method & path | Description |
|---|---|
| `GET /` | Mobile-first guest landing page |
| `GET /tv` | TV ambient player |
| `GET /qr?format=svg\|png&scale=2..20` | QR code of `GUEST_PORTAL_URL` (falls back to `PUBLIC_BASE_URL`) |
| `GET /healthz` | `{status, version, sharing_guests}` |
| `POST /api/session` | Create/refresh guest session (cookie `gam_session` + JSON `token`); optional `{display_name}` |
| `GET /api/session` | Current guest state (`pending` → `awaiting_picker` / `waiting_selection` → `sharing` / `empty`), polling Picker when ready |
| `PATCH /api/session` | Update `display_name` (sanitised, max 32 chars) |
| `POST /api/session/picker` | Create a fresh Picker session (re-open / change photos); returns `auth_url` if re-auth needed |
| `POST /api/session/upload?filename=photo.jpg` | Raw image body (one photo per request; JPEG/PNG/WebP/GIF/BMP by magic bytes). Kept in RAM, appended to the session, TV notified. Limits: `UPLOAD_MAX_FILE_BYTES` (413), `UPLOAD_MAX_GUEST_BYTES` (413), `UPLOAD_MAX_ITEMS` (413), unsupported type (415), no session (404) |
| `POST /api/session/leave` | Stop sharing now: immediate wipe + TV notification + remote Picker delete (if any) |
| `GET /auth/google` | Redirect to Google OAuth (Picker scope, offline access, state = guest token) |
| `GET /auth/callback` | Code exchange, create Picker session, redirect to `${GUEST_PORTAL_URL}/auth/return?code=…` |
| `GET /auth/return` | Redeem the single-use return code, set the portal cookie, redirect to `/` |
| `GET /api/tv/bootstrap` | Snapshot for the TV: guests, fallback slides, config |
| `GET /api/events` | SSE stream: initial `snapshot`, updates, `guest_removed`; 15 s keepalives |
| `GET /api/media/{guest_id}/{item_id}?w=1920` | RAM-proxied photo (sizing 64–3840 px, auth to Google, token/baseUrl refresh + retries) |
| `GET /media/fallback/{name}` | Static fallback images (image extensions only, path-safe) |
| `PROPFIND/GET/HEAD/OPTIONS /webdav/...` | Read-only virtual WebDAV; other methods → 405 |

Guest authentication is the HttpOnly cookie (or `X-Guest-Token` header for
scripted clients); TV, media and WebDAV endpoints are open on the LAN by design
(they expose no tokens — only photo bytes while a guest is actively sharing).

---

## Privacy & security model

- **Two opt-in sources, minimal access.** Guests can upload individual photos
  straight from their phone's photo picker (no Google account involved), or
  use Google Photos Picker, which requests only
  `photospicker.mediaitems.readonly`; guests choose individual photos in
  Google's own UI and the server never receives library access.
- **In-memory only.** No database, no SQLite file, no downloaded guest photos,
  no thumbnail files. Sessions are `GuestSession` dataclasses in a dict; images
  are a capped LRU with TTL. `/tmp` is unused (PrivateTmp in systemd; RAM cache
  in Docker).
- **Guaranteed wipe path.** Removing a guest deletes it from id/token/IP
  indexes, wipes tokens/picker ids/baseUrls/media (including uploaded `bytes`
  references and their metadata), clears all `ByteCache` keys prefixed with
  that guest id, clears presence timers, emits SSE removal, and only then
  best-effort deletes the remote Picker session.
- **Minimal secrets at rest.** OAuth tokens are never logged, never sent to TVs
  (`public_dict` strips tokens, baseUrls, and Google URLs), and the Google
  client secret stays in `.env` (mode 600 in systemd install).
- **Browser/TV caches.** Server responses use `Cache-Control: no-store`; the
  DreamService wrapper disables the WebView cache. For app privacy, avoid
  pointing a full desktop browser with a persistent HTTP cache at `/tv`; the
  guest portal page shows cached thumbnails in phone browser memory only.
- **Network exposure.** The portal/WebDAV/TV are for your LAN. If you use a
  tunnel for OAuth (Option B), put access control on the tunnel. Do not port
  forward `:8000` to the internet. The WebDAV endpoint has no auth; anyone on
  the LAN can stream currently-shared photos while a guest is connected.
- **Input handling.** Display names are stripped of control chars, `<`, `>`,
  `&`, collapsed whitespace, capped at 32 chars and rendered with `textContent`
  only. WebDAV paths reject `..`, only image extensions are exposed, and
  fallback file serving confines names to `FALLBACK_MEDIA_DIR`.
- **Headers.** Pages send a strict CSP (`default-src 'self'`, no inline
  scripts/styles), `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer`; cookies are HttpOnly/SameSite=Lax and `Secure`
  whenever `PUBLIC_BASE_URL` is https.
- **Google testing-mode caveat.** Refresh tokens expire after 7 days for apps
  in *Testing*; publish the app if you want long-lived guest sessions without
  re-auth.

---

## Memory & performance on a Pi 3B

- Single uvicorn worker (no gunicorn prefork), pure-Python HTTP/1.1, no headless
  browser, no Pillow/ImageMagick. Guest images are resized by Google via the
  `=w1920` suffix — the Pi only copies bytes. Direct uploads are stored as-is
  in RAM within the per-guest budget (default 40 MB) and served without
  re-encoding.
- Measured during development (x86_64 host, idle + one session + background
  loops): **~63 MB RSS** running directly, **~39 MiB** in the Docker container.
  On a Pi 3B expect roughly 60–95 MB, leaving plenty of headroom under 1 GB;
  Compose caps the container at 256 MB and systemd uses `MemoryMax=250M`.
- RAM image cache capped at 24 MB (`MEDIA_CACHE_MAX_BYTES`), entries expire in
  5 minutes, images > 8 MB rejected. Presence pings only registered guest IPs
  (max 8 concurrent pings, 1 s timeout).
- Slideshow width defaults to 1920 px (TV `?w=1920`); WebDAV defaults to 1920 px
  and accepts `?w=`; phone thumbnails request `?w=160`.
- Pi tips: use a quality SD card or USB SSD (logs are tiny; `--no-access-log`
  avoids disk writes per request), disable swap or use zram, keep fallback
  images modest (10–30 at 1080p/1440p).

---

## Testing

```bash
cd backend
python3 -m venv ../.venv && ../.venv/bin/pip install -r requirements-dev.txt
../.venv/bin/python -m pytest          # 100 tests, all offline
```

- **Unit:** store wipe guarantees, sanitisation, RAM cache TTL/LRU/clear,
  picker URL/normalisation/pagination, env parsing, one-time return codes,
  split-origin settings, presence grace state machine (visible, absent < grace,
  absent ≥ grace, reappear reset, stale ARP, ping fallback, MAC learning, other
  LAN clients).
- **HTTP integration** (httpx ASGI client + fake Google OAuth/Picker/image host):
  landing/TV/QR pages, OAuth redirect + callback, picker polling and throttling,
  empty selection, restart picker, full media proxy flow (auth header, cache hit,
  TTL expiry, 403 → `baseUrl` re-list + retry, proactive refresh at threshold,
  401 → refresh-token grant + retry, 502 on upstream failure), TV bootstrap and
  SSE snapshot payload, manual leave wipe, disconnect-past-grace wipe (including
  cache bytes, scrub and remote Picker DELETE), guest returning within grace,
  fallback media serving, WebDAV PROPFIND/GET/HEAD/DEPTH/405/purge/encoding,
  split-origin tunnel handoff (callback → one-time code → LAN cookie, public
  host 404s, LAN portal/QR stay local), direct phone uploads (RAM-only media,
  WebDAV listing/GET, type/size/item/byte validation, no-Google-OAuth mode,
  uploads surviving a Google baseUrl refresh, manual-leave and presence-grace
  wipes).
- **BDD (Gherkin, `pytest-bdd`):** `tests/features/*.feature` —
  `picker_baseurl_refresh.feature`, `presence_purge.feature`,
  `webdav_aerial_views.feature`.
- The fake Google server simulates expiring `baseUrl`s (old version → 403),
  expiring access tokens (401), Picker session readiness and deletion, so the
  refresh paths are exercised end-to-end without network access.

---

## Troubleshooting

- **`redirect_uri_mismatch`** — the console URI must equal
  `${PUBLIC_BASE_URL}/auth/callback` exactly, including `https`, port and path.
  Wait a few minutes to hours after changing it; clear the browser cache for
  accounts.google.com if needed.
- **Google says the redirect URI is invalid / "must use HTTPS"** — you used
  an `http://` or raw-IP redirect. Follow "HTTPS for OAuth" above; note
  `photos.home.arpa` cannot obtain a publicly trusted certificate.
- **Picker opens but nothing appears on the TV** — open the portal page and
  check the status ("Waiting for you to finish picking" → tap Done in Google
  Photos, return to the tab); check `journalctl`/`docker compose logs` for
  Picker API errors; confirm all guests' Google accounts are test users while
  the app is in Testing.
- **401 from upstream / images stop after an hour** — access tokens last ~1 h,
  baseUrls ~60 min. The server refreshes both automatically; persistent 401/403
  means the refresh token was revoked (testing-mode 7-day expiry, or guest
  removed access at myaccount.google.com/permissions) — the guest simply picks
  photos again.
- **Guest is purged while still on the couch** — phone Wi-Fi sleep or AP
  isolation. Increase `DISCONNECT_GRACE_SECONDS` (e.g. 300); ensure the Pi and
  guests share L2 (host networking in Docker, no AP isolation); ICMP-blocked
  phones are still detected via ARP (neighbour states REACHABLE/DELAY/PROBE).
- **Guest never purged after leaving** — on bridge networking the Pi cannot see
  LAN clients (`network_mode: host` fixes it); on VLAN-separated networks ARP
  cannot see guests; check `ip neigh show` on the Pi while the phone is connected.
- **Docker container can't run ping** — keep `cap_add: [NET_RAW]` in Compose
  (or `AmbientCapabilities=CAP_NET_RAW` in systemd); ARP-only detection still
  works without it when the kernel neighbour table is fresh.
- **Aerial Views shows 0 files** — enable *search subfolders*; set host
  `pi-ip:8000` and path `webdav`; ensure at least one guest is currently sharing
  (empty when nobody shares); run
  `curl -X PROPFIND -H 'Depth: 1' http://<pi-ip>:8000/webdav/` to verify 207.
- **Aerial Views keeps showing a departed guest's photo for a while** — Aerial
  Views caches its playlist; the WebDAV URLs 404 immediately, but its list
  refreshes on its schedule. Use the `/tv` player/DreamService for instant cuts.
- **TV shows stale QR target** — `/qr` encodes `GUEST_PORTAL_URL` (or
  `PUBLIC_BASE_URL` if unset); change `.env` and restart.
- **Public tunnel URL returns 404 for `/` or `/tv`** — expected in split-origin
  mode only `/auth/callback` and `/healthz` are public. Guests open the LAN
  `GUEST_PORTAL_URL` (QR).
- **Guest phone can't open the portal after scanning** — the phone must be on
  the same Wi-Fi (the portal is intentionally LAN-only); only the Google
  sign-in hop uses the tunnel.
- **Pi runs hot / slow during slideshows** — lower fallback image sizes; the TV
  requests 1920 px; avoid 4K guest originals being resized server-side (Google
  does the resize for you via the sizing suffix).

---

## License

MIT — see `LICENSE`.
