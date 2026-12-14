#!/usr/bin/env python3
"""SmartSIP — Asterisk üçün yüngül veb admin paneli.

v0.x yalnız oxuyur: status, canlı zənglər, zəng tarixçəsi, yazılar, diaqnostika, sistem, loq.
Asılılıq yoxdur (yalnız Python 3 standart kitabxanası). Asterisk-ə heç nə yazmır: yalnız sabit
`asterisk -rx "... show ..."` əmrlərini icra edir və CDR / yazı / loq fayllarını oxuyur.
Ayarlar mühit dəyişənlərindən gəlir (bax: .env.example).
"""
import base64, csv, hmac, ipaddress, json, os, platform, re, shutil, socket, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

VERSION = '0.1.1'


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


def sh(args, timeout=5):
    """Sabit arqument siyahısı ilə əmr icra edir (shell yoxdur). (kod, çıxış) qaytarır."""
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return -1, str(e)


def cli(cmd):
    """Yalnız kodda sabit yazılmış 'show' əmrləri üçün çağırılır (istifadəçi girişi buraya düşmür)."""
    return sh([ASTERISK, '-rx', cmd], 6)[1]


def read_file(path, default=''):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            return f.read().strip('\x00\n ')
    except OSError:
        return default


# ---------------------------------------------------------------- zəng tarixçəsi

def load_cdr():
    def read():
        rows, names, last = [], {}, {}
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
                    start = st.strftime('%Y-%m-%d %H:%M:%S')
                    last[r[1]] = last[r[2]] = start
                    rows.append({'src': r[1], 'dst': r[2], 'start': start,
                                 'dur': int(r[12] or 0), 'bill': int(r[13] or 0), 'disp': r[14],
                                 'uid': r[16], 'dir': d})
        except FileNotFoundError:
            pass
        rows.reverse()
        return rows, names, last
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


def query_cdr(q):
    rows, names, _ = load_cdr()
    rec = recordings()
    one = lambda k, d='': q.get(k, [d])[0]
    text, d, disp, d1, d2 = one('q').strip().lower(), one('dir'), one('disp'), one('from'), one('to')
    only_rec = one('rec') == '1'
    try:
        limit = max(1, min(int(one('limit', '100')), 1000))
        offset = max(0, int(one('offset', '0')))
    except ValueError:
        limit, offset = 100, 0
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
        if total > offset and len(out) < limit:
            out.append(dict(r, rec=f or '', sname=names.get(r['src'], ''), dname=names.get(r['dst'], '')))
    return {'total': total, 'rows': out}


# ---------------------------------------------------------------- status

def status():
    def read():
        _, names, last = load_cdr()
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
                                   'calls': int(m.group(3)), 'contacts': contacts.get(ext, []),
                                   'last': last.get(ext, '')})
        chans = []
        for l in cli('core show channels concise').splitlines():
            p = l.split('!')
            if len(p) >= 12:
                chans.append({'chan': p[0], 'exten': p[2], 'state': p[4], 'app': p[5], 'cid': p[7],
                              'dur': int(p[11]) if p[11].isdigit() else 0})
        return {'regs': regs, 'phones': phones, 'channels': chans,
                'now': datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S'), 'version': VERSION}
    return cached('status', 3, read)


# ---------------------------------------------------------------- sistem

def meminfo():
    m = dict(re.findall(r'^(\w+):\s+(\d+)', read_file('/proc/meminfo'), re.M))
    total, avail = int(m.get('MemTotal', 0)) * 1024, int(m.get('MemAvailable', 0)) * 1024
    return total, avail


def temperature():
    t = read_file('/sys/class/thermal/thermal_zone0/temp')
    return round(int(t) / 1000, 1) if t.lstrip('-').isdigit() else None


def system():
    def read():
        du = shutil.disk_usage('/')
        total, avail = meminfo()
        os_name = re.search(r'^PRETTY_NAME="?([^"\n]*)', read_file('/etc/os-release'), re.M)
        addrs = [l.split()[0] + ' — ' + ' '.join(l.split()[2:]) for l in sh(['ip', '-4', '-br', 'addr'])[1].splitlines()
                 if l and not l.startswith('lo ')]
        gw = re.search(r'default via (\S+)', sh(['ip', '-4', 'route', 'show', 'default'])[1])
        ver = cli('core show version')
        try:
            up = int(float(read_file('/proc/uptime').split()[0]))
        except (ValueError, IndexError):
            up = 0
        return {'hostname': socket.gethostname(),
                'model': read_file('/proc/device-tree/model') or platform.machine(),
                'os': os_name.group(1) if os_name else platform.system(),
                'kernel': platform.release(),
                'asterisk': ver.split(' built')[0] if ver.startswith('Asterisk') else '',
                'addresses': addrs, 'gateway': gw.group(1) if gw else '',
                'uptime': up, 'load': read_file('/proc/loadavg').split()[:3],
                'mem_total': total, 'mem_used': total - avail,
                'disk_total': du.total, 'disk_used': du.used,
                'temp': temperature(), 'smartsip': VERSION, 'python': platform.python_version()}
    return cached('system', 5, read)


# ---------------------------------------------------------------- diaqnostika

def ping(host):
    rc, out = sh(['ping', '-n', '-c', '2', '-W', '1', host], 6)
    m = re.search(r'= [\d.]+/([\d.]+)/', out)
    return rc == 0, (round(float(m.group(1)), 1) if m else None)


def server_host(uri):
    m = re.search(r'sip:(?:[^@\s]+@)?([A-Za-z0-9.\-]+)', uri)
    return m.group(1) if m else None


def diag():
    def read():
        st = status()
        out = []

        def add(group, title, state, detail, hint=''):
            out.append({'group': group, 'title': title, 'state': state, 'detail': detail, 'hint': hint})

        gw = re.search(r'default via (\S+)', sh(['ip', '-4', 'route', 'show', 'default'])[1])
        hosts = sorted({h for h in (server_host(r['server']) for r in st['regs']) if h})
        with ThreadPoolExecutor(8) as ex:
            f_ver = ex.submit(cli, 'core show version')
            f_gw = ex.submit(ping, gw.group(1)) if gw else None
            f_net = ex.submit(ping, '1.1.1.1')
            f_dns = ex.submit(sh, ['getent', 'hosts', 'github.com'], 4)
            f_ntp = ex.submit(sh, ['timedatectl', 'show', '-p', 'NTPSynchronized', '--value'], 4)
            f_srv = {h: (ex.submit(ping, h), ex.submit(sh, ['getent', 'hosts', h], 4)) for h in hosts}

        ver = f_ver.result()
        if ver.startswith('Asterisk'):
            add('Telefoniya', 'Asterisk xidməti', 'ok', ver.split(' built')[0])
        else:
            add('Telefoniya', 'Asterisk xidməti', 'bad', 'Asterisk cavab vermir',
                'Serverdə yoxlayın: sudo systemctl status asterisk')

        regs = st['regs']
        up = sum(1 for r in regs if r['status'] == 'Registered')
        if not regs:
            add('Telefoniya', 'Xarici xətt qeydiyyatı', 'info', 'Xarici xətt (trunk) qurulmayıb')
        elif up == len(regs):
            add('Telefoniya', 'Xarici xətt qeydiyyatı', 'ok', '%d xəttin hamısı qoşulub' % up)
        else:
            add('Telefoniya', 'Xarici xətt qeydiyyatı', 'bad' if up == 0 else 'warn',
                '%d xətdən %d-i qoşulub' % (len(regs), up),
                'Xarici zənglər işləmir. Aşağıda provayder serverinə yolu yoxlayın.' if up == 0 else '')

        for h, (fp, fr) in f_srv.items():
            ok, rtt = fp.result()
            ip = (fr.result()[1].split() or [''])[0]
            label = h + (' (' + ip + ')' if ip and ip != h else '')
            registered = any(r['status'] == 'Registered' for r in regs if server_host(r['server']) == h)
            if ok:
                add('Telefoniya', 'Provayder serverinə yol', 'ok', '%s — cavab verir, %s ms' % (label, rtt))
            elif registered:
                add('Telefoniya', 'Provayder serverinə yol', 'info', '%s — ping-ə cavab vermir, amma qeydiyyat işləyir' % label)
            else:
                add('Telefoniya', 'Provayder serverinə yol', 'bad', '%s — əlçatmazdır' % label,
                    'Şəbəkə yolu yoxdur: routerdə bu ünvana marşrutu və provayderin xəttini (modem portu) yoxlayın, sonra provayderə müraciət edin.')

        on = sum(1 for p in st['phones'] if p['state'] != 'Unavailable')
        add('Telefoniya', 'Daxili nömrələr', 'ok' if on else 'warn', '%d nömrədən %d-i qoşulub' % (len(st['phones']), on),
            '' if on else 'Heç bir telefon qoşulmayıb.')

        if f_gw:
            ok, rtt = f_gw.result()
            add('Şəbəkə', 'Şlüz (router)', 'ok' if ok else 'bad',
                '%s — %s' % (gw.group(1), ('cavab verir, %s ms' % rtt) if ok else 'cavab vermir'),
                '' if ok else 'Kabeli və routeri yoxlayın.')
        else:
            add('Şəbəkə', 'Şlüz (router)', 'bad', 'Standart marşrut yoxdur', 'Şəbəkə ayarlarını yoxlayın.')
        ok, rtt = f_net.result()
        add('Şəbəkə', 'İnternet', 'ok' if ok else 'warn', ('1.1.1.1 cavab verir, %s ms' % rtt) if ok else '1.1.1.1 cavab vermir')
        add('Şəbəkə', 'DNS', 'ok' if f_dns.result()[0] == 0 else 'warn',
            'Ad həlli işləyir' if f_dns.result()[0] == 0 else 'Ad həlli işləmir')
        ntp = f_ntp.result()[1].strip()
        add('Şəbəkə', 'Vaxt sinxronizasiyası', 'ok' if ntp == 'yes' else 'warn',
            'Saat sinxrondur' if ntp == 'yes' else 'Saat sinxron deyil',
            '' if ntp == 'yes' else 'Zəng vaxtları yanlış yazıla bilər.')

        thr = read_file('/sys/devices/platform/soc/soc:firmware/get_throttled')
        if thr:
            try:
                v = int(thr, 16)
                if v & 0x1:
                    add('Cihaz', 'Qidalanma', 'bad', 'Hazırda gərginlik aşağıdır', 'Adapteri və USB-C kabeli dəyişin (5V / 3A).')
                elif v & 0x10000:
                    add('Cihaz', 'Qidalanma', 'warn', 'Açılışdan bəri gərginlik düşməsi qeydə alınıb',
                        'Adapter və ya kabel zəifdir; rəsmi 5V / 3A adapter tövsiyə olunur.')
                else:
                    add('Cihaz', 'Qidalanma', 'ok', 'Gərginlik normaldır')
            except ValueError:
                pass
        t = temperature()
        if t is not None:
            add('Cihaz', 'Temperatur', 'ok' if t < 70 else 'warn' if t < 80 else 'bad', '%s °C' % t,
                '' if t < 70 else 'Soyutmanı yoxlayın.')
        du = shutil.disk_usage('/')
        pct = round(du.used * 100 / du.total)
        add('Cihaz', 'Disk', 'ok' if pct < 85 else 'warn' if pct < 95 else 'bad',
            '%d%% dolu (%.1f GB boş)' % (pct, du.free / 2**30), '' if pct < 85 else 'Köhnə yazıları və loqları təmizləyin.')
        total, avail = meminfo()
        if total:
            mp = round((total - avail) * 100 / total)
            add('Cihaz', 'Yaddaş', 'ok' if mp < 90 else 'warn', '%d%% istifadə olunur' % mp)
        add('Cihaz', 'Zəng tarixçəsi faylı', 'ok' if os.path.exists(CDR) else 'warn',
            CDR if os.path.exists(CDR) else CDR + ' tapılmadı')
        return {'checks': out, 'at': datetime.now(TZ).strftime('%H:%M:%S')}
    return cached('diag', 20, read)


def tail_log(n):
    for path in (LOG, LOG + '.1'):
        try:
            size = os.path.getsize(path)
            if size == 0:
                continue
            with open(path, 'rb') as f:
                f.seek(max(0, size - 400000))
                data = f.read().decode('utf-8', 'replace')
            lines = re.sub(r'\x1b\[[0-9;]*m', '', data).splitlines()
            return {'file': path, 'lines': lines[-n:]}
        except OSError:
            continue
    return {'file': LOG, 'lines': []}


# ---------------------------------------------------------------- HTTP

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
        self.send_header('X-Frame-Options', 'DENY')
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
            elif u.path == '/api/system':
                self.send(200, system())
            elif u.path == '/api/diag':
                if 'force' in q:
                    with _lock:
                        _cache.pop('diag', None)
                self.send(200, diag())
            elif u.path == '/api/log':
                self.send(200, tail_log(400))
            elif u.path.startswith('/rec/'):
                self.recording(unquote(u.path[5:]), 'dl' in q)
            else:
                self.send(404, 'Not found', 'text/plain')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send(500, {'error': str(e)})

    def recording(self, name, download):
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
        if download:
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
:root{--bg:#f3f5f8;--card:#fff;--side:#111827;--sidefg:#c9d1de;--sideact:#1f2a3d;--fg:#18202e;--mut:#667085;--line:#e4e7ec;--soft:#f7f8fa;
--ok:#12805c;--okbg:#e2f5ed;--bad:#b42318;--badbg:#fdecea;--warn:#b25e09;--warnbg:#fdf1e0;--info:#3b5bdb;--infobg:#e9eeff;--acc:#2f5fe0}
@media(prefers-color-scheme:dark){:root{--bg:#0e1116;--card:#171b22;--side:#0a0d12;--sidefg:#aeb7c6;--sideact:#1b2331;--fg:#e5e8ee;--mut:#8e98a8;--line:#272d38;--soft:#1c2129;
--ok:#4fcf9f;--okbg:#12322a;--bad:#ff8f84;--badbg:#3a1b18;--warn:#f3b562;--warnbg:#38290f;--info:#9db4ff;--infobg:#1b2547;--acc:#7fa2ff}}
*{box-sizing:border-box}html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;display:flex}
aside{width:228px;flex:none;background:var(--side);color:var(--sidefg);display:flex;flex-direction:column;position:sticky;top:0;height:100vh}
.brand{display:flex;align-items:center;gap:10px;padding:18px 18px 16px;color:#fff;font-weight:700;font-size:17px;letter-spacing:.2px}
.brand i{width:28px;height:28px;border-radius:8px;background:var(--acc);display:grid;place-items:center;font-style:normal;font-size:14px;color:#fff}
nav{padding:6px 10px;display:flex;flex-direction:column;gap:2px;flex:1;overflow:auto}
nav a{display:flex;align-items:center;gap:11px;padding:9px 11px;border-radius:8px;color:inherit;text-decoration:none;font-weight:500}
nav a:hover{background:var(--sideact);color:#fff}nav a.on{background:var(--sideact);color:#fff;box-shadow:inset 3px 0 0 var(--acc)}
nav a svg{width:17px;height:17px;flex:none;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
nav a .n{margin-left:auto;font-size:11px;padding:1px 7px;border-radius:999px;background:var(--bad);color:#fff;font-weight:700}
.foot{padding:12px 18px;font-size:12px;color:#6b7686;border-top:1px solid #1c2330}
.main{flex:1;min-width:0;display:flex;flex-direction:column}
header{display:flex;align-items:center;gap:14px;padding:14px 26px;background:var(--card);border-bottom:1px solid var(--line);position:sticky;top:0;z-index:5}
header h1{margin:0;font-size:18px;font-weight:650}header .sp{flex:1}header small{color:var(--mut);font-variant-numeric:tabular-nums}
#page{padding:22px 26px 60px;max-width:1560px;width:100%}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:14px;margin-bottom:18px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px}
.tile .k{color:var(--mut);font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.05em}
.tile .v{font-size:26px;font-weight:680;margin-top:6px;line-height:1.15}.tile .s{color:var(--mut);font-size:12.5px;margin-top:4px}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(380px,1fr));gap:18px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;margin-bottom:18px}.cols .card{margin:0}
.card>h2{font-size:14px;font-weight:650;margin:0;padding:13px 18px;border-bottom:1px solid var(--line);display:flex;align-items:center;gap:10px}
.card>h2 .sp{flex:1}.card>h2 small{font-weight:400;color:var(--mut)}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}
th,td{text-align:left;padding:9px 18px;border-bottom:1px solid var(--line);white-space:nowrap;vertical-align:middle}
th{font-size:11.5px;color:var(--mut);font-weight:650;text-transform:uppercase;letter-spacing:.04em;background:var(--soft)}
tr:last-child td{border-bottom:0}tbody tr:hover td{background:var(--soft)}td.num{font-variant-numeric:tabular-nums}td small,.m{color:var(--mut)}
.b{display:inline-flex;align-items:center;gap:6px;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:650}
.b:before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.ok{color:var(--ok);background:var(--okbg)}.bad{color:var(--bad);background:var(--badbg)}.warn{color:var(--warn);background:var(--warnbg)}.info{color:var(--info);background:var(--infobg)}.off{color:var(--mut);background:var(--soft)}
.bar{display:flex;flex-wrap:wrap;gap:8px;padding:13px 18px;border-bottom:1px solid var(--line);align-items:center}
input,select,button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--line);border-radius:8px;padding:7px 10px}
input:focus,select:focus{outline:2px solid var(--acc);outline-offset:-1px}
button{cursor:pointer;font-weight:550}button:hover{background:var(--soft)}button.p{background:var(--acc);border-color:var(--acc);color:#fff}button.p:hover{filter:brightness(1.08)}
label.c{display:flex;align-items:center;gap:6px;color:var(--mut)}
audio{height:30px;width:220px;vertical-align:middle}a{color:var(--acc)}
.empty{padding:22px 18px;color:var(--mut)}.err{color:var(--bad)}
.chk{display:flex;gap:13px;padding:13px 18px;border-bottom:1px solid var(--line);align-items:flex-start}.chk:last-child{border-bottom:0}
.chk .d{width:10px;height:10px;border-radius:50%;margin-top:6px;flex:none}.chk .t{font-weight:600}.chk .h{color:var(--mut);font-size:13px;margin-top:2px}
.d.ok{background:var(--ok)}.d.bad{background:var(--bad)}.d.warn{background:var(--warn)}.d.info{background:var(--info)}
.grp{padding:9px 18px;font-size:11.5px;font-weight:650;text-transform:uppercase;letter-spacing:.05em;color:var(--mut);background:var(--soft);border-bottom:1px solid var(--line)}
dl{display:grid;grid-template-columns:190px 1fr;margin:0}dt,dd{padding:10px 18px;border-bottom:1px solid var(--line);margin:0}dt{color:var(--mut)}
.meter{height:6px;border-radius:3px;background:var(--line);overflow:hidden;margin-top:6px;max-width:320px}.meter i{display:block;height:100%;background:var(--acc)}
pre{margin:0;padding:14px 18px;max-height:65vh;overflow:auto;font:12px/1.55 ui-monospace,Consolas,monospace;white-space:pre-wrap;word-break:break-word}
pre .E{color:var(--bad)}pre .W{color:var(--warn)}
.more{padding:12px 18px;text-align:center;border-top:1px solid var(--line)}
@media(max-width:820px){body{flex-direction:column}aside{width:auto;height:auto;position:static;flex-direction:row;align-items:center}
.brand{padding:10px 14px}nav{flex-direction:row;padding:6px}nav a span.l{display:none}.foot{display:none}header{padding:12px 16px}#page{padding:16px}
dl{grid-template-columns:130px 1fr}}
</style></head><body>
<aside>
 <div class="brand"><i>S</i>SmartSIP</div>
 <nav id="nav"></nav>
 <div class="foot" id="foot"></div>
</aside>
<div class="main">
 <header><h1 id="title"></h1><span class="sp"></span><span id="pill"></span><small id="clock"></small></header>
 <div id="page"></div>
</div>
<script>
const $=(s,r=document)=>r.querySelector(s);
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const dur=s=>{s=+s||0;const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+':'+String(m).padStart(2,'0'):m)+':'+String(x).padStart(2,'0')};
const upt=s=>{const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?d+' gün '+h+' saat':h?h+' saat '+m+' dəq':m+' dəq'};
const gb=b=>(b/2**30).toFixed(1)+' GB';
const REG={Registered:['Qoşulub','ok'],Rejected:['Qoşulmur','bad'],Unregistered:['Qoşulmur','bad']};
const EP={'Not in use':['Hazır','ok'],'In use':['Danışır','warn'],'Busy':['Məşğul','warn'],'Ringing':['Zəng çalır','warn'],'Ring':['Zəng çalır','warn'],'On Hold':['Gözləmədə','warn'],'Unavailable':['Oflayn','off']};
const DISP={'ANSWERED':['Cavablandı','ok'],'NO ANSWER':['Cavabsız','warn'],'BUSY':['Məşğul','warn'],'FAILED':['Alınmadı','bad']};
const DIR={in:'Gələn',out:'Gedən',int:'Daxili'};
const badge=(m,k)=>{const v=m[k]||[k,'off'];return `<span class="b ${v[1]}">${esc(v[0])}</span>`};
const who=(n,name)=>esc(n)+(name?` <small>${esc(name)}</small>`:'');
const ICON={home:'<path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/>',users:'<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.900 1.900 6.500 5.500"/><path d="M16 5a3.500 3.500 0 010 6.500M18.500 14.800c1.700.800 2.700 2.500 3 5.200"/>',link:'<path d="M10 14a4.500 4.500 0 006.400 0l3-3a4.500 4.500 0 00-6.400-6.400l-1 1"/><path d="M14 10a4.500 4.500 0 00-6.400 0l-3 3a4.500 4.500 0 006.400 6.400l1-1"/>',phone:'<path d="M5 3h4l2 5-2.500 1.500a11 11 0 006 6L16 13l5 2v4a2 2 0 01-2 2A16 16 0 013 5a2 2 0 012-2z"/>',pulse:'<path d="M3 12h4l3-8 4 16 3-8h4"/>',chip:'<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',list:'<path d="M8 6h13M8 12h13M8 18h13M3.500 6h.010M3.500 12h.010M3.500 18h.010"/>'};
const svg=k=>`<svg viewBox="0 0 24 24">${ICON[k]}</svg>`;
let S=null,D=null,cur=null,tick=0;
async function get(u){const r=await fetch(u);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}

const PAGES={
 dash:{title:'İcmal',icon:'home',html:`
  <div class="tiles">
   <div class="tile"><div class="k">Xarici xətt</div><div class="v" id="t-trunk">–</div><div class="s" id="t-trunk-s"></div></div>
   <div class="tile"><div class="k">Telefonlar</div><div class="v" id="t-ph">–</div><div class="s">qoşulu / cəmi</div></div>
   <div class="tile"><div class="k">Aktiv zənglər</div><div class="v" id="t-ch">–</div><div class="s">hazırda</div></div>
   <div class="tile"><div class="k">Bu gün</div><div class="v" id="t-today">–</div><div class="s" id="t-today-s">&nbsp;</div></div>
  </div>
  <div class="cols">
   <div class="card"><h2>Diqqət tələb edənlər <span class="sp"></span><a href="#diag">Diaqnostika</a></h2><div id="issues"><div class="empty">Yoxlanılır…</div></div></div>
   <div class="card"><h2>Aktiv zənglər</h2><div class="scroll" id="chans"></div></div>
  </div>
  <div class="card"><h2>Son zənglər <span class="sp"></span><a href="#calls">Hamısı</a></h2><div class="scroll"><table id="recent"></table></div></div>`,
  enter(){this.calls();this.today()},
  update(){
   if(!S)return;
   const up=S.regs.filter(r=>r.status==='Registered').length;
   $('#t-trunk').innerHTML=!S.regs.length?'–':up===S.regs.length?'<span style="color:var(--ok)">İşləyir</span>':up?'<span style="color:var(--warn)">Qismən</span>':'<span style="color:var(--bad)">İşləmir</span>';
   $('#t-trunk-s').textContent=S.regs.length?up+' / '+S.regs.length+' xətt qoşulub':'trunk qurulmayıb';
   $('#t-ph').textContent=S.phones.filter(p=>p.state!=='Unavailable').length+' / '+S.phones.length;
   $('#t-ch').textContent=S.channels.length?Math.max(1,Math.ceil(S.channels.filter(c=>c.state==='Up').length/2)):0;
   $('#chans').innerHTML=chanTable();
   if(D){const bad=D.checks.filter(c=>c.state==='bad'||c.state==='warn');
    $('#issues').innerHTML=bad.length?bad.map(check).join(''):'<div class="empty">Hər şey qaydasındadır.</div>'}
   if(tick%6===0){this.calls();this.today()}
  },
  async calls(){try{const d=await get('/api/cdr?limit=8');if(cur!=='dash')return;
   $('#recent').innerHTML='<thead><tr><th>Vaxt</th><th>İstiqamət</th><th>Kimdən</th><th>Kimə</th><th>Nəticə</th><th>Danışıq</th></tr></thead><tbody>'+(d.rows.map(r=>`<tr><td class="num">${esc(r.start)}</td><td>${DIR[r.dir]}</td><td>${who(r.src,r.sname)}</td><td>${who(r.dst,r.dname)}</td><td>${badge(DISP,r.disp)}</td><td class="num">${dur(r.bill)}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">Hələ zəng yoxdur.</td></tr>')+'</tbody>'}catch(e){}},
  async today(){const t=new Date(),day=t.getFullYear()+'-'+String(t.getMonth()+1).padStart(2,'0')+'-'+String(t.getDate()).padStart(2,'0');
   try{const a=await get('/api/cdr?limit=1&from='+day+'&to='+day),b=await get('/api/cdr?limit=1&disp=ANSWERED&from='+day+'&to='+day);if(cur!=='dash')return;
    $('#t-today').textContent=a.total;$('#t-today-s').textContent=a.total?b.total+' cavablandı':'zəng olmayıb'}catch(e){}}
 },
 ext:{title:'Daxili nömrələr',icon:'users',html:`
  <div class="card"><div class="bar"><input id="xq" placeholder="Nömrə və ya ad" size="22">
   <select id="xs"><option value="">Hamısı</option><option value="on">Yalnız qoşulu</option><option value="off">Yalnız oflayn</option></select>
   <span class="sp" style="flex:1"></span><small class="m" id="xn"></small></div>
   <div class="scroll"><table id="xt"></table></div></div>`,
  enter(){$('#xq').oninput=$('#xs').onchange=()=>this.update()},
  update(){
   if(!S)return;const q=$('#xq').value.trim().toLowerCase(),f=$('#xs').value;
   const rows=S.phones.filter(p=>(!q||(p.ext+' '+p.name).toLowerCase().includes(q))&&(!f||(f==='on')===(p.state!=='Unavailable')));
   $('#xn').textContent=rows.length+' nömrə';
   $('#xt').innerHTML='<thead><tr><th>Nömrə</th><th>Ad</th><th>Vəziyyət</th><th>Cihaz</th><th>Gecikmə</th><th>Son zəng</th></tr></thead><tbody>'+(rows.map(p=>`<tr><td><b>${esc(p.ext)}</b></td><td>${esc(p.name)||'<span class="m">—</span>'}</td><td>${badge(EP,p.state)}</td><td class="num">${p.contacts.map(c=>esc(c.ip)).join(', ')||'<span class="m">—</span>'}</td><td class="num">${p.contacts.map(c=>c.rtt&&c.rtt!=='nan'?Math.round(+c.rtt)+' ms':'').filter(Boolean).join(', ')||'<span class="m">—</span>'}</td><td class="num">${esc(p.last)||'<span class="m">heç vaxt</span>'}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">Uyğun nömrə yoxdur.</td></tr>')+'</tbody>'}
 },
 trunk:{title:'Xarici xətlər',icon:'link',html:`
  <div class="card"><h2>Qeydiyyatlar</h2><div class="scroll"><table id="rt"></table></div></div>
  <div class="card"><h2>Provayderə yol</h2><div id="rp"><div class="empty">Yoxlanılır…</div></div></div>`,
  update(){
   if(!S)return;
   $('#rt').innerHTML='<thead><tr><th>Xətt</th><th>Server</th><th>Vəziyyət</th></tr></thead><tbody>'+(S.regs.map(r=>`<tr><td><b>${esc(r.name)}</b></td><td>${esc(r.server)}</td><td>${badge(REG,r.status)}</td></tr>`).join('')||'<tr><td colspan="3" class="empty">Xarici xətt qurulmayıb.</td></tr>')+'</tbody>';
   if(D){const c=D.checks.filter(c=>c.title==='Provayder serverinə yol'||c.title==='Xarici xətt qeydiyyatı');$('#rp').innerHTML=c.map(check).join('')||'<div class="empty">Məlumat yoxdur.</div>'}
  }
 },
 calls:{title:'Zənglər',icon:'phone',html:`
  <div class="card"><form class="bar" id="f">
   <input name="q" placeholder="Nömrə və ya ad" size="18">
   <select name="dir"><option value="">Bütün istiqamətlər</option><option value="in">Gələn</option><option value="out">Gedən</option><option value="int">Daxili</option></select>
   <select name="disp"><option value="">Bütün nəticələr</option><option value="ANSWERED">Cavablandı</option><option value="NO ANSWER">Cavabsız</option><option value="BUSY">Məşğul</option><option value="FAILED">Alınmadı</option></select>
   <input type="date" name="from" title="Başlanğıc tarix"><input type="date" name="to" title="Son tarix">
   <label class="c"><input type="checkbox" name="rec" value="1"> yalnız yazısı olanlar</label>
   <button class="p">Axtar</button><button type="button" id="reset">Təmizlə</button>
   <span style="flex:1"></span><small class="m" id="cn"></small></form>
   <div class="scroll"><table><thead><tr><th>Vaxt</th><th>İstiqamət</th><th>Kimdən</th><th>Kimə</th><th>Nəticə</th><th>Danışıq</th><th>Yazı</th></tr></thead><tbody id="ct"></tbody></table></div>
   <div class="more" id="cm" hidden><button type="button" id="more">Daha çox göstər</button></div></div>`,
  enter(){this.off=0;$('#f').onsubmit=e=>{e.preventDefault();this.load(0)};$('#f').onchange=()=>this.load(0);
   $('#reset').onclick=()=>{$('#f').reset();this.load(0)};$('#more').onclick=()=>this.load(this.off);this.load(0)},
  update(){},
  async load(off){
   const p=new URLSearchParams(new FormData($('#f')));p.set('limit',100);p.set('offset',off);
   try{const d=await get('/api/cdr?'+p);if(cur!=='calls')return;
    const h=d.rows.map(r=>`<tr><td class="num">${esc(r.start)}</td><td>${DIR[r.dir]}</td><td>${who(r.src,r.sname)}</td><td>${who(r.dst,r.dname)}</td><td>${badge(DISP,r.disp)}</td><td class="num">${dur(r.bill)}</td><td>${r.rec?`<audio controls preload="none" src="/rec/${encodeURIComponent(r.rec)}"></audio> <a href="/rec/${encodeURIComponent(r.rec)}?dl=1">yüklə</a>`:''}</td></tr>`).join('');
    if(off)$('#ct').insertAdjacentHTML('beforeend',h);else $('#ct').innerHTML=h||'<tr><td colspan="7" class="empty">Bu şərtlərə uyğun zəng yoxdur.</td></tr>';
    this.off=off+d.rows.length;$('#cn').textContent=d.total+' zəng';$('#cm').hidden=this.off>=d.total;
   }catch(e){$('#ct').innerHTML='<tr><td colspan="7" class="empty err">Yüklənmədi: '+esc(e.message)+'</td></tr>'}}
 },
 diag:{title:'Diaqnostika',icon:'pulse',html:`
  <div class="card"><h2>Yoxlamalar <small id="dat"></small><span class="sp"></span><button type="button" id="drun">Yenidən yoxla</button></h2><div id="dl"><div class="empty">Yoxlanılır…</div></div></div>`,
  enter(){$('#drun').onclick=async()=>{$('#drun').disabled=true;$('#drun').textContent='Yoxlanılır…';await loadDiag(true);$('#drun').disabled=false;$('#drun').textContent='Yenidən yoxla'}},
  update(){
   if(!D)return;$('#dat').textContent='son yoxlama '+D.at;let g='',h='';
   for(const c of D.checks){if(c.group!==g){g=c.group;h+=`<div class="grp">${esc(g)}</div>`}h+=check(c)}
   $('#dl').innerHTML=h}
 },
 sys:{title:'Sistem',icon:'chip',html:`<div class="card"><h2>Server</h2><dl id="sd"><dt>Yüklənir…</dt><dd></dd></dl></div>`,
  enter(){this.load()},update(){if(tick%2===0)this.load()},
  async load(){try{const s=await get('/api/system');if(cur!=='sys')return;
   const meter=(u,t)=>`<div class="meter"><i style="width:${t?Math.round(u*100/t):0}%"></i></div>`;
   const row=(k,v)=>`<dt>${k}</dt><dd>${v}</dd>`;
   $('#sd').innerHTML=row('Ad',esc(s.hostname))+row('Cihaz',esc(s.model))+row('Əməliyyat sistemi',esc(s.os)+' <span class="m">· nüvə '+esc(s.kernel)+'</span>')
    +row('Asterisk',esc(s.asterisk)||'<span class="err">cavab vermir</span>')+row('SmartSIP','v'+esc(s.smartsip)+' <span class="m">· Python '+esc(s.python)+'</span>')
    +row('IP ünvanlar',s.addresses.map(esc).join('<br>')||'—')+row('Şlüz',esc(s.gateway)||'—')
    +row('İşləmə müddəti',upt(s.uptime))+row('Yük',s.load.map(esc).join(' · ')+' <span class="m">(1 / 5 / 15 dəq)</span>')
    +row('Yaddaş',gb(s.mem_used)+' / '+gb(s.mem_total)+meter(s.mem_used,s.mem_total))
    +row('Disk',gb(s.disk_used)+' / '+gb(s.disk_total)+meter(s.disk_used,s.disk_total))
    +(s.temp!=null?row('Temperatur',s.temp+' °C'):'')}catch(e){$('#sd').innerHTML='<dt class="err">Yüklənmədi</dt><dd>'+esc(e.message)+'</dd>'}}
 },
 log:{title:'Asterisk loqu',icon:'list',html:`
  <div class="card"><div class="bar"><input id="lq" placeholder="Mətn üzrə süz" size="26">
   <select id="ll"><option value="">Bütün səviyyələr</option><option value="ERROR">Yalnız xətalar</option><option value="WARNING|ERROR">Xəbərdarlıq və xətalar</option></select>
   <button type="button" id="lr">Yenilə</button><span style="flex:1"></span><small class="m" id="lf"></small></div><pre id="lp">Yüklənir…</pre></div>`,
  enter(){this.lines=[];$('#lq').oninput=$('#ll').onchange=()=>this.draw();$('#lr').onclick=()=>this.load();this.load()},update(){},
  async load(){try{const d=await get('/api/log');if(cur!=='log')return;this.lines=d.lines;$('#lf').textContent=d.file;this.draw();$('#lp').scrollTop=1e9}catch(e){$('#lp').textContent='Yüklənmədi: '+e.message}},
  draw(){const q=$('#lq').value.toLowerCase(),lv=$('#ll').value?new RegExp('\\b('+$('#ll').value+')\\b'):null;
   const l=this.lines.filter(x=>(!q||x.toLowerCase().includes(q))&&(!lv||lv.test(x)));
   $('#lp').innerHTML=l.map(x=>{const c=/\bERROR\b/.test(x)?'E':/\bWARNING\b/.test(x)?'W':'';return c?`<span class="${c}">${esc(x)}</span>`:esc(x)}).join('\n')||'Uyğun sətir yoxdur.'}
 }
};
function check(c){return `<div class="chk"><span class="d ${c.state}"></span><div><div class="t">${esc(c.title)}</div><div>${esc(c.detail)}</div>${c.hint?`<div class="h">${esc(c.hint)}</div>`:''}</div></div>`}
function chanTable(){return S.channels.length?'<table><thead><tr><th>Kanal</th><th>Zəng edən</th><th>Nömrə</th><th>Vəziyyət</th><th>Müddət</th></tr></thead><tbody>'+S.channels.map(c=>`<tr><td>${esc(c.chan)}</td><td>${esc(c.cid)}</td><td>${esc(c.exten)}</td><td>${esc(c.state)}</td><td class="num">${dur(c.dur)}</td></tr>`).join('')+'</tbody></table>':'<div class="empty">Hazırda aktiv zəng yoxdur.</div>'}
function nav(){const bad=D?D.checks.filter(c=>c.state==='bad').length:0;
 $('#nav').innerHTML=Object.entries(PAGES).map(([k,p])=>`<a href="#${k}" class="${k===cur?'on':''}">${svg(p.icon)}<span class="l">${p.title}</span>${k==='diag'&&bad?`<span class="n">${bad}</span>`:''}</a>`).join('')}
function go(){const k=location.hash.slice(1);cur=PAGES[k]?k:'dash';const p=PAGES[cur];
 $('#title').textContent=p.title;$('#page').innerHTML=p.html;nav();if(p.enter)p.enter();p.update();window.scrollTo(0,0)}
function pill(){if(!S)return;const up=S.regs.filter(r=>r.status==='Registered').length;
 $('#pill').innerHTML=!S.regs.length?'':up===S.regs.length?'<span class="b ok">Xarici xətt işləyir</span>':'<span class="b bad">Xarici xətt işləmir</span>';
 $('#clock').textContent=S.now;$('#foot').textContent='SmartSIP v'+S.version}
async function loadStatus(){try{S=await get('/api/status');pill();tick++;PAGES[cur].update()}catch(e){$('#pill').innerHTML='<span class="b bad">Serverlə əlaqə yoxdur</span>'}}
async function loadDiag(force){try{D=await get('/api/diag'+(force?'?force=1':''));nav();PAGES[cur].update()}catch(e){}}
addEventListener('hashchange',go);go();loadStatus();loadDiag();
setInterval(loadStatus,5000);setInterval(loadDiag,60000);
</script></body></html>
"""

if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
