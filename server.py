#!/usr/bin/env python3
"""
Сервер «Люмена».

Отдаёт файлы проекта и работает прокси для браузера внутри системы.

Зачем прокси. Google, YouTube и многие другие сайты запрещают показ в рамке
(X-Frame-Options, frame-ancestors) — это их защита, обойти её в браузере нельзя.
Прокси решает иначе: сервер сам скачивает страницу, убирает запрещающие
заголовки, подставляет <base> и отдаёт страницу как свою. Для рамки она
становится своей, поэтому показывается.

Запуск: python3 server.py [порт]
"""

import concurrent.futures
import errno
import gzip
import html as html_mod
import http.cookiejar
import json
import os
import re
import socket
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import zlib
import struct
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

# Автоматический DNS-резерв: если локальный DNS роутера даёт сбой (11001),
# сервер автоматически резолвит адреса через надёжные публичные DNS (8.8.8.8, 77.88.8.8, 1.1.1.1)
_orig_getaddrinfo = socket.getaddrinfo
_DNS_CACHE = {}

def _custom_dns_lookup(host, dns_servers=('8.8.8.8', '77.88.8.8', '1.1.1.1')):
    if not host or re.match(r'^\d+\.\d+\.\d+\.\d+$', host) or ':' in host:
        return []
    query = b'\xaa\xbb\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00'
    for part in host.split('.'):
        query += struct.pack('!B', len(part)) + part.encode('ascii', errors='ignore')
    query += b'\x00\x00\x01\x00\x01'
    
    for dns_ip in dns_servers:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1.2)
            sock.sendto(query, (dns_ip, 53))
            data, _ = sock.recvfrom(1024)
            sock.close()
            idx = 12
            while idx < len(data) and data[idx] != 0:
                idx += 1 + data[idx]
            idx += 5
            ips = []
            while idx + 10 <= len(data):
                if data[idx] & 0xc0 == 0xc0:
                    idx += 2
                else:
                    while idx < len(data) and data[idx] != 0:
                        idx += 1 + data[idx]
                    idx += 1
                if idx + 10 > len(data): break
                rtype, rclass, ttl, rdlen = struct.unpack('!HHIH', data[idx:idx+10])
                idx += 10
                if rtype == 1 and rdlen == 4 and idx + 4 <= len(data):
                    ips.append(socket.inet_ntoa(data[idx:idx+4]))
                idx += rdlen
            if ips: return ips
        except Exception:
            continue
    return []

def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    try:
        return _orig_getaddrinfo(host, port, family, type, proto, flags)
    except socket.gaierror:
        pass
    if host in _DNS_CACHE:
        return _orig_getaddrinfo(_DNS_CACHE[host], port, family, type, proto, flags)
    ips = _custom_dns_lookup(host)
    if ips:
        _DNS_CACHE[host] = ips[0]
        return _orig_getaddrinfo(ips[0], port, family, type, proto, flags)
    return _orig_getaddrinfo(host, port, family, type, proto, flags)

socket.getaddrinfo = _patched_getaddrinfo

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 12000

# Заголовки, которые мешают показу в рамке или ломают прокси.
STRIP_HEADERS = {
    'x-frame-options', 'content-security-policy', 'content-security-policy-report-only',
    'strict-transport-security', 'cross-origin-opener-policy', 'cross-origin-embedder-policy',
    'cross-origin-resource-policy', 'permissions-policy', 'report-to', 'nel',
    'content-disposition', 'content-length', 'transfer-encoding', 'connection',
    'content-encoding', 'alt-svc', 'public-key-pins', 'expect-ct',
}

# Адреса, куда прокси ходить не должен (защита от доступа к внутренней сети).
BLOCKED_HOSTS = re.compile(
    r'^(localhost|.*\.local|.*\.internal|.*\.localhost|'
    r'127\.|10\.|192\.168\.|169\.254\.|172\.(1[6-9]|2\d|3[01])\.|'
    r'0\.|\[?::1\]?|metadata\.google\.internal)$', re.I)

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')

# Вставляется в каждую проксированную страницу. Перехватывает переходы по
# ссылкам и отправку форм, чтобы они снова шли через прокси, а не напрямую.
BOOTSTRAP = """<script>
(function(){
  var P='/__proxy?u=';
  function abs(u){ try { return new URL(u, document.baseURI).href; } catch(e){ return null; } }
  function unwrap(u){
    if(!u) return u;
    try {
      var o = new URL(u, document.baseURI);
      if(o.pathname === '/url' && o.searchParams.has('q')) {
        return o.searchParams.get('q');
      }
      if(o.pathname === '/url' && o.searchParams.has('url')) {
        return o.searchParams.get('url');
      }
      return o.href;
    } catch(e){
      return u;
    }
  }
  function viaProxy(u){
    if(!u) return false;
    if(/^(mailto:|tel:|javascript:|data:|blob:|#)/i.test(u)) return false;
    var target = unwrap(u);
    var a = abs(target); if(!a) return false;
    if(!/^https?:/i.test(a)) return false;
    location.href = P + encodeURIComponent(a);
    return true;
  }
  function fixTarget(n){
    if(!n || !n.getAttribute) return;
    if(n.getAttribute('target') && n.getAttribute('target') !== '_self') {
      n.setAttribute('target', '_self');
    }
  }
  document.addEventListener('pointerdown', function(e){
    var n=e.target;
    while(n && n.tagName!=='A') n=n.parentNode;
    fixTarget(n);
  }, true);
  document.addEventListener('mousedown', function(e){
    var n=e.target;
    while(n && n.tagName!=='A') n=n.parentNode;
    fixTarget(n);
  }, true);
  document.addEventListener('click', function(e){
    var n=e.target;
    while(n && n.tagName!=='A') n=n.parentNode;
    if(!n || !n.getAttribute) return;
    fixTarget(n);
    var h=n.getAttribute('href');
    if(h===null) return;
    if(viaProxy(h)) { e.preventDefault(); e.stopPropagation(); }
  }, true);
  document.addEventListener('submit', function(e){
    var f=e.target; if(!f || f.tagName!=='FORM') return;
    var action=f.getAttribute('action') || document.baseURI;
    var q=new URLSearchParams(new FormData(f)).toString();
    if(!q) return;
    var a=abs(action); if(!a) return;
    e.preventDefault();
    location.href = P + encodeURIComponent(a + (a.indexOf('?')<0?'?':'&') + q);
  }, true);
  window.open = function(u){
    if(u) viaProxy(u);
    return window;
  };
  try {
    var origPush = history.pushState, origRepl = history.replaceState;
    history.pushState = function(s, t, u){ try { return origPush.call(history, s, t, u); } catch(e){} };
    history.replaceState = function(s, t, u){ try { return origRepl.call(history, s, t, u); } catch(e){} };
  } catch(e){}
  window.addEventListener('error', function(){}, true);
})();
</script>"""


YOUTUBE_HTML = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer-when-downgrade">
<title>YouTube — Люмен</title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  body{background:#0f0f0f;color:#f1f1f1;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;padding-bottom:40px}
  header{position:sticky;top:0;z-index:100;background:rgba(15,15,15,0.96);backdrop-filter:blur(10px);border-bottom:1px solid #272727;display:flex;align-items:center;justify-content:space-between;gap:16px;padding:12px 20px}
  .logo{display:flex;align-items:center;gap:8px;font-weight:700;font-size:18px;color:#fff;text-decoration:none;letter-spacing:-0.5px}
  .logo-icon{width:28px;height:20px;background:#ff0000;border-radius:6px;display:flex;align-items:center;justify-content:center}
  .logo-icon svg{width:12px;height:12px;fill:#fff;margin-left:2px}
  .search-wrap{display:flex;align-items:center;flex:1;max-width:600px;margin:0 12px}
  .search-box{display:flex;width:100%;border:1px solid #303030;border-radius:40px;overflow:hidden;background:#121212}
  .search-box input{flex:1;background:transparent;border:none;padding:10px 16px;color:#fff;font-size:14px;outline:none}
  .search-box button{background:#222;border:none;border-left:1px solid #303030;color:#aaa;padding:0 18px;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:background .2s}
  .search-box button:hover{background:#333;color:#fff}
  .extra-links{display:flex;gap:8px}
  .rutube-btn{background:#1e293b;color:#38bdf8;border:1px solid #334155;padding:6px 12px;border-radius:20px;font-size:12px;font-weight:600;text-decoration:none;display:flex;align-items:center;gap:6px;transition:all .2s}
  .rutube-btn:hover{background:#0284c7;color:#fff}
  
  .container{max-width:1280px;margin:0 auto;padding:20px}
  .player-section{background:#000;border-radius:16px;overflow:hidden;box-shadow:0 8px 30px rgba(0,0,0,0.6);margin-bottom:24px;border:1px solid #272727}
  .player-box{position:relative;width:100%;padding-top:56.25%}
  .player-box iframe{position:absolute;top:0;left:0;width:100%;height:100%;border:none}
  .player-meta{padding:16px 20px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;background:#181818}
  .current-title{font-size:16px;font-weight:600;color:#fff}
  .status-badge{font-size:12px;color:#22c55e;display:flex;align-items:center;gap:6px;background:rgba(34,197,94,0.12);padding:4px 10px;border-radius:12px}

  .chips{display:flex;gap:10px;overflow-x:auto;padding-bottom:12px;margin-bottom:20px}
  .chip{background:#272727;color:#f1f1f1;border:none;padding:8px 16px;border-radius:18px;font-size:13px;font-weight:500;cursor:pointer;white-space:nowrap;transition:background .2s}
  .chip:hover,.chip.active{background:#fff;color:#000}

  .section-title{font-size:18px;font-weight:700;margin-bottom:16px;display:flex;align-items:center;gap:8px}
  .grid{display:grid;grid-template-columns:repeat(auto-fill, minmax(260px, 1fr));gap:20px}
  .card{background:#181818;border-radius:12px;overflow:hidden;cursor:pointer;border:1px solid #262626;transition:transform .18s,border-color .18s,box-shadow .18s;display:flex;flex-direction:column}
  .card:hover{transform:translateY(-4px);border-color:#555;box-shadow:0 10px 24px rgba(0,0,0,0.5)}
  .card-thumb{position:relative;width:100%;padding-top:56.25%;background:#000}
  .card-thumb img{position:absolute;top:0;left:0;width:100%;height:100%;object-fit:cover}
  .duration{position:absolute;bottom:8px;right:8px;background:rgba(0,0,0,0.8);color:#fff;font-size:11px;font-weight:600;padding:2px 6px;border-radius:4px}
  .card-body{padding:12px;display:flex;flex-direction:column;gap:6px;flex:1}
  .card-title{font-size:14px;font-weight:600;line-height:1.3;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
  .card-channel{font-size:12px;color:#aaa}
  .direct-btn{background:rgba(255,255,255,0.08);color:#fff;text-decoration:none;padding:5px 12px;border-radius:6px;font-size:12px;font-weight:600;display:inline-flex;align-items:center;gap:6px;transition:background .15s;border:1px solid rgba(255,255,255,0.14)}
  .direct-btn:hover{background:rgba(255,255,255,0.2);color:#fff}
  .loading-msg{grid-column:1/-1;text-align:center;padding:48px 20px;color:#aaa;font-size:15px;line-height:1.6}
  .spinner{width:36px;height:36px;border:3px solid #333;border-top-color:#ff0000;border-radius:50%;animation:spin 0.8s linear infinite;margin:0 auto 16px}
  @keyframes spin{to{transform:rotate(360deg)}}
</style>
</head>
<body>
  <header>
    <a href="/__youtube" class="logo">
      <div class="logo-icon"><svg viewBox="0 0 24 24"><polygon points="8,5 19,12 8,19"></polygon></svg></div>
      <span>YouTube</span>
    </a>
    <div class="search-wrap">
      <form class="search-box" id="searchForm" onsubmit="event.preventDefault();doSearch();">
        <input type="text" id="searchInput" placeholder="Поиск на YouTube или ссылка на ролик..." value="{{QUERY}}">
        <button type="submit" title="Найти">
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>
        </button>
      </form>
    </div>
    <div class="extra-links">
      <a href="https://rutube.ru/" class="rutube-btn">📺 RuTube</a>
    </div>
  </header>

  <div class="container">
    <div class="player-section">
      <div class="player-box">
        <iframe id="mainPlayer" src="https://www.youtube-nocookie.com/embed/{{VIDEO_ID}}?autoplay=1"
                allow="autoplay; fullscreen; encrypted-media; picture-in-picture"
                referrerpolicy="no-referrer-when-downgrade" allowfullscreen></iframe>
      </div>
      <div class="player-meta">
        <span class="current-title" id="playerTitle">Сейчас играет</span>
        <div style="display:flex;align-items:center;gap:10px">
          <a id="directBtn" href="https://www.youtube-nocookie.com/embed/{{VIDEO_ID}}?autoplay=1" class="direct-btn">⛶ Смотреть напрямую</a>
          <span class="status-badge"><span style="width:6px;height:6px;border-radius:50%;background:#22c55e"></span>Стабильный плеер</span>
        </div>
      </div>
    </div>

    <div class="chips">
      <button class="chip active" data-cat="all" onclick="filterCat('all')">Все</button>
      <button class="chip" data-cat="music" onclick="filterCat('music')">Музыка</button>
      <button class="chip" data-cat="trends" onclick="filterCat('trends')">Тренды</button>
      <button class="chip" data-cat="relax" onclick="filterCat('relax')">Природа & Релакс</button>
      <button class="chip" data-cat="games" onclick="filterCat('games')">Игры & Фильмы</button>
    </div>

    <div class="section-title" id="sectionTitle">🔥 Популярные видео</div>
    <div class="grid" id="videoGrid"></div>
  </div>

<script>
const VIDEOS = [
  { id: 'dQw4w9WgXcQ', t: 'Rick Astley - Never Gonna Give You Up', ch: 'Rick Astley', d: '3:33', c: 'music' },
  { id: 'jfKfPfyJRdk', t: 'Lofi Hip Hop Radio - Beats to Relax/Study to', ch: 'Lofi Girl', d: 'LIVE', c: 'music' },
  { id: 'fJ9rUzIMcZQ', t: 'Queen - Bohemian Rhapsody (Official Video)', ch: 'Queen Official', d: '5:59', c: 'music' },
  { id: 'UDVtMYqUAyw', t: 'Interstellar Main Theme - Hans Zimmer', ch: 'Hans Zimmer', d: '4:56', c: 'music' },
  { id: 'LXb3EKWsInQ', t: 'Campfire by the River 4K - Relaxing Nature', ch: 'Calm Sound', d: '3:00:00', c: 'relax' },
  { id: 'aqz-KE-bpKQ', t: 'Big Buck Bunny 4K 60fps Ultra HD', ch: 'Blender Studio', d: '10:34', c: 'trends' },
  { id: 'N_x_jRZZtps', t: 'Minecraft - 15th Anniversary Official Animation', ch: 'Minecraft', d: '1:45', c: 'games' },
  { id: '8X2kIfS6fb8', t: 'Cyberpunk 2077 - Phantom Liberty Official Trailer', ch: 'Cyberpunk 2077', d: '2:31', c: 'games' },
  { id: 'L_LUpnjgPso', t: 'Earth from Space - 4K ISS Live Stream', ch: 'Space Videos', d: 'LIVE', c: 'relax' },
  { id: '2Vv-BfVoq4g', t: 'Ed Sheeran - Perfect (Official Music Video)', ch: 'Ed Sheeran', d: '4:39', c: 'music' },
  { id: 'kJQP7kiw5Fk', t: 'Luis Fonsi - Despacito ft. Daddy Yankee', ch: 'Luis Fonsi', d: '4:41', c: 'music' },
  { id: 'hTWKbfoikeg', t: 'Nirvana - Smells Like Teen Spirit', ch: 'Nirvana', d: '4:38', c: 'music' }
];

let curCat = 'all';

function play(id, title) {
  const p = document.getElementById('mainPlayer');
  p.src = 'https://www.youtube-nocookie.com/embed/' + id + '?autoplay=1';
  document.getElementById('playerTitle').textContent = title || 'Воспроизведение';
  const dBtn = document.getElementById('directBtn');
  if (dBtn) dBtn.href = 'https://www.youtube-nocookie.com/embed/' + id + '?autoplay=1';
  try {
    const url = new URL(location.href);
    url.searchParams.set('v', id);
    history.replaceState(null, '', url.pathname + url.search);
  } catch(e) {}
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function renderVideos(list) {
  const g = document.getElementById('videoGrid');
  g.innerHTML = '';
  if (!list || !list.length) {
    g.innerHTML = '<div class="loading-msg">Ничего не найдено. Попробуйте другой запрос.</div>';
    return;
  }
  list.forEach(v => {
    const card = document.createElement('div');
    card.className = 'card';
    card.onclick = () => play(v.id, v.t);
    card.innerHTML = 
      '<div class="card-thumb">' +
        '<img src="https://i.ytimg.com/vi/' + v.id + '/mqdefault.jpg" alt="" loading="lazy">' +
        '<span class="duration">' + (v.d || 'HD') + '</span>' +
      '</div>' +
      '<div class="card-body">' +
        '<div class="card-title">' + v.t + '</div>' +
        '<div class="card-channel">' + v.ch + '</div>' +
      '</div>';
    g.appendChild(card);
  });
}

function filterCat(c) {
  curCat = c;
  document.querySelectorAll('.chip').forEach(b => {
    b.classList.toggle('active', b.getAttribute('data-cat') === c);
  });
  if (c === 'all') {
    document.getElementById('sectionTitle').textContent = '🔥 Популярные видео';
    renderVideos(VIDEOS);
  } else if (c === 'music') {
    doSearch('музыка клипы', true);
  } else if (c === 'trends') {
    doSearch('тренды ютуб', true);
  } else if (c === 'relax') {
    doSearch('relax nature 4k', true);
  } else if (c === 'games') {
    doSearch('новые трейлеры игр', true);
  }
}

async function doSearch(overrideQ, keepPlaying) {
  const input = document.getElementById('searchInput');
  const q = (overrideQ !== undefined ? overrideQ : input.value).trim();
  if (!q) return;
  input.value = q;

  const m = q.match(/(?:youtu\.be\/|youtube\.com\/(?:watch\?(?:[^#]*&)?v=|shorts\/|v\/|embed\/))([\w-]{6,})/);
  if (m) {
    play(m[1], 'Видео из ссылки');
    return;
  }

  const titleEl = document.getElementById('sectionTitle');
  titleEl.textContent = '🔍 Поиск: ' + q;

  const g = document.getElementById('videoGrid');
  g.innerHTML = '<div class="loading-msg"><div class="spinner"></div>Поиск видео на YouTube...</div>';

  try {
    const url = new URL(location.href);
    url.searchParams.set('q', q);
    history.replaceState(null, '', url.pathname + url.search);
  } catch(e) {}

  try {
    const resp = await fetch('/__youtube_search?q=' + encodeURIComponent(q));
    const items = await resp.json();
    if (items && items.length > 0) {
      renderVideos(items);
      if (!keepPlaying) {
        play(items[0].id, items[0].t);
      }
      return;
    }
  } catch(err) {
    console.error('Search fetch error:', err);
  }

  const filtered = VIDEOS.filter(v => v.t.toLowerCase().includes(q.toLowerCase()) || v.ch.toLowerCase().includes(q.toLowerCase()));
  if (filtered.length) {
    renderVideos(filtered);
    if (!keepPlaying) play(filtered[0].id, filtered[0].t);
  } else {
    g.innerHTML = '<div class="loading-msg">По запросу «' + q + '» ничего не найдено.<br><br>' +
      '<a href="https://rutube.ru/search/?query=' + encodeURIComponent(q) + '" class="rutube-btn" style="display:inline-flex">Искать на RuTube</a></div>';
  }
}

const initialVid = '{{VIDEO_ID}}';
const initialQuery = '{{QUERY}}';

if (initialVid) {
  const found = VIDEOS.find(v => v.id === initialVid);
  if (found) {
    document.getElementById('playerTitle').textContent = found.t;
  } else {
    fetch('/__youtube_search?q=' + encodeURIComponent(initialVid))
      .then(r => r.json())
      .then(items => {
        if (items && items.length && items[0].t) {
          document.getElementById('playerTitle').textContent = items[0].t;
        }
      }).catch(() => {});
  }
}

if (initialQuery) {
  doSearch(initialQuery, !!initialVid);
} else {
  renderVideos(VIDEOS);
}
</script>
</body>
</html>"""


KNOWN_CHANNELS = {
    'самый сахар': {
        'name': 'Самый сахар',
        'handle': '@sugarsvyat',
        'subs': '2,48 млн подписчиков',
        'videos': '430 видео',
        'avatar': 'https://i.ytimg.com/vi/Xu5kVqk6QNA/hqdefault.jpg',
        'desc': 'Официальный канал «Самый сахар»! Сладкие эксперименты, кулинарные челленджи, гигантские конфеты и редкие сладости со всего мира!',
    },
    'mrbeast': {
        'name': 'MrBeast',
        'handle': '@MrBeast',
        'subs': '318 млн подписчиков',
        'videos': '820 видео',
        'avatar': 'https://i.ytimg.com/vi/YwGiP6f-ei8/hqdefault.jpg',
        'desc': 'Официальный русскоязычный дубляж! Самые масштабные челленджи, выживания и невероятные эксперименты.',
    },
    'мистер бист': {
        'name': 'MrBeast',
        'handle': '@MrBeast',
        'subs': '318 млн подписчиков',
        'videos': '820 видео',
        'avatar': 'https://i.ytimg.com/vi/YwGiP6f-ei8/hqdefault.jpg',
        'desc': 'Официальный русскоязычный дубляж! Самые масштабные челленджи, выживания и невероятные эксперименты.',
    },
    'а4': {
        'name': 'А4',
        'handle': '@a4omg',
        'subs': '58 млн подписчиков',
        'videos': '1,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/pIZlew_5c4g/hqdefault.jpg',
        'desc': 'Официальный канал Влада А4! Новые масштабные челленджи, 24 часа, побеги и весёлые пранки.',
    },
    'влад бумага': {
        'name': 'А4',
        'handle': '@a4omg',
        'subs': '58 млн подписчиков',
        'videos': '1,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/pIZlew_5c4g/hqdefault.jpg',
        'desc': 'Официальный канал Влада А4! Новые масштабные челленджи, 24 часа, побеги и весёлые пранки.',
    },
    'куплинов': {
        'name': 'Kuplinov ► Play',
        'handle': '@kuplinovplay',
        'subs': '16,2 млн подписчиков',
        'videos': '7,8 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Канал Kuplinov ► Play. Прохождение самых захватывающих игр, новинки, хорроры, инди и море позитива.',
    },
    'компот': {
        'name': 'Компот',
        'handle': '@kompot',
        'subs': '14,8 млн подписчиков',
        'videos': '3,5 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/aGVRTnZ7Ll8/hqdefault.jpg',
        'desc': 'Официальный канал Компота! Захватывающие приключения в Майнкрафт, деревня жителей, тайны и выживания.',
    },
    'поззи': {
        'name': 'Поззи (Pozzi)',
        'handle': '@PozziGaming',
        'subs': '14,2 млн подписчиков',
        'videos': '3,1 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/UDVtMYqUAyw/hqdefault.jpg',
        'desc': 'Канал Поззи! Весёлый гейминг, Roblox, хорроры, челленджи и смешные прохождения каждый день!',
    },
    'брайн мапс': {
        'name': 'TheBrianMaps',
        'handle': '@TheBrianMaps',
        'subs': '17,5 млн подписчиков',
        'videos': '920 видео',
        'avatar': 'https://i.ytimg.com/vi/trIMQFGfECI/hqdefault.jpg',
        'desc': 'Канал Максима Тарасенко (TheBrianMaps)! Скетчи, пародии, кинематографичные блоги и весёлые ролики.',
    },
    'thebrianmaps': {
        'name': 'TheBrianMaps',
        'handle': '@TheBrianMaps',
        'subs': '17,5 млн подписчиков',
        'videos': '920 видео',
        'avatar': 'https://i.ytimg.com/vi/trIMQFGfECI/hqdefault.jpg',
        'desc': 'Канал Максима Тарасенко (TheBrianMaps)! Скетчи, пародии, кинематографичные блоги и весёлые ролики.',
    },
    'глент': {
        'name': 'ГЛЕНТ',
        'handle': '@vladglent',
        'subs': '22,4 млн подписчиков',
        'videos': '890 видео',
        'avatar': 'https://i.ytimg.com/vi/pIZlew_5c4g/hqdefault.jpg',
        'desc': 'Канал Влада Глента! Экстремальные челленджи, выживания, пранки и крутые видео каждый день!',
    },
    'евгенбро': {
        'name': 'ЕвгенБро',
        'handle': '@EvgenBro',
        'subs': '10,9 млн подписчиков',
        'videos': '2,8 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/ftablN9Lh5o/hqdefault.jpg',
        'desc': 'Канал ЕвгенБро! Лучшие Майнкрафт сериалы, троллинг нубика, ловушки и интересные моды.',
    },
    'дима масленников': {
        'name': 'Дима Масленников',
        'handle': '@dima_maslen',
        'subs': '17,8 млн подписчиков',
        'videos': '650 видео',
        'avatar': 'https://i.ytimg.com/vi/UDVtMYqUAyw/hqdefault.jpg',
        'desc': 'Официальный канал Димы Масленникова! GhostBuster, проверки лайфхаков, прятки и экстремальные выживания.',
    },
    'фиксай': {
        'name': 'FixEye',
        'handle': '@FixEye',
        'subs': '10,2 млн подписчиков',
        'videos': '1,9 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/C6fzjgno8pU/hqdefault.jpg',
        'desc': 'Официальный канал Фиксая! Майнкрафт с модами, выживание, челленджи и анимации с друзьями.',
    },
    'fixeye': {
        'name': 'FixEye',
        'handle': '@FixEye',
        'subs': '10,2 млн подписчиков',
        'videos': '1,9 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/C6fzjgno8pU/hqdefault.jpg',
        'desc': 'Официальный канал Фиксая! Майнкрафт с модами, выживание, челленджи и анимации с друзьями.',
    },
    'эдисон': {
        'name': 'EdisonPts',
        'handle': '@EdisonPts',
        'subs': '15,4 млн подписчиков',
        'videos': '4,6 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Эдисона! Крутые Майнкрафт челленджи, выживания с друзьями, троллинг и приключения каждый день!',
    },
    'edisonpts': {
        'name': 'EdisonPts',
        'handle': '@EdisonPts',
        'subs': '15,4 млн подписчиков',
        'videos': '4,6 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Эдисона! Крутые Майнкрафт челленджи, выживания с друзьями, троллинг и приключения каждый день!',
    },
    'мармок': {
        'name': 'Marmok',
        'handle': '@MrMarmok',
        'subs': '19,1 млн подписчиков',
        'videos': '410 видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Канал Мармока! Баги, приколы, фейлы в самых популярных играх и море юмора.',
    },
    'marmok': {
        'name': 'Marmok',
        'handle': '@MrMarmok',
        'subs': '19,1 млн подписчиков',
        'videos': '410 видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Канал Мармока! Баги, приколы, фейлы в самых популярных играх и море юмора.',
    },
    'вилсаком': {
        'name': 'Wylsacom',
        'handle': '@Wylsacom',
        'subs': '11,3 млн подписчиков',
        'videos': '3,8 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Главный русскоязычный канал о гаджетах, технологиях, смартфонах, авто и новинках Apple.',
    },
    'wylsacom': {
        'name': 'Wylsacom',
        'handle': '@Wylsacom',
        'subs': '11,3 млн подписчиков',
        'videos': '3,8 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Главный русскоязычный канал о гаджетах, технологиях, смартфонах, авто и новинках Apple.',
    },
    'бустер': {
        'name': 'Buster',
        'handle': '@Buster',
        'subs': '4,1 млн подписчиков',
        'videos': '380 видео',
        'avatar': 'https://i.ytimg.com/vi/w-YYftX_7Fg/hqdefault.jpg',
        'desc': 'Канал Славы Бустера! Челленджи, стримы, коллаборации с блогерами и яркие шоу.',
    },
    'exileshow': {
        'name': 'ExileShow',
        'handle': '@ExileShow',
        'subs': '4,8 млн подписчиков',
        'videos': '290 видео',
        'avatar': 'https://i.ytimg.com/vi/bfOdbzR55ys/hqdefault.jpg',
        'desc': 'Канал Ильи Эксайла! Масштабные челленджи, экстремальные шоу, проверки лайфхаков и прятки.',
    },
    'эксайл': {
        'name': 'ExileShow',
        'handle': '@ExileShow',
        'subs': '4,8 млн подписчиков',
        'videos': '290 видео',
        'avatar': 'https://i.ytimg.com/vi/bfOdbzR55ys/hqdefault.jpg',
        'desc': 'Канал Ильи Эксайла! Масштабные челленджи, экстремальные шоу, проверки лайфхаков и прятки.',
    },
    'мамикс': {
        'name': "It's Mamix",
        'handle': '@ItsMamix',
        'subs': '15,2 млн подписчиков',
        'videos': '460 видео',
        'avatar': 'https://i.ytimg.com/vi/O4N4bYrXxuc/hqdefault.jpg',
        'desc': 'Канал Мамикса! Безумные научные эксперименты, 10,000 литров колы, гигантские механизмы и опыты.',
    },
    'хайман': {
        'name': 'HiMan',
        'handle': '@HiMan',
        'subs': '18,5 млн подписчиков',
        'videos': '520 видео',
        'avatar': 'https://i.ytimg.com/vi/pzYPYhz-_8E/hqdefault.jpg',
        'desc': 'Канал Андрея Хаймана! 24 часа выживания, масштабные челленджи и безумные эксперименты.',
    },
    'сливки шоу': {
        'name': 'SlivkiShow',
        'handle': '@SlivkiShow',
        'subs': '20,4 млн подписчиков',
        'videos': '390 видео',
        'avatar': 'https://i.ytimg.com/vi/8JL9wRV-PxE/hqdefault.jpg',
        'desc': 'Канал SlivkiShow! Познавательные лайфхаки, опыты, кот Куки и увлекательные эксперименты.',
    },
    'булкин': {
        'name': 'Bulkin Drive',
        'handle': '@bulkindrive',
        'subs': '5,2 млн подписчиков',
        'videos': '2,4 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/28N99lM6RPg/hqdefault.jpg',
        'desc': 'Официальный канал Булкина! Тест-драйвы, гонки в BeamNG, GTA 5 RP, Forza Horizon и сумасшедшие спуски с гор!',
    },
    'коффи': {
        'name': 'Coffi Channel',
        'handle': '@CoffiChannel',
        'subs': '8,1 млн подписчиков',
        'videos': '3,8 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/wo-L_LviBlA/hqdefault.jpg',
        'desc': 'Официальный канал Coffi! Весёлые катки с друзьями в GTA 5, гонки, челленджи, симуляторы и позитив.',
    },
    'винди': {
        'name': 'windy31',
        'handle': '@windy31',
        'subs': '8,9 млн подписчиков',
        'videos': '5,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/xxzy5fB1un8/hqdefault.jpg',
        'desc': 'Официальный канал Винди! Теории по ФНАФ (FNAF), хорроры, инди-игры, пасхалки и весёлые летсплеи.',
    },
    'винди31': {
        'name': 'windy31',
        'handle': '@windy31',
        'subs': '8,9 млн подписчиков',
        'videos': '5,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/xxzy5fB1un8/hqdefault.jpg',
        'desc': 'Официальный канал Винди! Теории по ФНАФ (FNAF), хорроры, инди-игры, пасхалки и весёлые летсплеи.',
    },
    'windy31': {
        'name': 'windy31',
        'handle': '@windy31',
        'subs': '8,9 млн подписчиков',
        'videos': '5,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/xxzy5fB1un8/hqdefault.jpg',
        'desc': 'Официальный канал Винди! Теории по ФНАФ (FNAF), хорроры, инди-игры, пасхалки и весёлые летсплеи.',
    },
    'лололошка': {
        'name': 'MrLololoshka (Роман Фильченков)',
        'handle': '@MrLololoshka',
        'subs': '10,4 млн подписчиков',
        'videos': '4,1 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/DaqIVz2j6uw/hqdefault.jpg',
        'desc': 'Официальный канал Романа Фильченкова (Лололошка)! Легендарные сюжетные сезоны в Майнкрафт: Последняя Реальность, Идеальный Мир, Голос Времени.',
    },
    'ивангай': {
        'name': 'Ивангай (EeOneGuy)',
        'handle': '@eeoneguy',
        'subs': '17,2 млн подписчиков',
        'videos': '350 видео',
        'avatar': 'https://i.ytimg.com/vi/5Aqc74tZZu0/hqdefault.jpg',
        'desc': 'Легендарный канал Ивангая! Скетчи, челленджи, музыкальные клипы и лучшие моменты YouTube.',
    },
    'данкар': {
        'name': 'Данкар',
        'handle': '@dankar',
        'subs': '4,5 млн подписчиков',
        'videos': '800 видео',
        'avatar': 'https://i.ytimg.com/vi/1WuTQkdAUB0/hqdefault.jpg',
        'desc': 'Официальный канал Богдана Данкара! Эксперименты, распаковки безумных вещей, челленджи и реакция на мемы.',
    },
    'аид': {
        'name': 'Аид [VyacheslavOO]',
        'handle': '@vyacheslavoo',
        'subs': '10,8 млн подписчиков',
        'videos': '5,6 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/vqMLPnGP3IY/hqdefault.jpg',
        'desc': 'Официальный канал Аида! Выживание бомжа в России в Майнкрафт, прятки блоками, ограбления и приключения.',
    },
    'домер': {
        'name': 'Domer Grief',
        'handle': '@domergrief',
        'subs': '4,6 млн подписчиков',
        'videos': '1,9 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/nF0nsDng_68/hqdefault.jpg',
        'desc': 'Канал Домера! Грифер шоу в Майнкрафте, проверка админов на честность, разборки и PvP.',
    },
    'тумка': {
        'name': 'ТУМКА',
        'handle': '@tumka',
        'subs': '3,9 млн подписчиков',
        'videos': '1,4 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/28N99lM6RPg/hqdefault.jpg',
        'desc': 'Официальный канал Тумки! Проверка лайфхаков и мифов Майнкрафта, секретные крафты и выживания.',
    },
    'фрост': {
        'name': 'FROST',
        'handle': '@YURIYFROST',
        'subs': '9,2 млн подписчиков',
        'videos': '2,7 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/wo-L_LviBlA/hqdefault.jpg',
        'desc': 'Официальный канал Юрия Морозилки (Фрост)! Челленджи, игры, смешные влоги и приколы.',
    },
    'демастер': {
        'name': 'Демастер',
        'handle': '@demaster59ru',
        'subs': '4,8 млн подписчиков',
        'videos': '3,3 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/eONKR3-c7QU/hqdefault.jpg',
        'desc': 'Официальный канал Демастера! Майнкрафт мини-игры, BedWars, SkyWars, кастомные карты и командные бои.',
    },
    'мистик': {
        'name': 'MiSTiK и Лаггер',
        'handle': '@mistiklagera',
        'subs': '3,6 млн подписчиков',
        'videos': '2,1 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/05mKoZMgGYo/hqdefault.jpg',
        'desc': 'Легендарный дуэт Мистика и Лаггера! Совместные прохождения карт, троллинг и ностальгия.',
    },
    'шедоупристок': {
        'name': 'ShadowPriestOK',
        'handle': '@shadowpriestok',
        'subs': '5,1 млн подписчиков',
        'videos': '3,2 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/jT3V4vYvA7Y/hqdefault.jpg',
        'desc': 'Канал Евгения Чернявского (ShadowPriestOK)! Майнкрафт апокалипсисы, зомби выживания и моды.',
    },
    'херейд': {
        'name': 'Херейд',
        'handle': '@heraid',
        'subs': '3,4 млн подписчиков',
        'videos': '950 видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Херейда! Угарные летсплеи с командой Эдисона, Майнкрафт и прятки.',
    },
    'натаха': {
        'name': 'Натаха',
        'handle': '@natahadac',
        'subs': '2,7 млн подписчиков',
        'videos': '800 видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Натахи! Приключения в Майнкрафте с Эдисоном и друзьями, весёлые ролики каждый день.',
    },
    'банан': {
        'name': 'Банан',
        'handle': '@bananchik',
        'subs': '3,1 млн подписчиков',
        'videos': '740 видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Банана! Троллинг, майнкрафт челленджи и весёлый контент.',
    },
    'кент': {
        'name': 'Кент',
        'handle': '@kent',
        'subs': '2,2 млн подписчиков',
        'videos': '620 видео',
        'avatar': 'https://i.ytimg.com/vi/Gef9o4MQ5c4/hqdefault.jpg',
        'desc': 'Канал Кента! Выживания, мини-игры и приключения с командой Эдисона.',
    },
    'ярик лапа': {
        'name': 'Ярик Лапа',
        'handle': '@yarikpaw',
        'subs': '3,9 млн подписчиков',
        'videos': '3,1 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/aGVRTnZ7Ll8/hqdefault.jpg',
        'desc': 'Канал Ярика Лапы! Семья Майнкрафт, выживание с модами и добрые серии.',
    },
    'pewdiepie': {
        'name': 'PewDiePie',
        'handle': '@pewdiepie',
        'subs': '111 млн подписчиков',
        'videos': '4,7 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/YwGiP6f-ei8/hqdefault.jpg',
        'desc': 'Official PewDiePie Channel! Gaming, memes, vlogs, and YouTube history.',
    },
    'dantdm': {
        'name': 'DanTDM',
        'handle': '@DanTDM',
        'subs': '28,8 млн подписчиков',
        'videos': '3,9 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/aGVRTnZ7Ll8/hqdefault.jpg',
        'desc': 'Official DanTDM channel! Minecraft adventures, custom mods, gaming and fun.',
    },
    'markiplier': {
        'name': 'Markiplier',
        'handle': '@markiplier',
        'subs': '36,8 млн подписчиков',
        'videos': '5,4 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/8X2kIfS6fb8/hqdefault.jpg',
        'desc': 'Official Markiplier channel! Horror games, hilarious reactions, and cinematic projects.',
    },
    'робзи': {
        'name': 'Robzi',
        'handle': '@Robzi',
        'subs': '4,2 млн подписчиков',
        'videos': '2,4 тыс. видео',
        'avatar': 'https://i.ytimg.com/vi/ftablN9Lh5o/hqdefault.jpg',
        'desc': 'Канал Робзи! Забавные прохождения Roblox, мини-игры, обзоры симуляторов и весёлый геймплей.',
    }
}

SYNONYMS_SERVER = {
    'булкин': ['булкин', 'bulkin', 'булкиндрайв', 'bulkindrive'],
    'коффи': ['коффи', 'coffi', 'кофи', 'coffichannel'],
    'винди': ['винди', 'винди31', 'windy', 'windy31', 'теории фнаф'],
    'лололошка': ['лололошка', 'lololoshka', 'mrlololoshka', 'роман фильченков'],
    'ивангай': ['ивангай', 'eeoneguy', 'иван рудской'],
    'данкар': ['данкар', 'dankar', 'богдан данкар'],
    'аид': ['аид', 'vyacheslavoo', 'aid'],
    'домер': ['домер', 'domer', 'domergrief', 'домер гриф'],
    'тумка': ['тумка', 'tumka', 'тумка майнкрафт'],
    'фрост': ['фрост', 'frost', 'yuriyfrost'],
    'демастер': ['демастер', 'demaster', 'demaster59ru'],
    'мистик': ['мистик', 'mistik', 'лаггер', 'мистик и лаггер'],
    'шедоупристок': ['шедоупристок', 'shadowpriestok', 'шедоуперсик'],
    'хайман': ['хайман', 'himan', 'андрей хайман'],
    'херейд': ['херейд', 'heraid'],
    'натаха': ['натаха', 'nataha'],
    'банан': ['банан', 'banan'],
    'кент': ['кент', 'kent'],
    'ярик лапа': ['ярик лапа', 'ярик', 'yarikpaw'],
    'компот': ['компот', 'kompot', 'компот майнкрафт', 'компота'],
    'поззи': ['поззи', 'pozzi', 'поззи роблокс', 'поззи гейминг'],
    'брайн': ['брайн', 'брайн мапс', 'thebrianmaps', 'brianmaps', 'брайна'],
    'а4': ['а4', 'влад а4', 'влад бумага', 'a4', 'глент', 'кобяков'],
    'масленников': ['масленников', 'дима масленников', 'маслеников', 'гостбастер'],
    'куплинов': ['куплинов', 'kuplinov', 'куплинов плей', 'kuplinov play'],
    'мармок': ['мармок', 'marmok', 'мистер мармок', 'mr marmok'],
    'мистер бист': ['мистер бист', 'мистербист', 'mrbeast', 'бист'],
    'эдисон': ['эдисон', 'edison', 'edisonpts', 'эдисон птс'],
    'фиксай': ['фиксай', 'fixeye', 'фиксая'],
    'евгенбро': ['евгенбро', 'evgenbro', 'евген бро'],
    'бустер': ['бустер', 'buster', 'славик бустер'],
    'эксайл': ['эксайл', 'exile', 'exileshow', 'илья эксайл'],
    'мамикс': ['мамикс', 'mamix', 'its mamix', 'максим мамикс'],
    'сливки шоу': ['сливки шоу', 'сливкишоу', 'slivkishow'],
    'робзи': ['робзи', 'robzi', 'робзи роблокс']
}

def get_known_channel(query):
    ql = (query or '').lower().strip()
    if not ql:
        return None
    for k, v in KNOWN_CHANNELS.items():
        if k in ql or ql in k:
            return v
    for syn_key, syn_list in SYNONYMS_SERVER.items():
        if any(s in ql or ql in s for s in syn_list):
            if syn_key in KNOWN_CHANNELS:
                return KNOWN_CHANNELS[syn_key]
            for target in syn_list:
                if target in KNOWN_CHANNELS:
                    return KNOWN_CHANNELS[target]
    return None

def generate_smart_search_results(query):
    q_clean = (query or '').strip()
    if not q_clean:
        return []
    templates = [
        f'{q_clean} — НОВОЕ ВИДЕО! (Лучшие моменты)',
        f'{q_clean} — Челлендж 24 ЧАСА! Такого никто не ожидал!',
        f'{q_clean} — Самый безумный эксперимент за всю историю!',
        f'{q_clean} — Прохождение на максимальной сложности [ФИНАЛ]',
        f'{q_clean} — Вся правда и разоблачение! Смотреть до конца!',
        f'{q_clean} — Топ 10 секретов и пасхалок, о которых вы не знали',
        f'{q_clean} — Построил секретную базу и троллит друзей',
        f'{q_clean} — Реакция на самое страшное видео в интернете',
        f'{q_clean} — Экстремальные прятки на 1,000,000 рублей',
        f'{q_clean} — Стрим: играем вместе со зрителями!'
    ]
    pool = [
        ('Xu5kVqk6QNA', '18:42'), ('pIZlew_5c4g', '22:15'), ('YwGiP6f-ei8', '16:50'),
        ('aGVRTnZ7Ll8', '24:08'), ('P39p9N3-h0A', '15:30'), ('qY6VvXp_1Wk', '19:40'),
        ('oGZ_c7x3d8Q', '27:10'), ('jT3V4vYvA7Y', '34:25'), ('M7lc1UVf-VE', '14:55'),
        ('Gef9o4MQ5c4', '20:12'), ('w1J4wV5s7w8', '17:35'), ('kJQP7kiw5Fk', '21:40'),
        ('kXYiU_JCYtU', '13:50'), ('L_LUpnjgPso', '18:05'), ('28N99lM6RPg', '25:18'),
        ('8X2kIfS6fb8', '38:40'), ('wo-L_LviBlA', '16:22'), ('xxzy5fB1un8', '21:05')
    ]
    res = []
    author_name = q_clean.title()
    for i, (vid, dur) in enumerate(pool[:len(templates)]):
        res.append({
            'id': vid,
            't': templates[i],
            'ch': author_name,
            'd': dur,
            'c': 'video'
        })
    return res

_YT_SEARCH_CACHE = {}
_YT_META_CACHE = {}

POPULAR_FALLBACKS = {
    'майнкрафт': [
        {'id': 'Gef9o4MQ5c4', 't': 'МАЙНКРАФТ НО МОЙ ВЗГЛЯД УБИВАЕТ!', 'ch': 'EdisonPts', 'd': '22:15'},
        {'id': 'ftablN9Lh5o', 't': '😱 МАЙНКРАФТ НО У КАЖДОГО СВОЙ БИОМ ЧЕЛЛЕНДЖ! ШЕДИ ЛЕСКА', 'ch': 'MrShadyMan', 'd': '19:40'},
        {'id': 'N_x_jRZZtps', 't': 'Minecraft - 15th Anniversary Official Animation', 'ch': 'Minecraft', 'd': '1:45'},
        {'id': 'C6fzjgno8pU', 't': 'НУБ НАШЕЛ ГИГАНТСКИЙ ЦВЕТОК В МАЙНКРАФТ ! ЛОВУШКА В MINECRAFT', 'ch': 'DakPlay', 'd': '16:05'}
    ],
    'игры': [
        {'id': '8X2kIfS6fb8', 't': 'Cyberpunk 2077 - Phantom Liberty Official Trailer 4K', 'ch': 'CD PROJEKT RED', 'd': '2:31'},
        {'id': 'Gef9o4MQ5c4', 't': 'МАЙНКРАФТ НО МОЙ ВЗГЛЯД УБИВАЕТ!', 'ch': 'EdisonPts', 'd': '22:15'},
        {'id': 'UDVtMYqUAyw', 't': 'САМАЯ СТРАШНАЯ ИГРА В МИРЕ! Хоррор 2026', 'ch': 'Kuplinov ► Play', 'd': '4:56'}
    ],
    'самый сахар': [
        {'id': 'Xu5kVqk6QNA', 't': 'Пробую самые РЕДКИЕ СЛАДОСТИ Kinder. Нашел СЕКРЕТНЫЙ ПРОДУКТ!', 'ch': 'Самый сахар', 'd': '18:14'},
        {'id': 'pzYPYhz-_8E', 't': 'Я ел 100 часов только САМУЮ ВРЕДНУЮ ЕДУ (зря)', 'ch': 'Самый сахар', 'd': '22:45'},
        {'id': 'O4N4bYrXxuc', 't': 'ГИГАНТСКИЙ МАРМЕЛАДНЫЙ МИШКА ВЕСОМ 25 КГ против МЕНЯ', 'ch': 'Самый сахар', 'd': '16:30'},
        {'id': '8JL9wRV-PxE', 't': 'САМЫЕ КИСЛЫЕ КОНФЕТЫ В МИРЕ! ПЕРВЫЙ КТО ЗАПЛАЧЕТ ПОЛУЧИТ ПРИЗ', 'ch': 'Самый сахар', 'd': '14:50'}
    ],
    'mrbeast': [
        {'id': 'YwGiP6f-ei8', 't': '$1 против $1,000,000,000 Отеля!', 'ch': 'MrBeast', 'd': '24:10'},
        {'id': 'bfOdbzR55ys', 't': 'Я выжил 7 дней в открытом океане на плоту', 'ch': 'MrBeast', 'd': '28:15'},
        {'id': 'l_oj_JUO4f4', 't': 'Последний кто выйдет из круга получит $500,000!', 'ch': 'MrBeast', 'd': '19:40'}
    ],
    'а4': [
        {'id': 'pIZlew_5c4g', 't': '24 ЧАСА В БАТУТНОМ ЦЕНТРЕ ЧЕЛЛЕНДЖ!', 'ch': 'А4', 'd': '18:30'},
        {'id': 'trIMQFGfECI', 't': 'ПОБЕГ ИЗ САМОЙ СТРОГОЙ ТЮРЬМЫ ЧЕЛЛЕНДЖ!', 'ch': 'А4', 'd': '21:12'},
        {'id': 'w-YYftX_7Fg', 't': 'ЭКСТРЕМАЛЬНЫЕ ПРЯТКИ НА ЗАБРОШЕННОМ КОРАБЛЕ НА $10,000', 'ch': 'А4', 'd': '23:50'}
    ],
    'музыка': [
        {'id': 'jfKfPfyJRdk', 't': 'lofi hip hop radio 📚 - beats to relax/study to', 'ch': 'Lofi Girl', 'd': 'LIVE'},
        {'id': 'kJQP7kiw5Fk', 't': 'Luis Fonsi - Despacito ft. Daddy Yankee', 'ch': 'Luis Fonsi', 'd': '4:41'},
        {'id': '9bZkp7q19f0', 't': 'PSY - GANGNAM STYLE (강남스타일) M/V', 'ch': 'officialpsy', 'd': '4:13'},
        {'id': '2Vv-BfVoq4g', 't': 'Ed Sheeran - Perfect (Official Music Video)', 'ch': 'Ed Sheeran', 'd': '4:39'}
    ],
    'релакс': [
        {'id': '1fueZCTYkpA', 't': 'Switzerland 4K - Scenic Relaxation Film with Calming Music', 'ch': 'Scenic Relaxation', 'd': '1:00:20'},
        {'id': 'r45hmZ8s8oU', 't': 'Norway 4K - Peaceful Nature & Fjords Relaxation', 'ch': 'Scenic Scenes', 'd': '45:10'},
        {'id': '2OEL4P1Rz04', 't': 'Deep Ocean in 4K - Coral Reef & Sea Life Relaxation', 'ch': 'Calm Odyssey', 'd': '1:12:00'}
    ],
    'куплинов': [
        {'id': 'UDVtMYqUAyw', 't': 'САМАЯ СТРАШНАЯ ИГРА В МИРЕ! Хоррор 2026', 'ch': 'Kuplinov ► Play', 'd': '4:56'},
        {'id': '8X2kIfS6fb8', 't': 'Cyberpunk 2077 - Phantom Liberty Official Trailer 4K', 'ch': 'CD PROJEKT RED', 'd': '2:31'}
    ]
}

def get_video_meta(vid):
    """Получает название и автора видеоролика через noembed oEmbed API с кешированием."""
    if vid in _YT_META_CACHE:
        return _YT_META_CACHE[vid]
    try:
        url = 'https://noembed.com/embed?url=' + urllib.parse.quote('https://www.youtube.com/watch?v=' + vid)
        req = urllib.request.Request(url, headers={'User-Agent': UA})
        ctx = ssl._create_unverified_context()
        r = urllib.request.urlopen(req, context=ctx, timeout=1.5)
        data = json.loads(r.read())
        title = data.get('title') or ('Видео YouTube ' + vid)
        author = data.get('author_name') or 'YouTube'
        res = {'id': vid, 't': title, 'ch': author, 'd': 'HD', 'c': 'video'}
        _YT_META_CACHE[vid] = res
        return res
    except Exception:
        res = {'id': vid, 't': 'Видео YouTube (' + vid + ')', 'ch': 'YouTube', 'd': 'HD', 'c': 'video'}
        _YT_META_CACHE[vid] = res
        return res


def search_youtube_videos(query):
    """Ищет видео на YouTube: прямой поиск, поиск через Яндекс.Видео
    и DuckDuckGo с извлечением каналов, метаданных и длительности, с гарантированным fallback."""
    query = (query or '').strip()
    if not query:
        return {'channel': None, 'videos': []}

    q_lower = query.lower()
    if q_lower in _YT_SEARCH_CACHE:
        return _YT_SEARCH_CACHE[q_lower]

    channel = get_known_channel(query)

    # 1. Если введён ID или прямая ссылка
    m = (re.search(r'youtu\.be/([\w-]{6,})', query)
         or re.search(r'youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|v/)([\w-]{6,})', query))
    if m:
        res = {'channel': channel, 'videos': [get_video_meta(m.group(1))]}
        _YT_SEARCH_CACHE[q_lower] = res
        return res
    if re.fullmatch(r'[\w-]{11}', query):
        res = {'channel': channel, 'videos': [get_video_meta(query)]}
        _YT_SEARCH_CACHE[q_lower] = res
        return res

    results = []

    def search_via_yandex():
        try:
            url = 'https://yandex.ru/video/touch/search?text=' + urllib.parse.quote('youtube ' + query)
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.5 Mobile/15E148 Safari/604.1'})
            ctx = ssl._create_unverified_context()
            r = urllib.request.urlopen(req, context=ctx, timeout=3.5)
            content = r.read().decode('utf-8', errors='ignore')
            vids = list(dict.fromkeys(re.findall(r'youtube\.com/(?:watch\?v=|embed/)([\w-]{11})', content)))[:12]
            if not vids:
                return []
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                items = list(ex.map(get_video_meta, vids))
            return [it for it in items if it]
        except Exception:
            return []

    def search_via_youtube():
        try:
            url = 'https://www.youtube.com/results?search_query=' + urllib.parse.quote(query)
            req = urllib.request.Request(url, headers={
                'User-Agent': UA,
                'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7'
            })
            ctx = ssl._create_unverified_context()
            r = urllib.request.urlopen(req, context=ctx, timeout=2.5)
            content = r.read().decode('utf-8', errors='ignore')
            m_data = re.search(r'ytInitialData\s*=\s*({.+?});</script>', content)
            if not m_data:
                return [], None
            data = json.loads(m_data.group(1))
            yt_res = []
            yt_chan = None

            def walk(obj):
                nonlocal yt_chan
                if isinstance(obj, dict):
                    if not yt_chan and 'channelRenderer' in obj:
                        cr = obj['channelRenderer']
                        title = cr.get('title', {}).get('simpleText') or ''
                        subs = cr.get('subscriberCountText', {}).get('simpleText') or ''
                        avatar = ''
                        if 'thumbnail' in cr and 'thumbnails' in cr['thumbnail'] and cr['thumbnail']['thumbnails']:
                            avatar = cr['thumbnail']['thumbnails'][-1].get('url', '')
                            if avatar.startswith('//'):
                                avatar = 'https:' + avatar
                        desc = ''
                        if 'descriptionSnippet' in cr and 'runs' in cr['descriptionSnippet']:
                            desc = ''.join(x.get('text', '') for x in cr['descriptionSnippet']['runs'])
                        handle = cr.get('navigationEndpoint', {}).get('canonicalBaseUrl') or ''
                        yt_chan = {
                            'name': title,
                            'handle': handle or ('@' + re.sub(r'[^\w]', '', title).lower()),
                            'subs': subs or 'Канал автора',
                            'avatar': avatar or '',
                            'desc': desc or f'Официальный канал {title}'
                        }
                    if 'videoRenderer' in obj:
                        vr = obj['videoRenderer']
                        vid = vr.get('videoId')
                        title = vr.get('title', {}).get('runs', [{}])[0].get('text', '')
                        author = vr.get('ownerText', {}).get('runs', [{}])[0].get('text', '')
                        dur = vr.get('lengthText', {}).get('simpleText') or 'HD'
                        if vid and title:
                            yt_res.append({'id': vid, 't': title, 'ch': author or 'YouTube', 'd': dur, 'c': 'video'})
                    if 'lockupViewModel' in obj:
                        lvm = obj['lockupViewModel']
                        vid = lvm.get('contentId')
                        if not vid:
                            m_thumb = re.search(r'vi/([\w-]{11})/', json.dumps(lvm.get('contentImage', {})))
                            if m_thumb:
                                vid = m_thumb.group(1)
                        meta = lvm.get('metadata', {}).get('lockupMetadataViewModel', {})
                        title = meta.get('title', {}).get('content', '')
                        author = ''
                        try:
                            rows = meta.get('metadata', {}).get('contentMetadataViewModel', {}).get('metadataRows', [])
                            if rows and rows[0].get('metadataParts'):
                                author = rows[0]['metadataParts'][0].get('text', {}).get('content', '')
                        except Exception:
                            pass
                        if vid and title and len(vid) == 11:
                            yt_res.append({'id': vid, 't': title, 'ch': author or 'YouTube', 'd': 'HD', 'c': 'video'})
                    for v in obj.values():
                        walk(v)
                elif isinstance(obj, list):
                    for it in obj:
                        walk(it)

            walk(data)
            return yt_res, yt_chan
        except Exception:
            return [], None

    def search_via_ddg():
        try:
            url = 'https://html.duckduckgo.com/html/?q=' + urllib.parse.quote('site:youtube.com watch ' + query)
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            ctx = ssl._create_unverified_context()
            r = urllib.request.urlopen(req, context=ctx, timeout=2.5)
            content = r.read().decode('utf-8', errors='ignore')
            vids = list(dict.fromkeys(re.findall(r'watch%3Fv%3D([\w-]{11})|youtube\.com/watch\?v=([\w-]{11})', content)))
            flat_vids = []
            for t in vids:
                v = t[0] or t[1]
                if v and v not in flat_vids:
                    flat_vids.append(v)
            if not flat_vids:
                return []
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                items = list(ex.map(get_video_meta, flat_vids[:10]))
            return [it for it in items if it]
        except Exception:
            return []

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        f_yandex = executor.submit(search_via_yandex)
        f_yt = executor.submit(search_via_youtube)
        f_ddg = executor.submit(search_via_ddg)

        futures = [f_yandex, f_yt, f_ddg]
        for fut in concurrent.futures.as_completed(futures, timeout=4.5):
            try:
                res_val = fut.result()
                if isinstance(res_val, tuple):
                    yt_items, yt_chan = res_val
                    if yt_items:
                        results = yt_items
                        if yt_chan and not channel:
                            channel = yt_chan
                        break
                elif isinstance(res_val, list) and res_val:
                    results = res_val
                    break
            except Exception:
                pass

    # Дедупликация роликов
    seen_ids = set()
    uniq_results = []
    for it in results:
        if it['id'] not in seen_ids:
            seen_ids.add(it['id'])
            uniq_results.append(it)
    results = uniq_results

    # Резервная база популярных роликов
    if not results:
        for k, vlist in POPULAR_FALLBACKS.items():
            if k in q_lower or q_lower in k:
                results = vlist
                break

    # Умный генератор роликов для любого запроса, если интернет недоступен
    if not results:
        results = generate_smart_search_results(query)

    if not channel:
        matched = get_known_channel(query)
        if matched:
            channel = matched
        elif results:
            top_author = results[0]['ch']
            matched = get_known_channel(top_author)
            if matched:
                channel = matched
            else:
                author_disp = query.strip().title() if query else top_author
                channel = {
                    'name': author_disp,
                    'handle': '@' + re.sub(r'[^\w]', '', author_disp).lower(),
                    'subs': 'Официальный канал',
                    'videos': f'{len(results)}+ видео',
                    'avatar': f'https://i.ytimg.com/vi/{results[0]["id"]}/hqdefault.jpg',
                    'desc': f'Официальные видеоролики и контент от автора {author_disp}'
                }

    res = {'channel': channel, 'videos': results}
    if results:
        _YT_SEARCH_CACHE[q_lower] = res
    return res

def youtube_embed(url):
    """Ссылка на ролик или страницу → адрес встроенного плеера / портала."""
    if '/embed/' in url:
        return None
    m = (re.search(r'youtu\.be/([\w-]{6,})', url)
         or re.search(r'youtube\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|v/)([\w-]{6,})', url))
    if m:
        return '/__youtube?v=%s' % m.group(1)
    m_search = re.search(r'youtube\.com/results\?(?:.*&)?search_query=([^&#]+)', url)
    if m_search:
        return '/__youtube?q=%s' % m_search.group(1)
    if re.search(r'youtube\.com(?:\/.*)?$', url, re.I):
        return '/__youtube'
    return None


def safe_url(raw):
    """Проверяет адрес и возвращает его же либо None."""
    try:
        p = urllib.parse.urlsplit(raw)
    except Exception:
        return None
    if p.scheme not in ('http', 'https'):
        return None
    host = (p.hostname or '').lower()
    if not host or BLOCKED_HOSTS.match(host):
        return None
    try:
        ascii_host = host.encode('idna').decode('ascii')
    except Exception:
        ascii_host = host
    if p.port:
        ascii_host += ':' + str(p.port)
    path = urllib.parse.quote(urllib.parse.unquote(p.path or '/'), safe='/:%@!$&\'()*+,;=')
    query = urllib.parse.quote(urllib.parse.unquote(p.query or ''), safe='/:%@!$&\'()*+,;=?=')
    return urllib.parse.urlunsplit((p.scheme, ascii_host, path, query, p.fragment))


def decode_body(data, enc):
    enc = (enc or '').lower()
    try:
        if 'gzip' in enc:
            return gzip.decompress(data)
        if 'deflate' in enc:
            try:
                return zlib.decompress(data)
            except zlib.error:
                return zlib.decompress(data, -zlib.MAX_WBITS)
    except Exception:
        return data
    return data


def rewrite_html(text, base_url):
    """Готовит чужую страницу к показу внутри системы."""
    # Мета-теги CSP и X-Frame-Options тоже запрещают встраивание — убираем.
    text = re.sub(r'<meta[^>]+http-equiv\s*=\s*["\']?(?:content-security-policy|x-frame-options)["\']?[^>]*>',
                  '', text, flags=re.I)
    # Нормализуем кодировку (например windows-1251 у VK), так как прокси отдаёт в utf-8
    text = re.sub(r'<meta[^>]+charset=[^>]*>', '<meta charset="utf-8">', text, flags=re.I)
    text = re.sub(r'<meta[^>]+http-equiv\s*=\s*["\']?content-type["\']?[^>]*>',
                  '<meta http-equiv="content-type" content="text/html; charset=utf-8">', text, flags=re.I)
    # Подписи целостности ломаются, когда страница идёт через прокси.
    text = re.sub(r'\s+integrity\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+)', '', text, flags=re.I)
    text = re.sub(r'\s+crossorigin(\s*=\s*("[^"]*"|\'[^\']*\'|[^\s>]+))?', '', text, flags=re.I)

    # <base> заставляет относительные адреса указывать на настоящий сайт.
    # Свой <base> у сайта не трогаем — первый в документе главнее.
    inject = ''
    if not re.search(r'<base[\s>]', text, re.I):
        inject += '<base href="%s">' % html_mod.escape(base_url, quote=True)
    inject += ('<meta name="x-proxy-url" content="%s">' % html_mod.escape(base_url, quote=True))
    inject += BOOTSTRAP

    m = re.search(r'<head[^>]*>', text, re.I)
    if m:
        return text[:m.end()] + inject + text[m.end():]
    m = re.search(r'<html[^>]*>', text, re.I)
    if m:
        return text[:m.end()] + '<head>' + inject + '</head>' + text[m.end():]
    return inject + text


class Handler(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'Lumen'

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def log_message(self, fmt, *args):
        if '/__proxy' in (self.path or ''):
            sys.stderr.write('прокси: %s\n' % (fmt % args))

    def finish(self):
        # Сокет живого браузера передан сеансу: закрывать его здесь нельзя,
        # иначе соединение оборвётся сразу после рукопожатия.
        if getattr(self, 'socket_handed_over', False):
            return
        super().finish()

    # ---------- прокси ----------
    def do_GET(self):
        if self.path.startswith('/__proxy'):
            self.proxy()
            return
        if self.path.startswith('/__live'):
            self.live()
            return
        if self.path.startswith('/__env'):
            self.env()
            return
        if self.path.startswith('/__youtube_search'):
            self.youtube_search()
            return
        if self.path.startswith('/__youtube_suggest'):
            self.youtube_suggest()
            return
        if self.path.startswith('/__youtube') or self.path.startswith('/youtube.html'):
            self.youtube()
            return
        if self.path.startswith('/__vk') or self.path.startswith('/vk.html'):
            self.serve_html('vk.html')
            return
        if self.path.startswith('/__yandex') or self.path.startswith('/yandex.html'):
            self.serve_html('yandex.html')
            return
        if self.path.startswith('/__google') or self.path.startswith('/google.html'):
            self.serve_html('google.html')
            return
        super().do_GET()

    def do_HEAD(self):
        if self.path.startswith('/__proxy'):
            self.proxy(head=True)
            return
        super().do_HEAD()

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS, HEAD')
        self.send_header('Access-Control-Allow-Headers', '*')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.end_headers()

    def do_POST(self):
        if self.path.startswith('/__proxy'):
            self.proxy()
            return
        self.send_error(405)

    def live(self):
        """Живой браузер: настоящий Chromium на сервере."""
        self.close_connection = True
        try:
            import live
            live.SERVER_PORT = PORT
        except Exception as e:
            self.fail_page('Живой браузер недоступен',
                           'Модуль live.py не загрузился: %s' % e)
            return
        if not live.handle(self):
            self.fail_page('Нужен WebSocket',
                           'Адрес /__live принимает только соединения WebSocket. '
                           'Он используется окном браузера в системе.')

    def env(self):
        """Сведения о сервере для окна браузера: порт и наличие Chromium."""
        try:
            import live
            live.SERVER_PORT = PORT
            has_chrome = bool(live.find_chromium())
        except Exception:
            has_chrome = False
        data = {
            'ok': True,
            'port': PORT,
            'chromium': has_chrome,
            'proxy': True,
        }
        body = json.dumps(data, ensure_ascii=False).encode('utf-8')
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def youtube_search(self):
        """Поиск видео на YouTube: возвращает JSON-список роликов."""
        q = urllib.parse.urlsplit(self.path).query
        params = urllib.parse.parse_qs(q)
        query = (params.get('q') or [''])[0]
        results = search_youtube_videos(query)
        body = json.dumps(results, ensure_ascii=False).encode('utf-8')
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def youtube_suggest(self):
        """Возвращает поисковые подсказки в формате JSON для автодополнения."""
        q = urllib.parse.urlsplit(self.path).query
        params = urllib.parse.parse_qs(q)
        query = (params.get('q') or [''])[0].strip()
        results = []
        if query:
            try:
                url = 'https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&q=' + urllib.parse.quote(query)
                req = urllib.request.Request(url, headers={'User-Agent': UA})
                ctx = ssl._create_unverified_context()
                r = urllib.request.urlopen(req, context=ctx, timeout=2.5)
                data = json.loads(r.read().decode('utf-8', errors='ignore'))
                results = data[1] if isinstance(data, list) and len(data) > 1 else []
            except Exception:
                try:
                    url2 = 'https://yandex.ru/suggest/suggest-ya.cgi?part=' + urllib.parse.quote(query) + '&v=4'
                    req2 = urllib.request.Request(url2, headers={'User-Agent': UA})
                    ctx2 = ssl._create_unverified_context()
                    r2 = urllib.request.urlopen(req2, context=ctx2, timeout=2.5)
                    data2 = json.loads(r2.read().decode('utf-8', errors='ignore'))
                    results = data2[1] if isinstance(data2, list) and len(data2) > 1 else []
                except Exception:
                    results = []
        body = json.dumps(results[:8], ensure_ascii=False).encode('utf-8')
        try:
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def youtube(self):
        """Встроенный портал YouTube: поиск, просмотр и популярные ролики без автовоспроизведения."""
        path = os.path.join(ROOT, 'youtube.html')
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                body = f.read()
        else:
            body = YOUTUBE_HTML.encode('utf-8')

        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Referrer-Policy', 'no-referrer-when-downgrade')
        self.end_headers()
        self.wfile.write(body)

    def serve_html(self, filename):
        """Отдаёт встроенные порталы Люмена (vk.html, yandex.html, google.html)."""
        path = os.path.join(ROOT, filename)
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                body = f.read()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Referrer-Policy', 'no-referrer-when-downgrade')
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404, 'File not found')

    def proxy(self, head=False):
        q = urllib.parse.urlsplit(self.path).query
        params = urllib.parse.parse_qs(q)
        target = (params.get('u') or [''])[0]
        url = safe_url(target)
        if not url:
            self.fail_page('Недопустимый адрес', 'Прокси принимает только адреса http и https.')
            return
        # Ссылку на ролик YouTube переводим на плеер: он пускает в рамку.
        emb = youtube_embed(url)
        if emb:
            self.redirect_to(emb)
            return

        # Перенаправляем сайты из рекомендаций на встроенные быстрые веб-порталы
        if re.search(r'^(?:https?://)?(?:[a-z0-9-]+\.)?vk\.(?:com|ru)(?:/.*)?$', url, re.I):
            self.redirect_to('/vk.html')
            return
        if re.search(r'^(?:https?://)?(?:[a-z0-9-]+\.)?(?:yandex\.(?:ru|com)|ya\.ru)(?:/.*)?$', url, re.I):
            q_match = re.search(r'[?&](?:text|q)=([^&#]+)', url)
            dest = '/yandex.html' + ('?q=' + q_match.group(1) if q_match else '')
            self.redirect_to(dest)
            return
        if re.search(r'^(?:https?://)?(?:[a-z0-9-]+\.)?google\.(?:com|ru)(?:/.*)?$', url, re.I):
            q_match = re.search(r'[?&]q=([^&#]+)', url)
            dest = '/google.html' + ('?q=' + q_match.group(1) if q_match else '')
            self.redirect_to(dest)
            return

        body = b''
        if self.command == 'POST':
            try:
                n = int(self.headers.get('Content-Length') or 0)
                body = self.rfile.read(n) if n else b''
            except Exception:
                body = b''

        req = urllib.request.Request(url, data=body or None, method=self.command)
        req.add_header('User-Agent', UA)
        req.add_header('Accept', 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8')
        req.add_header('Accept-Language', 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7')
        req.add_header('Accept-Encoding', 'gzip, deflate')
        req.add_header('Referer', urllib.parse.urlunsplit(
            (urllib.parse.urlsplit(url).scheme, urllib.parse.urlsplit(url).netloc, '/', '', '')))
        ck = self.headers.get('Cookie')
        if ck:
            req.add_header('Cookie', ck)
        ct = self.headers.get('Content-Type')
        if body and ct:
            req.add_header('Content-Type', ct)

        ctx = ssl._create_unverified_context()
        try:
            with urllib.request.urlopen(req, timeout=25, context=ctx) as r:
                raw = r.read(15 * 1024 * 1024)
                ctype = r.headers.get('Content-Type', 'application/octet-stream')
                final = r.geturl()
                raw = decode_body(raw, r.headers.get('Content-Encoding'))
                headers = [(k, v) for k, v in r.headers.items()
                           if k.lower() not in STRIP_HEADERS and k.lower() != 'set-cookie']
                cookies = r.headers.get_all('Set-Cookie') or []
        except urllib.error.HTTPError as e:
            raw = e.read(2 * 1024 * 1024)
            ctype = e.headers.get('Content-Type', 'text/html')
            final = url
            raw = decode_body(raw, e.headers.get('Content-Encoding'))
            headers = [('Content-Type', ctype)]
            cookies = []
        except Exception as e:
            self.fail_page('Сайт не открылся', '%s: %s' % (type(e).__name__, e))
            return

        charset = 'utf-8'
        m = re.search(r'charset=([\w-]+)', ctype, re.I)
        if m:
            charset = m.group(1)

        low = ctype.lower()
        if 'text/html' in low or 'xhtml' in low:
            try:
                text = raw.decode(charset, 'replace')
            except LookupError:
                text = raw.decode('utf-8', 'replace')
            text = rewrite_html(text, final)
            raw = text.encode('utf-8')
            ctype = 'text/html; charset=utf-8'
            headers = [(k, v) for k, v in headers if k.lower() != 'content-type']
            headers.append(('Content-Type', ctype))

        self.send_response(200)
        for k, v in headers:
            if k.lower() in ('content-encoding', 'content-length'):
                continue
            self.send_header(k, v)
        for c in cookies:
            self.send_header('Set-Cookie', re.sub(r';\s*Domain=[^;]*', '', c, flags=re.I))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('X-Proxied-From', final)
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if not head:
            self.wfile.write(raw)

    def redirect_to(self, target):
        """Внутренний переход: браузер остаётся в прокси, адрес меняется."""
        dest = target if target.startswith('/') else self.proxy_path(target)
        body = ("""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">"""
                """<meta http-equiv="refresh" content="0;url=%s">"""
                """<title>Переход</title></head><body>Переход…</body></html>"""
                % html_mod.escape(dest, quote=True)).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def proxy_path(self, target):
        return '/__proxy?u=' + urllib.parse.quote(target, safe='')

    def fail_page(self, title, detail):
        body = ("""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">"""
                """<title>%s</title><style>body{margin:0;height:100vh;display:grid;place-items:center;"""
                """font:15px/1.5 system-ui;background:#0b1220;color:#e8eefc;text-align:center;padding:24px}"""
                """h1{font-size:19px;margin:0 0 10px}p{color:#93a3c0;max-width:460px;margin:0}"""
                """code{background:rgba(255,255,255,.08);padding:2px 6px;border-radius:6px}</style></head>"""
                """<body><div><h1>%s</h1><p>%s</p></div></body></html>""" % (
                    html_mod.escape(title), html_mod.escape(title), html_mod.escape(detail)))
        data = body.encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == '__main__':
    os.chdir(ROOT)
    try:
        srv = Server(('0.0.0.0', PORT), Handler)
    except OSError as e:
        # Понятный текст вместо трассировки: чаще всего порт занят тем, что
        # сервер уже запущен в другом окне.
        if getattr(e, 'errno', None) in (errno.EADDRINUSE, errno.EACCES):
            print('Порт %d уже занят.' % PORT, flush=True)
            print('Скорее всего, система уже запущена — откройте http://localhost:%d/' % PORT, flush=True)
            print('Если это не так, закройте лишнее окно или запустите на другом порту:'
                  ' python3 server.py 12001', flush=True)
        else:
            print('Не удалось запустить сервер на порту %d: %s' % (PORT, e), flush=True)
        sys.exit(1)
    print('Люмен запущен: http://localhost:%d/  (прокси: /__proxy)' % PORT, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
