"""只读内网卡组速览：监听所有网卡，页面仅显示玩家、部落和 8 张卡。"""

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import Request as _HttpRequest, urlopen as _urlopen


_CARD_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")


def _card_host_ok(host) -> bool:
    host = (host or "").lower()
    return host == "royaleapi.com" or host.endswith(".royaleapi.com")


def fetch_card(url):
    """Download one card image; the image CDNs (cdns*.royaleapi.com) send
    Cross-Origin-Resource-Policy, so browsers cannot embed them cross-origin
    directly and we proxy same-origin instead. The CDN paths need no cookies."""
    parts = urlsplit(url)
    if parts.scheme != "https" or not _card_host_ok(parts.netloc):
        return None, None
    req = _HttpRequest(url, headers={
        "User-Agent": _CARD_UA,
        "Referer": "https://royaleapi.com/",
    })
    with _urlopen(req, timeout=10) as resp:
        data = resp.read(2 * 1024 * 1024)
        ctype = resp.headers.get("Content-Type", "image/webp")
    return data, ctype


class QuickViewServer:
    host = "0.0.0.0"

    def __init__(self, port):
        self.port = int(port)
        self._httpd = None
        self._thread = None
        self._lock = threading.Lock()
        # decks: 玩家页最近的多套卡组（第 0 套是最新一把用的），供页面翻页。
        self._data = {"name": "", "clan": "", "status": "", "decks": []}

    @property
    def running(self):
        return self._httpd is not None

    def start(self):
        if self._httpd is not None:
            return
        quick_view = self

        class Handler(QuickViewHandler):
            server_view = quick_view

        httpd = ThreadingHTTPServer((self.host, self.port), Handler)
        httpd.daemon_threads = True
        self.port = int(httpd.server_address[1])
        self._httpd = httpd
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="deck-quick-view", daemon=True)
        self._thread.start()

    def stop(self):
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=3)

    def update(self, payload):
        """接收 /royaleapi/deck 的原始成功响应，只保留速览需要的字段。"""
        matched = payload.get("matched") or {}
        clan = matched.get("clan") or {}
        deck = payload.get("deck") or {}
        raw_cards = deck.get("cards") if isinstance(deck, dict) else deck
        raw_decks = payload.get("decks")
        if not isinstance(raw_decks, list) or not raw_decks:
            raw_decks = [raw_cards] if raw_cards else []
        decks = []
        for src_deck in raw_decks[:6]:
            cards = src_deck.get("cards") if isinstance(src_deck, dict) else src_deck
            conv = []
            for card in (cards or [])[:8]:
                if isinstance(card, dict):
                    name = str(card.get("name") or "")
                    image = str(card.get("src") or "")
                else:
                    name = str(card)
                    image = ""
                if image:
                    image = urljoin("https://royaleapi.com", image)
                    if urlsplit(image).scheme not in ("http", "https"):
                        image = ""
                if image:
                    # Same-origin proxy URL: direct royaleapi images are
                    # refused by their Cross-Origin-Resource-Policy header.
                    image = "/card?u=" + quote(image, safe="")
                conv.append({"name": name, "src": image})
            if conv:
                decks.append(conv)
        data = {
            "name": str(matched.get("name") or payload.get("query") or ""),
            "clan": str(clan.get("name") or "") if isinstance(clan, dict) else str(clan),
            "decks": decks,
            "status": str(payload.get("status") or ""),
        }
        with self._lock:
            old = self._data
            # 已显示完整卡组时，任何无卡组的更新（查询中占位、失败、误识别
            # 名字触发的新查询）都不冲掉它；带卡组的新结果才整体替换。
            if old["decks"] and not data["decks"]:
                return
            self._data = data

    def snapshot(self):
        with self._lock:
            data = self._data
            return {"name": data["name"], "clan": data["clan"],
                    "status": data["status"],
                    "decks": [[dict(card) for card in d] for d in data["decks"]]}

    def state_json(self) -> str:
        return json.dumps(self.snapshot(), ensure_ascii=True)

    def render(self):
        data = self.snapshot()
        cards = []
        if not data["decks"] and data["name"]:
            # Named but no deck yet: show the streamed lookup stage.
            cards.append('<div class="pending">%s</div>' % html.escape(
                data["status"] or "查询中…"))
        for card in (data["decks"][0] if data["decks"] else [])[:8]:
            name = html.escape(card["name"])
            image = ""
            if card["src"]:
                image = '<img src="%s" alt="%s" loading="eager">' % (
                    html.escape(card["src"], quote=True), name)
            cards.append('<figure class="card">%s<figcaption>%s</figcaption></figure>'
                         % (image, name))
        return PAGE_TEMPLATE % {
            "name": html.escape(data["name"]),
            "clan": html.escape(data["clan"]),
            "page": ('<span class="cur">1</span><span class="bar"></span>'
                     '<span class="tot">%d</span>' % len(data["decks"])) if data["decks"] else "",
            "navhidden": "" if data["decks"] else " hidden",
            "nextdis": "" if len(data["decks"]) > 1 else " disabled",
            "cards": "".join(cards),
        }


class QuickViewHandler(BaseHTTPRequestHandler):
    server_view = None
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/state.json":
            body = self.server_view.state_json().encode("utf-8")
            ctype = "application/json"
            cache = "no-store"
        elif path == "/":
            body = self.server_view.render().encode("utf-8")
            ctype = "text/html; charset=utf-8"
            cache = "no-store"
        elif path == "/card":
            target = ""
            for chunk in urlsplit(self.path).query.split("&"):
                key, _, val = chunk.partition("=")
                if key == "u":
                    target = unquote(val)
                    break
            try:
                data, ctype = fetch_card(target) if target else (None, None)
            except Exception:
                data, ctype = None, None
            if not data:
                self.send_error(404)
                return
            body, ctype, cache = data, ctype, "max-age=86400"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


PAGE_TEMPLATE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Deck</title>
<style>
*{box-sizing:border-box}html,body{margin:0;height:100%%;background:#090d12;color:#f5f7fa;overflow:hidden}
body{font-family:Arial,"Microsoft YaHei",sans-serif}
/* Fixed-size stage scaled to fit the real viewport: the whole deck always
   stays fully visible, however small the display slot is. */
main{position:absolute;left:0;top:0;transform-origin:0 0;width:900px;padding:20px;display:flex;flex-direction:column}
/* Tall layout: one header row — < button | [name+clan stacked, right-aligned |
   page number] | > button — with the deck grid below. */
.cards{order:2;margin-top:18px;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
.who{order:1;display:flex;align-items:center;justify-content:center;gap:12px}
.id{display:flex;align-items:center;gap:14px;min-width:0}
.nc{display:flex;flex-direction:column;align-items:flex-end;min-width:0;text-align:right}
.nc h1{margin:0;font-size:40px;line-height:1.2;overflow-wrap:anywhere}
.nc .clan{min-height:1.4em;margin:6px 0 0;color:#aebdce;font-size:22px;overflow-wrap:anywhere}
.page{flex:0 0 auto;display:flex;flex-direction:column;align-items:center;gap:3px;color:#aebdce}
.page .cur{font-size:22px;line-height:1;color:#f5f7fa}
.page .bar{width:22px;height:2px;background:#3a4656}
.page .tot{font-size:14px;line-height:1}
.nav{flex:0 0 auto;width:44px;height:56px;padding:0;border:none;background:none;color:#aebdce;cursor:pointer;display:flex;align-items:center;justify-content:center}
.nav svg{width:26px;height:26px;display:block}
.nav:disabled{opacity:.25;cursor:default}
.card{min-width:0;margin:0}.card img{display:block;width:100%%;aspect-ratio:5/6;object-fit:contain}
figcaption{overflow:hidden;text-align:center;color:#e6edf3;font-size:14px;line-height:1.25}
.cards .pending{grid-column:1/-1;text-align:center;color:#aebdce;font-size:18px;padding:40px 0}
/* Wider than tall: who is the left column — name+clan at the top
   (left-aligned), the pager (上, page, 下) pinned to the column bottom;
   the cards grid fills the rest on the right. */
@media (orientation:landscape){
main{width:1240px;flex-direction:row;align-items:stretch;gap:18px}
.who{flex:0 0 auto;width:280px;margin-top:0;flex-direction:column;align-items:stretch;justify-content:flex-start;container-type:size}
.id{display:contents}
.nc{order:1;align-items:flex-start;width:100%%;text-align:left}
.nc h1{font-size:34px}
.nc .clan{margin-top:10px;font-size:20px}
.nav{order:2;width:100%%;flex:1;align-items:center}
/* cqh: pager icons and page number scale with the column height, keeping
   their relative sizes constant; the px values are the fallback. */
.nav svg{width:7cqh;height:7cqh;margin:0 auto;transform:rotate(90deg)}
.page{order:3;width:100%%;margin:0;flex:1;flex-direction:row;align-items:center;justify-content:center}
.page .bar{display:none}
.page .cur{font-size:10cqh}
.page .cur::after{content:"/";margin:0 9px;color:#aebdce;font-size:9cqh}
.page .tot{font-size:9cqh}
.nav.next{order:4}
.cards{order:1;flex:1;width:auto;margin-top:0}
}
</style>
</head>
<body><main id="stage">
<div class="who">
<button class="nav prev" id="prev"%(navhidden)s disabled><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M15 5l-7 7 7 7" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg></button><div class="id"><div class="nc">
<h1 id="pname">%(name)s</h1>
<div class="clan" id="pclan">%(clan)s</div>
</div><div class="page" id="ppage">%(page)s</div>
</div><button class="nav next" id="next"%(navhidden)s%(nextdis)s><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 5l7 7-7 7" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
</div><div class="cards" id="pcards">%(cards)s</div>
</main>
<script>
(function(){
  var st=document.getElementById('stage');
  function fit(){
    var w=window.innerWidth,h=window.innerHeight;
    if(!w||!h)return;
    st.style.transform='none';
    var sw=st.offsetWidth,sh=st.offsetHeight;
    if(!sw||!sh)return;
    var s=Math.min(w/sw,h/sh,1);
    st.style.transform='translate('+((w-sw*s)/2)+'px,'+((h-sh*s)/2)+'px) scale('+s+')';
  }
  window.addEventListener('resize',fit);
  if(window.visualViewport)window.visualViewport.addEventListener('resize',fit);
  window.addEventListener('load',fit);
  setInterval(fit,200);
  fit();

  // Poll the snapshot instead of reloading the page: a full reload re-runs
  // fit() from the unscaled layout, which shows as a size jitter on the
  // phone every refresh. In-place updates keep the scale applied.
  function card(c){
    var fig=document.createElement('figure');
    fig.className='card';
    if(c.src){
      var im=document.createElement('img');
      im.src=c.src;im.alt=c.name||'';im.loading='eager';
      fig.appendChild(im);
    }
    var cap=document.createElement('figcaption');
    cap.textContent=c.name||'';
    fig.appendChild(cap);
    return fig;
  }
  // decks[0] is what the latest battle used; the player often rotates a few
  // maxed decks, so the page keeps all of them and flips locally — flipping
  // never touches the data, so the poll dedupe (lastSig) leaves it alone.
  var decks=[],deckIdx=0;
  var prevBtn=document.getElementById('prev'),nextBtn=document.getElementById('next');
  function renderDeck(){
    var box=document.getElementById('pcards');
    var fresh=document.createDocumentFragment();
    (decks[deckIdx]||[]).forEach(function(c){fresh.appendChild(card(c));});
    box.innerHTML='';
    box.appendChild(fresh);
    var pg=document.getElementById('ppage');
    pg.innerHTML='';
    if(decks.length){
      var cur=document.createElement('span');cur.className='cur';cur.textContent=deckIdx+1;
      var bar=document.createElement('span');bar.className='bar';
      var tot=document.createElement('span');tot.className='tot';tot.textContent=decks.length;
      pg.appendChild(cur);pg.appendChild(bar);pg.appendChild(tot);
    }
    prevBtn.hidden=false;nextBtn.hidden=false;
    prevBtn.disabled=deckIdx<=0;
    nextBtn.disabled=deckIdx>=decks.length-1;
    fit();
  }
  var lastSig=null;
  function apply(d){
    var sig=JSON.stringify(d);
    if(sig===lastSig)return;
    lastSig=sig;
    document.getElementById('pname').textContent=d.name||'';
    document.getElementById('pclan').textContent=d.clan||'';
    decks=d.decks||[];
    deckIdx=0;
    if(!decks.length&&d.name){
      // Named but no deck yet: show the streamed lookup stage.
      var p=document.createElement('div');
      p.className='pending';
      p.textContent=d.status||'查询中…';
      var box=document.getElementById('pcards');
      box.innerHTML='';
      box.appendChild(p);
      document.getElementById('ppage').textContent='';
      prevBtn.hidden=true;nextBtn.hidden=true;
      prevBtn.disabled=true;nextBtn.disabled=true;
      fit();
      return;
    }
    renderDeck();
  }
  prevBtn.addEventListener('click',function(){
    if(deckIdx>0){deckIdx--;renderDeck();}
  });
  nextBtn.addEventListener('click',function(){
    if(deckIdx<decks.length-1){deckIdx++;renderDeck();}
  });
  function poll(){
    fetch('/state.json',{cache:'no-store'})
      .then(function(r){return r.json();})
      .then(apply)
      .catch(function(){});
  }
  setInterval(poll,1000);
  poll();
})();
</script></body>
</html>
"""
