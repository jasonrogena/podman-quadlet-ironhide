#!/usr/bin/env python3
"""Minimal Torznab indexer backed by the chill.institute v4 API.

Prowlarr adds this as a "Generic Torznab" indexer. Torznab searches are turned
into chill.institute free-text queries (e.g. "Show Name S02E05") and the
results are returned as Torznab RSS.

Environment:
  CHILL_TOKEN     chill.institute user token (https://chill.institute/auth/chilly-token)
  CHILL_API_BASE  default https://api.chill.institute
  LISTEN_PORT     default 9117
  EMPTY_QUERY     query used for searches without one (Prowlarr's test, RSS sync), default 1080p
  EMPTY_MUSIC_QUERY  the same for music searches, default FLAC
"""

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape, quoteattr

API_BASE = os.environ.get("CHILL_API_BASE", "https://api.chill.institute").rstrip("/")
TOKEN = os.environ.get("CHILL_TOKEN", "")
PORT = int(os.environ.get("LISTEN_PORT", "9117"))
EMPTY_QUERY = os.environ.get("EMPTY_QUERY", "1080p")
EMPTY_MUSIC_QUERY = os.environ.get("EMPTY_MUSIC_QUERY", "FLAC")
TIMEOUT = 60
# chill's .torrent links: the adapter proxies these (see resolve_download).
DOWNLOAD_PREFIX = f"{API_BASE}/download/"

CAT_MOVIES, CAT_MOVIES_HD, CAT_MOVIES_UHD = 2000, 2040, 2045
CAT_TV, CAT_TV_HD, CAT_TV_UHD, CAT_TV_SPORT = 5000, 5040, 5045, 5060
CAT_AUDIO, CAT_AUDIO_MP3, CAT_AUDIO_LOSSLESS = 3000, 3010, 3040

# League/event names; sports releases rarely carry SxxEyy, so without this they'd look like films.
SPORT_RE = re.compile(
    r"\b(UFC|Bellator|PFL|ONE[ .]Championship|WWE|AEW|NFL|NBA|WNBA|NHL|MLB|MLS|NCAA[FB]?|Formula[ .]?[1E]|F1|"
    r"Grand[ .]Prix|MotoGP|NASCAR|IndyCar|WRC|Premier[ .]League|EPL|La[ .]Liga|Serie[ .]A|Bundesliga|Ligue[ .]1|"
    r"UEFA|Champions[ .]League|Europa[ .]League|FA[ .]Cup|World[ .]Cup|Super[ .]Bowl|Wimbledon|Roland[ .]Garros|"
    r"US[ .]Open|Australian[ .]Open|Six[ .]Nations|Rugby|Cricket|IPL|PGA|Masters[ .]Tournament|Ryder[ .]Cup|"
    r"Tour[ .]de[ .]France|Boxing|Wrestlemania|PPV)\b",
    re.I,
)
EPISODE_RE = re.compile(r"\bS\d{1,2}(E\d{1,3})?\b|\b\d{1,2}x\d{2}\b", re.I)
# Audio formats only count when nothing marks the release as video ("AAC5.1 x264" is a film).
AUDIO_RE = re.compile(
    r"\b(FLAC|ALAC|MP3|AAC|OGG|OPUS|WAV|APE|320\s?kbps|V0|24[- ]?bit|16[- ]?bit|Discography)\b", re.I
)
LOSSLESS_RE = re.compile(r"\b(FLAC|ALAC|WAV|APE|24[- ]?bit|16[- ]?bit)\b", re.I)
VIDEO_RE = re.compile(
    r"\b(x26[45]|h\.?26[45]|HEVC|AVC|XviD|DivX|\d{3,4}p|BluRay|BDRip|BRRip|WEB-?DL|WEBRip|HDTV|DVDRip|"
    r"HDRip|REMUX|MKV|MP4|AVI)\b",
    re.I,
)
BTIH_RE = re.compile(r"xt=urn:btih:([0-9a-z]+)", re.I)

log = logging.getLogger("chill-torznab")

CAPS = """<?xml version="1.0" encoding="UTF-8"?>
<caps>
  <server title="chill.institute"/>
  <limits max="100" default="100"/>
  <searching>
    <search available="yes" supportedParams="q"/>
    <tv-search available="yes" supportedParams="q,season,ep"/>
    <movie-search available="yes" supportedParams="q"/>
    <music-search available="yes" supportedParams="q,artist,album"/>
  </searching>
  <categories>
    <category id="2000" name="Movies">
      <subcat id="2040" name="Movies/HD"/>
      <subcat id="2045" name="Movies/UHD"/>
    </category>
    <category id="3000" name="Audio">
      <subcat id="3010" name="Audio/MP3"/>
      <subcat id="3040" name="Audio/Lossless"/>
    </category>
    <category id="5000" name="TV">
      <subcat id="5040" name="TV/HD"/>
      <subcat id="5045" name="TV/UHD"/>
      <subcat id="5060" name="TV/Sport"/>
    </category>
  </categories>
</caps>
"""


class ChillError(Exception):
    pass


def field(obj, camel, snake=None):
    """proto3 JSON may use camelCase or the original snake_case names."""
    if camel in obj:
        return obj[camel]
    return obj.get(snake or camel)


def chill_search(query):
    req = urllib.request.Request(
        f"{API_BASE}/v4/chill.v4.UserService/Search",
        data=json.dumps({"query": query}).encode(),
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as e:
        raise ChillError(f"chill.institute returned {e.code}: {e.read()[:300].decode(errors='replace')}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise ChillError(f"chill.institute unreachable: {e}")
    for stat in field(body, "indexerStats", "indexer_stats") or []:
        if stat.get("error"):
            log.warning("chill indexer %s: %s", stat.get("name"), stat["error"].splitlines()[0][:200])
    return body.get("results") or []


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fix_magnet(magnet):
    """chill redirects to magnets with a percent-encoded xt (urn%3Abtih%3A...), which Prowlarr rejects."""
    head, _, query = magnet.partition("?")
    parts = [
        "xt=" + urllib.parse.unquote(p[3:]) if p.lower().startswith("xt=") else p
        for p in query.split("&")
    ]
    return head + "?" + "&".join(parts)


def resolve_download(url):
    """Follow a chill download link. Returns ("magnet", uri) or ("torrent", bytes)."""
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url, timeout=TIMEOUT) as resp:
            return "torrent", resp.read()
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location", "")
        if e.code in (301, 302, 303, 307, 308) and location.lower().startswith("magnet:"):
            return "magnet", fix_magnet(location)
        raise ChillError(f"chill.institute download returned {e.code}")
    except (urllib.error.URLError, TimeoutError) as e:
        raise ChillError(f"chill.institute unreachable: {e}")


def build_query(params):
    q = (params.get("q") or "").strip()
    for key in ("artist", "album"):
        value = (params.get(key) or "").strip()
        if value and value.lower() not in q.lower():
            q += f" {value}"
    season, ep = params.get("season", "").strip(), params.get("ep", "").strip()
    if season.isdigit():
        q += f" S{int(season):02d}"
        if ep.isdigit():
            q += f"E{int(ep):02d}"
    elif season:
        # Daily shows: season=2024, ep=05/14
        q += f" {season} {ep.replace('/', ' ')}".rstrip()
    return q.strip()


def player_query(query):
    """"Vienna Open Alcaraz vs De Minaur" -> "Alcaraz De Minaur".

    Sportarr titles matches "<tournament> <player> vs <player>", but releases are
    often named after the players only, which chill's free-text search won't find
    with the tournament name in the query.
    """
    parts = re.split(r"\s+vs\.?\s+", query, maxsplit=1, flags=re.I)
    if len(parts) != 2 or not parts[0].split() or not parts[1].strip():
        return None
    return f"{parts[0].split()[-1]} {parts[1].strip()}"


def category(result, sport_search=False):
    if sport_search:
        # Sportarr matches releases to events itself and drops non-sports results.
        return CAT_TV, CAT_TV_SPORT
    info = field(result, "releaseInfo", "release_info") or {}
    title = result.get("title", "")
    res = (info.get("resolution") or "").lower()
    is_tv = info.get("season") is not None or bool(EPISODE_RE.search(title))
    if SPORT_RE.search(title):
        return CAT_TV, CAT_TV_SPORT
    if not is_tv and not res and AUDIO_RE.search(title) and not VIDEO_RE.search(title):
        return CAT_AUDIO, CAT_AUDIO_LOSSLESS if LOSSLESS_RE.search(title) else CAT_AUDIO_MP3
    if is_tv:
        return CAT_TV, CAT_TV_UHD if res == "2160p" else CAT_TV_HD if res in ("720p", "1080p") else None
    return CAT_MOVIES, CAT_MOVIES_UHD if res == "2160p" else CAT_MOVIES_HD if res in ("720p", "1080p") else None


def pub_date(value):
    try:
        dt = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        dt = datetime.now(timezone.utc)
    return format_datetime(dt, usegmt=True)


def as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def attr(name, value):
    return f'      <torznab:attr name="{name}" value={quoteattr(str(value))}/>\n'


def render_items(results, search_type, wanted_cats, base_url, sport_search=False):
    out = []
    for r in results:
        link = r.get("link") or ""
        if not link:
            continue
        cat, subcat = category(r, sport_search)
        # chill does free-text matching, so drop e.g. TV episodes from a movie search.
        expected = {"movie": CAT_MOVIES, "tvsearch": CAT_TV, "music": CAT_AUDIO}.get(search_type)
        if expected and cat != expected:
            continue
        cats = [c for c in (cat, subcat) if c]
        if wanted_cats and not any(c in wanted_cats or (c // 1000) * 1000 in wanted_cats for c in cats):
            continue
        if link.startswith(DOWNLOAD_PREFIX):
            dl = f"{base_url}/download?u={urllib.parse.quote(link, safe='')}"
        else:
            dl = link
        size = as_int(r.get("size"))
        seeders = as_int(r.get("seeders"))
        peers = as_int(r.get("peers"))
        item = "    <item>\n"
        item += f"      <title>{escape(r.get('title', ''))}</title>\n"
        item += f"      <guid isPermaLink=\"false\">{escape(str(r.get('id', '')) + '|' + link)}</guid>\n"
        item += f"      <link>{escape(dl)}</link>\n"
        item += f"      <pubDate>{pub_date(field(r, 'uploadedAt', 'uploaded_at'))}</pubDate>\n"
        item += f"      <size>{size}</size>\n"
        item += f"      <enclosure url={quoteattr(dl)} length=\"{size}\" type=\"application/x-bittorrent\"/>\n"
        for c in cats:
            item += attr("category", c)
        item += attr("size", size)
        item += attr("seeders", seeders)
        item += attr("peers", max(peers, seeders))
        if link.startswith("magnet:"):
            item += attr("magneturl", link)
            m = BTIH_RE.search(link)
            if m:
                item += attr("infohash", m.group(1).lower())
        imdb = field(r, "imdbId", "imdb_id")
        if imdb:
            item += attr("imdbid", imdb)
        item += "    </item>\n"
        out.append(item)
    return "".join(out)


def rss(items):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
        'xmlns:torznab="http://torznab.com/schemas/2015/feed">\n'
        "  <channel>\n    <title>chill.institute</title>\n"
        f"{items}  </channel>\n</rss>\n"
    )


def error_xml(code, description):
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<error code="{code}" description={quoteattr(description)}/>\n'


class Handler(BaseHTTPRequestHandler):
    server_version = "chill-torznab/1"

    def send(self, status, body, ctype="application/xml; charset=utf-8"):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        params = {k: v[-1] for k, v in urllib.parse.parse_qs(url.query).items()}
        if url.path == "/healthz":
            return self.send(200, "ok\n", "text/plain")
        if url.path == "/download":
            return self.download(params.get("u", ""))
        if url.path.rstrip("/") not in ("/api", "/api/v1/api"):
            return self.send(404, error_xml(202, "Not found"))

        t = params.get("t", "")
        if t == "caps":
            return self.send(200, CAPS)
        if t not in ("search", "tvsearch", "movie", "music"):
            return self.send(200, error_xml(202, f"Function not available: {t}"))

        # chill.institute has no "latest releases" feed; a broad query stands in for
        # RSS sync and keeps Prowlarr's indexer test (which needs results) passing.
        wanted = {int(c) for c in params.get("cat", "").split(",") if c.strip().isdigit()}
        music_only = t == "music" or (wanted and all(c // 1000 == 3 for c in wanted))
        query = build_query(params) or (EMPTY_MUSIC_QUERY if music_only else EMPTY_QUERY)
        # Only Sportarr asks for TV/Sport (5060); Sonarr's sync leaves it out.
        # Interactive searches send no categories at all, so try players there too.
        sport_search = CAT_TV_SPORT in wanted
        queries = [query]
        if (sport_search or not wanted) and (pq := player_query(query)):
            queries.append(pq)
        results, seen = [], set()
        try:
            for q in queries:
                for r in chill_search(q):
                    key = (r.get("id"), r.get("link"))
                    if key not in seen:
                        seen.add(key)
                        results.append(r)
        except ChillError as e:
            log.error("search %r failed: %s", queries, e)
            return self.send(200, error_xml(900, str(e)))
        base_url = f"http://{self.headers.get('Host', f'chill-torznab:{PORT}')}"
        items = render_items(results, t, wanted, base_url, sport_search)
        log.info("t=%s q=%r -> %d results, %d returned", t, queries, len(results), items.count("<item>"))
        return self.send(200, rss(items))

    def download(self, url):
        if not url.startswith(DOWNLOAD_PREFIX):
            return self.send(400, "only chill.institute download links are proxied\n", "text/plain")
        try:
            kind, value = resolve_download(url)
        except ChillError as e:
            log.error("download failed: %s", e)
            return self.send(502, f"{e}\n", "text/plain")
        if kind == "magnet":
            self.send_response(302)
            self.send_header("Location", value)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/x-bittorrent")
        self.send_header("Content-Length", str(len(value)))
        self.end_headers()
        self.wfile.write(value)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    if not TOKEN:
        log.warning("CHILL_TOKEN is not set; searches will fail")
    log.info("listening on :%d, upstream %s", PORT, API_BASE)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
