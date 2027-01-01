"""reelix.ac adapter'ı (film + dizi, TMDB kimlikli, İngilizce site).

Site video barındırmıyor; "Server 1" gömülü oynatıcısı VidBolt kullanılır.

Zincir (canlı doğrulandı, 2026-12):
  GET reelix.ac/api/search?q=                  -> {titles: [{id, slug, title, type}]}
  GET reelix.ac/tv/<slug>                      -> data-season="N"
  GET reelix.ac/api/title/tv/<id>/seasons/<n>  -> {episodes: [{number, title}]}
  GET vidbolt.xyz/embed/... (Referer: reelix)  -> window.__vbTok
  GET vidbolt.xyz/api/resolve?... (x-vb-token) -> {stream: {sources: [...]}}
  GET api.thesubtitledb.org/v1/by-tmdb/...?lang=tr -> Türkçe altyazılar

4K (varsa) ayrı bir master'da durur → MergedStream.extra_video_urls.
"""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from hayalet.core.extractor import ExtractError
from hayalet.core.m3u8_parser import get_av_urls
from hayalet.core.merge import AudioSource, MergedStream
from hayalet.core.models import Episode, Series
from hayalet.core.network import BlockedError, Network, media_headers
from hayalet.core.resolver import ResolverError
from hayalet.core.session import SessionState
from hayalet.core.sites import register

_PLAYER = "https://vidbolt.xyz"
_SUBS = "https://api.thesubtitledb.org/v1/by-tmdb"
_TOKEN_RE = re.compile(r'__vbTok="([^"]+)"')
_SEASON_RE = re.compile(r'data-season="(\d+)"')
# İlk boş tercih = oynatıcının kendi seçimi; HLS vermezse sıradakiler.
_SERVERS = ("", "orion", "vega", "dracula")


def _duration(net: Network, url: str, referer: str) -> float:
    text = net.get(url, referer=referer, headers=media_headers(referer)).text
    variant = next((ln for ln in text.splitlines() if ln and not ln.startswith("#")), "")
    if "#EXT-X-STREAM-INF" in text and variant:
        text = net.get(urljoin(url, variant), referer=referer,
                       headers=media_headers(referer)).text
    return sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text))


def _pick_subtitle(items: list[dict], duration: float) -> str | None:
    """Süresi videoya en yakın altyazı (yapay zekâ / işitme engelli olanlar sona)."""
    if not items:
        return None
    best = min(items, key=lambda s: (
        bool(s.get("ai_transcribed") or s.get("ai")),
        abs((s.get("duration_s") or 0) - duration) // 30 if duration else 0,
        bool(s.get("hearing_impaired"))))
    return best["download_url"] + "?format=vtt"


class ReelixAdapter:
    name = "reelix"
    known_domain = "https://reelix.ac"

    def resolve_domain(self, net: Network, session: SessionState,
                       override: str | None = None, use_cache: bool = True) -> str:
        domain = (override or self.known_domain).rstrip("/")
        try:
            r = net.get(domain, referer=domain)
        except BlockedError as e:
            raise ResolverError(f"{domain}'e ulaşılamadı: {e}")
        if r.status_code != 200:
            raise ResolverError(f"{domain} yanıt vermiyor (HTTP {r.status_code}).")
        session.base_url = domain
        session.referer = domain
        return domain

    def _json(self, net: Network, url: str, referer: str, headers: dict | None = None):
        r = net.get(url, referer=referer, headers=headers)
        try:
            return r.json()
        except ValueError as e:
            raise ExtractError(f"reelix: {url} JSON dönmedi (HTTP {r.status_code}): {e}")

    def search(self, net: Network, session: SessionState, query: str) -> list[Series]:
        base = session.base_url
        r = net.get(base + "/api/search", referer=base + "/", params={"q": query})
        out = []
        for t in r.json().get("titles") or []:
            kind = t.get("type")
            if kind not in ("movie", "tv") or not t.get("id") or not t.get("title"):
                continue
            rating = t.get("rating")
            out.append(Series(
                name=t["title"], slug=f"{kind}/{t['id']}/{t.get('slug') or ''}",
                type="Film" if kind == "movie" else "Dizi", site=self.name,
                year=str(t.get("year") or ""), rating=f"{rating:.1f}" if rating else "",
                poster_url=t.get("poster") or "", backdrop_url=t.get("backdrop") or "",
                description=t.get("overview") or ""))
        return out

    def suggest(self, net: Network, session: SessionState, query: str) -> list[Series]:
        return self.search(net, session, query)

    def get_episodes(self, net: Network, session: SessionState, series: Series) -> list[Episode]:
        base = session.base_url
        kind, tmdb_id, slug = series.slug.split("/", 2)
        if kind == "movie":
            return [Episode(season=1, number=1, url=f"movie/{tmdb_id}", title=series.name)]
        page = net.get(f"{base}/tv/{slug}", referer=base + "/").text
        episodes = []
        for season in sorted({int(s) for s in _SEASON_RE.findall(page)}):
            if season < 1:
                continue
            data = self._json(net, f"{base}/api/title/tv/{tmdb_id}/seasons/{season}", base + "/")
            episodes += [Episode(season=season, number=e["number"],
                                 url=f"tv/{tmdb_id}/{season}/{e['number']}",
                                 title=e.get("title") or "")
                         for e in data.get("episodes") or []]
        return episodes

    def _resolve(self, net: Network, session: SessionState, path: str) -> list[dict]:
        """VidBolt'tan HLS kaynak listesi."""
        kind, tmdb_id, *rest = path.split("/")
        embed = f"{_PLAYER}/embed/{path}"
        page = net.get(embed, referer=session.base_url + "/",
                       headers={"Sec-Fetch-Dest": "iframe"}).text
        token = _TOKEN_RE.search(page)
        if not token:
            raise ExtractError("reelix: oynatıcı jetonu bulunamadı.")
        query = f"type={kind}&id={tmdb_id}"
        if rest:
            query += f"&season={rest[0]}&episode={rest[1]}"
        headers = {"x-vb-token": token.group(1), "Accept": "*/*",
                   "Sec-Fetch-Dest": "empty", "Sec-Fetch-Mode": "cors",
                   "Sec-Fetch-Site": "same-origin"}
        for server in _SERVERS:
            url = f"{_PLAYER}/api/resolve?{query}"
            if server:
                url += f"&prefer={server}"
            try:
                stream = self._json(net, url, embed, headers).get("stream") or {}
            except (ExtractError, BlockedError):
                continue
            sources = [s for s in stream.get("sources") or []
                       if s.get("kind") == "hls" and s.get("url")]
            if sources:
                return sources
        raise ExtractError("reelix: çalışan HLS kaynağı yok.")

    def build_stream(self, net: Network, session: SessionState,
                     episode: Episode, series: Series) -> MergedStream:
        sources = self._resolve(net, session, episode.url)
        referer = _PLAYER + "/"
        main = next((s for s in sources if s.get("quality") != "4K"), sources[0])
        url = main["url"]
        # Altyazı listesi ayrı serviste ve yavaş (ölçüldü 3 sn): ses kanalları
        # okunurken yanda istenir.
        kind, tmdb_id, *rest = episode.url.split("/")
        where = f"movie/{tmdb_id}" if kind == "movie" else \
            f"tv/{tmdb_id}/season/{rest[0]}/episode/{rest[1]}"
        ex = ThreadPoolExecutor(max_workers=1)
        subs = ex.submit(self._json, Network(session) if isinstance(net, Network) else net,
                         f"{_SUBS}/{where}?lang=tr&limit=100", referer)
        ex.shutdown(wait=False)
        _, tracks = get_av_urls(net, session, url, referer, "best")
        # Türkçe varsa o, yoksa İngilizce ilk sırada (kaynak alfabetik diziyor).
        tracks.sort(key=lambda t: (not t.is_turkish, not t.lang.startswith("en")))
        audios = [AudioSource(url=t.url, referer=referer, lang=t.lang or "und",
                              name=t.name or "Ses", is_turkish=t.is_turkish,
                              is_default=i == 0)
                  for i, t in enumerate(tracks)]
        extra = tuple(s["url"] for s in sources
                      if s.get("quality") == "4K" and s["url"] != url)

        subtitle = None
        try:     # altyazı ayrı bir serviste; o ölürse video yine oynasın
            items = (subs.result().get("subtitles") or {}).get("items") or []
            if items:       # süre yalnız seçecek birden çok altyazı varsa gerekli
                subtitle = _pick_subtitle(
                    items, _duration(net, url, referer) if len(items) > 1 else 0)
        except Exception:
            pass
        return MergedStream(video_master_url=url, video_referer=referer, audios=audios,
                            subtitle_url=subtitle, subtitle_referer=referer,
                            extra_video_urls=extra)


register(ReelixAdapter())
