# Playlist Scraper Backend

Turns a public playlist link into clean JSON: playlist details plus every track with its title, artists, album and duration. No platform API keys or user login are needed.

It powers playlist import in [SuvMusic](https://github.com/suvojeet-sengupta/SuvMusic).

**Live API:** `https://playlist.suvojeetsengupta.in/api/v1`

## Supported platforms

| Platform | Status |
|---|---|
| Spotify | ✅ Supported, including playlists longer than 100 tracks |
| Apple Music | 🚧 Planned (returns `501`) |
| YouTube Music | 🚧 Planned (returns `501`) |

Playlists must be public.

## Architecture

```
client ──► api-gateway (NestJS, :3010) ──► scraper-service (FastAPI, :3011) ──► platform
```

- **api-gateway** is the public entry point. It validates input, wraps responses in a common format and serves Swagger docs.
- **scraper-service** does the scraping, with one scraper per platform.

## API

All paths are relative to `/api/v1`. Interactive docs are served at `/docs`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/playlist/import?url=<playlist url>` | Import a playlist |
| `POST` | `/playlist/import` | Import a playlist; body: `{"url": "<playlist url>"}` |
| `GET` | `/playlist/platforms` | List platforms and whether each is supported |
| `GET` | `/health` | Gateway health |
| `GET` | `/health/scraper` | Gateway and scraper health |

### Example

```bash
curl "https://playlist.suvojeetsengupta.in/api/v1/playlist/import?url=https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
```

```json
{
  "success": true,
  "data": {
    "success": true,
    "platform": "spotify",
    "playlist": {
      "name": "Today’s Top Hits",
      "owner": "Spotify",
      "total_tracks": 50,
      "image_url": "https://i.scdn.co/image/...",
      "url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
    },
    "tracks": [
      {
        "title": "Babydoll",
        "artists": [{ "name": "Jamie Miller", "id": "2LkkwxA19J8C52wPQl5bG6" }],
        "album": { "name": "Babydoll" },
        "duration_ms": 178822,
        "duration_formatted": "2:58",
        "explicit": false,
        "external_url": "https://open.spotify.com/track/1o9mAOmNm3wT2NdyGV1Ard"
      }
    ],
    "scrape_duration_ms": 827
  },
  "metadata": { "timestamp": "2026-12-01T21:42:00.944Z", "version": "1.0.0" }
}
```

Some fields are trimmed above for brevity.

### Errors

Errors use the same envelope with `success: false`:

```json
{
  "success": false,
  "error": { "code": "HTTP_400", "message": "Unsupported playlist URL. ..." }
}
```

| Status | Meaning |
|---|---|
| `400` | Invalid or unsupported URL |
| `404` | Playlist not found or private |
| `501` | Platform recognised but not implemented yet |
| `503` | Scraper service unavailable |

## Running it

Requires Docker with Docker Compose.

```bash
git clone https://github.com/suvojeet-sengupta/playlist-scraper-backend.git
cd playlist-scraper-backend
cp api-gateway/.env.example api-gateway/.env
cp scraper-service/.env.example scraper-service/.env
docker compose up -d --build
```

The API is then available at `http://localhost:3015/api/v1`.

```bash
curl http://localhost:3015/api/v1/health/scraper
```

To expose it only on the local machine (for example behind a reverse proxy or Cloudflare Tunnel), add a `docker-compose.override.yml`:

```yaml
services:
  scraper-service:
    ports: !reset []
  api-gateway:
    ports: !override
      - "127.0.0.1:3015:3010"
```

## Configuration

**api-gateway** (`api-gateway/.env`)

| Variable | Default | Description |
|---|---|---|
| `PORT` | `3010` | Port inside the container |
| `SCRAPER_SERVICE_URL` | `http://localhost:3011` | Scraper address; Compose sets it to `http://scraper-service:3011` |
| `NODE_ENV` | `development` | Set to `production` by Compose |

**scraper-service** (`scraper-service/.env`)

| Variable | Default | Description |
|---|---|---|
| `HOST` | `0.0.0.0` | Bind address |
| `PORT` | `3011` | Port inside the container |
| `DEBUG` | `False` | Verbose logging |
| `CORS_ORIGINS` | `*` | Comma-separated allowed origins |
| `SPOTIFY_FETCH_PLAYLIST_HASH` | built in | Query hash used to page through Spotify playlists. Spotify changes it from time to time; if imports stop at 100 tracks, update this value. |

## Local development

```bash
# scraper-service
cd scraper-service
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 3011

# api-gateway, in another terminal
cd api-gateway
npm ci
npm run start:dev
```

## Notes

This service reads public data from Spotify's web player. It is not affiliated with or endorsed by Spotify, Apple or YouTube, and it may break when those sites change.
