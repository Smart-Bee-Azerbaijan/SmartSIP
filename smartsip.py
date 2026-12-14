#!/usr/bin/env python3
"""Asterisk üçün sadə, yalnız-oxuma veb panel: status, canlı zənglər, zəng tarixçəsi, yazılar, loq.

Asılılıq yoxdur (yalnız Python 3 standart kitabxanası). Asterisk-ə heç nə yazmır:
yalnız sabit `asterisk -rx "... show ..."` əmrlərini icra edir və CDR / yazı / loq fayllarını oxuyur.
Ayarlar mühit dəyişənlərindən gəlir (bax: .env.example).
"""
import base64, csv, hmac, ipaddress, json, os, re, subprocess, threading, time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

def env(name, default=None):
    """SMARTSIP_<AD> oxunur; köhnə PANEL_<AD> adı da qəbul edilir."""
    return os.environ.get('SMARTSIP_' + name, os.environ.get('PANEL_' + name, default))


USER = env('USER', 'admin')
PASS = env('PASSWORD')
if not PASS:
    raise SystemExit('SMARTSIP_PASSWORD təyin edilməyib (bax: .env.example)')
PORT = int(env('PORT', '8090'))
ALLOW = [ipaddress.ip_network(x.strip()) for x in
         env('ALLOW', '127.0.0.0/8,192.168.1.0/24').split(',') if x.strip()]
TZ = timezone(timedelta(hours=int(env('TZ_HOURS', '4'))))
CDR = env('CDR', '/var/log/asterisk/cdr-csv/Master.csv')
MON = env('MONITOR', '/var/spool/asterisk/monitor')
LOG = env('LOG', '/var/log/asterisk/messages')
ASTERISK = env('ASTERISK_BIN', '/usr/sbin/asterisk')

_lock = threading.Lock()
_cache = {}


def cached(key, ttl, fn):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    val = fn()
    with _lock:
        _cache[key] = (time.time(), val)
    return val


def cli(cmd):
    """Yalnız kodda sabit yazılmış 'show' əmrləri üçün çağırılır (istifadəçi girişi buraya düşmür)."""
    try:
        r = subprocess.run([ASTERISK, '-rx', cmd], capture_output=True, text=True, timeout=6)
        return r.stdout
    except Exception as e:
        return 'ERR ' + str(e)


def load_cdr():
    def read():
        rows, names = [], {}
        try:
            with open(CDR, newline='', encoding='utf-8', errors='replace') as f:
                for r in csv.reader(f):
                    if len(r) < 17:
                        continue
                    m = re.match(r'"?([^"<]*)"?\s*<([^>]*)>', r[4])
                    if m and m.group(1).strip() and m.group(1).strip() != m.group(2):
                        names[m.group(2)] = m.group(1).strip()
                    try:
                        st = datetime.strptime(r[9], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).astimezone(TZ)
                    except ValueError:
                        continue
                    if r[3] == 'incoming':
                        d = 'in'
                    elif 'trunk' in r[8].lower() or 'trunk' in r[6].lower():
                        d = 'out'
                    else:
                        d = 'int'
                    rows.append({'src': r[1], 'dst': r[2], 'start': st.strftime('%Y-%m-%d %H:%M:%S'),
                                 'dur': int(r[12] or 0), 'bill': int(r[13] or 0), 'disp': r[14],
                                 'uid': r[16], 'dir': d})
        except FileNotFoundError:
            pass
        rows.reverse()
        return rows, names
    try:
        mt = os.path.getmtime(CDR)
    except OSError:
        mt = 0
    return cached(('cdr', mt), 3600, read)


def recordings():
    def read():
        idx = {}
        try:
            for n in os.listdir(MON):
                if n.endswith('.wav'):
                    idx[n.split('-', 1)[0]] = n
        except OSError:
            pass
        return idx
    return cached('rec', 20, read)


def status():
    def read():
        names = load_cdr()[1]
        regs = []
        for l in cli('pjsip show registrations').splitlines():
            m = re.match(r'\s*([^\s/<]+)/(sip:\S+)\s+(\S+)\s+(\w+)', l)
            if m:
                regs.append({'name': m.group(1), 'server': m.group(2), 'status': m.group(4)})
        contacts = {}
        for l in cli('pjsip show contacts').splitlines():
            m = re.match(r'\s*Contact:\s+([^\s/<]+)/(\S+)\s+\S+\s+(\w+)\s+(\S+)', l)
            if m:
                ip = re.search(r'@([^:;>]+)', m.group(2))
                contacts.setdefault(m.group(1), []).append(
                    {'ip': ip.group(1) if ip else m.group(2), 'status': m.group(3), 'rtt': m.group(4)})
        phones = []
        for l in cli('pjsip show endpoints').splitlines():
            m = re.match(r'\s*Endpoint:\s+([^\s<]+)\s+(Not in use|In use|Unavailable|Busy|Ringing|Ring|On Hold|Invalid|Unknown)\s+(\d+) of', l)
            if m:
                ext = m.group(1).split('/')[0]
                if ext.isdigit():
                    phones.append({'ext': ext, 'name': names.get(ext, ''), 'state': m.group(2),
                                   'calls': int(m.group(3)), 'contacts': contacts.get(ext, [])})
        chans = []
        for l in cli('core show channels concise').splitlines():
            p = l.split('!')
            if len(p) >= 12:
                chans.append({'chan': p[0], 'ctx': p[1], 'exten': p[2], 'state': p[4], 'app': p[5],
                              'data': p[6], 'cid': p[7], 'dur': int(p[11] or 0) if p[11].isdigit() else 0})
        try:
            up = int(float(open('/proc/uptime').read().split()[0]))
        except Exception:
            up = 0
        return {'regs': regs, 'phones': phones, 'channels': chans, 'uptime': up,
                'now': datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')}
    return cached('status', 3, read)


def query_cdr(q):
    rows, names = load_cdr()
    rec = recordings()
    text = q.get('q', [''])[0].strip().lower()
    d = q.get('dir', [''])[0]
    disp = q.get('disp', [''])[0]
    d1, d2 = q.get('from', [''])[0], q.get('to', [''])[0]
    only_rec = q.get('rec', [''])[0] == '1'
    try:
        limit = max(1, min(int(q.get('limit', ['200'])[0]), 2000))
    except ValueError:
        limit = 200
    out, total = [], 0
    for r in rows:
        if d and r['dir'] != d:
            continue
        if disp and r['disp'] != disp:
            continue
        day = r['start'][:10]
        if (d1 and day < d1) or (d2 and day > d2):
            continue
        f = rec.get(r['uid'])
        if only_rec and not f:
            continue
        if text and text not in (r['src'] + ' ' + r['dst'] + ' ' + names.get(r['src'], '') + ' ' + names.get(r['dst'], '')).lower():
            continue
        total += 1
        if len(out) < limit:
            out.append(dict(r, rec=f or '', sname=names.get(r['src'], ''), dname=names.get(r['dst'], '')))
    return {'total': total, 'rows': out}


def tail_log(n):
    for path in (LOG, LOG + '.1'):
        try:
            size = os.path.getsize(path)
            if size == 0:
                continue
            with open(path, 'rb') as f:
                f.seek(max(0, size - 300000))
                data = f.read().decode('utf-8', 'replace')
            lines = re.sub(r'\x1b\[[0-9;]*m', '', data).splitlines()
            return {'file': path, 'lines': lines[-n:]}
        except OSError:
            continue
    return {'file': LOG, 'lines': []}


class H(BaseHTTPRequestHandler):
    server_version = 'SmartSIP'

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype='application/json; charset=utf-8', extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def allowed(self):
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if not any(ip in n for n in ALLOW):
            self.send(403, 'Forbidden', 'text/plain')
            return False
        h = self.headers.get('Authorization', '')
        if h.startswith('Basic '):
            try:
                u, _, p = base64.b64decode(h[6:]).decode('utf-8').partition(':')
                if hmac.compare_digest(u, USER) and hmac.compare_digest(p, PASS):
                    return True
            except Exception:
                pass
        self.send(401, 'Giriş tələb olunur', 'text/plain; charset=utf-8',
                  {'WWW-Authenticate': 'Basic realm="SmartSIP"'})
        return False

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self.allowed():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == '/':
                self.send(200, PAGE, 'text/html; charset=utf-8')
            elif u.path == '/api/status':
                self.send(200, status())
            elif u.path == '/api/cdr':
                self.send(200, query_cdr(q))
            elif u.path == '/api/log':
                self.send(200, tail_log(300))
            elif u.path.startswith('/rec/'):
                self.recording(unquote(u.path[5:]))
            else:
                self.send(404, 'Not found', 'text/plain')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send(500, {'error': str(e)})

    def recording(self, name):
        if not re.fullmatch(r'[\w.+\-]+\.wav', name) or name not in recordings().values():
            return self.send(404, 'Not found', 'text/plain')
        path = os.path.join(MON, name)
        size = os.path.getsize(path)
        start, end = 0, size - 1
        m = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range', ''))
        code = 200
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
            else:
                start = max(0, size - int(m.group(2)))
            if start > end:
                return self.send(416, '', 'text/plain', {'Content-Range': 'bytes */%d' % size})
            code = 206
        self.send_response(code)
        self.send_header('Content-Type', 'audio/wav')
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Content-Length', str(end - start + 1))
        if code == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        if 'dl' in parse_qs(urlparse(self.path).query):
            self.send_header('Content-Disposition', 'attachment; filename="%s"' % name)
        self.end_headers()
        if self.command == 'HEAD':
            return
        with open(path, 'rb') as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


PAGE = r"""<!doctype html>
<html lang="az"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SmartSIP</title>
<style>
:root{--bg:#f4f5f7;--card:#fff;--fg:#1c2330;--mut:#667085;--line:#e3e6ec;--ok:#12805c;--okbg:#e3f5ee;--bad:#b42318;--badbg:#fdecea;--warn:#b54708;--warnbg:#fef4e6;--acc:#2456d6}
@media(prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1b1f27;--fg:#e6e9ef;--mut:#98a2b3;--line:#2b313c;--ok:#4cc79a;--okbg:#143328;--bad:#ff8a7d;--badbg:#3b1a17;--warn:#f5b55b;--warnbg:#3a2a12;--acc:#7da2ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;align-items:center;gap:12px;padding:14px 20px;border-bottom:1px solid var(--line);background:var(--card);position:sticky;top:0;z-index:5}
header h1{font-size:17px;margin:0;font-weight:650}header .sp{flex:1}header small{color:var(--mut)}
main{max-width:1280px;margin:0 auto;padding:18px 20px 60px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin-bottom:18px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.tile .k{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:.04em}.tile .v{font-size:24px;font-weight:650;margin-top:4px}.tile .s{color:var(--mut);font-size:12px;margin-top:2px}
section{background:var(--card);border:1px solid var(--line);border-radius:10px;margin-bottom:18px;overflow:hidden}
section>h2{font-size:14px;margin:0;padding:12px 16px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px}
section>h2 .sp{flex:1}.pad{padding:12px 16px}.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:8px 12px;border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:middle}
th{font-size:12px;color:var(--mut);font-weight:600;background:var(--bg)}tr:last-child td{border-bottom:0}td.num{font-variant-numeric:tabular-nums}
.b{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600}
.ok{color:var(--ok);background:var(--okbg)}.bad{color:var(--bad);background:var(--badbg)}.warn{color:var(--warn);background:var(--warnbg)}.mut{color:var(--mut);background:var(--bg)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:8px;padding:12px 16px}
.ph{border:1px solid var(--line);border-radius:8px;padding:9px 11px;display:flex;flex-direction:column;gap:3px}
.ph .t{display:flex;justify-content:space-between;align-items:center;gap:8px}.ph .e{font-weight:650;font-size:15px}.ph .n{color:var(--mut);font-size:12px;min-height:16px;overflow:hidden;text-overflow:ellipsis}
.filters{display:flex;flex-wrap:wrap;gap:8px;padding:12px 16px;border-bottom:1px solid var(--line)}
input,select,button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:7px;padding:6px 9px}
button{cursor:pointer}button.p{background:var(--acc);border-color:var(--acc);color:#fff}
audio{height:30px;width:230px;vertical-align:middle}a{color:var(--acc)}
pre{margin:0;padding:12px 16px;max-height:420px;overflow:auto;font:12px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word}
.empty{padding:18px 16px;color:var(--mut)}.err{color:var(--bad)}
</style></head><body>
<header><h1>SmartSIP</h1><small id="now"></small><span class="sp"></span><small id="live"></small></header>
<main>
<div class="tiles">
 <div class="tile"><div class="k">Xarici xətt</div><div class="v" id="t-trunk">–</div><div class="s" id="t-trunk-s"></div></div>
 <div class="tile"><div class="k">Telefonlar</div><div class="v" id="t-ph">–</div><div class="s">qoşulu / cəmi</div></div>
 <div class="tile"><div class="k">Aktiv zənglər</div><div class="v" id="t-ch">–</div><div class="s">hazırda</div></div>
 <div class="tile"><div class="k">Bu gün</div><div class="v" id="t-today">–</div><div class="s" id="t-today-s"></div></div>
 <div class="tile"><div class="k">Sistem işləyir</div><div class="v" id="t-up">–</div><div class="s">son açılışdan</div></div>
</div>
<section><h2>Xarici xətlər (trunk)</h2><div class="scroll"><table id="regs"></table></div></section>
<section><h2>Aktiv zənglər</h2><div class="scroll" id="chans"></div></section>
<section><h2>Daxili nömrələr</h2><div class="grid" id="phones"></div></section>
<section><h2>Zəng tarixçəsi <span class="sp"></span><small id="cdr-n" style="color:var(--mut);font-weight:400"></small></h2>
 <form class="filters" id="f">
  <input name="q" placeholder="Nömrə və ya ad" size="18">
  <select name="dir"><option value="">Bütün istiqamətlər</option><option value="in">Gələn</option><option value="out">Gedən</option><option value="int">Daxili</option></select>
  <select name="disp"><option value="">Bütün nəticələr</option><option value="ANSWERED">Cavablandı</option><option value="NO ANSWER">Cavabsız</option><option value="BUSY">Məşğul</option><option value="FAILED">Alınmadı</option></select>
  <input type="date" name="from" title="Başlanğıc"><input type="date" name="to" title="Son">
  <label style="display:flex;align-items:center;gap:5px"><input type="checkbox" name="rec" value="1"> yalnız yazısı olanlar</label>
  <button class="p">Axtar</button><button type="button" id="reset">Təmizlə</button>
 </form>
 <div class="scroll"><table id="cdr"></table></div></section>
<section><h2>Asterisk loqu <span class="sp"></span><button type="button" id="logbtn">Yenilə</button></h2><pre id="log">…</pre></section>
</main>
<script>
const $=s=>document.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dur=s=>{s=+s||0;const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0')};
const upt=s=>{const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?d+' gün '+h+' s':h?h+' s '+m+' dəq':m+' dəq'};
const REG={Registered:['Qoşulub','ok'],Rejected:['Qoşulmur','bad'],Unregistered:['Qoşulmur','bad']};
const EP={'Not in use':['Hazır','ok'],'In use':['Danışır','warn'],'Busy':['Məşğul','warn'],'Ringing':['Zəng çalır','warn'],'Ring':['Zəng çalır','warn'],'On Hold':['Gözləmədə','warn'],'Unavailable':['Oflayn','mut']};
const DISP={'ANSWERED':['Cavablandı','ok'],'NO ANSWER':['Cavabsız','warn'],'BUSY':['Məşğul','warn'],'FAILED':['Alınmadı','bad']};
const DIR={in:'Gələn',out:'Gedən',int:'Daxili'};
const badge=(m,k)=>{const v=m[k]||[k,'mut'];return `<span class="b ${v[1]}">${esc(v[0])}</span>`};
async function get(u){const r=await fetch(u);if(!r.ok)throw new Error(r.status);return r.json()}
async function loadStatus(){
 try{
  const s=await get('/api/status');
  $('#now').textContent=s.now;$('#live').textContent='avtomatik yenilənir';$('#live').className='';
  const up=s.regs.filter(r=>r.status==='Registered').length;
  $('#t-trunk').innerHTML=s.regs.length?(up===s.regs.length?'<span style="color:var(--ok)">İşləyir</span>':up?'<span style="color:var(--warn)">Qismən</span>':'<span style="color:var(--bad)">İşləmir</span>'):'–';
  $('#t-trunk-s').textContent=s.regs.length?up+' / '+s.regs.length+' xətt qoşulub':'trunk tapılmadı';
  const on=s.phones.filter(p=>p.state!=='Unavailable').length;
  $('#t-ph').textContent=on+' / '+s.phones.length;
  const calls=s.channels.filter(c=>c.state==='Up').length;
  $('#t-ch').textContent=s.channels.length?Math.max(1,Math.ceil(calls/2)):0;
  $('#t-up').textContent=upt(s.uptime);
  $('#regs').innerHTML='<tr><th>Xətt</th><th>Server</th><th>Vəziyyət</th></tr>'+(s.regs.map(r=>`<tr><td>${esc(r.name)}</td><td>${esc(r.server)}</td><td>${badge(REG,r.status)}</td></tr>`).join('')||'<tr><td colspan="3" class="empty">Trunk yoxdur</td></tr>');
  $('#chans').innerHTML=s.channels.length?'<table><tr><th>Kanal</th><th>Zəng edən</th><th>Nömrə</th><th>Vəziyyət</th><th>Müddət</th></tr>'+s.channels.map(c=>`<tr><td>${esc(c.chan)}</td><td>${esc(c.cid)}</td><td>${esc(c.exten)}</td><td>${esc(c.state)}</td><td class="num">${dur(c.dur)}</td></tr>`).join('')+'</table>':'<div class="empty">Hazırda aktiv zəng yoxdur.</div>';
  $('#phones').innerHTML=s.phones.map(p=>`<div class="ph"><div class="t"><span class="e">${esc(p.ext)}</span>${badge(EP,p.state)}</div><div class="n">${esc(p.name)}</div><div class="n">${p.contacts.map(c=>esc(c.ip)+(c.rtt&&c.rtt!=='nan'?' · '+Math.round(+c.rtt)+' ms':'')).join(', ')}</div></div>`).join('')||'<div class="empty">Nömrə tapılmadı</div>';
 }catch(e){$('#live').textContent='əlaqə yoxdur ('+e.message+')';$('#live').className='err'}
}
async function loadCdr(){
 const p=new URLSearchParams(new FormData($('#f')));
 try{
  const d=await get('/api/cdr?'+p);
  $('#cdr-n').textContent=d.total+' zəng'+(d.total>d.rows.length?' (ilk '+d.rows.length+' göstərilir)':'');
  $('#cdr').innerHTML='<tr><th>Vaxt</th><th>İstiqamət</th><th>Kimdən</th><th>Kimə</th><th>Nəticə</th><th>Danışıq</th><th>Yazı</th></tr>'+(d.rows.map(r=>`<tr><td class="num">${esc(r.start)}</td><td>${DIR[r.dir]||''}</td><td>${esc(r.src)}${r.sname?' <small style="color:var(--mut)">'+esc(r.sname)+'</small>':''}</td><td>${esc(r.dst)}${r.dname?' <small style="color:var(--mut)">'+esc(r.dname)+'</small>':''}</td><td>${badge(DISP,r.disp)}</td><td class="num">${dur(r.bill)}</td><td>${r.rec?`<audio controls preload="none" src="/rec/${encodeURIComponent(r.rec)}"></audio> <a href="/rec/${encodeURIComponent(r.rec)}?dl=1">yüklə</a>`:''}</td></tr>`).join('')||'<tr><td colspan="7" class="empty">Bu şərtlərə uyğun zəng yoxdur.</td></tr>');
 }catch(e){$('#cdr').innerHTML='<tr><td class="empty err">Yüklənmədi: '+esc(e.message)+'</td></tr>'}
}
async function loadToday(){
 const t=new Date(),day=t.getFullYear()+'-'+String(t.getMonth()+1).padStart(2,'0')+'-'+String(t.getDate()).padStart(2,'0');
 try{const a=await get('/api/cdr?limit=1&from='+day+'&to='+day),b=await get('/api/cdr?limit=1&disp=ANSWERED&from='+day+'&to='+day);
  $('#t-today').textContent=a.total;$('#t-today-s').textContent=b.total+' cavablandı'}catch(e){}
}
async function loadLog(){try{const d=await get('/api/log');$('#log').textContent=d.lines.join('\n')||'Loq boşdur.';$('#log').scrollTop=1e9}catch(e){$('#log').textContent='Yüklənmədi: '+e.message}}
$('#f').addEventListener('submit',e=>{e.preventDefault();loadCdr()});
$('#f').addEventListener('change',loadCdr);
$('#reset').addEventListener('click',()=>{$('#f').reset();loadCdr()});
$('#logbtn').addEventListener('click',loadLog);
loadStatus();loadCdr();loadToday();loadLog();
setInterval(loadStatus,5000);setInterval(loadToday,60000);
</script></body></html>
"""

if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
