"""Spotify playlist scraper (Unofficial Web Scraping).

No official API keys are needed. The flow is:

1. Load the public embed page (``open.spotify.com/embed/playlist/{id}``) and
   read its ``__NEXT_DATA__`` payload. It contains the first 100 tracks and an
   anonymous access token.
2. Use that token against the web player's internal GraphQL endpoint
   (``api-partner.spotify.com/pathfinder``, operation ``fetchPlaylist``) to
   page through *every* track of the playlist.

If step 2 fails (e.g. Spotify rotated the persisted-query hash), the scraper
falls back to the 100 tracks from the embed payload.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone

import httpx

from app.config import get_settings
from app.models.base import (
    Album,
    Artist,
    PlaylistInfo,
    PlaylistResponse,
    Track,
)
from app.scrapers.base import BaseScraper
from app.utils.sanitizer import Sanitizer

logger = logging.getLogger(__name__)

_SPOTIFY_PLAYLIST_RE = re.compile(
    r"open\.spotify\.com/playlist/([A-Za-z0-9]+)"
)
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
)
_PATHFINDER_URL = "https://api-partner.spotify.com/pathfinder/v2/query"
_PAGE_SIZE = 1000
_MAX_TRACKS = 20_000  # Safety cap against runaway pagination.


class SpotifyScraper(BaseScraper):
    """Unofficial scraper for Spotify public playlists."""

    platform_name = "spotify"

    def __init__(self) -> None:
        self._fetch_playlist_hash = get_settings().spotify_fetch_playlist_hash

    # ── Interface ─────────────────────────────────────────────────────

    @classmethod
    def can_handle(cls, url: str) -> bool:
        return "open.spotify.com/playlist/" in url

    def extract_playlist_id(self, url: str) -> str:
        m = _SPOTIFY_PLAYLIST_RE.search(url)
        if not m:
            raise ValueError(f"Cannot extract Spotify playlist ID from: {url}")
        return m.group(1)

    async def scrape_playlist(self, playlist_id: str) -> PlaylistResponse:
        """Fetch full playlist data by scraping Spotify public pages."""
        start = time.perf_counter()
        logger.info("Scraping Spotify playlist %s", playlist_id)

        async with httpx.AsyncClient(
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            timeout=30.0,
        ) as client:
            embed_state = await self._fetch_embed_state(client, playlist_id)
            entity = embed_state.get("data", {}).get("entity", {})
            if not entity:
                raise ValueError(f"Playlist data missing in payload for ID: {playlist_id}")

            # The embed payload is the only place with audio preview URLs.
            previews = {
                item.get("uri"): (item.get("audioPreview") or {}).get("url")
                for item in entity.get("trackList", [])
            }

            token = (
                embed_state.get("settings", {}).get("session", {}).get("accessToken")
            )
            full = None
            if token:
                try:
                    full = await self._fetch_full_playlist(client, token, playlist_id)
                except Exception:
                    logger.warning(
                        "Pathfinder pagination failed for %s; falling back to "
                        "embed payload (max %d tracks). If this persists, update "
                        "SPOTIFY_FETCH_PLAYLIST_HASH.",
                        playlist_id,
                        len(entity.get("trackList", [])),
                        exc_info=True,
                    )
            else:
                logger.warning("No access token in embed payload for %s", playlist_id)

        if full is not None:
            raw_playlist, raw_items = full
            source = "pathfinder"
            playlist_info = self._build_playlist_info_full(
                raw_playlist, playlist_id, len(raw_items)
            )
            tracks = self._build_tracks(
                raw_items, lambda item, pos: self._build_track_full(item, pos, previews)
            )
        else:
            source = "embed"
            playlist_info = self._build_playlist_info(entity, playlist_id)
            tracks = self._build_tracks(entity.get("trackList", []), self._build_track)

        elapsed_ms = int((time.perf_counter() - start) * 1000)
        logger.info(
            "Scraped %d tracks from '%s' in %d ms (%s)",
            len(tracks),
            playlist_info.name,
            elapsed_ms,
            source,
        )

        return PlaylistResponse(
            success=True,
            platform=self.platform_name,
            playlist=playlist_info,
            tracks=tracks,
            scraped_at=datetime.now(timezone.utc).isoformat(),
            scrape_duration_ms=elapsed_ms,
        )

    # ── Fetching ──────────────────────────────────────────────────────

    @staticmethod
    async def _fetch_embed_state(client: httpx.AsyncClient, playlist_id: str) -> dict:
        response = await client.get(f"https://open.spotify.com/embed/playlist/{playlist_id}")
        if response.status_code == 404:
            raise ValueError(f"Spotify playlist '{playlist_id}' not found.")
        if response.status_code != 200:
            raise RuntimeError(f"Spotify returned status {response.status_code}")

        match = _NEXT_DATA_RE.search(response.text)
        if not match:
            raise RuntimeError("Failed to extract Spotify payload. The page structure might have changed.")

        try:
            payload = json.loads(match.group(1))
        except Exception as e:
            raise RuntimeError(f"Failed to decode Spotify payload: {e}")

        return payload.get("props", {}).get("pageProps", {}).get("state", {})

    async def _fetch_full_playlist(
        self, client: httpx.AsyncClient, token: str, playlist_id: str
    ) -> tuple[dict, list[dict]]:
        """Page through the playlist via the web player's GraphQL endpoint.

        Returns the raw playlist object and the list of all raw items.
        """
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        raw_playlist: dict = {}
        items: list[dict] = []
        total: int | None = None

        while total is None or len(items) < min(total, _MAX_TRACKS):
            body = {
                "operationName": "fetchPlaylist",
                "variables": {
                    "uri": f"spotify:playlist:{playlist_id}",
                    "offset": len(items),
                    "limit": _PAGE_SIZE,
                    "enableWatchFeedEntrypoint": False,
                },
                "extensions": {
                    "persistedQuery": {
                        "version": 1,
                        "sha256Hash": self._fetch_playlist_hash,
                    }
                },
            }
            response = await client.post(_PATHFINDER_URL, headers=headers, json=body)
            response.raise_for_status()
            data = response.json()
            if data.get("errors"):
                raise RuntimeError(f"Pathfinder error: {data['errors'][0].get('message')}")

            raw_playlist = data["data"]["playlistV2"]
            if raw_playlist.get("__typename") != "Playlist":
                raise RuntimeError(f"Unexpected playlist type: {raw_playlist.get('__typename')}")

            content = raw_playlist.get("content", {})
            page = content.get("items", [])
            total = content.get("totalCount", 0)
            if not page:
                break
            items.extend(page)

        return raw_playlist, items

    # ── Builders: shared ──────────────────────────────────────────────

    @staticmethod
    def _build_tracks(raw_items: list[dict], build) -> list[Track]:
        tracks: list[Track] = []
        for raw in raw_items:
            try:
                track = build(raw, len(tracks) + 1)
            except Exception:
                logger.warning("Skipping malformed track in payload", exc_info=True)
                continue
            if track is not None:
                tracks.append(track)
        return tracks

    @staticmethod
    def _id_from_uri(uri: str | None) -> str | None:
        return uri.split(":")[-1] if uri else None

    # ── Builders: pathfinder payload ──────────────────────────────────

    @staticmethod
    def _build_playlist_info_full(raw: dict, playlist_id: str, total: int) -> PlaylistInfo:
        images = raw.get("images", {}).get("items", [])
        sources = images[0].get("sources", []) if images else []
        owner = raw.get("ownerV2", {}).get("data", {}).get("name")

        return PlaylistInfo(
            name=Sanitizer.clean_text(raw.get("name", "")) or "Untitled",
            description=Sanitizer.clean_text(raw.get("description")),
            owner=Sanitizer.clean_text(owner),
            platform="spotify",
            platform_id=playlist_id,
            url=f"https://open.spotify.com/playlist/{playlist_id}",
            image_url=sources[0].get("url") if sources else None,
            total_tracks=total,
            followers=raw.get("followers"),
        )

    @classmethod
    def _build_track_full(
        cls, raw: dict, position: int, previews: dict[str, str | None]
    ) -> Track | None:
        data = raw.get("itemV2", {}).get("data", {})
        if data.get("__typename") != "Track":
            # Podcast episodes, local files, unavailable items.
            return None

        artists = [
            Artist(
                name=Sanitizer.clean_text(a.get("profile", {}).get("name", "")) or "Unknown",
                id=cls._id_from_uri(a.get("uri")),
                url=f"https://open.spotify.com/artist/{cls._id_from_uri(a.get('uri'))}"
                if a.get("uri")
                else None,
            )
            for a in data.get("artists", {}).get("items", [])
        ]

        album = None
        raw_album = data.get("albumOfTrack")
        if raw_album:
            album_id = cls._id_from_uri(raw_album.get("uri"))
            covers = sorted(
                raw_album.get("coverArt", {}).get("sources", []),
                key=lambda s: s.get("width") or 0,
                reverse=True,
            )
            album = Album(
                name=Sanitizer.clean_text(raw_album.get("name", "")) or "Untitled",
                id=album_id,
                url=f"https://open.spotify.com/album/{album_id}" if album_id else None,
                image_url=covers[0].get("url") if covers else None,
            )

        uri = data.get("uri")
        track_id = cls._id_from_uri(uri) or ""
        duration_ms = data.get("trackDuration", {}).get("totalMilliseconds", 0)

        return Track(
            title=Sanitizer.clean_text(data.get("name", "")) or "Untitled",
            artists=artists,
            album=album,
            duration_ms=duration_ms,
            duration_formatted=Sanitizer.format_duration(duration_ms),
            isrc=None,
            track_number=position,
            explicit=data.get("contentRating", {}).get("label") == "EXPLICIT",
            preview_url=previews.get(uri),
            external_url=f"https://open.spotify.com/track/{track_id}" if track_id else None,
            platform_id=track_id,
            platform="spotify",
        )

    # ── Builders: embed payload (fallback, max 100 tracks) ────────────

    @staticmethod
    def _build_playlist_info(raw: dict, playlist_id: str) -> PlaylistInfo:
        images = raw.get("coverArt", {}).get("sources", [])
        image_url = images[0].get("url") if images else None

        return PlaylistInfo(
            name=Sanitizer.clean_text(raw.get("title", "")) or "Untitled",
            description=Sanitizer.clean_text(raw.get("subtitle")),
            owner="Spotify" if "Spotify" in str(raw.get("subtitle", "")) else None,
            platform="spotify",
            platform_id=playlist_id,
            url=f"https://open.spotify.com/playlist/{playlist_id}",
            image_url=image_url,
            total_tracks=len(raw.get("trackList", [])),
            followers=None,
        )

    @staticmethod
    def _build_track(raw: dict, track_number: int) -> Track:
        # Artists
        artists: list[Artist] = []
        subtitle = raw.get("subtitle", "")
        if subtitle:
            artist_names = [a.strip() for a in re.split(r',| ', subtitle) if a.strip()]
            for name in artist_names:
                artists.append(
                    Artist(
                        name=Sanitizer.clean_text(name),
                        id=None,
                        url=None,
                        image_url=None,
                    )
                )

        duration_ms = raw.get("duration", 0)

        uri = raw.get("uri", "")
        track_id = uri.split(":")[-1] if uri else ""

        return Track(
            title=Sanitizer.clean_text(raw.get("title", "")) or "Untitled",
            artists=artists,
            album=None,
            duration_ms=duration_ms,
            duration_formatted=Sanitizer.format_duration(duration_ms),
            isrc=None,
            track_number=track_number,
            explicit=raw.get("isExplicit", False),
            preview_url=raw.get("audioPreview", {}).get("url") if raw.get("audioPreview") else None,
            external_url=f"https://open.spotify.com/track/{track_id}" if track_id else None,
            platform_id=track_id,
            platform="spotify",
        )
