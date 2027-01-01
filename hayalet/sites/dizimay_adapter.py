"""dizimay.pro site adapter'ı (Kore/Çin/Asya/BL dizileri, WordPress).

Basit WordPress kazıması: arama `/?s=`, dizi sayfası `/dizi/<slug>/`, bölüm
`/bolum/<slug>-N-bolum/`. Oynatıcı ok.ru embed'i → ortak `_okru` çözücüsü.
Asya dizilerinde altyazı videoya gömülü gelir; ayrı altyazı kanalı yok.

Zincir (canlı doğrulandı, 2026-11):
  GET /?s=<q>                    -> /dizi/<slug>/ linkli sonuç kartları
  GET /dizi/<slug>/             -> /bolum/<slug>-N-bolum/ bölüm linkleri
  GET /bolum/<slug>-N-bolum/    -> #pframe data-src=[{u,t}]: ok.ru ya da videoseyred
"""
from __future__ import annotations

import html
import json
import re
from urllib.parse import quote_plus

from hayalet.core import remote
from hayalet.core.extractor import ExtractError
from hayalet.core.m3u8_parser import get_av_urls
from hayalet.core.merge import AudioSource, MergedStream
from hayalet.core.models import Episode, Series
from hayalet.core.network import BlockedError, Network
from hayalet.core.resolver import ResolverError
from hayalet.core.session import SessionState
from hayalet.core.sites import register
from hayalet.sites import _okru

_CARD_RE = re.compile(r'<a[^>]+href="(https?://[^"]*/dizi/[^"]+)"[^>]*>(.*?)</a>', re.S)
_BOLUM_RE = re.compile(r'href="(https?://[^"]*/bolum/[^"]+)"')
_EPNUM_RE = re.compile(r'-(\d+)-?bolum')
_SEASON_RE = re.compile(r'-(\d+)-?sezon-')      # arcane-1sezon-…, arcane-2-sezon-…
# Kartın tamamını almak ada rozet/puan/tür de karıştırıyordu; ad yalnız <h3>'te.
_TITLE_RE = re.compile(r'<h3[^>]*>(.*?)</h3>', re.S)
_SCORE_RE = re.compile(r'<span class="sc">\s*([\d.,]+)\s*</span>')
_YEAR_RE = re.compile(r'<small>[^<]*\b((?:19|20)\d\d)\b[^<]*</small>')
_POSTER_RE = re.compile(r'<img[^>]+\ssrc="([^"]+)"')
# Oynatıcı listesi: data-src="[{&quot;u&quot;:&quot;https:\/\/ok.ru\/videoembed\/…"
_PLAYERS_RE = re.compile(r'id="pframe"[^>]*?\sdata-src="([^"]+)"', re.S)
_IFRAME_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']+)["\']', re.I)   # eski tema
_SEYRED_RE = re.compile(r'//videoseyred\.in/embed/(\d+)')


def _clean(fragment: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", fragment))).strip()


def _videoseyred(net: Network, video_id: str) -> tuple[str, str, str | None]:
    """videoseyred embed'i -> (m3u8, referer, Türkçe altyazı)."""
    referer = f"https://videoseyred.in/embed/{video_id}"
    item = net.get(f"https://videoseyred.in/playlist/{video_id}.json",
                   referer=referer).json()[0]
    master = item["sources"][0]["file"]
    sub = next((t.get("file") for t in item.get("tracks") or []
                if t.get("kind") == "captions" and t.get("language") == "tur"), None)
    return master, referer, sub


class DizimayAdapter:
    name = "dizimay"
    known_domain = "https://dizimay.pro"

    def resolve_domain(self, net: Network, session: SessionState,
                       override: str | None = None, use_cache: bool = True) -> str:
        domain = (override or remote.get(self.name + ".known_domain",
                                         self.known_domain)).rstrip("/")
        try:
            r = net.get(domain, referer=domain)
        except BlockedError as e:
            raise ResolverError(f"{domain}'e ulaşılamadı: {e}")
        if r.status_code != 200:
            raise ResolverError(f"{domain} yanıt vermiyor (HTTP {r.status_code}).")
        session.base_url = domain
        session.referer = domain
        return domain

    def search(self, net: Network, session: SessionState, query: str) -> list[Series]:
        base = session.base_url
        page = net.get(f"{base}/?s={quote_plus(query)}", referer=base + "/").text
        out, seen = [], set()
        links = _CARD_RE.findall(page)
        # Sonuç kartlarında <h3> var; yan sütundaki "popüler" listesi de /dizi/
        # linki taşıyor ama başlıksız.
        cards = [c for c in links if "<h3" in c[1]]
        for link, inner in cards:
            slug = re.sub(r"^https?://[^/]+/", "", link).strip("/")
            title = _TITLE_RE.search(inner)
            name = _clean(title.group(1) if title else inner)
            if not name or slug in seen:
                continue
            seen.add(slug)
            score, year, poster = (r.search(inner)
                                   for r in (_SCORE_RE, _YEAR_RE, _POSTER_RE))
            out.append(Series(name=name, slug=slug, type="Dizi", site=self.name,
                              rating=score.group(1).replace(",", ".") if score else "",
                              year=year.group(1) if year else "",
                              poster_url=poster.group(1) if poster else ""))
        return out

    def suggest(self, net: Network, session: SessionState, query: str) -> list[Series]:
        return self.search(net, session, query)

    def get_episodes(self, net: Network, session: SessionState,
                     series: Series) -> list[Episode]:
        base = session.base_url
        page = net.get(series.url(base), referer=base + "/").text
        episodes, seen = [], set()
        for link in _BOLUM_RE.findall(page):
            if link in seen:
                continue
            seen.add(link)
            num = _EPNUM_RE.search(link)
            season = _SEASON_RE.search(link)
            episodes.append(Episode(
                season=int(season.group(1)) if season else 1,
                number=int(num.group(1)) if num else 0,
                url=link))
        return sorted(episodes, key=lambda e: (e.season, e.number))

    def build_stream(self, net: Network, session: SessionState,
                     episode: Episode, series: Series) -> MergedStream:
        base = session.base_url
        page = net.get(episode.url, referer=base + "/").text
        m = _PLAYERS_RE.search(page)
        try:
            players = json.loads(html.unescape(m.group(1))) if m else []
        except ValueError:
            players = []
        links = [str(p.get("u") or "") for p in players if isinstance(p, dict)]
        links += _IFRAME_RE.findall(page)
        iframes = [u for u in links if "ok.ru/" in u or _SEYRED_RE.search(u)]
        if not iframes:
            raise ExtractError("dizimay: bu bölümde ok.ru oynatıcısı yok "
                               "(videoseyred de yok).")

        last_err: Exception | None = None
        for iframe in iframes:
            try:
                seyred = _SEYRED_RE.search(iframe)
                if seyred:
                    master, referer, sub = _videoseyred(net, seyred.group(1))
                else:
                    master, referer = _okru.resolve(net, iframe, episode.url)
                    sub = None
                _, tracks = get_av_urls(net, session, master, referer, "best")
                audios = [AudioSource(url=t.url, referer=referer, lang=(t.lang or "und"),
                                      name=(t.name or "Ses"), is_turkish=t.is_turkish)
                          for t in tracks]
                for i, a in enumerate(audios):
                    a.is_default = i == 0
                return MergedStream(video_master_url=master, video_referer=referer,
                                    audios=audios, subtitle_url=sub,
                                    subtitle_referer=referer)
            except Exception as e:
                last_err = e
                continue
        raise ExtractError(f"dizimay: çalışan kaynak yok ({len(iframes)} denendi): {last_err}")


register(DizimayAdapter())
