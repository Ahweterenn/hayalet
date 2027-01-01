"""Yerel 'impersonating' HLS proxy — izleme için ses+görüntü+altyazı sorununu çözer.

CDN, TLS taklidi olmayan istemcileri (tarayıcı/ffmpeg) 403 ile engelliyor;
ses ayrı rendition; segmentler .jpg gibi gizli. Çözüm: oynatıcı localhost'taki bu
proxy'ye bağlanır, proxy tüm playlist/segment isteklerini curl-cffi (impersonate) ile
çekip verir. Playlist URL'leri proxy'ye yönlendirilir; segmentler .ts olarak sunulur.

Ayrıca Türkçe altyazı, master'a bir HLS SUBTITLES kanalı olarak enjekte edilir; böylece
her oynatıcı altyazıyı native (DEFAULT) görür — ayrı bir CLI parametresine gerek kalmaz.
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from curl_cffi import requests as creq

from hayalet.core.network import media_headers
from hayalet.core.session import SessionState

# hls.js yerel kopyası (izleme sayfası dış CDN'e bağımlı olmasın). Dosya yoksa
# handler CDN'e yönlendirir (güvenlik ağı).
_ASSETS = Path(__file__).resolve().parent.parent / "assets"
_HLS_CDN = "https://cdn.jsdelivr.net/npm/hls.js@1.5.15/dist/hls.min.js"
_hls_cache: bytes | None = None


def _hls_js() -> bytes | None:
    global _hls_cache
    if _hls_cache is None:
        try:
            _hls_cache = (_ASSETS / "hls.min.js").read_bytes()
        except Exception:
            _hls_cache = b""
    return _hls_cache or None


def _b64(u: str) -> str:
    return base64.urlsafe_b64encode(u.encode()).decode()


def _unb64(s: str) -> str:
    return base64.urlsafe_b64decode(s.encode()).decode()


def first_pts(data: bytes) -> float | None:
    """MPEG-TS parçasındaki akışların EN ERKEN başlangıç PTS'si (sn); TS değilse None.

    En erken olan alınır, çünkü oynatıcılar zaman çizgisini ona göre kuruyor:
    hdfilmcehennemi parçalarında görüntü 0,184'te, gömülü ses 0,101'de başlıyor
    ve hls.js altyazıyı tam 0,101 kaydırıyordu (ölçüldü); görüntünün değeriyle
    eşlemek 0,083 sn fazla düzeltiyordu.

    Bazı CDN'ler parçanın başına sahte resim başlığı koyuyor; 188 baytlık
    adımla tutarlı 0x47 dizisinin başladığı yer aranır.
    """
    ilk: dict[int, float] = {}
    bas = next((i for i in range(min(len(data), 4096))
                if all(i + k * 188 < len(data) and data[i + k * 188] == 0x47
                       for k in range(5))), None)
    if bas is None:
        return None
    for p in range(bas, len(data) - 188, 188):
        pk = data[p:p + 188]
        if pk[0] != 0x47 or not pk[1] & 0x40:
            continue
        pid = ((pk[1] & 0x1F) << 8) | pk[2]
        if pid in ilk:
            continue
        afc = (pk[3] >> 4) & 3
        off = 4 + (1 + pk[4] if afc in (2, 3) else 0)
        if afc == 2 or off + 14 > 188:
            continue
        pes = pk[off:]
        if pes[0:3] != b"\x00\x00\x01" or not 0xC0 <= pes[3] <= 0xEF:
            continue
        if not pes[7] & 0x80:
            continue
        b = pes[9:14]
        ilk[pid] = ((((b[0] >> 1) & 7) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15)
                    | (b[3] << 7) | (b[4] >> 1)) / 90000.0
    return min(ilk.values()) if ilk else None


def _looks_like_media(data: bytes) -> bool:
    """Segment gövdesi medya mı? Boş ya da HTML/metin hata sayfasıysa False.

    Biçim (TS/fMP4/AAC) kontrol edilmez — siteler farklı kapsayıcı kullanıyor;
    yalnız CDN'in 200/hata koduyla döndürdüğü sayfa elenir.
    """
    if not data:
        return False
    head = bytes(data[:512]).lstrip().lower()
    if head.startswith((b"<", b"{")) or b"<html" in head:
        # Sahte resim başlığının ardında gerçek TS olabilir; 0x47 dizisi varsa medya.
        return first_pts(bytes(data[:8192])) is not None
    return True


def add_timestamp_map(vtt: bytes, pts: float | None) -> bytes:
    """WebVTT'ye HLS X-TIMESTAMP-MAP ekler: altyazının 0'ı videonun `pts`'sine."""
    if pts is None or b"X-TIMESTAMP-MAP" in vtt[:400]:
        return vtt
    satir = b"X-TIMESTAMP-MAP=MPEGTS:%d,LOCAL:00:00:00.000" % round(pts * 90000)
    bas = vtt.lstrip(b"\xef\xbb\xbf")
    if not bas.startswith(b"WEBVTT"):
        return vtt
    ilk, _, kalan = bas.partition(b"\n")
    return ilk.rstrip(b"\r") + b"\n" + satir + b"\n" + kalan


def build_subs_playlist(vtt_local_url: str) -> str:
    """Tek .vtt'yi saran VOD altyazı media playlist'i (vtt zaten proxy URL'si)."""
    return (
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:99999\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n#EXT-X-PLAYLIST-TYPE:VOD\n"
        f"#EXTINF:99999.0,\n{vtt_local_url}\n#EXT-X-ENDLIST\n"
    )


def build_master_playlist(video_variants, audios, subtitle=None) -> str:
    """Birden çok kaynaktan sentetik HLS master (tüm URL'ler proxy'lenmiş olmalı).

    video_variants: [(local_url, bandwidth, height[, codecs])]  (en az bir tane)
    audios:         [(local_url, name, lang, is_default)]  (0+; boşsa ses videoda gömülü)
    subtitle:       (local_subs_playlist_url, name, lang) | None
    """
    lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
    aud_grp = 'AUDIO="aud"' if audios else ""
    sub_grp = 'SUBTITLES="subs"' if subtitle else ""

    for i, (url, name, lang, is_def) in enumerate(audios):
        lines.append(
            '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",'
            f'NAME="{name}",LANGUAGE="{lang or "und"}",'
            f'DEFAULT={"YES" if is_def else "NO"},AUTOSELECT=YES,'
            f'URI="{url}"'
        )
    if subtitle:
        surl, sname, slang = subtitle
        lines.append(
            '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",'
            f'NAME="{sname}",LANGUAGE="{slang or "und"}",'
            f'DEFAULT=NO,AUTOSELECT=YES,FORCED=NO,URI="{surl}"'
        )

    for url, bw, height, *rest in video_variants:
        attrs = f"BANDWIDTH={bw or 3000000}"
        if height:
            attrs += f",RESOLUTION={int(height*16/9)}x{height}"
        # CODECS olmadan ExoPlayer varyantın içinde ses olup olmadığını
        # bilemiyor: hdfilmcehennemi varyantları Türkçe sesi gömülü taşıyor
        # (ffprobe: h264+aac), ayrıca Türkçe/English ayrı kanallar var. Kaynakta
        # ne yazıyorsa aynen veriyoruz; ses grubu URI'li olduğundan standart
        # gereği ayrı kanallar çalınır, gömülü ses değil.
        if rest and rest[0]:
            attrs += f',CODECS="{rest[0]}"'
        for g in (aud_grp, sub_grp):
            if g:
                attrs += "," + g
        lines.append("#EXT-X-STREAM-INF:" + attrs)
        lines.append(url)
    return "\n".join(lines) + "\n"


# İzleme sayfası: video + tek bir dişli ikonu (sağ üst — sağ alt, native video
# denetimlerinin/tam ekran düğmesinin tam üstüne denk geldiği için taşındı),
# YouTube tarzı katmanlı ayarlar menüsü (Kalite / Ses / Altyazı, altyazının
# içinde Boyut+Renk alt menüsü).
# __SRC__ / __TITLE__ çalışma anında _player_page() içinde değiştirilir.
_PLAYER_TEMPLATE = """<!doctype html><html lang='tr'><head><meta charset='utf-8'>
<meta name='viewport' content='width=device-width,initial-scale=1'>
<title>İzle</title><style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#000;overflow:hidden;font-family:system-ui,'Segoe UI',sans-serif}
#wrap{position:fixed;inset:0}
video{width:100%;height:100%;background:#000}
#bar{position:fixed;top:0;left:0;right:0;padding:10px 14px;color:#fff;
background:linear-gradient(#000c,#0000);opacity:0;transition:opacity .25s;
z-index:5;pointer-events:none}
#wrap.active #bar{opacity:1}
#bar .t{font-weight:600;max-width:70vw;overflow:hidden;text-overflow:ellipsis;
white-space:nowrap;display:inline-block}
/* Denetimler fareyle etkileşim olmadığında (idle) tamamen gizlenir; #wrap'e
   JS ile eklenen .active sınıfı görünürlüğü yönetir (tam ekranda da çalışır —
   eski :hover mantığı tam ekranda imleç ekranın üzerinde sayıldığından hiç
   gizlenmiyordu). İmleç de idle'da gizlenir. */
#wrap:not(.active){cursor:none}
.ctlbtn{position:fixed;top:8px;width:36px;height:36px;border-radius:50%;
background:rgba(20,20,20,.75);color:#fff;border:1px solid #5558;
display:flex;align-items:center;justify-content:center;cursor:pointer;
font-size:16px;opacity:0;transition:opacity .2s,background .2s;z-index:6;
user-select:none}
.ctlbtn:hover{background:rgba(45,45,45,.9)}
#wrap.active .ctlbtn,#gear.open{opacity:1}
#gear{right:12px;font-size:17px}
#fsBtn{right:56px}
#gear.hidden,#fsBtn.hidden{display:none}
/* "Sonraki bölüm" hapı — sadece bölümün SONUNA doğru (son ~45 sn) sağ altta
   belirir; bütün bölüm boyunca durmaz. Bölüm bitince otomatik geçiş zaten olur,
   bu düğme son sahnede erken/manuel geçiş içindir. Sonraki bölüm yoksa (.hidden)
   hiç görünmez; son sahne değilse (görünürlük 'show' sınıfıyla) gizli kalır. */
#nextBtn{position:fixed;right:16px;bottom:64px;padding:9px 16px;border-radius:22px;
background:rgba(20,20,20,.82);color:#fff;border:1px solid #6668;cursor:pointer;
font-size:13px;font-weight:600;display:flex;align-items:center;gap:7px;
opacity:0;transform:translateY(8px);pointer-events:none;
transition:opacity .25s,transform .25s,background .2s;z-index:6;user-select:none}
#nextBtn:hover{background:rgba(210,40,40,.92)}
#nextBtn.show{opacity:1;transform:none;pointer-events:auto}
#nextBtn.hidden{display:none}
/* Native tam ekran düğmesi videoyu TEK BAŞINA tam ekran yapıyor (gear/menü/
   altyazı katmanımız kayboluyor). Onu gizleyip tüm tam ekranı kendi #wrap
   düğmemiz/F tuşumuz üzerinden yönlendiriyoruz (WebKit/Blink). */
video::-webkit-media-controls-fullscreen-button{display:none}
#menu{position:fixed;right:12px;top:52px;width:260px;
max-height:min(60vh,420px);overflow-y:auto;background:rgba(24,24,24,.94);
backdrop-filter:blur(8px);border:1px solid #444;border-radius:10px;color:#fff;
font-size:13px;box-shadow:0 8px 28px #000a;z-index:7}
#menu.hidden{display:none}
#menu .hd{display:flex;align-items:center;gap:8px;padding:11px 12px;
border-bottom:1px solid #3a3a3a;font-weight:600}
#menu .hd .back{cursor:pointer;opacity:.75;padding:0 4px;font-size:16px}
#menu .hd .back:hover{opacity:1}
#menu .row{display:flex;align-items:center;justify-content:space-between;
padding:9px 14px;cursor:pointer;gap:10px}
#menu .row:hover{background:rgba(255,255,255,.1)}
#menu .row .l{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#menu .row .r{display:flex;align-items:center;gap:6px;opacity:.65;
font-size:12px;flex-shrink:0}
#menu .row .check{color:#4dabf7;opacity:1;font-size:13px}
#menu .row .chev{opacity:.55;font-size:14px}
#menu .sep{height:1px;background:#3a3a3a;margin:4px 0}
#menu .sec{padding:8px 14px 2px;font-size:11px;opacity:.5;
text-transform:uppercase;letter-spacing:.05em}
#capOverlay{position:absolute;left:0;right:0;bottom:7%;display:none;
justify-content:center;pointer-events:none;z-index:4;padding:0 4%}
#capOverlay span{display:inline-block;max-width:92%;text-align:center;
white-space:pre-line;line-height:1.35;border-radius:.2em}
video::cue{color:transparent;background:transparent;text-shadow:none}
</style></head><body><div id='wrap'>
<video id='v' controls autoplay playsinline></video>
<div id='bar'><span class='t' id='ttl'></span></div>
<div id='fsBtn' class='ctlbtn' title='Tam ekran (F)'>⛶</div>
<div id='gear' class='ctlbtn' title='Ayarlar'>⚙</div>
<div id='nextBtn' class='hidden' title='Sonraki bölüm (N)'><span>Sonraki bölüm</span><span>⏭</span></div>
<div id='menu' class='hidden'></div>
<div id='capOverlay'><span id='capText'></span></div>
</div>
<script src='/hls.js'></script>
<script>
var src=__SRC__,title=__TITLE__,resume=__RESUME__;
var v=document.getElementById('v');
var wrap=document.getElementById('wrap');
var gear=document.getElementById('gear');
var menu=document.getElementById('menu');
var $=function(i){return document.getElementById(i);};
$('ttl').textContent=title;document.title=title;

var fsBtn=$('fsBtn');
var nextBtn=$('nextBtn');

// Sonraki bölüm: /next ucu sıradaki bölümün kaynağını (aynı proxy'de kurulmuş)
// döndürür → kaynağı yerinde değiştiririz, kullanıcı terminale dönmez. hasNext,
// URL'deki n=1 ile başlar; her geçişte /next yanıtındaki hasNext ile güncellenir.
var hasNext=(new URLSearchParams(location.search)).get('n')==='1';
var advancing=false;
// Nesil sayacı: her /progress bildirimi "hangi bölüm için" olduğunu bu numarayla
// taşır. Sunucu tarafında (cli._watch_flow) bölüm geçişi network gecikmesi
// içerdiğinden, tarayıcının periyodik ping'i TAM geçiş sırasında eski bölümün
// neredeyse-bitmiş zaman damgasıyla gelip YENİ bölümün kaydını kirletebiliyordu
// (canlı test edilip doğrulandı). Sunucu, gen eşleşmeyen ping'leri artık yok sayar.
var gen=0;
// hasNext yoksa düğme büsbütün yok (.hidden). Varsa bile yalnızca bölümün
// SONUNA doğru (.show) görünür — aşağıdaki timeupdate bunu yönetir.
function updateNextBtn(){nextBtn.classList.toggle('hidden',!hasNext);
if(!hasNext)nextBtn.classList.remove('show');}
updateNextBtn();
// Son ~45 sn kala düğmeyi göster; öncesinde gizle. Yeni bölüm yüklenince
// currentTime sıfırlandığından otomatik olarak yeniden gizlenir.
var NEXT_TAIL=45;
v.addEventListener('timeupdate',function(){
if(!hasNext){nextBtn.classList.remove('show');return;}
var d=v.duration;
var near=isFinite(d)&&d>0&&(d-v.currentTime)<=NEXT_TAIL&&v.currentTime>0;
nextBtn.classList.toggle('show',near);
});
function goNext(){
if(advancing||!hasNext)return;
advancing=true;
nextBtn.firstChild.textContent='Yükleniyor…';
fetch('/next').then(function(r){return r.status===204?null:r.json();}).then(function(d){
advancing=false;
nextBtn.firstChild.textContent='Sonraki bölüm';
if(!d||!d.src||d.error){hasNext=false;updateNextBtn();return;}
title=d.title;$('ttl').textContent=title;document.title=title;
hasNext=!!d.hasNext;updateNextBtn();
gen=d.gen||0;
loadStream(d.src);
}).catch(function(){advancing=false;nextBtn.firstChild.textContent='Sonraki bölüm';});
}
nextBtn.onclick=function(e){e.stopPropagation();goNext();};
// Bölüm bitince otomatik olarak sonraki bölüme geç.
v.addEventListener('ended',function(){if(hasNext)goNext();});

// Video (native denetimleri) klavye fokusunu alırsa tarayıcı kendi dahili
// kısayollarını (boşluk/ok tuşları vb.) devreye sokuyor ve bu olaylar bizim
// document seviyesindeki dinleyicimize HİÇ ulaşmıyor (native tamamen yutuyor) —
// böylece "10sn ileri sar" gibi tutarlı kısayollarımız, kullanıcı denetim
// çubuğuna dokunur dokunmaz beklenmedik/tutarsız bir native davranışa dönüşüyordu.
// Video hiçbir zaman fokusu tutmasın diye anında blur ediyoruz; fare ile
// oynat/durdur/ses/kaydırma çubuğu etkileşimleri bundan etkilenmez, sadece
// klavye fokusunun native'e geçmesi engellenir.
v.addEventListener('focus',function(){v.blur();});

function toggleFullscreen(){
if(document.fullscreenElement)document.exitFullscreen();
else if(wrap.requestFullscreen)wrap.requestFullscreen();
}
fsBtn.onclick=function(e){e.stopPropagation();toggleFullscreen();};

// Çift tıklama ile tam ekran: tarayıcının native çift-tık davranışı yalnızca
// <video>'yu tam ekrana alıp gear/menü/altyazı katmanını dışarıda bırakıyor.
// İki katmanlı savunma:
// (1) capture fazında çift-tıkı yakalayıp preventDefault ile native davranışı
//     bastırmaya çalış, kendi toggleFullscreen'imize yönlendir;
// (2) native yine de çıplak <video>'yu tam ekran yaparsa (bazı Chromium
//     sürümlerinde preventDefault bunu durdurmuyor), fullscreenchange ile
//     yakala: tam ekran öğesi wrap değil de video ise çık ve wrap'i tam ekran
//     yap. Böylece nasıl tetiklenirse tetiklensin sonuç hep tam katmanı kapsar.
function onDblclick(e){e.preventDefault();e.stopPropagation();toggleFullscreen();}
v.addEventListener('dblclick',onDblclick,true);
wrap.addEventListener('dblclick',onDblclick,true);
document.addEventListener('fullscreenchange',function(){
if(document.fullscreenElement===v){
// Native çift-tık çıplak videoyu tam ekran yaptı: geri al, doğru katmanı aç.
var re=document.exitFullscreen();
if(re&&re.then)re.then(function(){if(wrap.requestFullscreen)wrap.requestFullscreen();});
else if(wrap.requestFullscreen)wrap.requestFullscreen();
}
});

// Denetimleri (bar/gear/fs düğmesi + imleç) fare hareketinde göster, hareketsiz
// kalınca gizle. Menü açıkken asla gizlenmez. Eski :hover mantığı tam ekranda
// hiç gizlenmiyordu; bu, tam ekranda da doğru çalışır.
var hideTimer;
function showControls(){
wrap.classList.add('active');
clearTimeout(hideTimer);
hideTimer=setTimeout(function(){
if(menu.classList.contains('hidden'))wrap.classList.remove('active');
},2800);
}
wrap.addEventListener('mousemove',showControls);
wrap.addEventListener('mousedown',showControls);
wrap.addEventListener('touchstart',showControls,{passive:true});
showControls();

document.addEventListener('keydown',function(e){
if(/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName))return;
if(!menu.classList.contains('hidden')){
if(e.key==='Escape')closeMenu();
return;
}
var k=e.key.toLowerCase();
if(k==='f'||k===' '||k==='k'||k==='arrowright'||k==='arrowleft'||
k==='arrowup'||k==='arrowdown'||k==='m'||k==='n')showControls();
switch(k){
case 'n':
e.preventDefault();
goNext();
break;
case 'f':
e.preventDefault();
toggleFullscreen();
break;
case ' ':
case 'k':
e.preventDefault();
v.paused?v.play():v.pause();
break;
case 'arrowright':
e.preventDefault();
v.currentTime+=10;
break;
case 'arrowleft':
e.preventDefault();
v.currentTime-=10;
break;
case 'arrowup':
e.preventDefault();
v.volume=Math.min(1,v.volume+.1);
break;
case 'arrowdown':
e.preventDefault();
v.volume=Math.max(0,v.volume-.1);
break;
case 'm':
e.preventDefault();
v.muted=!v.muted;
break;
}
});

// Altyazı, native cue render yerine KENDİ katmanımızda (#capOverlay) çizilir.
// Neden: native/hls.js cue render'ının stili (boyut/renk/arka plan) tarayıcıya
// göre değişip hiç yansımayabiliyor. Bunun yerine seçili altyazı track'inin
// modunu 'hidden'a çekiyoruz — böylece TARAYICI hiçbir şey ÇİZMİYOR ama cue'lar
// (activeCues) okunabilir kalıyor; metni alıp tamamen kontrolümüzdeki bir
// <span>'e basıyoruz. 'hidden' yapmak ('showing' yerine), altyazının ekranda
// ÇİFT (native + bizimki) görünmesini de kökten engelliyor.
var SUBSIZE={s:'.85em',m:'1.25em',l:'1.75em',xl:'2.25em'};
var SUBSIZE_L={s:'Küçük',m:'Orta',l:'Büyük',xl:'Çok büyük'};
var SUBCOLOR={w:'#fff',y:'#ffeb3b',g:'#00e676',c:'#18ffff'};
var SUBCOLOR_L={w:'Beyaz',y:'Sarı',g:'Yeşil',c:'Camgöbeği'};
var SUBBG={n:'transparent',h:'rgba(0,0,0,.6)',s:'rgba(0,0,0,.9)'};
var SUBBG_L={n:'Yok',h:'Yarı saydam',s:'Koyu'};
var subSize=localStorage.getItem('subsize')||'m';
var subColor=localStorage.getItem('subcolor')||'w';
var subBg=localStorage.getItem('subbg')||'n';
var capOverlay=$('capOverlay');
var capText=$('capText');
function applyCue(){
capText.style.fontSize=(SUBSIZE[subSize]||SUBSIZE.m);
capText.style.color=(SUBCOLOR[subColor]||SUBCOLOR.w);
capText.style.background=(SUBBG[subBg]||SUBBG.n);
capText.style.padding=(subBg==='n')?'0':'.15em .5em';
capText.style.textShadow='0 0 3px #000,0 0 3px #000';
}
applyCue();
function escCueText(t){
var e=t.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
return e.replace(/&lt;(\\/?)(i|b|u)&gt;/g,'<$1$2>');
}
function hideNativeCues(){
// hls.js seçili track'i 'showing' yapar (native render açık). 'hidden'a çekip
// native render'ı kapatıyoruz; cue'lar okunmaya devam eder.
if(!h)return;
var tts=v.textTracks;
for(var i=0;i<tts.length;i++){
var tt=tts[i];
if((tt.kind==='subtitles'||tt.kind==='captions')&&tt.mode==='showing')tt.mode='hidden';
}
}
function pollCaptions(){
if(!h){capOverlay.style.display='none';return;}
hideNativeCues();
applySubOffset();   // sonradan eklenen cue'lar da kaydırılsın (kendi içinde ucuz)
var text='',tts=v.textTracks;
for(var i=0;i<tts.length;i++){
var tt=tts[i];
if((tt.kind!=='subtitles'&&tt.kind!=='captions')||tt.mode==='disabled')continue;
if(tt.activeCues&&tt.activeCues.length){
var parts=[];
for(var j=0;j<tt.activeCues.length;j++)parts.push(tt.activeCues[j].text||'');
text=parts.join('\\n');
}
}
if(h.subtitleDisplay&&text){
capText.innerHTML=escCueText(text).replace(/\\n/g,'<br>');
capOverlay.style.display='flex';
}else{
capOverlay.style.display='none';
}
}
setInterval(pollCaptions,120);

// --- Altyazı-ses hizalaması (bkz. core/subsync.py) ----------------------
// Ölçüm sunucuda, oynatmayla PARALEL sürer; burada yalnız sonucu bekleyip
// YÜKLÜ cue'ların zamanlarını yerinde kaydırıyoruz. Cue nesneleri değişebilir
// olduğu için activeCues kendiliğinden yeniden hesaplanır — çizim kodunun
// (pollCaptions) hiç haberi olmaz, bu yüzden en az riskli yol budur.
var subOff=0,subRate=1,subDone=false,subTimer=null,cueCounts={};
function applySubOffset(){
if(!subOff&&subRate===1)return;
var tts=v.textTracks;
for(var i=0;i<tts.length;i++){
var tt=tts[i];
if(tt.kind!=='subtitles'&&tt.kind!=='captions')continue;
var cs=tt.cues;
if(!cs)continue;
// hls.js cue'ları parça parça ekleyebilir; sayı değişmediyse tarama yapma.
if(cueCounts[i]===cs.length)continue;
cueCounts[i]=cs.length;
for(var j=0;j<cs.length;j++){
var c=cs[j];
if(c._sy)continue;              // aynı cue iki kez kaydırılmasın
c._sy=1;
try{
var st=c.startTime*subRate+subOff,en=c.endTime*subRate+subOff;
c.startTime=st<0?0:st;
c.endTime=en<0?0:en;
}catch(err){}
}
}
}
function pollSubSync(){
fetch('/subsync',{cache:'no-store'}).then(function(r){return r.json();})
.then(function(j){
if(!j||!j.ready)return;
subDone=true;
if(subTimer){clearInterval(subTimer);subTimer=null;}
subOff=+j.offset||0;
subRate=+j.rate||1;               // kare hızı uyuşmazlığı (bkz. subsync.RATES)
if(subOff||subRate!==1)applySubOffset();
}).catch(function(){});
}
function resetSubSync(){
subOff=0;subRate=1;subDone=false;cueCounts={};
if(subTimer)clearInterval(subTimer);
subTimer=setInterval(function(){if(!subDone)pollSubSync();},2000);
}
resetSubSync();

var stack=['root'];
var h=null;

function openMenu(){stack=['root'];render();menu.classList.remove('hidden');gear.classList.add('open');showControls();}
function closeMenu(){menu.classList.add('hidden');gear.classList.remove('open');showControls();}
function pushView(n){stack.push(n);render();}
function popView(){stack.pop();if(!stack.length)stack=['root'];render();}

gear.onclick=function(e){
e.stopPropagation();
if(menu.classList.contains('hidden'))openMenu();else closeMenu();
};
// Menü içindeki satır tıklamaları render()'da kendi DOM node'unu siliyor
// (menu.innerHTML=''); olay yine de document'a kabarcıklanmaya devam eder ve
// aşağıdaki "dışına tıklayınca kapat" mantığı, artık DOM'da olmayan eski
// node'u "menü dışında" sanıp menüyü anında kapatırdı. Bunu menü konteynerinin
// kendisinde durdurarak önlüyoruz (menu asla kendi kendini silmiyor).
menu.addEventListener('click',function(e){e.stopPropagation();});
document.addEventListener('click',function(e){
if(!menu.classList.contains('hidden')&&!menu.contains(e.target)&&e.target!==gear)closeMenu();
});

function mkEl(tag,cls){
var e=document.createElement(tag);
if(cls)e.className=cls;
return e;
}
function addHeader(title,back){
var hd=mkEl('div','hd');
if(back){
var b=mkEl('span','back');
b.textContent='‹';
b.onclick=popView;
hd.appendChild(b);
}
var t=document.createElement('span');
t.textContent=title;
hd.appendChild(t);
menu.appendChild(hd);
}
function addRow(label,value,checked,onClick,chevron){
var r=mkEl('div','row');
var l=mkEl('div','l');
l.textContent=label;
r.appendChild(l);
var right=mkEl('div','r');
if(value)right.appendChild(document.createTextNode(value));
if(checked){
var c=mkEl('span','check');
c.textContent='✓';
right.appendChild(c);
}
if(chevron){
var cv=mkEl('span','chev');
cv.textContent='›';
right.appendChild(cv);
}
r.appendChild(right);
if(onClick)r.onclick=onClick;
menu.appendChild(r);
}
function addSep(){menu.appendChild(mkEl('div','sep'));}
function addSec(label){
var s=mkEl('div','sec');
s.textContent=label;
menu.appendChild(s);
}

function qualityLabel(){
if(!h)return'';
if(h.autoLevelEnabled)return'Otomatik';
var L=h.levels[h.currentLevel];
return L?(L.height?L.height+'p':(Math.round((L.bitrate||0)/1000)+'k')):'';
}
function audioLabel(){
if(!h||!h.audioTracks||!h.audioTracks.length)return'';
var T=h.audioTracks[h.audioTrack];
return T?(T.name||T.lang||''):'';
}
function subLabel(){
if(!h||!h.subtitleDisplay)return'Kapalı';
var T=(h.subtitleTracks||[])[h.subtitleTrack];
return T?(T.name||T.lang||'Açık'):'Kapalı';
}

function render(){
menu.innerHTML='';
var view=stack[stack.length-1];
if(view==='root'){
addHeader('Ayarlar',false);
if(h){
if(h.levels&&h.levels.length>1){
addRow('Kalite',qualityLabel(),false,function(){pushView('quality');},true);
}
if(h.audioTracks&&h.audioTracks.length>1){
addRow('Ses',audioLabel(),false,function(){pushView('audio');},true);
}
addRow('Altyazı',subLabel(),false,function(){pushView('subtitle');},true);
}else{
addRow('Yükleniyor…',null,false,null,false);
}
}else if(view==='quality'){
addHeader('Kalite',true);
addRow('Otomatik',null,!!h.autoLevelEnabled,function(){h.currentLevel=-1;closeMenu();},false);
(h.levels||[]).forEach(function(L,i){
var lbl=L.height?(L.height+'p'):(Math.round((L.bitrate||0)/1000)+'k');
addRow(lbl,null,(!h.autoLevelEnabled&&h.currentLevel===i),function(){h.currentLevel=i;closeMenu();},false);
});
}else if(view==='audio'){
addHeader('Ses',true);
(h.audioTracks||[]).forEach(function(T,i){
addRow(T.name||T.lang||('Ses '+(i+1)),null,h.audioTrack===i,function(){h.audioTrack=i;closeMenu();},false);
});
}else if(view==='subtitle'){
addHeader('Altyazı',true);
addRow('Kapalı',null,!h.subtitleDisplay,function(){h.subtitleDisplay=false;closeMenu();},false);
(h.subtitleTracks||[]).forEach(function(T,i){
addRow(T.name||T.lang||('Altyazı '+(i+1)),null,h.subtitleDisplay&&h.subtitleTrack===i,function(){h.subtitleDisplay=true;h.subtitleTrack=i;closeMenu();},false);
});
addSep();
addRow('Altyazı Ayarları',null,false,function(){pushView('substyle');},true);
}else if(view==='substyle'){
addHeader('Altyazı Ayarları',true);
addSec('Boyut');
Object.keys(SUBSIZE_L).forEach(function(k){
addRow(SUBSIZE_L[k],null,subSize===k,function(){subSize=k;localStorage.setItem('subsize',k);applyCue();render();},false);
});
addSec('Renk');
Object.keys(SUBCOLOR_L).forEach(function(k){
addRow(SUBCOLOR_L[k],null,subColor===k,function(){subColor=k;localStorage.setItem('subcolor',k);applyCue();render();},false);
});
addSec('Arka Plan');
Object.keys(SUBBG_L).forEach(function(k){
addRow(SUBBG_L[k],null,subBg===k,function(){subBg=k;localStorage.setItem('subbg',k);applyCue();render();},false);
});
}
}

// loadStream: bir kaynağı hls.js'e yükler. Sonraki bölüme geçişte (goNext)
// yeniden çağrılır — önce eski Hls örneğini yok edip yenisini kurar.
function loadStream(source){
if(h){try{h.destroy();}catch(e){}h=null;}
resetSubSync();   // kayma bölüme özgü: yeni bölümde baştan ölçülür
// Düz progressive dosya (ör. anime fansub MP4'ü): HLS değil → hls.js'i atla,
// doğrudan native <video> ile oynat. Ayrı altyazı/kalite kanalı yok → gear gizli.
if(/\\.mp4(\\?|$)/i.test(source)){
v.src=source;
v.play().catch(function(){});
gear.classList.add('hidden');
return;
}
if(window.Hls&&Hls.isSupported()){
// renderTextTracksNatively:true → cue'lar native TextTrack'lere yazılır (bize
// activeCues verir, hls.js kendi <div> altyazı katmanını OLUŞTURMAZ). Ardından
// track modunu 'hidden'a çekip (pollCaptions) native render'ı da kapatıyoruz;
// altyazıyı yalnız kendi katmanımız çiziyor → asla çift görünmüyor.
// Segmentler tek parça çok büyük olabiliyor (ör. 1080p'de ~15-20MB) ve
// proxy üzerinden yavaş CDN'den inince varsayılan 20sn'lik fragLoadingTimeOut'a
// takılıp iptal ediliyordu → oynatıcı sessizce donuyordu. Timeout'ları yükseltip
// yavaş bağlantıya tolerans veriyoruz.
h=new Hls({subtitleDisplay:true,renderTextTracksNatively:true,
fragLoadingTimeOut:120000,manifestLoadingTimeOut:30000,levelLoadingTimeOut:30000,
fragLoadingMaxRetry:8,manifestLoadingMaxRetry:4,levelLoadingMaxRetry:4});
h.loadSource(source);
h.attachMedia(v);
h.on(Hls.Events.MANIFEST_PARSED,function(){
v.play().catch(function(){});
if(!menu.classList.contains('hidden'))render();
});
h.on(Hls.Events.AUDIO_TRACKS_UPDATED,function(){if(!menu.classList.contains('hidden'))render();});
h.on(Hls.Events.SUBTITLE_TRACKS_UPDATED,function(){if(!menu.classList.contains('hidden'))render();});
if(Hls.Events.SUBTITLE_TRACK_SWITCH)h.on(Hls.Events.SUBTITLE_TRACK_SWITCH,hideNativeCues);
h.on(Hls.Events.LEVEL_SWITCHED,function(){if(!menu.classList.contains('hidden'))render();});
// Fatal hataları yut yerine kurtarmayı dene (aksi halde oynatıcı sessizce donuyordu):
// ağ hatası → yeniden yükle, medya hatası → kurtar, diğer → bırak ve bildir.
h.on(Hls.Events.ERROR,function(evt,data){
if(!data||!data.fatal)return;
if(data.type===Hls.ErrorTypes.NETWORK_ERROR){toast('Ağ hatası — yeniden deneniyor…');try{h.startLoad();}catch(e){}}
else if(data.type===Hls.ErrorTypes.MEDIA_ERROR){toast('Medya hatası — kurtarılıyor…');try{h.recoverMediaError();}catch(e){}}
else{toast('Oynatma hatası: '+((data&&data.details)||'bilinmeyen'));try{h.destroy();}catch(e){}h=null;}
});
}else if(v.canPlayType('application/vnd.apple.mpegurl')){
v.src=source;
v.play().catch(function(){});
gear.classList.add('hidden');
}else{
document.body.innerHTML='<p style=\\'color:#fff;padding:1em\\'>Tarayıcı HLS oynatamıyor.</p>';
}
}
// toast: geçici durum/hata mesajı (ayrı bir <div>, inline stil — şablon CSS'ine
// dokunmadan). Büyük segment inerken "donmuş" görünmesin diye bekleme de burada gösterilir.
var _toastEl=null,_toastT=null;
function toast(msg,sticky){
if(!_toastEl){_toastEl=document.createElement('div');
_toastEl.style.cssText='position:absolute;left:50%;bottom:12%;transform:translateX(-50%);'
+'background:rgba(0,0,0,.78);color:#fff;padding:8px 14px;border-radius:8px;font:14px system-ui,sans-serif;'
+'z-index:9999;pointer-events:none;max-width:80%;text-align:center;transition:opacity .2s';
wrap.appendChild(_toastEl);}
_toastEl.textContent=msg;_toastEl.style.opacity='1';
if(_toastT){clearTimeout(_toastT);_toastT=null;}
if(!sticky)_toastT=setTimeout(function(){if(_toastEl)_toastEl.style.opacity='0';},2500);
}
function hideToast(){if(_toastT){clearTimeout(_toastT);_toastT=null;}if(_toastEl)_toastEl.style.opacity='0';}
// Video veri beklerken (ilk büyük segment inerken) bilgilendir; oynayınca gizle.
v.addEventListener('waiting',function(){toast('Yükleniyor…',true);});
v.addEventListener('stalled',function(){toast('Yükleniyor…',true);});
v.addEventListener('playing',hideToast);
v.addEventListener('canplay',hideToast);

// Kaldığın yerden devam: SADECE ilk bölümün ilk yüklemesinde uygulanır (sonraki
// bölüme geçişte — goNext/loadStream — resume=0 davranışına döner, çünkü yeni
// bölüm zaten baştan izleniyor). loadedmetadata hem hls.js hem native Safari
// yolunda ateşlenir, tek noktadan idare eder.
var firstLoad=true;
v.addEventListener('loadedmetadata',function(){
if(!firstLoad)return;
firstLoad=false;
if(resume>0&&(!isFinite(v.duration)||resume<v.duration-5)){
try{v.currentTime=resume;}catch(e){}
}
});

// Birkaç saniyede bir oynatma konumunu proxy'ye bildir (proxy prefs.json'a yazar).
// Proxy portu her çalıştırmada rastgele olduğundan localStorage kalıcı olmaz —
// kalıcılık Python tarafında (bkz. cli._watch_flow on_progress). Aynı değeri
// tekrar tekrar göndermemek için (duraklatılmışken) son gönderilenle kıyaslanır.
var _lastSentT=-1;
setInterval(function(){
if(!v.duration||!isFinite(v.duration))return;
var t=v.currentTime;
if(Math.abs(t-_lastSentT)<1)return;
_lastSentT=t;
fetch('/progress?t='+t.toFixed(1)+'&d='+v.duration.toFixed(1)+'&g='+gen).catch(function(){});
},5000);

loadStream(src);
</script></body></html>
"""


class HLSProxy:
    @property
    def vtt_pts(self) -> float | None:
        """Videonun ilk PTS'si. Okuma sürüyorsa yalnız .vtt isteği bekler,
        oynatmanın başlaması beklemez (ölçüldü: bazı CDN'lerde 8 sn)."""
        value = self._vtt_pts
        if hasattr(value, "result"):
            try:
                value = value.result(timeout=20)
            except Exception:
                value = None
        return value

    @vtt_pts.setter
    def vtt_pts(self, value) -> None:
        self._vtt_pts = value

    def __init__(self, session: SessionState, referer: str,
                 subtitle_url: str | None = None,
                 subtitle_referer: str | None = None):
        self.session = session
        self.referer = referer
        self.subtitle_url = subtitle_url
        self.subtitle_referer = subtitle_referer or referer
        self._virtual: dict[int, tuple[str, str]] = {}
        self._vcount = 0
        self._lock = threading.Lock()
        # Dizi izlerken "sonraki bölüm" köprüsü. actions.watch bunu bir çağrılabilire
        # ayarlar; tarayıcı /next'e istek atınca çağrılır ve sıradaki bölümün
        # {"src","title","hasNext"} bilgisini döndürür (None → başka bölüm yok).
        self.next_handler = None
        # Altyazı-ses hizalaması (bkz. core/subsync.py). Ölçüm oynatmayla
        # PARALEL sürer — izleyici beklemez. Sonuç çıkınca actions.watch burayı
        # doldurur, tarayıcı /subsync'ten okuyup yüklü cue'ları yerinde kaydırır.
        # Bölüm değişince sıfırlanmalı: kayma bölüme özgüdür.
        self.subsync = {"ready": False, "offset": 0.0}
        # Videonun ilk PTS'si (sn). Verilirse servis edilen her .vtt'ye
        # X-TIMESTAMP-MAP eklenir (bkz. add_timestamp_map).
        # Değer ya sayı ya da onu arka planda okuyan bir Future (bkz. property).
        self._vtt_pts = None
        # Dakika-dakika "kaldığın yerden devam": tarayıcı birkaç saniyede bir
        # /progress'e (currentTime, duration, nesil) bildirir; actions.watch bunu
        # prefs.json'a yazan (t, d, g) -> None imzalı bir callback'e bağlar. Proxy
        # portu her çalıştırmada rastgele olduğundan (localStorage origin'i port'a
        # bağlı → kalıcı olmaz) kalıcılık burada, proxy üzerinden Python tarafında
        # yapılır.
        self.progress_cb = None
        # Segment/playlist istekleri arasında TCP/TLS bağlantısını paylaşır (her
        # segment için yeniden el sıkışma yapmaz) — indirme/izleme hızını artırır.
        # curl-cffi Session'ı eşzamanlı thread'lerden kullanmak güvenli (test edildi).
        client_kwargs = {"impersonate": session.impersonate}
        if session.proxy:
            # Video/segment trafiği de aynı proxy'den (ör. Tor) geçmezse, sadece
            # arama/bölüm-sayfası isteklerini gizlemenin bir anlamı kalmaz.
            client_kwargs["proxies"] = {"http": session.proxy, "https": session.proxy}
        self._client = creq.Session(**client_kwargs)
        # Kaynaktan (CDN) fiilen indirilen bayt/zaman örnekleri — ffmpeg'in yazdığı
        # çıktı boyutundan (total_size) hesaplanan hız, segmentler tamamen tamponlanıp
        # tek seferde gönderildiğinden ("patlama-durma") gerçek ağ hızını yansıtmaz;
        # bu sayaç origin'den okunan gerçek bayt akışını, indirme sırasında ölçer.
        self._dl_lock = threading.Lock()
        self._dl_samples: deque = deque()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        # poll_interval: shutdown() bu süre kadar bekliyor; varsayılan 0.5 sn
        # bölümden bölüme geçişte her seferinde bekleme olarak yansıyordu.
        self._thread = threading.Thread(target=self.httpd.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)

    def _record_bytes(self, n: int, start: float, end: float) -> None:
        """Bir origin fetch'inin bayt sayısını + o fetch'in ne kadar sürdüğünü kaydeder.

        Sadece bitiş anını damgalamak (bayt sayısını anlık bir noktaya iğnelemek)
        yanlış hız verir: bir segment 3 saniyede inip ffmpeg'e tek seferde
        boşaltılırsa, o anki "şimdi - önceki-örnek" farkı sıfıra yakın olur ve hız
        gerçekte olduğundan onlarca kat yüksek/düşük görünür. Bunun yerine fetch'in
        kendi süresi (start→end) kullanılır — burst'ten etkilenmez.
        """
        if n <= 0:
            return
        dur = max(end - start, 0.001)
        with self._dl_lock:
            self._dl_samples.append((end, dur, n))
            while self._dl_samples and end - self._dl_samples[0][0] > 8.0:
                self._dl_samples.popleft()

    def recent_speed(self, window: float = 8.0) -> float:
        """Son `window` saniyede origin'den fiilen indirilen bayt/sn (gerçek ağ hızı).

        Her fetch'in kendi indirme süresine göre ağırlıklandırılır (bkz. _record_bytes);
        ffmpeg'in segmenti işleyip yazması arasındaki boşluklardan etkilenmez.
        """
        now = time.monotonic()
        with self._dl_lock:
            samples = [(dur, n) for end, dur, n in self._dl_samples if now - end <= window]
        if not samples:
            return 0.0
        total_bytes = sum(n for _, n in samples)
        total_dur = sum(dur for dur, _ in samples)
        return total_bytes / total_dur if total_dur > 0 else 0.0

    def virtual(self, text: str, kind: str = "m3u8") -> str:
        """Sentetik bir playlist'i barındır → yerel URL döndür (hls.js/ffmpeg çeker)."""
        with self._lock:
            vid = self._vcount
            self._vcount += 1
            self._virtual[vid] = (text, kind)
        return f"{self.base}/v.{kind}?i={vid}"

    def start(self) -> "HLSProxy":
        self._thread.start()
        return self

    def stop(self) -> None:
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass

    def proxied(self, real_url: str, kind: str = "ts",
                referer: str | None = None) -> str:
        # CDN segmentleri .jpg gibi gizliyor; oynatıcılar reddediyor. Proxy URL'sine
        # sahte uzantı (.m3u8 / .ts / .vtt) vererek kabul edilmesini sağlarız.
        # referer verilirse (çok-kaynaklı birleştirme) URL'ye gömülür; alt istekler
        # bu referer'ı devralır.
        u = f"{self.base}/s.{kind}?u={_b64(real_url)}"
        if referer:
            u += f"&r={_b64(referer)}"
        return u

    def _player_page(self, src: str, title: str, resume: float = 0.0) -> str:
        """Tarayıcıda HLS oynatan sayfa (hls.js) + sağ alttaki tek ayarlar menüsü.

        Tarayıcılar .m3u8'i çoğunlukla native oynatamaz; hls.js segmentleri yerel
        proxy'den çeker (proxy CDN'e impersonate ile gider). Altyazı master'a
        SUBTITLES kanalı olarak enjekte edilir. Kalite/ses/altyazı seçimi ve
        altyazı boyut-renk ayarı, dişli ikonun açtığı katmanlı (YouTube tarzı)
        tek bir menüde toplanır — bkz. _PLAYER_TEMPLATE.

        resume: ilk yüklemede (yalnızca ilk bölümde, "sonraki bölüm" geçişlerinde
        değil) atlanacak saniye — "kaldığın yerden devam".
        """
        return (
            _PLAYER_TEMPLATE
            .replace("__SRC__", json.dumps(src))
            .replace("__TITLE__", json.dumps(title))
            .replace("__RESUME__", json.dumps(resume))
        )

    def _subs_playlist(self) -> str:
        """Tek .vtt'yi saran, VOD altyazı media playlist'i."""
        vtt = self.proxied(self.subtitle_url, "vtt", referer=self.subtitle_referer)
        return build_subs_playlist(vtt)

    def _rewrite(self, text: str, base_url: str, referer: str | None = None) -> str:
        # Master playlist ise URL'ler alt-playlist (m3u8); media playlist ise segment (ts).
        # Dikkat: media playlist'lerde '#EXT-X-MEDIA-SEQUENCE' var → sadece STREAM-INF'e bak.
        # referer alt istekler için devralınır (çok-kaynaklı birleştirmede kritik).
        is_master = "#EXT-X-STREAM-INF" in text
        seg_kind = "m3u8" if is_master else "ts"
        inject_subs = is_master and bool(self.subtitle_url)

        out = []
        for line in text.splitlines():
            if line.startswith("#EXT-X-STREAM-INF") and inject_subs:
                if "SUBTITLES=" not in line:
                    line = line.rstrip() + ',SUBTITLES="subs"'
                out.append(line)
            elif line.startswith("#"):
                line = re.sub(
                    r'URI="([^"]+)"',
                    lambda m: 'URI="' + self.proxied(
                        urljoin(base_url, m.group(1)), "m3u8", referer=referer) + '"',
                    line,
                )
                out.append(line)
            elif line.strip():
                out.append(self.proxied(
                    urljoin(base_url, line.strip()), seg_kind, referer=referer))
            else:
                out.append(line)

        if inject_subs:
            media = ('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Türkçe",'
                     'LANGUAGE="tr",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,'
                     f'URI="{self.base}/subs.m3u8"')
            # #EXTM3U'dan hemen sonra ekle
            for i, ln in enumerate(out):
                if ln.startswith("#EXTM3U"):
                    out.insert(i + 1, media)
                    break
            else:
                out.insert(0, media)
        return "\n".join(out)

    def _handler(proxy):
        session = proxy.session
        # Oynatıcının segmenti/playlist'i yarıda bırakması (seek, kapatma, sonraki
        # segmente geçiş) socket'i resetler — bunlar normal, traceback basmayalım.
        _CONN_ERR = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # sessiz
                pass

            def handle_one_request(self):
                try:
                    super().handle_one_request()
                except _CONN_ERR:
                    self.close_connection = True

            def _fetch(self, real, timeout, stream=False, referer=None):
                return proxy._client.get(
                    real,
                    # Origin şart: bazı CDN'ler onsuz sahte 522 dönüyor
                    # (bkz. network.media_headers).
                    headers={"User-Agent": session.user_agent,
                             **media_headers(referer or proxy.referer)},
                    cookies=session.cookies,
                    timeout=timeout,
                    stream=stream,
                )

            def _safe_write(self, body):
                try:
                    self.wfile.write(body)
                except _CONN_ERR:
                    pass

            def do_GET(self):
                parsed = urlparse(self.path)

                # hls.js kütüphanesi (yerel kopya; yoksa CDN'e yönlendir)
                if parsed.path == "/hls.js":
                    js = _hls_js()
                    if js:
                        self.send_response(200)
                        self.send_header("Content-Type",
                                         "application/javascript; charset=utf-8")
                        self.send_header("Content-Length", str(len(js)))
                        self.send_header("Cache-Control", "max-age=86400")
                        self.end_headers()
                        self._safe_write(js)
                    else:
                        self.send_response(302)
                        self.send_header("Location", _HLS_CDN)
                        self.end_headers()
                    return

                # Tarayıcı oynatıcı sayfası (hls.js)
                if parsed.path == "/player.html":
                    q = parse_qs(parsed.query)
                    src = _unb64(q["u"][0]) if "u" in q else ""
                    title = _unb64(q["t"][0]) if "t" in q else "video"
                    try:
                        resume = float(q["s"][0]) if "s" in q else 0.0
                    except ValueError:
                        resume = 0.0
                    body = proxy._player_page(src, title, resume).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._safe_write(body)
                    return

                # Altyazı hizalaması: tarayıcı ölçüm bitene kadar birkaç saniyede
                # bir buraya bakar. Ölçüm arka planda sürdüğü için oynatma hiç
                # beklemez; sonuç gelince cue'lar yerinde kaydırılır.
                if parsed.path == "/subsync":
                    body = json.dumps(proxy.subsync).encode()
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self._safe_write(body)
                    return

                # Sonraki bölüm: tarayıcı (bölüm bitince ya da ⏭ düğmesi) burayı
                # çağırır; advance() sıradaki bölümü aynı proxy'de çözer. Ağ işi
                # birkaç saniye sürebilir — tarayıcı bu isteği bekler.
                if parsed.path == "/next":
                    result = None
                    if proxy.next_handler:
                        try:
                            result = proxy.next_handler()
                        except Exception as e:
                            body = json.dumps({"error": str(e)}).encode()
                            self.send_response(200)
                            self.send_header("Content-Type",
                                             "application/json; charset=utf-8")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self._safe_write(body)
                            return
                    if not result:
                        self.send_response(204)        # başka bölüm yok
                        self.end_headers()
                        return
                    body = json.dumps({
                        "src": result["src"],
                        "title": result.get("title", ""),
                        "hasNext": bool(result.get("hasNext")),
                        "gen": result.get("gen", 0),
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._safe_write(body)
                    return

                # Kaldığın yerden devam: tarayıcı birkaç saniyede bir buraya (currentTime,
                # duration, nesil) bildirir; actions.watch'ın bağladığı callback bunu
                # prefs.json'a yazar. Nesil (g), bu ping'in tarayıcıda HANGİ bölüm
                # yüklüyken gönderildiğini taşır — çağıran (cli._watch_flow) bunu kendi
                # nesil sayacıyla karşılaştırıp bayat ping'leri (bölüm geçişi sırasında
                # gönderilmiş, artık geçersiz) yok sayabilir. Cevap içeriği önemsiz
                # (fire-and-forget), 204 yeterli.
                if parsed.path == "/progress":
                    if proxy.progress_cb:
                        q = parse_qs(parsed.query)
                        try:
                            t = float(q.get("t", ["0"])[0])
                            d = float(q.get("d", ["0"])[0])
                            g = int(q.get("g", ["0"])[0])
                            proxy.progress_cb(t, d, g)
                        except (ValueError, IndexError):
                            pass
                    self.send_response(204)
                    self.end_headers()
                    return

                # Enjekte edilen altyazı media playlist'i
                if parsed.path == "/subs.m3u8" and proxy.subtitle_url:
                    body = proxy._subs_playlist().encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._safe_write(body)
                    return

                # Sentetik (virtual) playlist — çok-kaynaklı birleştirilmiş master/subs
                if parsed.path.startswith("/v."):
                    q = parse_qs(parsed.query)
                    text, kind = proxy._virtual.get(int(q.get("i", ["-1"])[0]), ("", "m3u8"))
                    body = text.encode()
                    if kind == "vtt":   # hizalama sonrasi kaydirilmis altyazi da eslesmeli
                        body = add_timestamp_map(body, proxy.vtt_pts)
                    self.send_response(200 if text else 404)
                    self.send_header("Content-Type",
                                     "application/vnd.apple.mpegurl" if kind == "m3u8"
                                     else "text/vtt; charset=utf-8" if kind == "vtt"
                                     else "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self._safe_write(body)
                    return

                q = parse_qs(parsed.query)
                if "u" not in q:
                    self.send_error(400)
                    return
                real = _unb64(q["u"][0])
                referer = _unb64(q["r"][0]) if "r" in q else None

                # Segment (.ts) = büyük ikili gövde. Tümünü belleğe alıp yazmak yerine
                # parça parça (stream) aktar: oynatıcı beklemeden oynatmaya başlar ve
                # yavaş/büyük segmentte 30sn'lik sabit timeout'a takılmaz.
                if parsed.path.endswith(".ts"):
                    self._stream_segment(real, referer)
                else:
                    self._proxy_playlist(real, parsed, referer)

            def _stream_segment(self, real, referer=None):
                # CDN segmentleri ara sıra tamamen takılıyor (curl 28: <1 byte/sec).
                # Tek takılan segment tüm ffmpeg indirmesini düşürmesin: segmenti
                # tampona alıp, hata olursa taze bağlantıyla birkaç kez yeniden dene.
                data = ctype = None
                for attempt in range(3):
                    r = None
                    t0 = time.monotonic()
                    try:
                        r = self._fetch(real, timeout=60, stream=True, referer=referer)
                        # curl-cffi 4xx/5xx'te hata fırlatmaz. CDN ara sıra sahte
                        # 522/403 HTML'i döndürüyor; bunu 200 video/mp2t diye geçirmek
                        # ExoPlayer'da ölümcül ERROR_CODE_PARSING_CONTAINER_MALFORMED
                        # veriyordu (yeniden deneyince düzelen oynatma hatası).
                        if not 200 <= r.status_code < 300:
                            raise ValueError(f"HTTP {r.status_code}")
                        buf = bytearray()
                        for chunk in r.iter_content(chunk_size=65536):
                            if chunk:
                                buf += chunk
                        if not _looks_like_media(buf):
                            raise ValueError("segment medya değil (boş/HTML)")
                        # bytes(buf) her segmentin TAM bir kopyasını daha çıkarıyordu
                        # (izlerken saniyede birkaç MB boşa kopya); wfile bytearray alır.
                        data = buf
                        ctype = r.headers.get("content-type") or "video/mp2t"
                        # Bazı sağlayıcılar TS segmentlerini .jpg gibi gösterir.
                        # Media3 gerçek gövdeyi görse bile bu MIME tipiyle segmenti
                        # resim olarak sınıflandırıp oynatmayı reddedebilir.
                        if ctype.split(";", 1)[0].strip().lower() in {
                                "image/jpeg", "image/jpg", "image/png",
                                "application/octet-stream"}:
                            ctype = "video/mp2t"
                        proxy._record_bytes(len(data), t0, time.monotonic())
                        break
                    except _CONN_ERR:
                        return                       # istemci gitti → bırak
                    except Exception:
                        if attempt == 2:
                            try:
                                self.send_error(502, "segment fetch failed")
                            except _CONN_ERR:
                                pass
                            return
                        time.sleep(0.5 * (attempt + 1))  # kısa geri çekilme, tekrar dene
                    finally:
                        if r is not None:
                            try:
                                r.close()
                            except Exception:
                                pass

                try:
                    self.send_response(200)
                    self.send_header("Content-Type", ctype or "video/mp2t")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.end_headers()
                    self._safe_write(data)
                except _CONN_ERR:
                    pass

            def _proxy_playlist(self, real, parsed, referer=None):
                r = None
                for attempt in range(3):
                    t0 = time.monotonic()
                    try:
                        r = self._fetch(real, timeout=60, referer=referer)
                        break
                    except Exception as e:
                        if attempt == 2:
                            try:
                                self.send_error(502, str(e))
                            except _CONN_ERR:
                                pass
                            return
                        time.sleep(0.5 * (attempt + 1))

                body = r.content
                proxy._record_bytes(len(body), t0, time.monotonic())
                ct = r.headers.get("content-type", "") or "application/octet-stream"
                low = real.lower()
                if ".m3u8" in low or body[:7] == b"#EXTM3U":
                    body = proxy._rewrite(r.text, real, referer).encode()
                    ct = "application/vnd.apple.mpegurl"
                elif parsed.path.endswith(".vtt") or ".vtt" in low:
                    ct = "text/vtt"
                    body = add_timestamp_map(body, proxy.vtt_pts)

                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self._safe_write(body)

        return Handler
