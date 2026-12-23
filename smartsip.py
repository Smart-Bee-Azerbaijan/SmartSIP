#!/usr/bin/env python3
"""SmartSIP — Asterisk üçün yüngül veb admin paneli.

Monitorinq: status, canlı zənglər, zəng tarixçəsi, yazılar, diaqnostika, sistem, loq.
İdarəetmə: daxili nömrələr (yarat / dəyiş / sil). Nömrələr SmartSIP-in öz bazasında saxlanır və
Asterisk konfiqurasiyası ondan yaradılır; hər dəyişiklik ehtiyat nüsxə + yoxlama + uğursuzluqda
geri qaytarma ilə tətbiq olunur. İdarəetməni aktiv etmək üçün bir dəfə: `smartsip.py adopt`.
Asılılıq yoxdur (yalnız Python 3 standart kitabxanası). Ayarlar: bax .env.example.
"""
import base64, csv, hashlib, hmac, ipaddress, json, os, platform, re, secrets, shutil, socket, sqlite3, subprocess, sys, threading, time
from collections import Counter
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import push
import sms

VERSION = '0.14.2'


def env(name, default=None):
    """SMARTSIP_<AD> oxunur; köhnə PANEL_<AD> adı da qəbul edilir."""
    return os.environ.get('SMARTSIP_' + name, os.environ.get('PANEL_' + name, default))


USER = env('USER', 'admin')
PASS = env('PASSWORD')
PORT = int(env('PORT', '8090'))
ALLOW = [ipaddress.ip_network(x.strip()) for x in
         env('ALLOW', '127.0.0.0/8,192.168.1.0/24').split(',') if x.strip()]
TZ = timezone(timedelta(hours=int(env('TZ_HOURS', '4'))))
CDR = env('CDR', '/var/log/asterisk/cdr-csv/Master.csv')
MON = env('MONITOR', '/var/spool/asterisk/monitor')
LOG = env('LOG', '/var/log/asterisk/messages')
ASTERISK = env('ASTERISK_BIN', '/usr/sbin/asterisk')
# AI köməkçi (aibridge.py): açar və nömrə verilibsə, dialplan-a əlavə olunur.
AI_EXT = (env('AI_EXTENSION') or '').strip() if (os.environ.get('ELEVENLABS_AGENT_ID') or os.environ.get('GEMINI_API_KEY') or '').strip() else ''
AI_PORT = int(env('AI_PORT') or 9092)
# Əlavə AI operatorlar (ayrı körpü xidməti, ayrı bilik): «901:9093,902:9094» — nömrə:port.
AI_EXTRA = {e: int(p) for e, p in re.findall(r'(9\d{2}):(\d{4,5})', env('AI_EXTRA') or '') if AI_EXT and e != AI_EXT}
AI_ALL = ({AI_EXT} if AI_EXT else set()) | set(AI_EXTRA)
# Tətbiq üçün əməkdaş siyahısı: Asterisk-in statik HTTP qovluğunda alt qovluq (məs. /var/lib/asterisk/static-http/smartcall/dir).
# Hər nömrənin öz faylı var, adı SIP parolundan törəyir: siyahını yalnız parolu bilən tətbiq aça bilir. Boşdursa, siyahı yazılmır.
DIRECTORY = (env('DIRECTORY') or '').strip()
AI_MAX_SECONDS = int(env('AI_MAX_SECONDS') or 600)
# İş vaxtı («1-5 10:00-18:00») və qeyri-iş günləri («01.01, 09.03.2027»): bu vaxtdan kənar şəhər zəngini əməkdaş əvəzinə AI qarşılayır.
AI_HOURS = re.fullmatch(r'\s*([1-7])\s*-\s*([1-7])\s+(\d{1,2}):?(\d{2})?\s*-\s*(\d{1,2}):?(\d{2})?\s*', env('AI_HOURS') or '')
AI_HOLIDAYS = sorted(set(re.findall(r'\d{2}\.\d{2}(?:\.\d{4})?', env('AI_HOLIDAYS') or '')))
# Salamlama yazısı (uzantısız yol): səslənəndə daxili nömrə yığmaq olar, yığılmasa AI cavab verir.
AI_WELCOME = (env('AI_WELCOME') or '').strip()
# Salam yazısından sonra daxili nömrənin yığılması neçə saniyə gözlənilir: uzun olsa, zəng edən boş sükut eşidir.
AI_WELCOME_WAIT = max(1, min(int(env('AI_WELCOME_WAIT') or 2), 10))
AI_RING = max(0, min(int(env('AI_RING') or 2), 10))     # cavabdan əvvəl zəng tonu, saniyə
AI_RING_SKIP = set((env('AI_RING_SKIP') or '').replace(',', ' ').split())     # bu operator nömrələri zəng tonu gözləmədən dərhal cavab verir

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
    """Yalnız kodda sabit yazılmış əmrlər üçün; dəyişən hissə yalnız yoxlanmış nömrə (rəqəmlər) ola bilər."""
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
                    # Şəhər zəngi AI köməkçiyə ötürüləndə kontekst dəyişir: istiqamət kanaldan bilinir.
                    if r[3] == 'incoming' or 'trunk' in r[5].lower():
                        d = 'in'
                    elif 'trunk' in r[8].lower() or 'trunk' in r[6].lower():
                        d = 'out'
                    else:
                        d = 'int'
                    start = st.strftime('%Y-%m-%d %H:%M:%S')
                    last[r[1]] = last[r[2]] = start
                    rows.append({'src': r[1], 'dst': r[2], 'start': start,
                                 'dur': int(r[12] or 0), 'bill': int(r[13] or 0), 'disp': r[14],
                                 'uid': r[16], 'dir': d,
                                 # zəngin gəldiyi şəhər nömrəsi (gələn zəng qaydası userfield-ə yazır)
                                 'did': r[17] if len(r) > 17 and re.fullmatch(r'\+?\d{5,15}', r[17]) else ''})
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
                # 44 bayt = yalnız WAV başlığı: səs yazılmayıb (zəng cavablanmayıb)
                if n.endswith('.wav') and os.path.getsize(os.path.join(MON, n)) > 44:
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
        f = rec.get(r['uid']) if r['bill'] > 0 else None   # eyni zəngin cavabsız cəhd sətirlərinə yazı bağlanmır
        if only_rec and not f:
            continue
        if text and text not in (r['src'] + ' ' + r['dst'] + ' ' + r['did'] + ' ' + names.get(r['src'], '') + ' ' + names.get(r['dst'], '')).lower():
            continue
        total += 1
        if total > offset and len(out) < limit:
            out.append(dict(r, rec=f or '', sname=names.get(r['src'], ''), dname=names.get(r['dst'], '')))
    return {'total': total, 'rows': out}


def price(name, default):
    try:
        return max(0.0, float(env(name) or default))
    except ValueError:
        return default


# AI operatorun xərci: 1 milyon token üçün ABŞ dolları. Modelin qiyməti dəyişəndə .env-də yenilənir.
AI_PRICE = {'in_text': price('AI_PRICE_IN_TEXT', 0.75), 'in_audio': price('AI_PRICE_IN_AUDIO', 3.0),
            'out_text': price('AI_PRICE_OUT_TEXT', 4.5), 'out_audio': price('AI_PRICE_OUT_AUDIO', 12.0)}
AI_USD_RATE = price('AI_USD_RATE', 1.7)                 # 1 dollar neçə manatdır


def ai_cost(r):
    """Bir zəngin təxmini xərci, dollarla. Model səs/mətn bölgüsü verməyibsə: giriş mətn (təlimat), çıxış səs sayılır."""
    ai = r['audio_in'] if r['audio_in'] is not None else 0
    ao = r['audio_out'] if r['audio_out'] is not None else r['tokens_out']
    return ((r['tokens_in'] - ai) * AI_PRICE['in_text'] + ai * AI_PRICE['in_audio'] +
            (r['tokens_out'] - ao) * AI_PRICE['out_text'] + ao * AI_PRICE['out_audio']) / 1e6


def report(q):
    """Günlük hesabat: zəng trafiki (zəng tarixçəsindən) və AI operatorun sərfi (ai_calls-dan)."""
    try:
        n = max(1, min(int(q.get('days', ['14'])[0]), 92))
    except ValueError:
        n = 14
    today = datetime.now(TZ).date()
    days = {(today - timedelta(days=i)).isoformat(): {
        'calls': 0, 'answered': 0, 'in': 0, 'out': 0, 'int': 0, 'talk': 0,
        'ai_calls': 0, 'ai_seconds': 0, 'tokens_in': 0, 'tokens_out': 0, 'cost': 0.0} for i in range(n)}
    for r in load_cdr()[0]:
        d = days.get(r['start'][:10])
        if d is None:
            continue
        d['calls'] += 1
        d[r['dir']] += 1
        if r['disp'] == 'ANSWERED':
            d['answered'] += 1
            d['talk'] += r['bill']
    try:
        with closing(db()) as c:
            for r in c.execute('SELECT * FROM ai_calls WHERE at >= ?', (min(days),)):
                d = days.get(r['at'][:10])
                if d is not None:
                    d['ai_calls'] += 1
                    d['ai_seconds'] += r['seconds']
                    d['tokens_in'] += r['tokens_in']
                    d['tokens_out'] += r['tokens_out']
                    d['cost'] += ai_cost(r)
            since = (c.execute('SELECT MIN(at) FROM ai_calls').fetchone()[0] or '')[:10]
            pending = c.execute('SELECT COUNT(*) FROM ai_messages WHERE done=0').fetchone()[0]
    except sqlite3.Error:
        since, pending = '', 0
    out = [dict(v, day=k, cost=round(v['cost'], 4)) for k, v in sorted(days.items(), reverse=True)]
    total = {k: round(sum(d[k] for d in out), 4) for k in out[0] if k != 'day'}
    return {'days': out, 'total': total, 'since': since, 'rate': AI_USD_RATE, 'price': AI_PRICE, 'pending': pending}


REPORT_PHONE = (env('REPORT_PHONE') or '').strip()      # həftəlik yekunun SMS ilə getdiyi nömrə; boşdursa, göndərilmir


def weekly_text(now=None):
    """Ötən 7 günün (bu gün daxil deyil) bir SMS-lik yekunu."""
    r = report({'days': ['8']})
    d = [x for x in r['days'] if x['day'] != (now or datetime.now(TZ)).date().isoformat()][:7]
    t = {k: sum(x[k] for x in d) for k in ('calls', 'answered', 'talk', 'ai_calls', 'cost')}
    h, m = divmod(t['talk'] // 60, 60)
    return ('SmartSIP, heftelik yekun: %d zeng, %d cavablandi, danisiq %d saat %d deq. AI operator: %d zeng, texmini xerc %.2f AZN. '
            'Geri zeng gozleyen mesaj: %d.' % (t['calls'], t['answered'], h, m, t['ai_calls'], t['cost'] * r['rate'], r['pending']))


def weekly_loop():
    """Bazar ertəsi saat 9-dan sonra, həftədə bir dəfə yekunu SMS ilə göndərir."""
    while REPORT_PHONE and sms.ready():
        try:
            n = datetime.now(TZ)
            week = '%d-%02d' % n.isocalendar()[:2]
            with closing(db()) as c:
                if n.weekday() == 0 and n.hour >= 9 and setting(c, 'weekly_sent') != week:
                    ok, info = sms.send(REPORT_PHONE, weekly_text(n))
                    print('Həftəlik yekun: ' + ('göndərildi' if ok else 'göndərilmədi: ' + str(info)), flush=True)
                    c.execute('INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', ('weekly_sent', week))
        except Exception as e:
            print('Həftəlik yekun alınmadı: %s' % e, flush=True)
        time.sleep(300)


# ---------------------------------------------------------------- status

def status():
    def read():
        _, names, last = load_cdr()
        own, firm = ext_names(), companies_get()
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
                    phones.append({'ext': ext, 'name': own.get(ext) or names.get(ext, ''), 'managed': ext in own, 'company': firm['ext'].get(ext, ''), 'state': m.group(2),
                                   'calls': int(m.group(3)), 'contacts': contacts.get(ext, []),
                                   'last': last.get(ext, '')})
        chans = []
        for l in cli('core show channels concise').splitlines():
            p = l.split('!')
            if len(p) >= 12:
                chans.append({'chan': p[0], 'exten': p[2], 'state': p[4], 'app': p[5], 'cid': p[7], 'bridge': p[12] if len(p) > 12 else '',
                              'dur': int(p[11]) if p[11].isdigit() else 0})
        return {'regs': regs, 'phones': phones, 'channels': chans,
                'now': datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S'), 'version': VERSION, 'managed': managed(), 'routing': routing_managed(), 'companies': firm['names']}
    return cached('status', 3, read)


def live_channels():
    return [l.split('!')[0] for l in cli('core show channels concise').splitlines() if l.count('!') >= 11]


def dial_number(v):
    n = re.sub(r'[\s()\-]', '', str(v or ''))
    if n.startswith('+994'):
        n = '0' + n[4:]
    elif n.startswith('994') and len(n) == 12:
        n = '0' + n[3:]
    if not re.fullmatch(r'\d{3,15}', n):
        raise UserError('Nömrə yanlışdır. Nümunə: 0551234567 və ya daxili 101.')
    return n


def call_log(action, target, detail):
    with closing(db()) as c, c:
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), action, target, detail))
    with _lock:
        _cache.pop('status', None)


def call_start(d):
    """«Zəng et»: əvvəl əməkdaşın telefonu çalır, götürəndə nömrə yığılır."""
    ext = str(d.get('from') or '')
    if ext not in ext_names():
        raise UserError('Daxili nömrə seçin.')
    n = dial_number(d.get('to'))
    cli('channel originate Local/%s@%s extension %s*%s@%s' % (ext, CALLME_CONTEXT, ext, n, CLICK_CONTEXT))
    call_log('call', ext, 'paneldən zəng: %s -> ***%s' % (ext, n[-3:]))
    return {'ok': True}


def call_announce(d):
    """Elan zəngi: mətn süni səslə oxunur, nömrəyə zəng gedir, götürəndə elan iki dəfə səslənir."""
    import hashlib
    from array import array
    n = dial_number(d.get('to'))
    text = ' '.join(str(d.get('text') or '').split())
    if not 5 <= len(text) <= 500:
        raise UserError('Elan mətni 5–500 simvol olmalıdır.')
    folder = os.path.join(STATE, 'sounds', 'panel')
    path = os.path.join(folder, hashlib.sha256(text.encode()).hexdigest()[:16])
    if not os.path.exists(path + '.sln'):
        try:
            import aibridge
        except Exception:
            raise UserError('Səsləndirmə qurulmayıb (AI köməkçi lazımdır).')
        raw = None
        for _ in range(2):
            try:
                raw = aibridge.speak(text)
                break
            except Exception as e:
                err = str(e)[:120]
        if not raw:
            raise UserError('Mətn səsləndirilmədi: ' + err)
        a = array('h')
        a.frombytes(raw)
        if sys.byteorder == 'little':                       # səs şəbəkə sırasındadır, .sln kiçik-sonluq istəyir
            a.byteswap()
        os.makedirs(folder, exist_ok=True)
        with open(path + '.new', 'wb') as f:
            f.write(b'\0' * 9600 + a.tobytes() + b'\0' * 8000)
        os.replace(path + '.new', path + '.sln')
    secs = os.path.getsize(path + '.sln') // 16000
    cli('channel originate Local/%s@%s application Playback %s&%s' % (n, PANEL_CONTEXT, path, path))
    call_log('announce', '', 'elan zəngi: ***%s, %d san' % (n[-3:], secs))
    return {'ok': True, 'seconds': secs}


def call_transfer(d):
    """Canlı zəngin bir tərəfini başqa daxili nömrəyə keçirir; o biri tərəf xətdən düşür."""
    chan, ext = str(d.get('chan') or ''), str(d.get('ext') or '')
    if not re.fullmatch(r'[\w/@.:;+\-]{1,120}', chan) or chan not in live_channels():
        raise UserError('Bu zəng artıq bitib.')
    if ext not in ext_names() and ext not in AI_ALL:
        raise UserError('Daxili nömrə seçin.')
    cli('channel redirect %s %s,%s,1' % (chan, DIAL_CONTEXT, ext))
    call_log('transfer', ext, 'zəng paneldən %s nömrəsinə ötürüldü' % ext)
    return {'ok': True}


def call_hangup(d):
    """Paneldən canlı zəngi bitirir. Kanal adı yalnız hazırda mövcud olan kanallardan biri ola bilər."""
    chan = str(d.get('chan') or '')
    if not re.fullmatch(r'[\w/@.:;+\-]{1,120}', chan) or chan not in live_channels():
        raise UserError('Bu zəng artıq bitib.')
    cli('channel request hangup ' + chan)
    with closing(db()) as c, c:
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'hangup', '', 'zəng paneldən bitirildi'))
    with _lock:
        _cache.pop('status', None)
    return {'ok': True}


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


# ---------------------------------------------------------------- nömrələrin idarəsi

STATE = env('STATE_DIR', '/var/lib/smartsip')
DB = os.path.join(STATE, 'smartsip.db')
BACKUPS = os.path.join(STATE, 'backups')
AST_ETC = env('ASTERISK_ETC', '/etc/asterisk')
GEN_DIR = os.path.join(AST_ETC, 'smartsip')
GEN_PJSIP = os.path.join(GEN_DIR, 'pjsip_extensions.conf')
GEN_DIAL = os.path.join(GEN_DIR, 'extensions.conf')
DIAL_CONTEXT = 'smartsip-extensions'
RING_CONTEXT, PUSH_CONTEXT = 'smartsip-ring', 'smartsip-push'
# Paneldən başladılan zənglər: elan zəngi, «zəng et» (əvvəl əməkdaşın telefonu çalır) və onun çaldırma qolu.
PANEL_CONTEXT, CLICK_CONTEXT, CALLME_CONTEXT = 'smartsip-panel', 'smartsip-click', 'smartsip-callme'
PUSH_AGI = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'push.py')
EXT_RE = re.compile(r'[1-8]\d{2,4}')
NAME_BAD = re.compile(r'["<>;\[\]\\\r\n]')
PASS_RE = re.compile(r'[A-Za-z0-9._~!@#%^*+=\-]{8,64}')
FALLBACK_PROFILE = {
    'endpoint': [['context', 'internal'], ['disallow', 'all'], ['allow', 'ulaw'], ['allow', 'alaw'],
                 ['dtmf_mode', 'rfc4733'], ['allow_transfer', 'yes'], ['rtp_symmetric', 'yes'],
                 ['rewrite_contact', 'yes'], ['force_rport', 'yes'], ['direct_media', 'no']],
    'auth': [['auth_type', 'userpass']],
    'aor': [['max_contacts', '5'], ['qualify_frequency', '30']]}
MIGRATIONS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')
_apply_lock = threading.Lock()


class UserError(Exception):
    """İstifadəçiyə göstərilən xəta (yanlış giriş və ya tətbiq olunmayan dəyişiklik)."""


def db():
    c = sqlite3.connect(DB, timeout=10, isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def migrate():
    """migrations/NNN_ad.up.sql fayllarından hələ tətbiq olunmayanları nömrə sırası ilə tətbiq edir."""
    with closing(db()) as c:
        c.execute('CREATE TABLE IF NOT EXISTS schema_migrations(version TEXT PRIMARY KEY, applied TEXT NOT NULL)')
        done = {r[0] for r in c.execute('SELECT version FROM schema_migrations')}
        for f in sorted(x for x in os.listdir(MIGRATIONS) if x.endswith('.up.sql')):
            v = f[:-len('.up.sql')]
            if v not in done:
                c.executescript('BEGIN;\n' + read_file(os.path.join(MIGRATIONS, f)) + '\nCOMMIT;')
                c.execute('INSERT INTO schema_migrations VALUES(?,?)', (v, now_s()))


def now_s():
    return datetime.now(TZ).strftime('%Y-%m-%d %H:%M:%S')


def managed():
    def read():
        if not os.path.exists(DB):
            return False
        try:
            with closing(db()) as c:
                r = c.execute("SELECT value FROM settings WHERE key='adopted'").fetchone()
                return bool(r and r[0] == '1')
        except sqlite3.Error:
            return False
    return cached('managed', 5, read)


def ext_names():
    """{nömrə: ad} — SmartSIP-in idarə etdiyi nömrələr (idarəetmə aktiv deyilsə boş)."""
    def read():
        if not managed():
            return {}
        with closing(db()) as c:
            return {r['ext']: r['name'] for r in c.execute('SELECT ext, name FROM extensions')}
    return cached('ext_names', 3, read)


def ring(exts, timeout):
    """Nömrələrin bütün cihazlarını birlikdə çaldıran dialplan sətirləri (bax: ring_contexts)."""
    return ([' same => n,Set(SSDIAL=)'] + [' same => n,Gosub(%s,%s,1)' % (RING_CONTEXT, e) for e in exts]
            + [' same => n,Dial(${SSDIAL},%d)' % timeout])


def ring_contexts():
    """Dial(PJSIP/NÖMRƏ) yalnız bir cihazı çaldırır; burada nömrənin qoşulu cihazlarının hamısı SSDIAL-a yığılır.
    Push ilə oyanan telefon (iPhone, batareyaya qənaət edən Android) üçün ayrıca qol: push.py telefonu oyadır,
    qoşulan kimi o da çalır. Zəng edən bu vaxt adi siqnal eşidir."""
    return ['[%s]' % RING_CONTEXT,
            'exten => _X.,1,Set(SSC=${PJSIP_DIAL_CONTACTS(${EXTEN})})',
            ' same => n,GotoIf($[${LEN(${SSC})} > 0]?push)', ' same => n,Set(SSC=PJSIP/${EXTEN})',
            ' same => n(push),GotoIf($[${DB_EXISTS(%s/${EXTEN})} = 0]?add)' % PUSH_CONTEXT,
            ' same => n,Set(SSC=${SSC}&Local/${EXTEN}@%s/n)' % PUSH_CONTEXT,
            ' same => n(add),GotoIf($[${LEN(${SSDIAL})} = 0]?first)', ' same => n,Set(SSDIAL=${SSDIAL}&${SSC})', ' same => n,Return()',
            ' same => n(first),Set(SSDIAL=${SSC})', ' same => n,Return()', '',
            '[%s]' % PUSH_CONTEXT,
            'exten => _X.,1,Set(CDR_PROP(disable)=1)', ' same => n,Ringing()',
            ' same => n,AGI(%s,${EXTEN})' % PUSH_AGI, ' same => n,GotoIf($[${LEN(${SSNEW})} = 0]?end)',
            ' same => n,Dial(${SSNEW},60)', ' same => n(end),Hangup()', '']


def ai_open():
    """0,1 saniyəlik sükut faylı (uzantısız yol). Dial onu körpüyə səsləndirir: körpü zəngi ilk səs paketindən tanıyır,
    mobil şəbəkə isə zəng edən susanda paket göndərmir — bu olmasa, operator zəng edən danışana qədər susur."""
    path = os.path.join(STATE, 'sounds', 'open')
    try:
        if not os.path.exists(path + '.sln'):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path + '.sln', 'wb') as f:
                f.write(bytes(1600))
    except OSError:
        pass
    return path


def out_context():
    try:
        with closing(db()) as c:
            return setting(c, 'outbound_context', 'internal')
    except Exception:
        return 'internal'


def render(rows):
    """Bazadakı nömrələrdən (pjsip mətni, dialplan mətni) yaradır."""
    head = ['; SmartSIP tərəfindən yaradılıb. Əl ilə dəyişməyin: növbəti dəyişiklikdə üstündən yazılacaq.', '']
    p, d = list(head), head + ring_contexts() + ['[%s]' % DIAL_CONTEXT]
    for r in sorted(rows, key=lambda r: int(r['ext'])):
        e, name = r['ext'], r['name']
        p += ['[%s]' % e, 'type=endpoint']
        p += ['%s=%s' % (k, v) for k, v in json.loads(r['endpoint_opts']) if not (name and k == 'callerid')]
        if name:
            p.append('callerid="%s" <%s>' % (name, e))
        p += ['auth=' + r['auth_name'], 'aors=' + r['aor_name'], '', '[%s]' % r['auth_name'], 'type=auth']
        p += ['%s=%s' % (k, v) for k, v in json.loads(r['auth_opts'])]
        p += ['username=' + r['auth_user'], 'password=' + r['password'], '', '[%s]' % r['aor_name'], 'type=aor']
        p += ['%s=%s' % (k, v) for k, v in json.loads(r['aor_opts'])] + ['']
        d += ['exten => %s,1,NoOp(SmartSIP: ${CALLERID(num)} -> ${EXTEN})' % e,
              ' same => n,MixMonitor(${UNIQUEID}-${CALLERID(num)}-${EXTEN}.wav)']
        d += ring(['${EXTEN}'], 25) + [' same => n,Hangup()']
    if AI_EXT:
        # L(): körpü dayansa belə xətt limitdən bir az sonra Asterisk tərəfindən bağlanır.
        # Əvvəl zəng tonu: səs birdən açılmasın, zəng edən xəttin getdiyini eşitsin.
        tone = [' same => n,Ringing()', ' same => n,Wait(%d)' % AI_RING] if AI_RING else []
        d += ['exten => %s,1,NoOp(SmartSIP AI: ${CALLERID(num)} -> ${EXTEN})' % AI_EXT] + (tone if AI_EXT not in AI_RING_SKIP else []) + [' same => n,Answer()']
        if AI_WELCOME:
            d += [' same => n,Read(SSEXT,%s,3,,1,%d)' % (AI_WELCOME, AI_WELCOME_WAIT),
                  ' same => n,GotoIf($["${SSEXT}" = "" | "${SSEXT}" = "%s"]?ai)' % AI_EXT,
                  ' same => n,GotoIf(${DIALPLAN_EXISTS(%s,${SSEXT},1)}?%s,${SSEXT},1)' % (DIAL_CONTEXT, DIAL_CONTEXT)]
        # AI zəngi köçürmək istəyəndə SSNEXT-i yazır; əməkdaş cavab verməsə, zəng edən AI-a qayıdır (SSFAIL).
        def talk(port):
            return ([' same => n(ai),MixMonitor(${UNIQUEID}-${CALLERID(num)}-${EXTEN}.wav)',
                     ' same => n(ask),Dial(UnicastRTP/127.0.0.1:%d/c(slin),10,gA(%s)L(%d))' % (port, ai_open(), (AI_MAX_SECONDS + 15) * 1000),
                     ' same => n,GotoIf($["${SSNEXT}" = ""]?end)', ' same => n,Set(SSTO=${SSNEXT})', ' same => n,Set(SSNEXT=)']
                    + ring(['${SSTO}'], 25)
                    + [' same => n,GotoIf($["${DIALSTATUS}" = "ANSWER"]?end)',
                       ' same => n,Set(SSFAIL=${SSTO})', ' same => n,Goto(ask)', ' same => n(end),Hangup()'])
        d += talk(AI_PORT)
        for e, port in sorted(AI_EXTRA.items()):        # əlavə operator: öz körpüsü, salam səsi yoxdur
            d += ['exten => %s,1,NoOp(SmartSIP AI: ${CALLERID(num)} -> ${EXTEN})' % e] + (tone if e not in AI_RING_SKIP else []) + [' same => n,Answer()'] + talk(port)
        # Heç bir qaydaya uyğun gəlməyən nömrə: AI salamlayır və nömrənin təyin edilmədiyini deyir.
        for pat in ('_X', '_X.'):
            d += ['exten => %s,1,NoOp(SmartSIP unknown: ${CALLERID(num)} -> ${EXTEN})' % pat] + tone + [' same => n,Answer()',
                  ' same => n,Set(SSUNKNOWN=${FILTER(0-9,${EXTEN})})', ' same => n,Goto(%s,%s,ai)' % (DIAL_CONTEXT, AI_EXT)]
    # Paneldən başladılan zənglər. Zəng edənin nömrəsi mütləq yazılır: boş qalsa, xarici xətt zəngi gizli nömrə kimi çıxarır.
    oc = out_context()
    d += ['', '[%s]' % PANEL_CONTEXT, 'exten => _X.,1,Set(CALLERID(all)="Panel" <panel>)', ' same => n,Goto(%s,${EXTEN},1)' % oc,
          '', '[%s]' % CLICK_CONTEXT, 'exten => _X.,1,Set(CALLERID(num)=${CUT(EXTEN,*,1)})',
          ' same => n,Goto(%s,${CUT(EXTEN,*,2)},1)' % oc,
          '', '[%s]' % CALLME_CONTEXT, 'exten => _X.,1,Set(CDR_PROP(disable)=1)']
    d += ring(['${EXTEN}'], 30) + [' same => n,Hangup()']
    return '\n'.join(p) + '\n', '\n'.join(d) + '\n'


def write_atomic(path, text):
    tmp = path + '.new'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


def reload_asterisk(trunks=False, pjsip=True):
    # res_pjsip-in yenilənməsi xarici xətləri yenidən qeydiyyata salır: yalnız zəng qaydası dəyişibsə, onlara toxunma.
    if pjsip or trunks:
        cli('module reload res_pjsip.so')
    if trunks:
        cli('module reload res_pjsip_endpoint_identifier_ip.so')
        cli('module reload res_pjsip_outbound_registration.so')
    cli('dialplan reload')


def endpoint_exists(ext):
    return bool(re.search(r'^\s*Endpoint:\s+%s\b' % re.escape(ext), cli('pjsip show endpoint ' + ext), re.M))


def wait_endpoint(ext, should_exist):
    for _ in range(12):
        if endpoint_exists(ext) == should_exist:
            return True
        time.sleep(0.5)
    return False


def backup_generated(label):
    d = os.path.join(BACKUPS, datetime.now(TZ).strftime('%Y%m%d-%H%M%S') + '-' + label)
    os.makedirs(d, mode=0o750, exist_ok=True)
    for f in os.listdir(GEN_DIR):
        if f.endswith('.conf'):
            shutil.copy2(os.path.join(GEN_DIR, f), d)
    old = sorted(x for x in os.listdir(BACKUPS) if not x.startswith('adopt'))
    for x in old[:-50]:
        shutil.rmtree(os.path.join(BACKUPS, x), ignore_errors=True)


def change(action, ext, mutate, detail=''):
    if not managed():
        raise UserError('Nömrələrin idarəsi aktiv deyil.')
    apply_change(action, ext, mutate, lambda: endpoint_exists(ext) == (action != 'delete'), detail)


def clean_name(v):
    name = str(v or '').strip()
    if len(name) > 40 or NAME_BAD.search(name):
        raise UserError('Ad 40 simvoldan qısa olmalı və " < > ; [ ] \\ işarələri olmamalıdır.')
    return name


def clean_password(v):
    pw = str(v or '')
    if not PASS_RE.fullmatch(pw):
        raise UserError('Parol 8–64 simvol olmalıdır: hərf, rəqəm və . _ ~ ! @ # % ^ * + = - işarələri.')
    return pw


def ext_get(ext):
    with closing(db()) as c:
        r = c.execute('SELECT * FROM extensions WHERE ext=?', (ext,)).fetchone()
    if not r:
        raise UserError('Nömrə tapılmadı.')
    addr = (system()['addresses'] or [''])[0]
    ip = re.search(r'(\d+\.\d+\.\d+\.\d+)', addr)
    opts = json.loads(r['endpoint_opts'])
    return {'ext': r['ext'], 'name': r['name'], 'company': r['company'], 'password': r['password'], 'user': r['auth_user'],
            'server': ip.group(1) if ip else socket.gethostname(), 'port': 5060,
            'webrtc': ['webrtc', 'yes'] in opts, 'created': r['created'], 'updated': r['updated']}


def ext_create(data):
    ext = str(data.get('ext', '')).strip()
    if not EXT_RE.fullmatch(ext):
        raise UserError('Nömrə 3–5 rəqəm olmalı və 1–8 ilə başlamalıdır.')
    name, pw = clean_name(data.get('name')), clean_password(data.get('password') or secrets.token_urlsafe(12).replace('_', 'x'))
    if endpoint_exists(ext):
        raise UserError('%s nömrəsi artıq mövcuddur.' % ext)

    def mutate(c):
        if c.execute('SELECT 1 FROM extensions WHERE ext=?', (ext,)).fetchone():
            raise UserError('%s nömrəsi artıq mövcuddur.' % ext)
        row = c.execute("SELECT value FROM settings WHERE key='default_profile'").fetchone()
        prof = json.loads(row[0]) if row else FALLBACK_PROFILE
        t = now_s()
        c.execute('INSERT INTO extensions(ext, name, password, auth_user, auth_name, aor_name, endpoint_opts, auth_opts, aor_opts, created, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (ext, name, pw, ext, 'auth' + ext, ext, json.dumps(prof['endpoint']),
                   json.dumps(prof['auth']), json.dumps(prof['aor']), t, t))
    change('create', ext, mutate, name)
    if data.get('company'):
        company_set(ext, data['company'])
    return ext_get(ext)


def ext_update(ext, data):
    cur = ext_get(ext)
    name = clean_name(data['name']) if 'name' in data else cur['name']
    pw = clean_password(data['password']) if data.get('password') and data['password'] != cur['password'] else cur['password']
    if 'company' in data and str(data['company'] or '').strip() != cur['company']:
        company_set(ext, data['company'])       # Asterisk-ə aid deyil: yalnız bazada dəyişir
    what = [x for x, ch in (('ad', name != cur['name']), ('parol', pw != cur['password'])) if ch]
    if not what:
        return ext_get(ext)
    change('update', ext, lambda c: c.execute('UPDATE extensions SET name=?, password=?, updated=? WHERE ext=?',
                                              (name, pw, now_s(), ext)), ', '.join(what))
    return ext_get(ext)


def companies_get():
    """{'names': [şirkətlər], 'ext': {nömrə: şirkət}} — nömrələrin şirkət qrupları (yalnız paneldə görünür)."""
    if not managed():
        return {'names': [], 'ext': {}}
    with closing(db()) as c:
        return {'names': [r[0] for r in c.execute('SELECT name FROM companies ORDER BY position, name')],
                'ext': {r['ext']: r['company'] for r in c.execute("SELECT ext, company FROM extensions WHERE company != ''")}}


def company_set(ext, company):
    company = str(company or '').strip()
    with closing(db()) as c:
        if company and not c.execute('SELECT 1 FROM companies WHERE name=?', (company,)).fetchone():
            raise UserError('«%s» adlı şirkət yoxdur.' % company)
        c.execute('UPDATE extensions SET company=?, updated=? WHERE ext=?', (company, now_s(), ext))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'update', ext, 'şirkət: ' + (company or '—')))
        c.commit()
    _cache.pop('status', None)
    directory_publish()


def company_create(d):
    name = clean_name(d.get('name'))
    if not name:
        raise UserError('Şirkətin adını yazın.')
    with closing(db()) as c:
        if c.execute('SELECT 1 FROM companies WHERE name=? COLLATE NOCASE', (name,)).fetchone():
            raise UserError('«%s» artıq var.' % name)
        c.execute('INSERT INTO companies VALUES(?, (SELECT COALESCE(MAX(position), 0) + 1 FROM companies), ?)', (name, now_s()))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'company-create', '', name))
        c.commit()
    _cache.pop('status', None)
    directory_publish()
    return companies_get()


def company_delete(d):
    name = str(d.get('name') or '').strip()
    with closing(db()) as c:
        if not c.execute('SELECT 1 FROM companies WHERE name=?', (name,)).fetchone():
            raise UserError('Şirkət tapılmadı.')
        c.execute("UPDATE extensions SET company='' WHERE company=?", (name,))
        c.execute('DELETE FROM companies WHERE name=?', (name,))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'company-delete', '', name))
        c.commit()
    _cache.pop('status', None)
    directory_publish()
    return companies_get()


def directory_publish():
    """Əməkdaş siyahısını (nömrə, ad, şirkət) tətbiq üçün yazır. Xəta panelin işinə mane olmur."""
    if not DIRECTORY or not managed():
        return 0
    try:
        with closing(db()) as c:
            rows = c.execute('SELECT ext, name, company, password, updated FROM extensions ORDER BY ext').fetchall()
            firms = [r[0] for r in c.execute('SELECT name FROM companies ORDER BY position, name')]
            # Paneldə adı yazılmayan nömrənin adı AI köməkçinin əsas əməkdaş siyahısından götürülür: «100: Ad, Şirkət»
            listed = {}
            for name, text in c.execute('SELECT name, body FROM ai_skills WHERE enabled=1 ORDER BY id'):
                if not re.match(r'\s*\[', name or ''):         # yalnız əsas operatorun bacarıqları
                    for e, line in re.findall(r'(?m)^(\d{2,6})[ \t]*:[ \t]*(\S.*)$', text):
                        listed.setdefault(e, [x.strip() for x in line.split(',', 1)])
        people = []
        for r in rows:
            hint = listed.get(r['ext']) or ['']
            name = r['name'] or ('' if hint[0] == '-' else hint[0])
            firm = r['company'] or next((f for f in firms if len(hint) > 1 and f.lower() == hint[1].lower()), '')
            if name:
                people.append({'ext': r['ext'], 'name': name, 'company': firm})
        body = json.dumps({'updated': max([r['updated'] for r in rows] or ['']), 'companies': firms, 'people': people},
                          ensure_ascii=False, separators=(',', ':'))
        os.makedirs(DIRECTORY, exist_ok=True)
        keep = set()
        for r in rows:
            f = hashlib.sha256(('smartcall-directory:%s:%s' % (r['ext'], r['password'])).encode()).hexdigest() + '.json'
            keep.add(f)
            path = os.path.join(DIRECTORY, f)
            if read_raw(path) != body:
                write_atomic(path, body)
        for f in os.listdir(DIRECTORY):
            if f.endswith('.json') and f not in keep:      # silinmiş nömrə və ya dəyişmiş parol: köhnə ünvan bağlanır
                os.remove(os.path.join(DIRECTORY, f))
        return len(keep)
    except Exception as e:
        print('Əməkdaş siyahısı yazılmadı: %s' % e, flush=True)
        return 0


def directory_loop():
    """AI köməkçinin əməkdaş siyahısı dəyişəndə də tətbiqdəki siyahı yenilənsin."""
    while True:
        directory_publish()
        time.sleep(600)


def names_get():
    if not managed():
        return {}
    with closing(db()) as c:
        return {r['ext']: r['name'] for r in c.execute('SELECT ext, name FROM extensions')}


def names_save(d):
    """Bir neçə nömrənin adını bir dəfəyə dəyişir: Asterisk yalnız bir dəfə yenilənir."""
    cur, new = names_get(), d.get('names')
    if not isinstance(new, dict):
        raise UserError('Yanlış sorğu.')
    diff = {}
    for e, n in new.items():
        if e not in cur:
            raise UserError('%s nömrəsi tapılmadı.' % e)
        try:
            n = clean_name(n)
        except UserError as x:
            raise UserError('%s: %s' % (e, x))
        if n != cur[e]:
            diff[e] = n
    if diff:
        one = sorted(diff)[0]
        change('update', one, lambda c: c.executemany('UPDATE extensions SET name=?, updated=? WHERE ext=?',
                                                      [(n, now_s(), e) for e, n in diff.items()]),
               'ad: ' + ', '.join(sorted(diff)))
    return {'changed': len(diff)}


def ext_delete(ext):
    ext_get(ext)
    def mutate(c):
        if setting(c, 'adopted_routing') == '1':
            used = [', '.join(json.loads(r['numbers'])) for r in c.execute('SELECT numbers, dest FROM inbound_routes').fetchall()
                    if ext in json.loads(r['dest'])]
            if used:
                raise UserError('Bu nömrəyə gələn zəng yönləndirilir (%s). Əvvəlcə yönləndirməni dəyişin.' % '; '.join(used))
        c.execute('DELETE FROM extensions WHERE ext=?', (ext,))
    change('delete', ext, mutate)
    return {'deleted': ext}


def audit_list():
    if not managed():
        return []
    with closing(db()) as c:
        return [dict(r) for r in c.execute('SELECT at, action, ext, detail FROM audit ORDER BY id DESC LIMIT 30')]


# ---------------------------------------------------------------- adopt: mövcud konfiqurasiyanın idxalı

def parse_conf(text):
    lines, secs, cur = text.split('\n'), [], None
    for i, l in enumerate(lines):
        m = re.match(r'\s*\[([^\]]+)\]\s*(\()?', l)
        if m:
            if cur:
                cur['end'] = i
            cur = {'name': m.group(1).strip(), 'start': i, 'end': len(lines), 'type': '', 'opts': [],
                   'tpl': bool(m.group(2)), 'semi': False}
            secs.append(cur)
            continue
        if cur is None:
            continue
        s = re.split(r'(?<!\\);', l, 1)[0].strip()
        if not s or s.startswith('#') or '=' not in s:
            continue
        k, v = (x.strip() for x in s.split('=', 1))
        if v.startswith('>'):
            v = v[1:].strip()
        if k == 'password' and ';' in l:
            cur['semi'] = True
        if k == 'type':
            cur['type'] = v
        else:
            cur['opts'].append([k, v])
    return lines, secs


def cli_params(cmd):
    return dict(re.findall(r'^\s+(\w+)\s+: ?(.*?)\s*$', cli(cmd), re.M))


def adopt(dry_run):
    pj, ex = os.path.join(AST_ETC, 'pjsip.conf'), os.path.join(AST_ETC, 'extensions.conf')
    if not dry_run and os.geteuid() != 0:
        raise SystemExit('root kimi icra edin: sudo python3 smartsip.py adopt')
    pj_text, ex_text = open(pj, encoding='utf-8').read(), open(ex, encoding='utf-8').read()
    lines, secs = parse_conf(pj_text)
    by = {}
    for i, s in enumerate(secs):
        by.setdefault(s['name'], []).append(i)
    rows, rm, skipped = [], set(), []
    for i, s in enumerate(secs):
        if s['type'] != 'endpoint' or not s['name'].isdigit():
            continue
        ext = s['name']
        o = s['opts']
        auths = [x.strip() for k, v in o if k == 'auth' for x in v.split(',')]
        aors = [x.strip() for k, v in o if k == 'aors' for x in v.split(',')]
        a = [j for n in auths for j in by.get(n, []) if secs[j]['type'] == 'auth'] if len(auths) == 1 else []
        r = [j for n in aors for j in by.get(n, []) if secs[j]['type'] == 'aor'] if len(aors) == 1 else []
        same = [j for j in by[ext] if j != i and j not in r and j not in a]
        if len(a) != 1 or len(r) != 1 or same or s['tpl'] or secs[a[0]]['tpl'] or secs[r[0]]['tpl'] or secs[a[0]]['semi'] \
                or not EXT_RE.fullmatch(ext) or len([j for j in by[ext] if secs[j]['type'] == 'endpoint']) != 1:
            skipped.append(ext)
            continue
        ao = dict(secs[a[0]]['opts'])
        if 'username' not in ao or 'password' not in ao:
            skipped.append(ext)
            continue
        rows.append({'ext': ext, 'name': '', 'password': ao['password'], 'auth_user': ao['username'],
                     'auth_name': auths[0], 'aor_name': aors[0],
                     'endpoint_opts': json.dumps([x for x in o if x[0] not in ('auth', 'aors')]),
                     'auth_opts': json.dumps([x for x in secs[a[0]]['opts'] if x[0] not in ('username', 'password')]),
                     'aor_opts': json.dumps(secs[r[0]]['opts'])})
        rm.update((i, a[0], r[0]))
    if not rows:
        raise SystemExit('İdxal ediləcək nömrə tapılmadı.')
    contexts = sorted({v for row in rows for k, v in json.loads(row['endpoint_opts']) if k == 'context'})
    missing_ctx = [c for c in contexts if not re.search(r'^\s*\[%s\]' % re.escape(c), ex_text, re.M)]
    sig = Counter((r['endpoint_opts'], r['auth_opts'], r['aor_opts']) for r in rows).most_common(1)[0][0]
    profile = {'endpoint': json.loads(sig[0]), 'auth': json.loads(sig[1]), 'aor': json.loads(sig[2])}

    kept, ndrop = drop_sections(lines, secs, rm)
    new_pj = kept + '\n\n; Daxili nömrələr SmartSIP tərəfindən idarə olunur (əl ilə dəyişməyin).\n#include smartsip/pjsip_extensions.conf\n'
    new_ex = ex_text
    for c in contexts:
        if c not in missing_ctx:
            new_ex = re.sub(r'^(\s*\[%s\][^\n]*\n)' % re.escape(c), r'\1include => %s\n' % DIAL_CONTEXT, new_ex, 1, re.M)
    new_ex = new_ex.rstrip('\n') + '\n\n; Daxili nömrələrin zəng qaydaları SmartSIP tərəfindən yaradılır.\n#include smartsip/extensions.conf\n'
    gen_p, gen_d = render(rows)

    print('İdxal olunacaq nömrələr (%d): %s' % (len(rows), ', '.join(r['ext'] for r in rows)))
    print('Toxunulmayan (qeyri-standart) nömrələr: %s' % (', '.join(skipped) or 'yoxdur'))
    print('pjsip.conf: %d sətirdən %d-i çıxarılır, #include əlavə olunur' % (len(lines), ndrop))
    print('extensions.conf: [%s] kontekst(lər)inə "include => %s" əlavə olunur' % (', '.join(contexts), DIAL_CONTEXT))
    if missing_ctx:
        raise SystemExit('extensions.conf-da kontekst tapılmadı: ' + ', '.join(missing_ctx))
    print('Yeni nömrələr üçün standart profil: ' + ' '.join('%s=%s' % (k, v) for k, v in profile['endpoint']))
    if dry_run:
        if '--preview' in sys.argv:   # yaradılacaq faylları baxış üçün ayrıca qovluğa yazır
            out = sys.argv[sys.argv.index('--preview') + 1]
            os.makedirs(out, exist_ok=True)
            for n, text in (('pjsip.conf', new_pj), ('extensions.conf', new_ex), ('pjsip_extensions.conf', gen_p), ('smartsip_extensions.conf', gen_d)):
                with open(os.path.join(out, n), 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
        print('\n(sınaq rejimi — heç nə dəyişdirilmədi)')
        return

    triples = [(r['ext'], r['auth_name'], r['aor_name']) for r in rows]
    snap = lambda: {e: (cli_params('pjsip show endpoint ' + e), cli_params('pjsip show auth ' + a), cli_params('pjsip show aor ' + r))
                    for e, a, r in triples}
    eps = lambda: sorted(re.findall(r'^\s*Endpoint:\s+([^\s/<]+)', cli('pjsip show endpoints'), re.M))
    before, before_eps = snap(), eps()
    if any(not v[0] for v in before.values()):
        raise SystemExit('Asterisk-dən cari vəziyyət oxunmadı; heç nə dəyişdirilmədi.')

    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    bdir = os.path.join(BACKUPS, 'adopt-' + stamp)
    os.makedirs(bdir, mode=0o750, exist_ok=True)
    os.makedirs(GEN_DIR, mode=0o750, exist_ok=True)
    shutil.copy2(pj, bdir)
    shutil.copy2(ex, bdir)
    shutil.copy2(pj, pj + '_pre-smartsip_' + stamp)
    shutil.copy2(ex, ex + '_pre-smartsip_' + stamp)

    def restore():
        shutil.copy2(os.path.join(bdir, 'pjsip.conf'), pj)
        shutil.copy2(os.path.join(bdir, 'extensions.conf'), ex)
        reload_asterisk()
    try:
        write_atomic(GEN_PJSIP, gen_p)
        write_atomic(GEN_DIAL, gen_d)
        for f, text in ((pj, new_pj), (ex, new_ex)):
            st = os.stat(f)
            with open(f, 'w', encoding='utf-8', newline='\n') as h:
                h.write(text)
            os.chmod(f, st.st_mode & 0o777)
        for path in (STATE, BACKUPS, bdir, GEN_DIR, GEN_PJSIP, GEN_DIAL):
            shutil.chown(path, 'asterisk', 'asterisk')
        for f in os.listdir(bdir):
            shutil.chown(os.path.join(bdir, f), 'asterisk', 'asterisk')
        reload_asterisk()
        time.sleep(3)
        after, after_eps = snap(), eps()
        diffs = []
        if before_eps != after_eps:
            diffs.append('endpoint siyahısı dəyişdi: %s' % sorted(set(before_eps) ^ set(after_eps)))
        for e in before:
            for kind, b, a in zip(('endpoint', 'auth', 'aor'), before[e], after[e]):
                for k in sorted(set(b) | set(a)):
                    if b.get(k) != a.get(k):
                        diffs.append('%s %s.%s: %r -> %r' % (e, kind, k, b.get(k), a.get(k)))
        if DIAL_CONTEXT not in cli('dialplan show ' + DIAL_CONTEXT):
            diffs.append('dialplan konteksti yüklənmədi')
        if diffs:
            restore()
            print('\nFƏRQ TAPILDI — bütün dəyişikliklər geri qaytarıldı:')
            print('\n'.join('  ' + d for d in diffs[:40]))
            raise SystemExit(1)
    except SystemExit:
        raise
    except BaseException as e:
        restore()
        raise SystemExit('Xəta: %s — dəyişikliklər geri qaytarıldı.' % e)

    migrate()
    with closing(db()) as c:
        t = now_s()
        c.execute('BEGIN')
        for r in rows:
            c.execute('INSERT INTO extensions(ext, name, password, auth_user, auth_name, aor_name, endpoint_opts, auth_opts, aor_opts, created, updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                      (r['ext'], r['name'], r['password'], r['auth_user'], r['auth_name'], r['aor_name'],
                       r['endpoint_opts'], r['auth_opts'], r['aor_opts'], t, t))
        c.execute("INSERT OR REPLACE INTO settings VALUES('default_profile', ?)", (json.dumps(profile),))
        c.execute("INSERT OR REPLACE INTO settings VALUES('adopted', '1')")
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (t, 'adopt', '', '%d nömrə idxal olundu' % len(rows)))
        c.execute('COMMIT')
    os.chmod(DB, 0o600)
    shutil.chown(DB, 'asterisk', 'asterisk')
    print('\nHAZIRDIR: %d nömrənin hamısı əvvəlki ilə eynidir (%d parametr müqayisə olundu).'
          % (len(rows), sum(len(x) for v in before.values() for x in v)))
    print('Ehtiyat nüsxə: ' + bdir)


# ---------------------------------------------------------------- xarici xətlər və zəng yönləndirməsi

GEN_TRUNKS = os.path.join(GEN_DIR, 'pjsip_trunks.conf')
GEN_IN = os.path.join(GEN_DIR, 'inbound.conf')
GEN_OUT = os.path.join(GEN_DIR, 'outbound.conf')
GEN_HEAD = '; SmartSIP tərəfindən yaradılıb. Əl ilə dəyişməyin: növbəti dəyişiklikdə üstündən yazılacaq.\n'
MARK_IN, MARK_OUT = 'SmartSIP inbound:', 'SmartSIP outbound:'
TRUNK_RE = re.compile(r'[a-z][a-z0-9-]{1,30}')
HOST_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,98}[A-Za-z0-9])?')
PROXY_RE = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9.-]{0,98}[A-Za-z0-9])?(?::\d{1,5})?')
NUM_RE = re.compile(r'\+?\d{3,20}')
SIPUSER_RE = re.compile(r'[A-Za-z0-9+@._-]{1,100}')
PATTERN_RE = re.compile(r'_[0-9XZN.!+\[\]-]{1,30}|\+?\d{1,20}')
FALLBACK_TRUNK = {
    'endpoint': [['disallow', 'all'], ['allow', 'alaw,ulaw'], ['direct_media', 'no'], ['force_rport', 'yes'],
                 ['rtp_symmetric', 'yes'], ['rewrite_contact', 'yes']],
    'identify': [], 'auth': [['auth_type', 'userpass']], 'aor': [],
    'registration': [['retry_interval', '60'], ['forbidden_retry_interval', '600'], ['expiration', '3600']],
    'sections': []}


def routing_managed():
    def read():
        if not managed():
            return False
        try:
            with closing(db()) as c:
                r = c.execute("SELECT value FROM settings WHERE key='adopted_routing'").fetchone()
                return bool(r and r[0] == '1')
        except sqlite3.Error:
            return False
    return cached('routing', 5, read)


def setting(c, key, default=''):
    r = c.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def read_raw(path):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read()
    except OSError:
        return None


def trunk_sections(t):
    """Xəttin sahələrindən pjsip bölmələrini qurur: [(növ, [[açar, dəyər], ...]), ...]."""
    x = json.loads(t['extra'])
    name, server, proxy = t['name'], t['server'], t['proxy']
    host = proxy or server
    tr = [['transport', t['transport']]] if t['transport'] else []
    px = [['outbound_proxy', 'sip:%s\\;lr' % proxy]] if proxy else []
    out = [('endpoint', tr + x['endpoint'] + [['outbound_auth', name], ['aors', name],
                                               ['from_domain', server], ['from_user', t['number']]]),
           ('identify', [['endpoint', name], ['match', host.rsplit(':', 1)[0] if ':' in host else host]] + x['identify']),
           ('auth', x['auth'] + [['username', t['username']], ['password', t['password']]]),
           ('aor', [['contact', 'sip:' + host]] + px + x['aor'])]
    if t['register']:
        out.append(('registration', [['outbound_auth', name], ['server_uri', 'sip:' + server],
                                     ['client_uri', 'sip:%s@%s' % (t['number'], server)]] + tr + px + x['registration']))
    return out + [(s['type'], s['opts']) for s in x['sections']]


def trunk_from_sections(name, secs):
    """Əl ilə yazılmış bölmələri xətt sahələrinə çevirir; quruluş standart deyilsə None qaytarır."""
    by = {}
    for s in secs:
        by.setdefault(s['type'], []).append(s)
    if any(len(by.get(k, [])) != 1 for k in ('endpoint', 'auth', 'aor', 'identify')) or len(by.get('registration', [])) > 1 \
            or any(s['tpl'] or s['semi'] for s in secs):
        return None
    take = lambda s, keys: ({k: v for k, v in s['opts'] if k in keys}, [o for o in s['opts'] if o[0] not in keys])
    ep, ep_x = take(by['endpoint'][0], ('transport', 'outbound_auth', 'aors', 'from_domain', 'from_user'))
    idn, idn_x = take(by['identify'][0], ('endpoint', 'match'))
    au, au_x = take(by['auth'][0], ('username', 'password'))
    ao, ao_x = take(by['aor'][0], ('contact', 'outbound_proxy'))
    reg = by.get('registration')
    rg, rg_x = take(reg[0], ('outbound_auth', 'server_uri', 'client_uri', 'transport', 'outbound_proxy')) if reg else ({}, [])
    m = re.fullmatch(r'sip:(.+)\\;lr', ao.get('outbound_proxy', ''))
    proxy = m.group(1) if m else ''
    server = ep.get('from_domain') or rg.get('server_uri', '')[4:]
    number = ep.get('from_user') or rg.get('client_uri', '')[4:].split('@')[0]
    if 'username' not in au or 'password' not in au or not server or not number or ('outbound_proxy' in ao) != bool(proxy):
        return None
    t = {'name': name, 'server': server, 'proxy': proxy, 'number': number, 'username': au['username'],
         'password': au['password'], 'transport': ep.get('transport', ''), 'register': 1 if reg else 0,
         'extra': json.dumps({'endpoint': ep_x, 'identify': idn_x, 'auth': au_x, 'aor': ao_x, 'registration': rg_x,
                              'sections': [{'type': s['type'], 'opts': s['opts']} for s in secs
                                           if s['type'] not in ('endpoint', 'identify', 'auth', 'aor', 'registration')]})}
    # Təhlükəsizlik yoxlaması: sahələrdən qurulan bölmələr orijinalla eyni seçimləri verməlidir.
    norm = lambda pairs: sorted((ty, sorted(Counter(tuple(o) for o in opts).items())) for ty, opts in pairs)
    return t if norm(trunk_sections(t)) == norm((s['type'], s['opts']) for s in secs) else None


def after_hours():
    """Əməkdaşa gedən şəhər zəngi: iş vaxtından kənar və qeyri-iş günü AI köməkçiyə keçir (o, mesaj götürür)."""
    if not AI_EXT or not AI_HOURS:
        return []
    d1, d2, h1, m1, h2, m2 = (int(x or 0) for x in AI_HOURS.groups())
    week, mon = 'mon tue wed thu fri sat sun'.split(), 'jan feb mar apr may jun jul aug sep oct nov dec'.split()
    out = []
    for h in AI_HOLIDAYS:
        if len(h) == 5:
            out += [' same => n,GotoIfTime(*,*,%d,%s?shut)' % (int(h[:2]), mon[int(h[3:5]) - 1])] if 1 <= int(h[3:5]) <= 12 else []
        else:
            out += [' same => n,GotoIf($["${STRFTIME(${EPOCH},,%%d.%%m.%%Y)}" = "%s"]?shut)' % h]
    return out + [' same => n,GotoIfTime(%02d:%02d-%02d:%02d,%s-%s,*,*?open)' % (h1, m1, h2 - (m2 == 0), (m2 - 1) % 60, week[d1 - 1], week[d2 - 1]),
                  ' same => n(shut),Goto(%s,%s,1)' % (DIAL_CONTEXT, AI_EXT)]


def render_routing(c):
    p = [GEN_HEAD]
    for t in c.execute('SELECT * FROM trunks ORDER BY name').fetchall():
        for ty, opts in trunk_sections(t):
            p += ['[%s]' % t['name'], 'type=' + ty] + ['%s=%s' % (k, v) for k, v in opts] + ['']
    i, n_in = [GEN_HEAD], 0
    for r in c.execute('SELECT * FROM inbound_routes ORDER BY id').fetchall():
        dest = json.loads(r['dest'])
        for num in json.loads(r['numbers']):
            n_in += 1
            i += ['exten => %s,1,NoOp(%s ${CALLERID(num)} -> %s)' % (num, MARK_IN, '+'.join(dest))]
            # zəng AI köməkçiyə və ya başqa nömrəyə ötürüləndə də tarixçədə hansı şəhər nömrəsinə gəldiyi qalır
            i += [' same => n,Set(CDR(userfield)=${EXTEN})']
            # nömrə gizli gəlirsə, telefonda «Anonymous» əvəzinə zəngin hansı xəttə gəldiyi görünür
            i += [' same => n,ExecIf($["${TOLOWER(${CALLERID(num)})}" = "anonymous" | "${CALLERID(num)}" = ""]?Set(CALLERID(name)=Xett %s))' % num[-2:]]
            if dest[0] in AI_ALL:                   # zəngi AI köməkçi qarşılayır; yazını və köçürməni onun dialplanı edir
                i += [' same => n,Goto(%s,%s,1)' % (DIAL_CONTEXT, dest[0]), '']
                continue
            people = [e for e in dest if not re.fullmatch(r'9\d{2}', e)]      # AI söndürülüb: ardınca yazılan nömrələr çalır
            if not people:
                i += [' same => n,Congestion(5)', ' same => n,Hangup()', '']
                continue
            i += after_hours()
            i += [' same => n%s,MixMonitor(${UNIQUEID}-${CALLERID(num)}-%s.wav,b)' % ('(open)' if AI_EXT and AI_HOURS else '', people[0])]
            i += ring(people, r['timeout']) + [' same => n,Hangup()', '']
    o, n_out = [GEN_HEAD], 0
    lines = {t['name']: t['server'] for t in c.execute('SELECT name, server FROM trunks ORDER BY name')}
    for r in c.execute('SELECT * FROM outbound_rules ORDER BY position, id').fetchall():
        n_out += 1
        o += ['exten => %s,1,NoOp(%s ${EXTEN})' % (r['pattern'], MARK_OUT),
              ' same => n,Set(CALLEDNUM=%s${EXTEN:%d})' % (r['prepend'], r['strip']),
              ' same => n,MixMonitor(${UNIQUEID}-${CALLERID(num)}-${CALLEDNUM}.wav)',
              ' same => n,Dial(PJSIP/${CALLEDNUM}@%s,%d)' % (r['trunk'], r['timeout'])]
        # Xətt məşğuldursa (operator ikinci zəngi rədd edir), eyni operatorun o biri nömrələri ilə yenidən yığılır.
        # Zəng edilən adam məşğuldursa (BUSY), yenidən yığılmır.
        for spare in [n for n, srv in lines.items() if n != r['trunk'] and srv == lines.get(r['trunk'])]:
            o += [' same => n,GotoIf($["${DIALSTATUS}" = "CHANUNAVAIL" | "${DIALSTATUS}" = "CONGESTION" | "${HANGUPCAUSE}" = "21"]?:end)',
                  ' same => n,Dial(PJSIP/${CALLEDNUM}@%s,%d)' % (spare, r['timeout'])]
        o += [' same => n(end),Hangup()', '']
    return '\n'.join(p), '\n'.join(i), '\n'.join(o), n_in, n_out


def wait_for(fn):
    for _ in range(12):
        if fn():
            return True
        time.sleep(0.5)
    return False


def apply_change(action, target, mutate, verify, detail='', trunks=False):
    """Bazanı dəyişir, bütün yaradılan faylları yeniləyir, Asterisk-i yeniləyir və nəticəni yoxlayır.
    Asterisk dəyişikliyi qəbul etməsə, fayllar və baza əvvəlki vəziyyətə qaytarılır."""
    with _apply_lock, closing(db()) as c:
        c.execute('BEGIN IMMEDIATE')
        try:
            mutate(c)
            files = dict(zip((GEN_PJSIP, GEN_DIAL), render(c.execute('SELECT * FROM extensions').fetchall())))
            expect = lambda: True
            if setting(c, 'adopted_routing') == '1':
                files[GEN_TRUNKS], files[GEN_IN], files[GEN_OUT], n_in, n_out = render_routing(c)
                cin, cout = setting(c, 'inbound_context', 'incoming'), setting(c, 'outbound_context', 'internal')
                expect = lambda: cli('dialplan show ' + cin).count(MARK_IN) == n_in and cli('dialplan show ' + cout).count(MARK_OUT) == n_out
            old = {p: read_raw(p) for p in files}
            backup_generated(action + '-' + re.sub(r'[^\w+.-]', '_', target))
            pjsip = any(files.get(p) != old.get(p) for p in (GEN_PJSIP, GEN_TRUNKS))
            for p, text in files.items():
                write_atomic(p, text)
            reload_asterisk(trunks, pjsip)
            if not wait_for(lambda: verify() and expect()):
                for p, text in old.items():
                    write_atomic(p, text or '')
                reload_asterisk(trunks, pjsip)
                raise UserError('Asterisk dəyişikliyi qəbul etmədi; əvvəlki vəziyyət bərpa olundu.')
            c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), action, target, detail))
            c.execute('COMMIT')
        except BaseException:
            if c.in_transaction:
                c.execute('ROLLBACK')
            raise
    with _lock:
        for k in ('status', 'ext_names', 'diag'):
            _cache.pop(k, None)
    directory_publish()


def sync_ai():
    """AI nömrəsi .env-də və ya SmartSIP versiyası dəyişibsə, yaradılan dialplan-ı yeniləyir (panel işə düşəndə)."""
    if AI_EXT and not re.fullmatch(r'9\d{2}', AI_EXT):
        print('SMARTSIP_AI_EXTENSION 900–999 arasında olmalıdır; AI nömrəsi dəyişdirilmədi.', flush=True)
        return
    if AI_WELCOME and not re.fullmatch(r'/[A-Za-z0-9/_-]{1,200}', AI_WELCOME):
        print('SMARTSIP_AI_WELCOME tam yol olmalıdır, uzantısız; AI nömrəsi dəyişdirilmədi.', flush=True)
        return
    try:
        if not managed():
            return
        with closing(db()) as c:
            want = render(c.execute('SELECT * FROM extensions').fetchall())
        # Migration nömrələrin ayarını dəyişibsə (məs. cihaz limiti), pjsip faylı da yenilənir.
        if want == (read_raw(GEN_PJSIP), read_raw(GEN_DIAL)):
            return
        there = lambda: 'SmartSIP AI:' in cli('dialplan show ' + DIAL_CONTEXT)
        apply_change('ai', AI_EXT or '-', lambda c: None, lambda: there() == bool(AI_EXT),
                     'AI köməkçi: ' + (AI_EXT or 'söndürülüb'))
        print('Dialplan yeniləndi; AI nömrəsi: ' + (AI_EXT or 'söndürülüb'), flush=True)
    except Exception as e:
        print('Dialplan yenilənmədi: %s' % e, flush=True)


TOKEN_CHARS = r'0-9A-Za-z_:\-'
TOKEN_RE = re.compile(r'^/registrar/contact/(\d{3,5});@.*?[;"]pn-provider=(apns|fcm);pn-prid=([%s]{64,400})(?![%s])'
                      % (TOKEN_CHARS, TOKEN_CHARS), re.M)
_greeted = set()


def push_sync():
    """Qoşulan telefonların push token-lərini bazaya yazır və hansı nömrənin oyadılmalı olduğunu Asterisk-ə (AstDB) bildirir.
    Qeydiyyat SIP parolu ilə təsdiqləndiyinə görə token üçün ayrıca giriş nöqtəsi lazım deyil."""
    # Apple token-i hex-dir və böyük-kiçik hərf fərqi yoxdur; Firebase token-i hərfin ölçüsünə həssasdır.
    seen = {(t.lower() if p == 'apns' else t): (e, p) for e, p, t in TOKEN_RE.findall(cli('database show registrar/contact'))}
    ready = push.providers()
    with closing(db()) as c:
        known = {r['token']: (r['ext'], r['provider']) for r in c.execute('SELECT token, ext, provider FROM push_tokens')}
        for t, (e, p) in seen.items():
            if known.get(t) != (e, p):
                c.execute('INSERT INTO push_tokens(token, ext, provider, updated) VALUES(?,?,?,?) ON CONFLICT(token) '
                          'DO UPDATE SET ext=excluded.ext, provider=excluded.provider, updated=excluded.updated', (t, e, p, now_s()))
        want = {r['ext'] for r in c.execute('SELECT DISTINCT ext, provider FROM push_tokens') if r['provider'] in ready}
    have = set(re.findall(r'^/%s/(\d+)\s' % PUSH_CONTEXT, cli('database show ' + PUSH_CONTEXT), re.M))
    for e in want - have:
        cli('database put %s %s 1' % (PUSH_CONTEXT, e))
    for e in have - want:
        cli('database del %s %s' % (PUSH_CONTEXT, e))
    if 'fcm' in ready:
        # Android tətbiqi bağlantını yalnız bu salamı alandan sonra buraxır: push işləmirsə, telefon qoşulu qalır.
        for t in [t for t, (e, p) in seen.items() if p == 'fcm' and t not in _greeted]:
            _greeted.add(t)
            code, reason = push.post_fcm(t, {'type': 'hello'})
            if code != 200:
                print('Android push yoxlaması alınmadı (…%s): %s %s' % (t[-6:], code, reason), flush=True)


def push_loop():
    failed = ''
    while True:
        try:
            push_sync()
            failed = ''
            if not push.providers():
                return                                  # .env dəyişəndə servis onsuz da yenidən başladılır
        except Exception as e:
            if str(e) != failed:
                failed = str(e)
                print('Push token-ləri yenilənmədi: ' + failed, flush=True)
        time.sleep(4)


def ai_get():
    if not os.path.exists(DB):
        return {'on': bool(AI_EXT), 'ext': AI_EXT, 'skills': [], 'messages': [], 'calls': []}
    with closing(db()) as c:
        return {'on': bool(AI_EXT), 'ext': AI_EXT,
                'skills': [dict(r) for r in c.execute('SELECT id, name, body, enabled, lazy, updated FROM ai_skills ORDER BY id')],
                'messages': [dict(r) for r in c.execute('SELECT * FROM ai_messages ORDER BY done, id DESC LIMIT 200')],
                'calls': [{'at': r['at'], 'caller': r['caller'], 'seconds': r['seconds'], 'result': r['result'], 'summary': r['summary'],
                           'cost': round(ai_cost(r), 4)} for r in c.execute('SELECT * FROM ai_calls ORDER BY id DESC LIMIT 100')]}


def skill_save(sid, d):
    name, body = ' '.join(str(d.get('name') or '').split()), str(d.get('body') or '').replace('\r', '').strip()
    if not 2 <= len(name) <= 60:
        raise UserError('Ad 2–60 simvol olmalıdır.')
    if not 10 <= len(body) <= 12000:
        raise UserError('Mətn 10–12 000 simvol olmalıdır.')
    on = 1 if d.get('enabled', True) else 0
    with closing(db()) as c:
        if c.execute('SELECT 1 FROM ai_skills WHERE name=? AND id<>?', (name, sid or 0)).fetchone():
            raise UserError('Bu adda bacarıq artıq var.')
        if sid is None:
            c.execute('INSERT INTO ai_skills(name, body, enabled, lazy, created, updated) VALUES(?,?,?,?,?,?)', (
                name, body, on, 1 if d.get('lazy') else 0, now_s(), now_s()))
        elif not c.execute('UPDATE ai_skills SET name=?, body=?, enabled=?, updated=? WHERE id=?', (name, body, on, now_s(), sid)).rowcount:
            raise UserError('Bacarıq tapılmadı.')
        elif 'lazy' in d:                               # göndərilməyibsə, əvvəlki seçim qalır
            c.execute('UPDATE ai_skills SET lazy=? WHERE id=?', (1 if d['lazy'] else 0, sid))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'ai-skill', name, 'yadda saxlanıldı'))
    return {'ok': True}


def skill_delete(sid):
    with closing(db()) as c:
        r = c.execute('SELECT name FROM ai_skills WHERE id=?', (sid,)).fetchone()
        if not r:
            raise UserError('Bacarıq tapılmadı.')
        c.execute('DELETE FROM ai_skills WHERE id=?', (sid,))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)', (now_s(), 'ai-skill', r['name'], 'silindi'))
    return {'ok': True}


def message_done(mid, d):
    with closing(db()) as c:
        if not c.execute('UPDATE ai_messages SET done=? WHERE id=?', (1 if d.get('done') else 0, mid)).rowcount:
            raise UserError('Mesaj tapılmadı.')
    return {'ok': True}


def need_routing():
    if not routing_managed():
        raise UserError('Xətlərin və yönləndirmənin idarəsi aktiv deyil.')


def transports():
    return re.findall(r'^\s*Transport:\s+(\S+)\s+(?:udp|tcp|tls|ws|wss)\b', cli('pjsip show transports'), re.M)


def clean_int(v, lo, hi, what):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = lo - 1
    if not lo <= n <= hi:
        raise UserError('%s %d–%d arasında olmalıdır.' % (what, lo, hi))
    return n


def trunk_public(r, secret=False):
    d = {k: r[k] for k in ('name', 'server', 'proxy', 'number', 'username', 'transport', 'created', 'updated')}
    d['register'] = bool(r['register'])
    if secret:
        d['password'] = r['password']
    return d


def trunk_list():
    if not routing_managed():
        return {'managed': False, 'trunks': [], 'transports': []}
    with closing(db()) as c:
        return {'managed': True, 'trunks': [trunk_public(r) for r in c.execute('SELECT * FROM trunks ORDER BY name')],
                'transports': transports()}


def trunk_get(name):
    need_routing()
    with closing(db()) as c:
        r = c.execute('SELECT * FROM trunks WHERE name=?', (name,)).fetchone()
    if not r:
        raise UserError('Xətt tapılmadı.')
    return trunk_public(r, True)


def trunk_clean(data, cur=None):
    g = lambda k: str(data[k]).strip() if k in data and data[k] is not None else (cur[k] if cur else '')
    f = {'server': g('server'), 'proxy': g('proxy'), 'number': g('number'), 'username': g('username'),
         'password': g('password'), 'transport': g('transport'),
         'register': (1 if data['register'] else 0) if 'register' in data else (int(cur['register']) if cur else 1)}
    if not HOST_RE.fullmatch(f['server']):
        raise UserError('Server ünvanı yanlışdır (məs. sip.provayder.az).')
    if f['proxy'] and not PROXY_RE.fullmatch(f['proxy']):
        raise UserError('Proksi ünvanı yanlışdır (məs. 10.0.0.1:5060).')
    if not NUM_RE.fullmatch(f['number']):
        raise UserError('Nömrə yalnız rəqəmlərdən ibarət olmalıdır (əvvəlində + ola bilər).')
    f['username'] = f['username'] or '%s@%s' % (f['number'], f['server'])
    if not SIPUSER_RE.fullmatch(f['username']):
        raise UserError('İstifadəçi adında yalnız hərf, rəqəm və + @ . _ - ola bilər.')
    pw = f['password']
    if not (cur and pw == cur['password']) and not (4 <= len(pw) <= 128 and all(32 < ord(ch) < 127 and ch not in ';\\' for ch in pw)):
        raise UserError('Parol 4–128 simvol olmalı, boşluq, ; və \\ olmamalıdır.')
    if f['transport'] and not (cur and f['transport'] == cur['transport']) and f['transport'] not in transports():
        raise UserError('Belə transport yoxdur.')
    return f


def trunk_create(data):
    need_routing()
    name = str(data.get('name', '')).strip().lower()
    if not TRUNK_RE.fullmatch(name):
        raise UserError('Ad kiçik latın hərfi ilə başlamalı, yalnız hərf, rəqəm və - olmalıdır (2–31 simvol).')
    f = trunk_clean(data)
    if endpoint_exists(name):
        raise UserError('%s adlı xətt və ya nömrə artıq mövcuddur.' % name)

    def mutate(c):
        if c.execute('SELECT 1 FROM trunks WHERE name=?', (name,)).fetchone():
            raise UserError('%s adlı xətt artıq mövcuddur.' % name)
        row = setting(c, 'trunk_profile')
        prof = json.loads(row) if row else dict(
            FALLBACK_TRUNK, endpoint=[['context', setting(c, 'inbound_context', 'incoming')]] + FALLBACK_TRUNK['endpoint'])
        t = now_s()
        c.execute('INSERT INTO trunks VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                  (name, f['server'], f['proxy'], f['number'], f['username'], f['password'], f['transport'],
                   f['register'], json.dumps(prof), t, t))
    apply_change('trunk-create', name, mutate, lambda: endpoint_exists(name), f['server'], True)
    return trunk_get(name)


def trunk_update(name, data):
    cur = trunk_get(name)
    f = trunk_clean(data, cur)
    what = [k for k in f if f[k] != (int(cur[k]) if k == 'register' else cur[k])]
    if not what:
        return cur

    def mutate(c):
        x = json.loads(c.execute('SELECT extra FROM trunks WHERE name=?', (name,)).fetchone()[0])
        if 'password' in what:   # köhnə parolun hazır heşi artıq yararsızdır
            x['auth'] = [o for o in x['auth'] if o[0] != 'md5_cred']
        c.execute('UPDATE trunks SET server=?, proxy=?, number=?, username=?, password=?, transport=?, register=?, extra=?, updated=? WHERE name=?',
                  (f['server'], f['proxy'], f['number'], f['username'], f['password'], f['transport'], f['register'],
                   json.dumps(x), now_s(), name))
    apply_change('trunk-update', name, mutate, lambda: endpoint_exists(name),
                 ', '.join('parol' if k == 'password' else k for k in what), True)
    return trunk_get(name)


def trunk_delete(name):
    trunk_get(name)

    def mutate(c):
        used = [r['pattern'] for r in c.execute('SELECT pattern FROM outbound_rules WHERE trunk=?', (name,))]
        if used:
            raise UserError('Bu xətt gedən zəng qaydasında istifadə olunur (%s). Əvvəlcə qaydanı dəyişin.' % ', '.join(used))
        c.execute('DELETE FROM trunks WHERE name=?', (name,))
    apply_change('trunk-delete', name, mutate, lambda: not endpoint_exists(name), '', True)
    return {'deleted': name}


def routes_get():
    if not routing_managed():
        return {'managed': False, 'inbound': [], 'outbound': [], 'trunks': [], 'exts': []}
    with closing(db()) as c:
        return {'managed': True, 'ai': AI_EXT,
                'inbound': [{'id': r['id'], 'numbers': json.loads(r['numbers']), 'dest': json.loads(r['dest']), 'timeout': r['timeout']}
                            for r in c.execute('SELECT * FROM inbound_routes ORDER BY id')],
                'outbound': [{k: r[k] for k in ('id', 'name', 'pattern', 'strip', 'prepend', 'trunk', 'timeout')}
                             for r in c.execute('SELECT * FROM outbound_rules ORDER BY position, id')],
                'trunks': [r['name'] for r in c.execute('SELECT name FROM trunks ORDER BY name')],
                'exts': [{'ext': r['ext'], 'name': r['name']} for r in c.execute('SELECT ext, name FROM extensions ORDER BY CAST(ext AS INTEGER)')]}


def as_list(v):
    items = v if isinstance(v, list) else re.split(r'[,\s]+', str(v or ''))
    out = []
    for x in (str(i).strip() for i in items):
        if x and x not in out:
            out.append(x)
    return out


def inbound_save(rid, data):
    need_routing()
    nums, dest = as_list(data.get('numbers')), as_list(data.get('dest'))
    timeout = clean_int(data.get('timeout', 30), 5, 300, 'Gözləmə müddəti')
    if not nums or len(nums) > 10 or any(not NUM_RE.fullmatch(n) for n in nums):
        raise UserError('Ən azı bir nömrə yazın; nömrə yalnız rəqəmlərdən ibarət olmalıdır (əvvəlində + ola bilər).')
    if not dest or len(dest) > 10:
        raise UserError('Zəngin gedəcəyi ən azı bir daxili nömrə yazın (ən çoxu 10).')

    def mutate(c):
        known = {r['ext'] for r in c.execute('SELECT ext FROM extensions')}
        if AI_ALL & set(dest[1:]):
            raise UserError('AI köməkçinin nömrəsi yalnız birinci yazıla bilər: ardınca yazılan nömrələr AI söndürüləndə çalır.')
        bad = [e for e in dest if e not in known and e not in AI_ALL]
        if bad:
            raise UserError('Belə daxili nömrə yoxdur: ' + ', '.join(bad))
        for r in c.execute('SELECT id, numbers FROM inbound_routes').fetchall():
            dup = set(json.loads(r['numbers'])) & set(nums)
            if dup and r['id'] != rid:
                raise UserError('Bu nömrə artıq başqa qaydada var: ' + ', '.join(sorted(dup)))
        t = now_s()
        if rid is None:
            c.execute('INSERT INTO inbound_routes(numbers, dest, timeout, created, updated) VALUES(?,?,?,?,?)',
                      (json.dumps(nums), json.dumps(dest), timeout, t, t))
        elif c.execute('UPDATE inbound_routes SET numbers=?, dest=?, timeout=?, updated=? WHERE id=?',
                       (json.dumps(nums), json.dumps(dest), timeout, t, rid)).rowcount != 1:
            raise UserError('Qayda tapılmadı.')
    apply_change('inbound-' + ('create' if rid is None else 'update'), nums[0], mutate, lambda: True,
                 '%s -> %s' % (', '.join(nums), ', '.join(dest)))
    return routes_get()


def outbound_save(rid, data):
    need_routing()
    name, pattern = clean_name(data.get('name')), str(data.get('pattern', '')).strip()
    prepend, trunk = str(data.get('prepend', '')).strip(), str(data.get('trunk', '')).strip()
    strip = clean_int(data.get('strip', 0), 0, 15, 'Silinən rəqəm sayı')
    timeout = clean_int(data.get('timeout', 60), 5, 300, 'Gözləmə müddəti')
    if not PATTERN_RE.fullmatch(pattern) or pattern.count('[') != pattern.count(']'):
        raise UserError('Şablon yanlışdır. Nümunə: _9XXXXXXX (9 və ardınca 7 rəqəm).')
    if not re.fullmatch(r'\+?\d{0,20}', prepend):
        raise UserError('Əvvələ əlavə olunan hissə yalnız rəqəm ola bilər (əvvəlində + ola bilər).')

    def mutate(c):
        if not c.execute('SELECT 1 FROM trunks WHERE name=?', (trunk,)).fetchone():
            raise UserError('Xətt seçin.')
        r = c.execute('SELECT id FROM outbound_rules WHERE pattern=?', (pattern,)).fetchone()
        if r and r['id'] != rid:
            raise UserError('Bu şablonla qayda artıq var.')
        t = now_s()
        if rid is None:
            pos = c.execute('SELECT COALESCE(MAX(position), 0) + 1 FROM outbound_rules').fetchone()[0]
            c.execute('INSERT INTO outbound_rules(name, pattern, strip, prepend, trunk, timeout, position, created, updated) VALUES(?,?,?,?,?,?,?,?,?)',
                      (name, pattern, strip, prepend, trunk, timeout, pos, t, t))
        elif c.execute('UPDATE outbound_rules SET name=?, pattern=?, strip=?, prepend=?, trunk=?, timeout=?, updated=? WHERE id=?',
                       (name, pattern, strip, prepend, trunk, timeout, t, rid)).rowcount != 1:
            raise UserError('Qayda tapılmadı.')
    apply_change('outbound-' + ('create' if rid is None else 'update'), pattern, mutate, lambda: True,
                 '%s -> %s' % (pattern, trunk))
    return routes_get()


def route_delete(table, rid):
    need_routing()

    def mutate(c):
        if c.execute('DELETE FROM %s WHERE id=?' % table, (rid,)).rowcount != 1:
            raise UserError('Qayda tapılmadı.')
    apply_change(('outbound' if table == 'outbound_rules' else 'inbound') + '-delete', str(rid), mutate, lambda: True)
    return routes_get()


# ---------------------------------------------------------------- adopt: xətlərin və yönləndirmənin idxalı

def drop_sections(lines, secs, rm):
    """rm-dəki bölmələri (və onlara aid başlıq şərhlərini) çıxarıb qalan mətni və çıxarılan sətir sayını qaytarır.
    Bölmə növbəti bölmədə və ya '#include' kimi direktivdə bitir: direktivlər heç vaxt çıxarılmır."""
    def body_end(s):
        return next((j for j in range(s['start'] + 1, s['end']) if lines[j].lstrip().startswith('#')), s['end'])

    def tail_start(s):
        j = body_end(s)
        while j > s['start'] + 1 and (not lines[j - 1].strip() or lines[j - 1].lstrip().startswith(';')):
            j -= 1
        return j
    drop = set()
    for i, s in enumerate(secs):
        nxt = i + 1 in rm and body_end(s) == s['end']
        if i in rm:
            drop.update(range(s['start'], s['end'] if nxt else tail_start(s)))
        elif nxt:
            drop.update(range(tail_start(s), s['end']))
    if any(lines[i].lstrip().startswith('#') for i in drop):
        raise SystemExit('Daxili xəta: direktiv sətri silinəcəkdi; heç nə dəyişdirilmədi.')
    kept = '\n'.join(l for i, l in enumerate(lines) if i not in drop)
    return re.sub(r'\n{3,}', '\n\n', kept).rstrip('\n'), len(drop)


def dial_blocks(lines, start, end):
    """Kontekstin gövdəsini 'exten => X,1,...' + 'same => n,...' bloklarına ayırır."""
    blocks, cur = [], None
    for i in range(start, end):
        s = re.split(r'(?<!\\);', lines[i], 1)[0].strip()
        m = re.match(r'exten\s*=>\s*([^,]+),\s*([^,]+),(.*)$', s)
        if m:
            cur = {'exten': m.group(1).strip(), 'first': m.group(2).strip() == '1', 'start': i, 'last': i, 'apps': [m.group(3).strip()]}
            blocks.append(cur)
        elif s and cur and re.match(r'same\s*=>\s*n\s*,', s):
            cur['apps'].append(s.split(',', 1)[1].strip())
            cur['last'] = i
        elif s:
            cur = None
    return blocks


def as_inbound(b, known):
    if not b['first'] or not NUM_RE.fullmatch(b['exten']):
        return None
    exts, timeout = set(), None
    for a in b['apps']:
        m = re.fullmatch(r'Dial\(PJSIP/(\d+),(\d+)\)', a)
        r = re.fullmatch(r'MixMonitor\(\$\{UNIQUEID\}-\$\{CALLERID\(num\)\}-(\d+)\.wav(?:,b)?\)', a)
        if m:
            exts.add(m.group(1))
            timeout = timeout or int(m.group(2))
        elif r:
            exts.add(r.group(1))
        elif not re.fullmatch(r'NoOp\(.*\)|Hangup\(\)', a):
            return None
    if timeout is None or len(exts) != 1 or not exts <= known:
        return None
    return {'number': b['exten'], 'dest': exts.pop(), 'timeout': timeout}


def as_outbound(b, trunks):
    if not b['first'] or not PATTERN_RE.fullmatch(b['exten']):
        return None
    apps = [a for a in b['apps'] if not re.fullmatch(r'NoOp\(.*\)|Hangup\(\)', a)]
    if len(apps) != 3:
        return None
    s = re.fullmatch(r'Set\(CALLEDNUM=(\+?\d*)\$\{EXTEN:(\d+)\}\)', apps[0])
    d = re.fullmatch(r'Dial\(PJSIP/\$\{CALLEDNUM\}@([^,)]+),(\d+)\)', apps[2])
    if not s or not d or apps[1] != 'MixMonitor(${UNIQUEID}-${CALLERID(num)}-${CALLEDNUM}.wav)' or d.group(1) not in trunks:
        return None
    return {'pattern': b['exten'], 'prepend': s.group(1), 'strip': int(s.group(2)), 'trunk': d.group(1), 'timeout': int(d.group(2))}


def adopt_routing(dry_run):
    pj, ex = os.path.join(AST_ETC, 'pjsip.conf'), os.path.join(AST_ETC, 'extensions.conf')
    if not dry_run and os.geteuid() != 0:
        raise SystemExit('root kimi icra edin: sudo python3 smartsip.py adopt')
    pj_text, ex_text = open(pj, encoding='utf-8').read(), open(ex, encoding='utf-8').read()
    with closing(db()) as c:
        ext_rows = c.execute('SELECT ext, endpoint_opts FROM extensions').fetchall()
    known = {r['ext'] for r in ext_rows}
    ctxs = Counter(v for r in ext_rows for k, v in json.loads(r['endpoint_opts']) if k == 'context')
    out_ctx = ctxs.most_common(1)[0][0] if ctxs else 'internal'

    # --- xətlər (pjsip.conf)
    lines, secs = parse_conf(pj_text)
    by = {}
    for i, s in enumerate(secs):
        by.setdefault(s['name'], []).append(i)
    trunks, rm, skipped = [], set(), []
    for name, idx in by.items():
        types = [secs[i]['type'] for i in idx]
        if 'endpoint' not in types or name.isdigit() or not ({'registration', 'identify'} & set(types)):
            continue
        t = trunk_from_sections(name, [secs[i] for i in idx]) if TRUNK_RE.fullmatch(name) else None
        if t:
            trunks.append(t)
            rm.update(idx)
        else:
            skipped.append(name)
    tnames = {t['name'] for t in trunks}
    in_ctxs = Counter(v for t in trunks for k, v in json.loads(t['extra'])['endpoint'] if k == 'context')
    in_ctx = in_ctxs.most_common(1)[0][0] if in_ctxs else 'incoming'
    kept, dropped = drop_sections(lines, secs, rm)
    new_pj = kept + '\n\n; Xarici xətlər SmartSIP tərəfindən idarə olunur (əl ilə dəyişməyin).\n#include smartsip/pjsip_trunks.conf\n'

    # --- yönləndirmə (extensions.conf)
    xl = ex_text.split('\n')
    heads = [(i, m.group(1)) for i, l in enumerate(xl) for m in [re.match(r'\s*\[([^\]]+)\]', l)] if m]
    span = {}
    for n, (i, name) in enumerate(heads):
        span.setdefault(name, (i, heads[n + 1][0] if n + 1 < len(heads) else len(xl)))
    inbound, outbound, cut = [], [], set()
    if in_ctx in span:
        for b in dial_blocks(xl, span[in_ctx][0] + 1, span[in_ctx][1]):
            r = as_inbound(b, known)
            if r:
                inbound.append(r)
                cut.update(range(b['start'], b['last'] + 1))
    if out_ctx in span:
        for b in dial_blocks(xl, span[out_ctx][0] + 1, span[out_ctx][1]):
            r = as_outbound(b, tnames)
            if r and r['pattern'] not in [o['pattern'] for o in outbound]:
                outbound.append(r)
                cut.update(range(b['start'], b['last'] + 1))
    groups = {}
    for r in inbound:
        g = groups.setdefault(r['dest'], {'numbers': [], 'dest': [r['dest']], 'timeout': r['timeout']})
        if r['number'] not in g['numbers']:
            g['numbers'].append(r['number'])
    routes = list(groups.values())
    inc = {span[c][0]: '#include smartsip/%s.conf' % f for c, f in ((in_ctx, 'inbound'), (out_ctx, 'outbound')) if c in span}
    out_lines = []
    for i, l in enumerate(xl):
        if i not in cut:
            out_lines.append(l)
        if i in inc:
            out_lines.append(inc[i])
    new_ex = re.sub(r'\n{3,}', '\n\n', '\n'.join(out_lines)).rstrip('\n') + '\n'
    for c, f in ((in_ctx, 'inbound'), (out_ctx, 'outbound')):
        if c not in span:
            new_ex += '\n[%s]\n#include smartsip/%s.conf\n' % (c, f)

    directives = lambda text: sorted(l.strip() for l in text.split('\n') if l.lstrip().startswith('#'))
    for old_text, new_text, added in ((pj_text, new_pj, 1), (ex_text, new_ex, 2)):
        if len(directives(new_text)) != len(directives(old_text)) + added \
                or not set(directives(old_text)) <= set(directives(new_text)):
            raise SystemExit('Daxili xəta: mövcud #include sətirləri qorunmadı; heç nə dəyişdirilmədi.')
    print('İdxal olunacaq xətlər (%d): %s' % (len(trunks), ', '.join(sorted(tnames)) or 'yoxdur'))
    print('Toxunulmayan (qeyri-standart) xətlər: %s' % (', '.join(skipped) or 'yoxdur'))
    print('pjsip.conf: %d sətir çıxarılır, #include əlavə olunur' % dropped)
    print('Gələn zəng qaydaları ([%s]): %s' % (in_ctx, '; '.join('%s -> %s' % (', '.join(r['numbers']), r['dest'][0]) for r in routes) or 'yoxdur'))
    print('Gedən zəng qaydaları ([%s]): %s' % (out_ctx, '; '.join('%s -> ilk %d rəqəm silinir, əvvələ "%s" yazılır, xətt %s' % (r['pattern'], r['strip'], r['prepend'], r['trunk']) for r in outbound) or 'yoxdur'))
    print('extensions.conf: %d sətir çıxarılır, iki #include əlavə olunur' % len(cut))
    if dry_run:
        if '--preview' in sys.argv:
            out = sys.argv[sys.argv.index('--preview') + 1]
            os.makedirs(out, exist_ok=True)
            for n, text in (('pjsip.conf', new_pj), ('extensions.conf', new_ex)):
                with open(os.path.join(out, n), 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
        print('\n(sınaq rejimi — heç nə dəyişdirilmədi)')
        return

    kinds = ('endpoint', 'auth', 'aor', 'identify', 'registration')
    snap = lambda: {(t['name'], k): cli_params('pjsip show %s %s' % (k, t['name'])) for t in trunks for k in kinds
                    if k != 'registration' or t['register']}
    eps = lambda: sorted(re.findall(r'^\s*Endpoint:\s+([^\s/<]+)', cli('pjsip show endpoints'), re.M))
    plain = lambda cmd: re.sub(r'\[[\w.]+:\d+\]', '', cli(cmd))
    before, before_eps, before_s = snap(), eps(), plain('dialplan show s@' + in_ctx)
    if any(not v for (n, k), v in before.items() if k == 'endpoint'):
        raise SystemExit('Asterisk-dən cari vəziyyət oxunmadı; heç nə dəyişdirilmədi.')

    stamp = datetime.now(TZ).strftime('%Y%m%d-%H%M%S')
    bdir = os.path.join(BACKUPS, 'adopt-routing-' + stamp)
    os.makedirs(bdir, mode=0o750, exist_ok=True)
    for f in (pj, ex):
        shutil.copy2(f, bdir)
        shutil.copy2(f, f + '_pre-smartsip-routing_' + stamp)
    gen = (GEN_TRUNKS, GEN_IN, GEN_OUT)

    def restore():
        shutil.copy2(os.path.join(bdir, 'pjsip.conf'), pj)
        shutil.copy2(os.path.join(bdir, 'extensions.conf'), ex)
        reload_asterisk(True)

    migrate()
    c = db()
    try:
        t = now_s()
        c.execute('BEGIN IMMEDIATE')
        for tr in trunks:
            c.execute('INSERT INTO trunks VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                      (tr['name'], tr['server'], tr['proxy'], tr['number'], tr['username'], tr['password'],
                       tr['transport'], tr['register'], tr['extra'], t, t))
        for r in routes:
            c.execute('INSERT INTO inbound_routes(numbers, dest, timeout, created, updated) VALUES(?,?,?,?,?)',
                      (json.dumps(r['numbers']), json.dumps(r['dest']), r['timeout'], t, t))
        for n, r in enumerate(outbound):
            c.execute('INSERT INTO outbound_rules(name, pattern, strip, prepend, trunk, timeout, position, created, updated) VALUES(?,?,?,?,?,?,?,?,?)',
                      ('', r['pattern'], r['strip'], r['prepend'], r['trunk'], r['timeout'], n + 1, t, t))
        if trunks:
            x = json.loads(Counter(tr['extra'] for tr in trunks).most_common(1)[0][0])
            x['auth'] = [o for o in x['auth'] if o[0] != 'md5_cred']
            x['sections'] = []
            c.execute("INSERT OR REPLACE INTO settings VALUES('trunk_profile', ?)", (json.dumps(x),))
        for k, v in (('inbound_context', in_ctx), ('outbound_context', out_ctx), ('adopted_routing', '1')):
            c.execute('INSERT OR REPLACE INTO settings VALUES(?, ?)', (k, v))
        c.execute('INSERT INTO audit(at, action, ext, detail) VALUES(?,?,?,?)',
                  (t, 'adopt-routing', '', '%d xətt, %d gələn, %d gedən qayda idxal olundu' % (len(trunks), len(routes), len(outbound))))
        texts = render_routing(c)
        for path, text in zip(gen, texts):
            write_atomic(path, text)
        for f, text in ((pj, new_pj), (ex, new_ex)):
            st = os.stat(f)
            with open(f, 'w', encoding='utf-8', newline='\n') as h:
                h.write(text)
            os.chmod(f, st.st_mode & 0o777)
        for path in (bdir,) + gen + tuple(os.path.join(bdir, f) for f in os.listdir(bdir)):
            shutil.chown(path, 'asterisk', 'asterisk')
        reload_asterisk(True)
        time.sleep(3)
        after, diffs = snap(), []
        if before_eps != eps():
            diffs.append('endpoint siyahısı dəyişdi: %s' % sorted(set(before_eps) ^ set(eps())))
        for key in before:
            b, a = before[key], after[key]
            diffs += ['%s %s.%s: %r -> %r' % (key[0], key[1], k, b.get(k), a.get(k)) for k in sorted(set(b) | set(a)) if b.get(k) != a.get(k)]
        if before_s != plain('dialplan show s@' + in_ctx):
            diffs.append('[%s] kontekstində s qaydası dəyişdi' % in_ctx)
        shown_in, shown_out = cli('dialplan show ' + in_ctx), cli('dialplan show ' + out_ctx)
        if shown_in.count(MARK_IN) != texts[3] or shown_out.count(MARK_OUT) != texts[4]:
            diffs.append('yaradılan zəng qaydaları yüklənmədi (%d/%d gələn, %d/%d gedən)'
                         % (shown_in.count(MARK_IN), texts[3], shown_out.count(MARK_OUT), texts[4]))
        for r in routes:
            for num in r['numbers']:
                if 'Gosub(%s,%s,1)' % (RING_CONTEXT, r['dest'][0]) not in cli('dialplan show %s@%s' % (num, in_ctx)):
                    diffs.append('%s nömrəsi %s-ə yönlənmir' % (num, r['dest'][0]))
        if diffs:
            c.execute('ROLLBACK')
            restore()
            print('\nFƏRQ TAPILDI — bütün dəyişikliklər geri qaytarıldı:')
            print('\n'.join('  ' + d for d in diffs[:40]))
            raise SystemExit(1)
        c.execute('COMMIT')
    except SystemExit:
        raise
    except BaseException as e:
        if c.in_transaction:
            c.execute('ROLLBACK')
        restore()
        raise SystemExit('Xəta: %s — dəyişikliklər geri qaytarıldı.' % e)
    finally:
        c.close()
    shutil.chown(DB, 'asterisk', 'asterisk')
    print('\nHAZIRDIR: %d xətt əvvəlki ilə eynidir (%d parametr müqayisə olundu); %d gələn, %d gedən qayda SmartSIP-ə keçdi.'
          % (len(trunks), sum(len(v) for v in before.values()), len(routes), len(outbound)))
    print('Ehtiyat nüsxə: ' + bdir)


WRITE_ROUTES = [
    ('POST', r'/api/hangup', lambda m, d: call_hangup(d)),
    ('POST', r'/api/call', lambda m, d: call_start(d)),
    ('POST', r'/api/announce', lambda m, d: call_announce(d)),
    ('POST', r'/api/transfer', lambda m, d: call_transfer(d)),
    ('POST', r'/api/extensions', lambda m, d: ext_create(d)),
    ('PUT', r'/api/names', lambda m, d: names_save(d)),
    ('POST', r'/api/companies', lambda m, d: company_create(d)),
    ('POST', r'/api/companies/delete', lambda m, d: company_delete(d)),
    ('PUT', r'/api/extensions/(\d+)', lambda m, d: ext_update(m.group(1), d)),
    ('DELETE', r'/api/extensions/(\d+)', lambda m, d: ext_delete(m.group(1))),
    ('POST', r'/api/trunks', lambda m, d: trunk_create(d)),
    ('PUT', r'/api/trunks/([a-z0-9-]+)', lambda m, d: trunk_update(m.group(1), d)),
    ('DELETE', r'/api/trunks/([a-z0-9-]+)', lambda m, d: trunk_delete(m.group(1))),
    ('POST', r'/api/inbound', lambda m, d: inbound_save(None, d)),
    ('PUT', r'/api/inbound/(\d+)', lambda m, d: inbound_save(int(m.group(1)), d)),
    ('DELETE', r'/api/inbound/(\d+)', lambda m, d: route_delete('inbound_routes', int(m.group(1)))),
    ('POST', r'/api/outbound', lambda m, d: outbound_save(None, d)),
    ('PUT', r'/api/outbound/(\d+)', lambda m, d: outbound_save(int(m.group(1)), d)),
    ('DELETE', r'/api/outbound/(\d+)', lambda m, d: route_delete('outbound_rules', int(m.group(1)))),
    ('POST', r'/api/ai/skills', lambda m, d: skill_save(None, d)),
    ('PUT', r'/api/ai/skills/(\d+)', lambda m, d: skill_save(int(m.group(1)), d)),
    ('DELETE', r'/api/ai/skills/(\d+)', lambda m, d: skill_delete(int(m.group(1)))),
    ('PUT', r'/api/ai/messages/(\d+)', lambda m, d: message_done(int(m.group(1)), d)),
]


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
            elif u.path == '/api/report':
                self.send(200, report(q))
            elif u.path == '/api/system':
                self.send(200, system())
            elif u.path == '/api/diag':
                if 'force' in q:
                    with _lock:
                        _cache.pop('diag', None)
                self.send(200, diag())
            elif u.path == '/api/log':
                self.send(200, tail_log(400))
            elif u.path == '/api/trunks':
                self.send(200, trunk_list())
            elif re.fullmatch(r'/api/trunks/[a-z0-9-]+', u.path):
                self.send(200, trunk_get(u.path.rsplit('/', 1)[1]))
            elif u.path == '/api/routes':
                self.send(200, routes_get())
            elif u.path == '/api/names':
                self.send(200, names_get())
            elif u.path == '/api/ai':
                self.send(200, ai_get())
            elif u.path == '/api/audit':
                self.send(200, audit_list())
            elif re.fullmatch(r'/api/extensions/\d+', u.path):
                self.send(200, ext_get(u.path.rsplit('/', 1)[1]))
            elif u.path.startswith('/rec/'):
                self.recording(unquote(u.path[5:]), 'dl' in q)
            else:
                self.send(404, 'Not found', 'text/plain')
        except (BrokenPipeError, ConnectionResetError):
            pass
        except UserError as e:
            self.send(404, {'error': str(e)})
        except Exception as e:
            self.send(500, {'error': str(e)})

    def write(self):
        """Dəyişdirən sorğular: yalnız panelin öz JS-indən (xüsusi başlıq + eyni mənbə) qəbul olunur."""
        if not self.allowed():
            return
        origin = self.headers.get('Origin')
        if self.headers.get('X-SmartSIP') != '1' or (origin and urlparse(origin).netloc != self.headers.get('Host')):
            return self.send(403, {'error': 'Sorğu rədd edildi.'})
        try:
            n = int(self.headers.get('Content-Length') or 0)
            data = json.loads(self.rfile.read(n).decode('utf-8')) if 0 < n <= 60000 else {}
            if not isinstance(data, dict):
                raise ValueError
        except ValueError:
            return self.send(400, {'error': 'Yanlış sorğu.'})
        path = urlparse(self.path).path
        try:
            for method, pat, fn in WRITE_ROUTES:
                m = re.fullmatch(pat, path)
                if m and method == self.command:
                    return self.send(200, fn(m, data))
            self.send(404, {'error': 'Tapılmadı.'})
        except UserError as e:
            self.send(400, {'error': str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send(500, {'error': str(e)})

    do_POST = do_PUT = do_DELETE = write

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
:root{--bg:#f3f6fa;--card:#fff;--side:#171e26;--sidefg:#a6abb2;--sideact:rgba(255,255,255,.08);--fg:#171e26;--mut:#70767d;--line:#ebeef2;--soft:#f7f8fa;
--ok:#12805c;--okbg:#e3f6ec;--bad:#d61e24;--badbg:#fdeaea;--warn:#8a6a00;--warnbg:#fff2c2;--info:#0f78d4;--infobg:#e4f1fc;--acc:#0f78d4;
--brand:#f4c20a;--pbg:#171e26;--pfg:#fff;--phov:#2b333d;--edge:rgba(24,32,41,.12);--shadow:0 4px 12px rgba(23,30,38,.04);
--mono:"SF Mono",SFMono-Regular,ui-monospace,"Cascadia Mono",Consolas,Menlo,monospace}
@media(prefers-color-scheme:dark){:root{--bg:#0f141a;--card:#171e26;--side:#0b0f14;--sidefg:#a6abb2;--fg:#f3f6fa;--mut:#8d9299;--line:#2b333d;--soft:#1e2630;
--ok:#5fd3a0;--okbg:#143328;--bad:#ff7b7b;--badbg:#3b1a1c;--warn:#f7d554;--warnbg:#3a3008;--info:#3797e5;--infobg:#10293f;--acc:#3797e5;
--pbg:#fff;--pfg:#171e26;--phov:#ebeef2;--edge:rgba(255,255,255,.14);--shadow:0 4px 12px rgba(0,0,0,.18)}}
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
button.s{padding:4px 10px;font-size:12.5px}button.dng{color:var(--bad);border-color:var(--bad)}button:disabled{opacity:.55;cursor:default}
.note{padding:13px 18px;background:var(--warnbg);border-bottom:1px solid var(--line)}.note code,dd code{font:12.5px ui-monospace,Consolas,monospace;background:var(--soft);padding:2px 6px;border-radius:5px;user-select:all}
#modal{position:fixed;inset:0;background:rgba(10,14,20,.55);display:none;align-items:flex-start;justify-content:center;padding:8vh 16px;z-index:20;overflow:auto}#modal.on{display:flex}
.dlg{background:var(--card);border:1px solid var(--line);border-radius:14px;width:100%;max-width:480px;box-shadow:0 20px 60px rgba(0,0,0,.3)}
.dlg h2{margin:0;padding:15px 20px;font-size:16px;border-bottom:1px solid var(--line)}.dlg .bd{padding:16px 20px;display:flex;flex-direction:column;gap:13px}
.dlg label{display:flex;flex-direction:column;gap:5px;font-size:12.5px;font-weight:600;color:var(--mut)}.dlg label input,.dlg label select{font-weight:400}.dlg label.c{flex-direction:row;align-items:center;font-weight:400}.dlg .two{display:grid;grid-template-columns:1fr 1fr;gap:12px}.dlg .hint{font-size:12.5px;color:var(--mut);line-height:1.6}
.dlg .row{display:flex;gap:8px}.dlg .row input{flex:1;min-width:0}.dlg .ft{display:flex;gap:8px;padding:14px 20px;border-top:1px solid var(--line)}.dlg .ft .sp{flex:1}
.dlg .inf{background:var(--soft);border-radius:9px;padding:10px 13px;font-size:13px;line-height:1.7}.dlg .msg{color:var(--bad);font-size:13px;min-height:1em}
@media(max-width:820px){body{flex-direction:column}aside{width:auto;height:auto;position:static;flex-direction:row;align-items:center}
.brand{padding:10px 14px}nav{flex-direction:row;padding:6px}nav a span.l{display:none}.foot{display:none}header{padding:12px 16px}#page{padding:16px}
dl{grid-template-columns:130px 1fr}}

/* Tərz: smartbee.az — mürəkkəb fon, sarı aksent, monospace menyu və düymələr, yumşaq kölgəli plitələr */
body{font-family:"SF Pro Display",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.brand{font-weight:650;letter-spacing:-.2px;font-size:18px}.brand i{background:var(--brand);color:#171e26;font-weight:800;width:30px;height:30px}
nav a{font-family:var(--mono);font-size:13px;letter-spacing:.2px;transition:background .2s,color .2s}
nav a.on{box-shadow:none}nav a.on svg{stroke:var(--brand)}nav a .n{background:var(--brand);color:#171e26;font-family:var(--mono)}
.foot{font-family:var(--mono);border-top-color:rgba(255,255,255,.08)}
header{margin:12px 26px 0;max-width:1508px;padding:12px 20px;border:0;border-radius:16px;top:12px;box-shadow:var(--shadow);
 background:color-mix(in srgb,var(--card) 80%,transparent);-webkit-backdrop-filter:blur(22px);backdrop-filter:blur(22px)}
header h1{font-size:20px;font-weight:600;letter-spacing:-.2px}header small{font-family:var(--mono);font-size:12px}
#page{padding-top:18px}
.card,.tile{border-radius:16px;box-shadow:var(--shadow)}
.tile .k,th,.grp{font-family:var(--mono);font-weight:500;letter-spacing:.4px}
.tile .v{font-size:32px;font-weight:600;letter-spacing:-.5px}.card>h2{font-size:15px;font-weight:600}
input,select,button{border-color:var(--edge)}input:focus,select:focus{outline-color:var(--brand)}
button{font-family:var(--mono);font-size:13px;font-weight:500;letter-spacing:.2px;transition:background .2s,color .2s,border-color .2s}
button:hover{background:var(--pbg);color:var(--pfg);border-color:var(--pbg)}
button.p{background:var(--pbg);border-color:var(--pbg);color:var(--pfg)}button.p:hover{background:var(--phov);border-color:var(--phov);filter:none}
button.dng:hover{background:var(--bad);border-color:var(--bad);color:#fff}button:disabled{pointer-events:none}
.b{font-family:var(--mono);font-size:11.5px;font-weight:500;border-radius:6px;padding:3px 9px}
a{color:var(--fg);text-decoration-color:var(--brand);text-decoration-thickness:2px;text-underline-offset:3px}
.card>h2 a{font-family:var(--mono);font-size:12.5px;font-weight:500}
.meter i{background:var(--brand)}.dlg{border-radius:16px}.dlg h2{font-weight:600}
.note code,dd code,.hint code{font-family:var(--mono)}pre{font-family:var(--mono)}
@media(max-width:820px){header{margin:10px 12px 0;top:8px}}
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
<div id="modal"></div>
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
const to=r=>who(r.dst,r.dname)+(r.did&&r.did!==r.dst?` <small title="Zəng bu şəhər nömrəsinə gəlib">← ${esc(r.did)}</small>`:'');
const ICON={home:'<path d="M3 11l9-8 9 8"/><path d="M5 10v10h14V10"/>',users:'<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c.6-3.6 3.2-5.5 6.5-5.5s5.900 1.900 6.500 5.500"/><path d="M16 5a3.500 3.500 0 010 6.500M18.500 14.800c1.700.800 2.700 2.500 3 5.200"/>',link:'<path d="M10 14a4.500 4.500 0 006.400 0l3-3a4.500 4.500 0 00-6.400-6.400l-1 1"/><path d="M14 10a4.500 4.500 0 00-6.400 0l-3 3a4.500 4.500 0 006.400 6.400l1-1"/>',phone:'<path d="M5 3h4l2 5-2.500 1.500a11 11 0 006 6L16 13l5 2v4a2 2 0 01-2 2A16 16 0 013 5a2 2 0 012-2z"/>',pulse:'<path d="M3 12h4l3-8 4 16 3-8h4"/>',chip:'<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 2v4M15 2v4M9 18v4M15 18v4M2 9h4M2 15h4M18 9h4M18 15h4"/>',list:'<path d="M8 6h13M8 12h13M8 18h13M3.500 6h.010M3.500 12h.010M3.500 18h.010"/>',bot:'<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 8V4M9 13v2M15 13v2M2 13v3M22 13v3"/>',route:'<circle cx="5" cy="6" r="2.500"/><circle cx="19" cy="18" r="2.500"/><path d="M7.500 6H15a3 3 0 010 6H9a3 3 0 000 6h7.500"/>'};
const svg=k=>`<svg viewBox="0 0 24 24">${ICON[k]}</svg>`;
const put=(q,h)=>{const e=$(q);if(e&&e._h!==h){e.innerHTML=h;e._h=h}};
let S=null,D=null,A=null,cur=null,tick=0,T={managed:false,trunks:[],transports:[]},R=null;
const OFFNOTE='Xətlərin və yönləndirmənin idarəsi hələ aktiv deyil. Mövcud qaydaları SmartSIP-ə keçirmək üçün serverdə bir dəfə icra edin: <code>sudo python3 /opt/smartsip/smartsip.py adopt</code> (əvvəlcə nə dəyişəcəyini görmək üçün sonuna <code>--dry-run</code> əlavə edin).';
async function get(u){const r=await fetch(u);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}
async function send(m,u,b){const r=await fetch(u,{method:m,headers:{'Content-Type':'application/json','X-SmartSIP':'1'},body:JSON.stringify(b||{})});
 const d=await r.json().catch(()=>({}));if(!r.ok)throw new Error(d.error||'HTTP '+r.status);return d}
const genPw=()=>{const a='abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789',v=crypto.getRandomValues(new Uint8Array(16));return Array.from(v,x=>a[x%a.length]).join('')};
const closeDlg=()=>{$('#modal').className='';$('#modal').innerHTML=''};
function dlg(html){const m=$('#modal');m.innerHTML='<div class="dlg">'+html+'</div>';m.className='on';m.onmousedown=e=>{if(e.target===m)closeDlg()};const i=$('input:not([readonly])',m);if(i)i.focus()}
async function run(btn,fn){const m=$('#modal .msg');m.textContent='';const bs=[...document.querySelectorAll('#modal button')];bs.forEach(b=>b.disabled=true);const t=btn.textContent;btn.textContent='Tətbiq olunur…';
 try{await fn();closeDlg();loadStatus();if(PAGES[cur].reload)PAGES[cur].reload()}catch(e){m.textContent=e.message;bs.forEach(b=>b.disabled=false);btn.textContent=t}}
function extNew(){dlg(`<h2>Yeni daxili nömrə</h2><div class="bd">
  <label>Nömrə<input id="f-ext" inputmode="numeric" maxlength="5" placeholder="məs. 206"></label>
  <label>Ad<input id="f-name" maxlength="40" placeholder="məs. Qəbul otağı"></label>
  ${(S&&S.companies||[]).length?`<label>Şirkət<select id="f-co"><option value="">—</option>${S.companies.map(c=>`<option>${esc(c)}</option>`).join('')}</select></label>`:''}
  <label>Parol<div class="row"><input id="f-pw" value="${genPw()}" autocomplete="off" spellcheck="false"><button type="button" id="f-gen">Yenisi</button></div></label>
  <div class="msg"></div></div><div class="ft"><span class="sp"></span><button id="f-x">Ləğv et</button><button class="p" id="f-ok">Yarat</button></div>`);
 $('#f-gen').onclick=()=>$('#f-pw').value=genPw();$('#f-x').onclick=closeDlg;
 $('#f-ok').onclick=e=>run(e.target,()=>send('POST','/api/extensions',{ext:$('#f-ext').value.trim(),name:$('#f-name').value,password:$('#f-pw').value,company:$('#f-co')?$('#f-co').value:''}))}
async function extEdit(ext){let x;try{x=await get('/api/extensions/'+ext)}catch(e){return}
 dlg(`<h2>Daxili nömrə ${esc(x.ext)}</h2><div class="bd">
  <label>Ad<input id="f-name" maxlength="40" value="${esc(x.name)}" placeholder="${esc(x.name?'':((S&&S.phones.find(p=>p.ext===ext))||{}).name||'')}"></label>
  ${(S&&S.companies||[]).length?`<label>Şirkət<select id="f-co"><option value="">—</option>${S.companies.map(c=>`<option${c===(x.company||'')?' selected':''}>${esc(c)}</option>`).join('')}</select></label>`:''}
  <label>Parol<div class="row"><input id="f-pw" type="password" value="${esc(x.password)}" autocomplete="off" spellcheck="false"><button type="button" id="f-show">Göstər</button><button type="button" id="f-gen">Yenisi</button></div></label>
  <div class="inf"><b>Telefonu qoşmaq üçün</b><br>Server: <code>${esc(x.server)}</code> &nbsp; Port: <code>${x.port}</code><br>İstifadəçi adı: <code>${esc(x.user)}</code> &nbsp; Parol: yuxarıdakı${x.webrtc?'<br>Bu nömrə brauzer (WebRTC) üçün qurulub.':''}</div>
  <div class="m" style="font-size:12.5px">Parol dəyişəndə telefonda da yenisini yazmaq lazımdır. Son dəyişiklik: ${esc(x.updated)}</div>
  <div class="msg"></div></div><div class="ft"><button class="dng" id="f-del">Sil</button><span class="sp"></span><button id="f-x">Bağla</button><button class="p" id="f-ok">Yadda saxla</button></div>`);
 const pw=$('#f-pw');$('#f-show').onclick=e=>{pw.type=pw.type==='password'?'text':'password';e.target.textContent=pw.type==='password'?'Göstər':'Gizlət'};
 $('#f-gen').onclick=()=>{pw.value=genPw();pw.type='text';$('#f-show').textContent='Gizlət'};$('#f-x').onclick=closeDlg;
 $('#f-ok').onclick=e=>run(e.target,()=>send('PUT','/api/extensions/'+ext,{name:$('#f-name').value,password:pw.value,...($('#f-co')?{company:$('#f-co').value}:{})}));
 $('#f-del').onclick=e=>{if(e.target.dataset.sure)return run(e.target,()=>send('DELETE','/api/extensions/'+ext));e.target.dataset.sure=1;e.target.textContent='Bəli, '+ext+' silinsin';e.target.className='dng p';e.target.style.background='var(--bad)'}}
function coDlg(){const draw=()=>{const cs=S.companies||[];dlg(`<h2>Şirkətlər</h2><div class="bd">
  <div id="co-l">${cs.map(c=>`<div class="row" style="justify-content:space-between;padding:6px 0;border-bottom:1px solid var(--line)"><span><b>${esc(c)}</b> <small class="m">${S.phones.filter(p=>p.company===c).length} nömrə</small></span><button class="s dng" data-co="${esc(c)}">Sil</button></div>`).join('')||'<div class="m">Hələ şirkət yoxdur.</div>'}</div>
  <label style="margin-top:12px">Yeni şirkət<div class="row"><input id="co-n" maxlength="40" placeholder="məs. Satış MMC"><button type="button" class="p" id="co-add">Əlavə et</button></div></label>
  <div class="m" style="font-size:12.5px">Şirkət silinəndə nömrələr silinmir, sadəcə şirkətsiz qalır.</div>
  <div class="msg"></div></div><div class="ft"><span class="sp"></span><button id="f-x">Bağla</button></div>`);
  $('#f-x').onclick=closeDlg;const go=async(url,name)=>{try{const r=await send('POST',url,{name});S.companies=r.names;S.phones.forEach(p=>p.company=r.ext[p.ext]||'');draw();PAGES.ext.update()}catch(e){$('#modal .msg').textContent=e.message}};
  $('#co-add').onclick=()=>go('/api/companies',$('#co-n').value);$('#co-n').onkeydown=e=>{if(e.key==='Enter')$('#co-add').click()};
  $('#co-l').onclick=e=>{const b=e.target.closest('button[data-co]');if(!b)return;if(b.dataset.sure)return go('/api/companies/delete',b.dataset.co);b.dataset.sure=1;b.textContent='Bəli, sil'}};draw()}
addEventListener('keydown',e=>{if(e.key==='Escape')closeDlg()});
const val=id=>$('#'+id).value.trim();
function delBtn(label,fn){const b=$('#f-del');if(!b)return;b.onclick=()=>{if(b.dataset.sure)return run(b,fn);b.dataset.sure=1;b.textContent='Bəli, '+label+' silinsin';b.className='dng p';b.style.background='var(--bad)'}}
const foot=(edit)=>`<div class="msg"></div></div><div class="ft">${edit?'<button class="dng" id="f-del">Sil</button>':''}<span class="sp"></span><button id="f-x">Bağla</button><button class="p" id="f-ok">${edit?'Yadda saxla':'Yarat'}</button></div>`;
async function trunkDlg(name){let x={server:'',proxy:'',number:'',username:'',password:'',transport:T.transports[0]||'',register:true};
 if(name){try{x=await get('/api/trunks/'+encodeURIComponent(name))}catch(e){return}}
 const tr=[...new Set([...T.transports,x.transport].filter(Boolean))];
 dlg(`<h2>${name?'Xətt '+esc(name):'Yeni xarici xətt'}</h2><div class="bd">
  ${name?'':'<label>Ad<input id="f-name" maxlength="31" placeholder="məs. provayder-1"></label>'}
  <div class="two"><label>Server<input id="f-server" value="${esc(x.server)}" placeholder="sip.provayder.az"></label>
  <label>Proksi (varsa)<input id="f-proxy" value="${esc(x.proxy)}" placeholder="10.0.0.1:5060"></label></div>
  <div class="two"><label>Nömrə<input id="f-number" value="${esc(x.number)}" placeholder="+994125550000"></label>
  <label>Transport<select id="f-tr"><option value="">(standart)</option>${tr.map(t=>`<option${t===x.transport?' selected':''}>${esc(t)}</option>`).join('')}</select></label></div>
  <label>İstifadəçi adı<input id="f-user" value="${esc(x.username)}" placeholder="boş qalsa: nömrə@server" autocomplete="off"></label>
  <label>Parol<div class="row"><input id="f-pw" type="password" value="${esc(x.password)}" autocomplete="new-password" spellcheck="false"><button type="button" id="f-show">Göstər</button></div></label>
  <label class="c"><input type="checkbox" id="f-reg"${x.register?' checked':''}> Provayderdə qeydiyyatdan keç</label>
  ${foot(name)}`);
 const pw=$('#f-pw');$('#f-show').onclick=e=>{pw.type=pw.type==='password'?'text':'password';e.target.textContent=pw.type==='password'?'Göstər':'Gizlət'};$('#f-x').onclick=closeDlg;
 const body=()=>({name:name||val('f-name'),server:val('f-server'),proxy:val('f-proxy'),number:val('f-number'),username:val('f-user'),password:pw.value,transport:$('#f-tr').value,register:$('#f-reg').checked});
 $('#f-ok').onclick=e=>run(e.target,()=>name?send('PUT','/api/trunks/'+encodeURIComponent(name),body()):send('POST','/api/trunks',body()));
 delBtn(name,()=>send('DELETE','/api/trunks/'+encodeURIComponent(name)))}
function inDlg(id){const x=id?R.inbound.find(r=>r.id===id):{numbers:[],dest:[],timeout:30};if(!x)return;
 dlg(`<h2>${id?'Gələn zəng qaydası':'Yeni gələn zəng qaydası'}</h2><div class="bd">
  <label>Xarici nömrələr<input id="f-nums" value="${esc(x.numbers.join(', '))}" placeholder="məs. 5550000, +994125550000"></label>
  <label>Çalacaq daxili nömrələr<input id="f-dest" value="${esc(x.dest.join(', '))}" placeholder="məs. 100 və ya 100, 101" list="f-exts"></label>
  <datalist id="f-exts">${R.exts.map(e=>`<option value="${esc(e.ext)}">${esc(e.name)}</option>`).join('')}</datalist>
  <label>Gözləmə müddəti (saniyə)<input id="f-to" type="number" min="5" max="300" value="${x.timeout}"></label>
  <div class="hint">Provayder nömrəni müxtəlif formada göndərə bilər, ona görə hər iki yazılışı vergüllə əlavə edin. Bir neçə daxili nömrə yazsanız, hamısı eyni vaxtda çalacaq. Danışıq yazılır. Birinci AI köməkçinin nömrəsini yazsanız, zəngi o qarşılayır; ardınca yazdığınız nömrələr yalnız AI söndürüləndə çalır.</div>
  ${foot(id)}`);
 $('#f-x').onclick=closeDlg;const body=()=>({numbers:val('f-nums'),dest:val('f-dest'),timeout:val('f-to')});
 $('#f-ok').onclick=e=>run(e.target,()=>id?send('PUT','/api/inbound/'+id,body()):send('POST','/api/inbound',body()));
 delBtn('qayda',()=>send('DELETE','/api/inbound/'+id))}
function outDlg(id){const x=id?R.outbound.find(r=>r.id===id):{name:'',pattern:'',strip:0,prepend:'',trunk:R.trunks[0]||'',timeout:60};if(!x)return;
 dlg(`<h2>${id?'Gedən zəng qaydası':'Yeni gedən zəng qaydası'}</h2><div class="bd">
  <label>Ad<input id="f-name" maxlength="40" value="${esc(x.name)}" placeholder="məs. Şəhər nömrələri"></label>
  <div class="two"><label>Yığılan nömrənin şablonu<input id="f-pat" value="${esc(x.pattern)}" placeholder="_9XXXXXXX" spellcheck="false"></label>
  <label>Xətt<select id="f-trunk">${R.trunks.map(t=>`<option${t===x.trunk?' selected':''}>${esc(t)}</option>`).join('')}</select></label></div>
  <div class="two"><label>Əvvəldən silinən rəqəm sayı<input id="f-strip" type="number" min="0" max="15" value="${x.strip}"></label>
  <label>Əvvələ əlavə olunan<input id="f-pre" value="${esc(x.prepend)}" placeholder="+99412"></label></div>
  <label>Gözləmə müddəti (saniyə)<input id="f-to" type="number" min="5" max="300" value="${x.timeout}"></label>
  <div class="hint">Şablon <code>_</code> ilə başlayır: <code>X</code> = 0–9, <code>Z</code> = 1–9, <code>N</code> = 2–9, <code>.</code> = istənilən davam. <code>_9XXXXXXX</code> — 9 və ardınca 7 rəqəm. Nümunə: <span id="f-ex"></span></div>
  ${foot(id)}`);
 const ex=()=>{const p=val('f-pat').replace(/^_/,'').replace(/\[(\d).*?\]/g,'$1').replace(/[XZN]/g,'5').replace(/[.!]/,'1234');const st=+val('f-strip')||0;$('#f-ex').textContent=p?p+' yığılanda xəttə '+val('f-pre')+p.slice(st)+' gedir.':''};
 ['f-pat','f-strip','f-pre'].forEach(i=>$('#'+i).oninput=ex);ex();
 $('#f-x').onclick=closeDlg;const body=()=>({name:val('f-name'),pattern:val('f-pat'),strip:val('f-strip'),prepend:val('f-pre'),trunk:$('#f-trunk').value,timeout:val('f-to')});
 $('#f-ok').onclick=e=>run(e.target,()=>id?send('PUT','/api/outbound/'+id,body()):send('POST','/api/outbound',body()));
 delBtn('qayda',()=>send('DELETE','/api/outbound/'+id))}

function skillDlg(id){const x=id?A.skills.find(s=>s.id===id):{name:'',body:'',enabled:1,lazy:0};if(!x)return;
 dlg(`<h2>${id?'Bacarıq':'Yeni bacarıq'}</h2><div class="bd">
  <label>Ad<input id="f-name" maxlength="60" value="${esc(x.name)}" placeholder="məs. Şirkət haqqında"></label>
  <label>AI nə bilməli və necə davranmalıdır<textarea id="f-body" rows="14" maxlength="12000" style="width:100%;resize:vertical;font:inherit;line-height:1.45;padding:10px 12px;border:1px solid var(--edge);border-radius:8px;background:transparent;color:inherit">${esc(x.body)}</textarea></label>
  <label class="c"><input type="checkbox" id="f-on"${x.enabled?' checked':''}> Aktivdir</label>
  <label class="c"><input type="checkbox" id="f-lazy"${x.lazy?' checked':''}> Yalnız lazım olanda oxunsun (xərci azaldır)</label>
  <div class="hint">«Yalnız lazım olanda»: AI əvvəlcə mətnin ilk abzasını görür, zəng bu mövzuya toxunanda qalanını açır. Məhsul və xidmət təsvirləri üçün seçin; ümumi qaydalar və əməkdaş siyahısı üçün seçməyin. İlk abzas mövzunu aydın desin.</div>
  <div class="hint">Adi mətnlə yazın: xidmətlər, qiymətlər, iş saatları, tez-tez verilən suallar, nəyi deməməli. Növbəti zəngdən işləyir. Məxfi məlumat yazmayın: zəng edən istənilən adam onu soruşa bilər.</div>
  ${foot(id)}`);
 $('#f-x').onclick=closeDlg;const body=()=>({name:val('f-name'),body:$('#f-body').value,enabled:$('#f-on').checked,lazy:$('#f-lazy').checked});
 $('#f-ok').onclick=e=>run(e.target,()=>id?send('PUT','/api/ai/skills/'+id,body()):send('POST','/api/ai/skills',body()));
 delBtn('bacarıq',()=>send('DELETE','/api/ai/skills/'+id))}

const PAGES={
 dash:{title:'İcmal',icon:'home',html:`
  <div class="tiles">
   <div class="tile"><div class="k">Xarici xətt</div><div class="v" id="t-trunk">–</div><div class="s" id="t-trunk-s"></div></div>
   <div class="tile"><div class="k">Telefonlar</div><div class="v" id="t-ph">–</div><div class="s">qoşulu / cəmi</div></div>
   <div class="tile"><div class="k">Aktiv zənglər</div><div class="v" id="t-ch">–</div><div class="s">hazırda</div></div>
   <div class="tile"><div class="k">Bu gün</div><div class="v" id="t-today">–</div><div class="s" id="t-today-s">&nbsp;</div></div>
   <div class="tile"><div class="k">Geri zəng gözləyir</div><div class="v" id="t-back">–</div><div class="s"><a href="#ai">mesajlara bax</a></div></div>
  </div>
  <div class="card" id="dids-c" hidden><h2>Şəhər nömrələri <span class="sp"></span><a href="#route">Yönləndirmə</a></h2><div class="hint" id="dids-n"></div><div class="scroll"><table id="dids"></table></div></div>
  <div class="cols">
   <div class="card"><h2>Diqqət tələb edənlər <span class="sp"></span><a href="#diag">Diaqnostika</a></h2><div id="issues"><div class="empty">Yoxlanılır…</div></div></div>
   <div class="card"><h2>Zəng mərkəzi <span class="sp"></span><button type="button" class="s" id="c-call">Zəng et</button> <button type="button" class="s" id="c-ann">Elan zəngi</button></h2><div class="scroll" id="chans"></div></div>
  </div>
  <div class="card"><h2>Günlük hesabat <span class="sp"></span><select id="rp-n"><option value="7">7 gün</option><option value="14" selected>14 gün</option><option value="30">30 gün</option><option value="90">90 gün</option></select></h2>
   <div class="hint" id="rp-note"></div><div class="scroll"><table id="rp"></table></div></div>
  <div class="card"><h2>Son zənglər <span class="sp"></span><a href="#calls">Hamısı</a></h2><div class="scroll"><table id="recent"></table></div></div>`,
  enter(){this.calls();this.today();this.report();this.dids();$('#rp-n').onchange=()=>this.report();$('#c-call').onclick=()=>callDlg();$('#c-ann').onclick=()=>annDlg();$('#chans').onclick=async e=>{const t=e.target.closest('button[data-x]');if(t)return xferDlg(t.dataset.x);const b=e.target.closest('button[data-ch]');if(!b)return;const ch=b.dataset.ch;if(hx!==ch){hx=ch;$('#chans').innerHTML=chanTable();return}hx='';b.disabled=true;try{await send('POST','/api/hangup',{chan:ch})}catch(x){}loadStatus()}},
  async dids(){try{const r=await get('/api/routes');if(cur!=='dash'||!r.managed)return;
   const n=e=>{if(r.ai&&e===r.ai)return 'AI köməkçi ('+esc(e)+')';const x=r.exts.find(a=>a.ext===e);return esc(e)+(x&&x.name?' — '+esc(x.name):'')};
   const out=r.outbound.map(o=>{const p=o.pattern.replace(/^_/,''),pre=p.replace(/[XZN.!].*$/,''),k=(p.match(/[XZN]/g)||[]).length;return esc(pre)+' + '+k+' rəqəm'});
   $('#dids-n').textContent=out.length?'Daxili telefondan şəhərə zəng: '+out.join(' və ya ')+'.':'';
   $('#dids').innerHTML='<thead><tr><th>Şəhər nömrəsi</th><th>Gələn zəng hara düşür</th></tr></thead><tbody>'+(r.inbound.map(x=>{const ai=r.ai&&x.dest[0]===r.ai,rest=x.dest.slice(1).map(n).join(', ');
    return `<tr><td class="num"><b>${esc(x.numbers.find(a=>a[0]==='+')||x.numbers[0])}</b></td><td>${ai?n(x.dest[0])+(rest?' <span class="hint">· AI söndürülsə: '+rest+'</span>':''):x.dest.map(n).join(', ')}</td></tr>`}).join('')||'<tr><td colspan="2" class="empty">Gələn zəng qaydası yoxdur.</td></tr>')+'</tbody>';
   $('#dids-c').hidden=false}catch(e){}},
  async report(){try{const d=await get('/api/report?days='+$('#rp-n').value);if(cur!=='dash')return;
   $('#t-back').textContent=d.pending;
   const max=Math.max(1,...d.days.map(x=>x.calls)),usd=v=>v?'$'+v.toFixed(v<1?3:2):'–',azn=v=>v?(v*d.rate).toFixed(2)+' ₼':'–',k=v=>v?v>=1e6?(v/1e6).toFixed(2)+' mln':v>=1e3?Math.round(v/1e3)+' min':v:'–';
   const row=(x,name,b)=>`<tr${b?' style="font-weight:600"':''}><td class="num">${name}</td><td class="num">${x.calls||'–'}${b?'':`<div style="height:4px;margin-top:3px;border-radius:2px;background:var(--ok);opacity:.55;width:${Math.round(x.calls/max*100)}%"></div>`}</td><td class="num">${x.answered||'–'}</td><td class="num">${x.in||'–'}</td><td class="num">${x.out||'–'}</td><td class="num">${x.int||'–'}</td><td class="num">${x.talk?dur(x.talk):'–'}</td><td class="num">${x.ai_calls||'–'}</td><td class="num">${x.ai_seconds?dur(x.ai_seconds):'–'}</td><td class="num">${k(x.tokens_in)} / ${k(x.tokens_out)}</td><td class="num">${usd(x.cost)}</td><td class="num">${azn(x.cost)}</td></tr>`;
   $('#rp').innerHTML='<thead><tr><th>Gün</th><th>Zəng</th><th>Cavablandı</th><th>Gələn</th><th>Gedən</th><th>Daxili</th><th>Danışıq</th><th>AI zəngi</th><th>AI danışıq</th><th>Token giriş / çıxış</th><th>AI xərci</th><th>Manatla</th></tr></thead><tbody>'+d.days.map(x=>row(x,esc(x.day))).join('')+row(d.total,'Cəmi',1)+'</tbody>';
   $('#rp-note').textContent='AI xərci təxminidir: modelin bildirdiyi tokenlər qiymət cədvəli ilə hesablanır (1 milyon token: mətn girişi $'+d.price.in_text+', səs girişi $'+d.price.in_audio+', səs çıxışı $'+d.price.out_audio+'; 1 $ = '+d.rate+' ₼). '+(d.since?'Sərf '+d.since+' tarixindən yazılır.':'Sərf hələ yazılmayıb: ilk AI zəngindən sonra görünəcək.')}catch(e){$('#rp-note').textContent='Hesabat yüklənmədi: '+e.message}},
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
   if(tick%60===0)this.report();
  },
  async calls(){try{const d=await get('/api/cdr?limit=8');if(cur!=='dash')return;
   $('#recent').innerHTML='<thead><tr><th>Vaxt</th><th>İstiqamət</th><th>Kimdən</th><th>Kimə</th><th>Nəticə</th><th>Danışıq</th></tr></thead><tbody>'+(d.rows.map(r=>`<tr><td class="num">${esc(r.start)}</td><td>${DIR[r.dir]}</td><td>${who(r.src,r.sname)}</td><td>${to(r)}</td><td>${badge(DISP,r.disp)}</td><td class="num">${dur(r.bill)}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">Hələ zəng yoxdur.</td></tr>')+'</tbody>'}catch(e){}},
  async today(){const t=new Date(),day=t.getFullYear()+'-'+String(t.getMonth()+1).padStart(2,'0')+'-'+String(t.getDate()).padStart(2,'0');
   try{const a=await get('/api/cdr?limit=1&from='+day+'&to='+day),b=await get('/api/cdr?limit=1&disp=ANSWERED&from='+day+'&to='+day);if(cur!=='dash')return;
    $('#t-today').textContent=a.total;$('#t-today-s').textContent=a.total?b.total+' cavablandı':'zəng olmayıb'}catch(e){}}
 },
 ext:{title:'Daxili nömrələr',icon:'users',html:`
  <div class="card"><div class="note" id="xnote" hidden>Nömrələrin idarəsi hələ aktiv deyil. Mövcud nömrələri SmartSIP-ə keçirmək üçün serverdə bir dəfə icra edin: <code>sudo python3 /opt/smartsip/smartsip.py adopt</code> (əvvəlcə nə dəyişəcəyini görmək üçün sonuna <code>--dry-run</code> əlavə edin).</div>
   <div class="bar"><input id="xq" placeholder="Nömrə və ya ad" size="22">
   <select id="xs"><option value="">Hamısı</option><option value="on">Yalnız qoşulu</option><option value="off">Yalnız oflayn</option></select>
   <select id="xc" aria-label="Şirkət"></select>
   <span class="sp" style="flex:1"></span><small class="m" id="xn"></small><small id="xm" style="color:var(--bad)"></small><button id="xcan" hidden>Ləğv et</button><button id="xco" hidden>Şirkətlər</button><button id="xed" hidden>Adları redaktə et</button><button class="p" id="xadd" hidden>+ Yeni nömrə</button></div>
   <div class="scroll"><table id="xt"></table></div></div>`,
  async edit(){let N;try{N=await get('/api/names')}catch(e){$('#xm').textContent='Adlar yüklənmədi: '+e.message;return}
   if(cur!=='ext')return;$('#xq').value='';$('#xs').value='';this.ed=false;this.update();this.ed=true;this.bar();
   put('#xt','<thead><tr><th>Nömrə</th><th>Ad — şöbə və ya əməkdaş</th><th>Vəziyyət</th></tr></thead><tbody>'+S.phones.filter(p=>p.ext in N).map(p=>`<tr><td><b>${esc(p.ext)}</b></td><td><input data-n="${esc(p.ext)}" maxlength="40" value="${esc(N[p.ext]||p.name)}" placeholder="məs. Satış şöbəsi" aria-label="${esc(p.ext)} nömrəsinin adı" style="width:100%;max-width:380px"></td><td>${badge(EP,p.state)}</td></tr>`).join('')+'</tbody>');
   const i=$('#xt input');if(i)i.focus()},
  bar(){const e=this.ed;$('#xcan').hidden=!e;$('#xed').textContent=e?'Yadda saxla':'Adları redaktə et';$('#xed').className=e?'p':'';$('#xq').disabled=$('#xs').disabled=e;$('#xm').textContent='';if(e)$('#xadd').hidden=true},
  async save(){const b=$('#xed'),names={};document.querySelectorAll('#xt input[data-n]').forEach(i=>names[i.dataset.n]=i.value);b.disabled=true;b.textContent='Tətbiq olunur…';$('#xm').textContent='';
   try{await send('PUT','/api/names',{names});if(cur!=='ext')return;this.stop();loadStatus()}catch(e){if(cur==='ext'){$('#xm').textContent=e.message;b.textContent='Yadda saxla'}}b.disabled=false},
  stop(){this.ed=false;this.bar();this.update()},
  enter(){this.ed=false;$('#xed').onclick=()=>this.ed?this.save():this.edit();$('#xcan').onclick=()=>this.stop();$('#xt').onkeydown=e=>{if(!this.ed||e.target.tagName!=='INPUT')return;if(e.key==='Enter'){const a=[...document.querySelectorAll('#xt input')],n=a[a.indexOf(e.target)+1];n?n.focus():$('#xed').focus()}else if(e.key==='Escape')this.stop()};$('#xq').oninput=$('#xs').onchange=$('#xc').onchange=()=>this.update();$('#xadd').onclick=extNew;$('#xco').onclick=coDlg;$('#xt').onclick=e=>{const b=e.target.closest('button[data-ext]');if(b)extEdit(b.dataset.ext)}},
  update(){
   if(!S||this.ed)return;$('#xed').hidden=$('#xco').hidden=!S.managed;const q=$('#xq').value.trim().toLowerCase(),f=$('#xs').value,cs=S.companies||[];
   const xc=$('#xc'),key=cs.join('|');if(xc.dataset.k!==key){const v=xc.value;xc.innerHTML='<option value="">Bütün şirkətlər</option>'+cs.map(c=>`<option>${esc(c)}</option>`).join('')+'<option value="-">Şirkətsiz</option>';xc.value=cs.includes(v)||v==='-'?v:'';xc.dataset.k=key}xc.hidden=!cs.length;const co=xc.value;
   const rows=S.phones.filter(p=>(!q||(p.ext+' '+p.name+' '+(p.company||'')).toLowerCase().includes(q))&&(!f||(f==='on')===(p.state!=='Unavailable'))&&(!co||(co==='-'?!p.company:p.company===co)));
   $('#xn').textContent=rows.length+' nömrə';$('#xnote').hidden=S.managed;$('#xadd').hidden=!S.managed;
   put('#xt','<thead><tr><th>Nömrə</th><th>Ad</th><th>Şirkət</th><th>Vəziyyət</th><th>Cihaz</th><th>Gecikmə</th><th>Son zəng</th><th></th></tr></thead><tbody>'+(rows.map(p=>`<tr><td><b>${esc(p.ext)}</b></td><td>${esc(p.name)||'<span class="m">—</span>'}</td><td>${p.company?`<span class="b info">${esc(p.company)}</span>`:'<span class="m">—</span>'}</td><td>${badge(EP,p.state)}</td><td class="num">${p.contacts.map(c=>esc(c.ip)).join(', ')||'<span class="m">—</span>'}</td><td class="num">${p.contacts.map(c=>c.rtt&&c.rtt!=='nan'?Math.round(+c.rtt)+' ms':'').filter(Boolean).join(', ')||'<span class="m">—</span>'}</td><td class="num">${esc(p.last)||'<span class="m">heç vaxt</span>'}</td><td>${p.managed?`<button class="s" data-ext="${esc(p.ext)}">Ayarlar</button>`:''}</td></tr>`).join('')||'<tr><td colspan="8" class="empty">Uyğun nömrə yoxdur.</td></tr>')+'</tbody>')}
 },
 trunk:{title:'Xarici xətlər',icon:'link',html:`
  <div class="card" id="tk-off" hidden><div class="note" style="border:0">${OFFNOTE}</div></div>
  <div class="card" id="tk-card" hidden><h2>Xətlər <span class="sp"></span><button class="p s" id="tk-add">+ Yeni xətt</button></h2><div class="scroll"><table id="tk"></table></div></div>
  <div class="card" id="rt-card"><h2>Qeydiyyatlar</h2><div class="scroll"><table id="rt"></table></div></div>
  <div class="card"><h2>Provayderə yol</h2><div id="rp"><div class="empty">Yoxlanılır…</div></div></div>`,
  enter(){this.reload();$('#tk-add').onclick=()=>trunkDlg();$('#tk').onclick=e=>{const b=e.target.closest('button[data-n]');if(b)trunkDlg(b.dataset.n)}},
  async reload(){try{T=await get('/api/trunks');if(cur==='trunk')this.update()}catch(e){}},
  update(){
   if(!S)return;
   $('#tk-off').hidden=S.routing;$('#tk-card').hidden=!T.managed;$('#rt-card').hidden=T.managed;
   if(T.managed)put('#tk','<thead><tr><th>Ad</th><th>Nömrə</th><th>Server</th><th>Proksi</th><th>Vəziyyət</th><th></th></tr></thead><tbody>'+(T.trunks.map(t=>{const r=S.regs.find(r=>r.name===t.name);return `<tr><td><b>${esc(t.name)}</b></td><td class="num">${esc(t.number)}</td><td>${esc(t.server)}</td><td class="num">${esc(t.proxy)||'<span class="m">—</span>'}</td><td>${!t.register?'<span class="b off">Qeydiyyatsız</span>':r?badge(REG,r.status):'<span class="b off">Naməlum</span>'}</td><td><button class="s" data-n="${esc(t.name)}">Ayarlar</button></td></tr>`}).join('')||'<tr><td colspan="6" class="empty">Xarici xətt qurulmayıb.</td></tr>')+'</tbody>');
   $('#rt').innerHTML='<thead><tr><th>Xətt</th><th>Server</th><th>Vəziyyət</th></tr></thead><tbody>'+(S.regs.map(r=>`<tr><td><b>${esc(r.name)}</b></td><td>${esc(r.server)}</td><td>${badge(REG,r.status)}</td></tr>`).join('')||'<tr><td colspan="3" class="empty">Xarici xətt qurulmayıb.</td></tr>')+'</tbody>';
   if(D){const c=D.checks.filter(c=>c.title==='Provayder serverinə yol'||c.title==='Xarici xətt qeydiyyatı');$('#rp').innerHTML=c.map(check).join('')||'<div class="empty">Məlumat yoxdur.</div>'}
  }
 },
 route:{title:'Yönləndirmə',icon:'route',html:`
  <div class="card" id="ro-off" hidden><div class="note" style="border:0">${OFFNOTE}</div></div>
  <div class="card"><h2>Gələn zənglər <small>xarici nömrəyə gələn zəng hansı daxili nömrədə çalsın</small><span class="sp"></span><button class="p s" id="ri-add" hidden>+ Yeni qayda</button></h2><div class="scroll"><table id="ri"></table></div></div>
  <div class="card"><h2>Gedən zənglər <small>yığılan nömrə hansı xətlə çıxsın</small><span class="sp"></span><button class="p s" id="ro-add" hidden>+ Yeni qayda</button></h2><div class="scroll"><table id="ro"></table></div></div>`,
  enter(){this.reload();$('#ri-add').onclick=()=>inDlg();$('#ro-add').onclick=()=>outDlg();
   $('#ri').onclick=e=>{const b=e.target.closest('button[data-id]');if(b)inDlg(+b.dataset.id)};$('#ro').onclick=e=>{const b=e.target.closest('button[data-id]');if(b)outDlg(+b.dataset.id)}},
  async reload(){try{R=await get('/api/routes');if(cur==='route')this.update()}catch(e){}},
  update(){
   if(!R||!$('#ri'))return;$('#ro-off').hidden=R.managed;$('#ri-add').hidden=$('#ro-add').hidden=!R.managed;
   const nm=e=>{const x=R.exts.find(a=>a.ext===e)||{},p=S&&S.phones.find(a=>a.ext===e);return who(e,x.name||(p&&p.name)||'')};
   put('#ri','<thead><tr><th>Xarici nömrə</th><th>Çalacaq daxili nömrə</th><th>Gözləmə</th><th></th></tr></thead><tbody>'+(R.inbound.map(r=>`<tr><td class="num"><b>${r.numbers.map(esc).join('</b>, <b>')}</b></td><td>${r.dest.map(nm).join(', ')}</td><td class="num">${r.timeout} san</td><td><button class="s" data-id="${r.id}">Ayarlar</button></td></tr>`).join('')||'<tr><td colspan="4" class="empty">Gələn zəng qaydası yoxdur.</td></tr>')+'</tbody>');
   put('#ro','<thead><tr><th>Ad</th><th>Şablon</th><th>Nömrə necə dəyişir</th><th>Xətt</th><th>Gözləmə</th><th></th></tr></thead><tbody>'+(R.outbound.map(r=>`<tr><td>${esc(r.name)||'<span class="m">—</span>'}</td><td class="num"><b>${esc(r.pattern)}</b></td><td>${r.strip?'ilk '+r.strip+' rəqəm silinir':'silinmir'}${r.prepend?', əvvələ '+esc(r.prepend)+' yazılır':''}</td><td>${esc(r.trunk)}</td><td class="num">${r.timeout} san</td><td><button class="s" data-id="${r.id}">Ayarlar</button></td></tr>`).join('')||'<tr><td colspan="6" class="empty">Gedən zəng qaydası yoxdur.</td></tr>')+'</tbody>')}
 },
 ai:{title:'AI köməkçi',icon:'bot',html:`
  <div class="card"><div class="note" style="border:0" id="ai-n">Yüklənir…</div></div>
  <div class="card"><h2>Mesajlar <small>AI-ın zəng edənlərdən götürdüyü</small></h2><div class="scroll"><table id="ai-m"></table></div></div>
  <div class="card"><h2>AI zəngləri <small>qısa xülasə; söhbətin özü saxlanmır</small></h2><div class="scroll"><table id="ai-c"></table></div></div>
  <div class="card"><h2>Bacarıqlar <small>AI-ın bildiyi məlumat və qaydalar</small><span class="sp"></span><button class="p s" id="ai-add">+ Yeni bacarıq</button></h2><div class="scroll"><table id="ai-s"></table></div></div>`,
  enter(){this.reload();$('#ai-add').onclick=()=>skillDlg();$('#ai-s').onclick=e=>{const b=e.target.closest('button[data-id]');if(b)skillDlg(+b.dataset.id)};
   $('#ai-m').onclick=async e=>{const b=e.target.closest('button[data-id]');if(!b)return;b.disabled=true;try{await send('PUT','/api/ai/messages/'+b.dataset.id,{done:!+b.dataset.done})}catch(x){}this.reload()}},
  async reload(){try{A=await get('/api/ai');if(cur==='ai')this.draw()}catch(e){}},
  update(){if(tick%3===0)this.reload()},
  draw(){if(!$('#ai-s'))return;
   put('#ai-n',A.on?`AI köməkçi aktivdir: <b>${esc(A.ext)}</b> nömrəsinə zəng edin. Suallara cavab verir, zəngi əməkdaşa köçürür və mesaj götürür.`:'AI köməkçi söndürülüb. Aktivləşdirmək üçün serverdə <code>/opt/smartsip/.env</code> faylında <code>GEMINI_API_KEY</code> və <code>SMARTSIP_AI_EXTENSION</code> yazın.');
   put('#ai-m','<thead><tr><th>Vaxt</th><th>Kim</th><th>Geri zəng</th><th>Mesaj</th><th></th></tr></thead><tbody>'+(A.messages.map(m=>`<tr><td class="num">${esc(m.at)}</td><td>${esc(m.name)||'<span class="m">—</span>'}${m.caller?` <small>${esc(m.caller)}</small>`:''}</td><td class="num">${esc(m.phone||m.caller)}</td><td style="white-space:normal">${esc(m.body)}</td><td><button class="s" data-id="${m.id}" data-done="${m.done}">${m.done?'Yenidən aç':'Həll olundu'}</button></td></tr>`).join('')||'<tr><td colspan="5" class="empty">Mesaj yoxdur.</td></tr>')+'</tbody>');
   put('#ai-c','<thead><tr><th>Vaxt</th><th>Kimdən</th><th>Müddət</th><th>Xülasə</th><th>Nəticə</th><th>Xərc</th></tr></thead><tbody>'+((A.calls||[]).map(c=>`<tr><td class="num">${esc(c.at)}</td><td class="num">${esc(c.caller)||'<span class="m">—</span>'}</td><td class="num">${dur(c.seconds)}</td><td style="white-space:normal">${esc(c.summary)||'<span class="m">—</span>'}</td><td>${esc(c.result)}</td><td class="num">${c.cost?'$'+c.cost.toFixed(3):'–'}</td></tr>`).join('')||'<tr><td colspan="6" class="empty">Hələ AI zəngi yazılmayıb.</td></tr>')+'</tbody>');
   put('#ai-s','<thead><tr><th>Ad</th><th>Vəziyyət</th><th>Həcm</th><th>Son dəyişiklik</th><th></th></tr></thead><tbody>'+(A.skills.map(s=>`<tr><td><b>${esc(s.name)}</b></td><td><span class="b ${s.enabled?'ok':'off'}">${s.enabled?'Aktiv':'Söndürülüb'}</span>${s.lazy?' <small>lazım olanda</small>':''}</td><td class="num">${s.body.length} simvol</td><td class="num">${esc(s.updated)}</td><td><button class="s" data-id="${s.id}">Ayarlar</button></td></tr>`).join('')||'<tr><td colspan="5" class="empty">Hələ bacarıq yoxdur: AI şirkət haqqında heç nə bilmir.</td></tr>')+'</tbody>')}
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
  update(){if(tick%2===0&&this.off<=100&&![...document.querySelectorAll('#ct audio')].some(a=>!a.paused))this.load(0)},
  async load(off){
   const p=new URLSearchParams(new FormData($('#f')));p.set('limit',100);p.set('offset',off);
   try{const d=await get('/api/cdr?'+p);if(cur!=='calls')return;
    const h=d.rows.map(r=>`<tr><td class="num">${esc(r.start)}</td><td>${DIR[r.dir]}</td><td>${who(r.src,r.sname)}</td><td>${to(r)}</td><td>${badge(DISP,r.disp)}</td><td class="num">${dur(r.bill)}</td><td>${r.rec?`<audio controls preload="none" src="/rec/${encodeURIComponent(r.rec)}"></audio> <a href="/rec/${encodeURIComponent(r.rec)}?dl=1">yüklə</a>`:''}</td></tr>`).join('');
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
let hx='';
const extOpts=()=>S.phones.filter(p=>p.managed).map(p=>`<option value="${esc(p.ext)}">${esc(p.ext)}${p.name?' · '+esc(p.name):''}</option>`).join('');
function chanWho(c){const m=c.chan.match(/^PJSIP\/(.+)-[0-9a-f]+$/);if(!m)return c.chan.startsWith('Local/')?'Panel zəngi':esc(c.chan);
 if(/^[0-9]+$/.test(m[1])){const p=S.phones.find(p=>p.ext===m[1]);return '<b>'+esc(m[1])+'</b>'+(p&&p.name?' <small class="m">'+esc(p.name)+'</small>':'')}
 return 'Xarici xətt'+(c.cid?' <small class="m">'+esc(c.cid)+'</small>':'')}
function chanTable(){const L=S.channels.filter(c=>!c.chan.startsWith('Local/')||S.channels.every(x=>x.chan.startsWith('Local/')));
 if(!L.length)return '<div class="empty">Hazırda aktiv zəng yoxdur.</div>';
 const peer=c=>{const o=c.bridge&&S.channels.find(x=>x!==c&&x.bridge===c.bridge&&!x.chan.startsWith('Local/'));return o?chanWho(o):(c.exten?esc(c.exten):'–')};
 return '<table><thead><tr><th>Tərəf</th><th>Kiminlə</th><th>Vəziyyət</th><th>Başlayandan</th><th></th></tr></thead><tbody>'+L.map(c=>`<tr><td>${chanWho(c)}</td><td>${peer(c)}</td><td>${({Up:'<span class="b ok">Danışır</span>',Ring:'<span class="b warn">Çalır</span>',Ringing:'<span class="b warn">Çalır</span>'})[c.state]||esc(c.state)}</td><td class="num">${dur(c.dur)}</td><td style="white-space:nowrap;text-align:right">${c.state==='Up'?`<button type="button" class="s" data-x="${esc(c.chan)}" title="Bu tərəfi başqa daxili nömrəyə keçir">Ötür</button> `:''}<button type="button" class="s dng" data-ch="${esc(c.chan)}">${hx===c.chan?'Əminsiniz?':'Bitir'}</button></td></tr>`).join('')+'</tbody></table>'}
function callDlg(){dlg(`<h2>Zəng et</h2><div class="bd">
  <label>Kimin telefonundan<select id="f-from">${extOpts()}</select></label>
  <label>Hara<input id="f-to" inputmode="tel" maxlength="20" placeholder="məs. 0551234567 və ya 101"></label>
  <div class="hint">Əvvəl seçilən əməkdaşın telefonu çalır. O, dəstəyi götürəndə nömrə yığılır.</div>
  <div class="msg"></div></div><div class="ft"><span class="sp"></span><button id="f-x">Ləğv et</button><button class="p" id="f-ok">Zəng et</button></div>`);
 $('#f-x').onclick=closeDlg;$('#f-ok').onclick=e=>run(e.target,()=>send('POST','/api/call',{from:$('#f-from').value,to:$('#f-to').value}))}
function annDlg(){dlg(`<h2>Elan zəngi</h2><div class="bd">
  <label>Nömrə<input id="f-to" inputmode="tel" maxlength="20" placeholder="məs. 0551234567"></label>
  <label>Elanın mətni<textarea id="f-text" rows="5" maxlength="500" style="width:100%;resize:vertical;font:inherit;line-height:1.45;padding:10px 12px;border:1px solid var(--edge);border-radius:8px;background:transparent;color:inherit" placeholder="məs. Salam! Sabah saat 10-da iclas olacaq."></textarea></label>
  <div class="hint">Mətn süni səslə oxunur və iki dəfə təkrarlanır. Səsin hazırlanması 10–20 saniyə çəkir, sonra zəng gedir. Dəstək götürülməsə, elan səslənmir; nəticə «Zənglər» səhifəsində görünür.</div>
  <div class="msg"></div></div><div class="ft"><span class="sp"></span><button id="f-x">Ləğv et</button><button class="p" id="f-ok">Zəng et</button></div>`);
 $('#f-x').onclick=closeDlg;$('#f-ok').onclick=e=>run(e.target,()=>send('POST','/api/announce',{to:$('#f-to').value,text:$('#f-text').value}))}
function xferDlg(ch){dlg(`<h2>Zəngi ötür</h2><div class="bd">
  <label>Hansı daxili nömrəyə<select id="f-ext">${extOpts()}</select></label>
  <div class="hint">Seçdiyiniz tərəf bu nömrəyə keçir, o biri tərəf xətdən düşür.</div>
  <div class="msg"></div></div><div class="ft"><span class="sp"></span><button id="f-x">Ləğv et</button><button class="p" id="f-ok">Ötür</button></div>`);
 $('#f-x').onclick=closeDlg;$('#f-ok').onclick=e=>run(e.target,()=>send('POST','/api/transfer',{chan:ch,ext:$('#f-ext').value}))}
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
    if len(sys.argv) > 1 and sys.argv[1] == 'adopt':
        dry = '--dry-run' in sys.argv
        if managed() and routing_managed():
            raise SystemExit('Artıq aktivdir: nömrələr, xətlər və yönləndirmə SmartSIP tərəfindən idarə olunur.')
        if not managed():
            print('== 1-ci mərhələ: daxili nömrələr ==')
            adopt(dry)
            _cache.clear()
            if dry:
                print('\n2-ci mərhələ (xətlər və yönləndirmə) birincidən sonra yoxlanıla bilər.')
                raise SystemExit(0)
        print('== 2-ci mərhələ: xarici xətlər və zəng yönləndirməsi ==')
        adopt_routing(dry)
    elif len(sys.argv) > 1:
        raise SystemExit('İstifadə: smartsip.py [adopt [--dry-run [--preview QOVLUQ]]]')
    else:
        if not PASS:
            raise SystemExit('SMARTSIP_PASSWORD təyin edilməyib (bax: .env.example)')
        if os.path.exists(DB):
            migrate()
            threading.Thread(target=directory_loop, daemon=True).start()
            threading.Thread(target=sync_ai, daemon=True).start()
            threading.Thread(target=push_loop, daemon=True).start()
            threading.Thread(target=weekly_loop, daemon=True).start()
        ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
