#!/usr/bin/env python3
"""SmartSIP push — zəng gələndə iPhone-u Apple VoIP push (APNs) ilə oyadır.

iOS fonda açıq bağlantı saxlamağa icazə vermir: tətbiq bağlananda telefon qeydiyyatdan çıxır. Dialplan ([smartsip-push])
bu faylı AGI kimi işə salır: telefona push göndərilir, tətbiq oyanıb yenidən qoşulanadək gözlənilir və yeni qoşulmanın
ünvanı SSNEW dəyişənində qaytarılır. Token-ləri SmartSIP (smartsip.py) qeydiyyat ünvanındakı pn-prid parametrindən yığır.
Asılılıq yoxdur: APNs HTTP/2 tələb etdiyinə görə curl, imza üçün openssl əmri işlədilir. Ayarlar: .env.example.
"""
import base64, json, os, re, sqlite3, subprocess, sys, tempfile, time, uuid
from contextlib import closing

HERE = os.path.dirname(os.path.abspath(__file__))
WAIT = 20           # telefonun oyanıb qoşulması üçün ən çox gözləmə, saniyə
JWT_TTL = 40 * 60   # Apple: açar 20–60 dəqiqədə bir yenilənməlidir


def load_env():
    """AGI-ni Asterisk başladır, systemd yox: ayarlar .env-dən özümüz oxunur."""
    try:
        with open(os.path.join(HERE, '.env'), encoding='utf-8') as f:
            for line in f:
                k, eq, v = line.strip().partition('=')
                if eq and not k.startswith('#'):
                    os.environ.setdefault(k.strip(), v.strip().strip('"\''))
    except OSError:
        pass


def conf(name, default=''):
    return (os.environ.get('SMARTSIP_APNS_' + name) or default).strip()


def configured():
    return all(conf(k) for k in ('KEY', 'KEY_ID', 'TEAM_ID', 'TOPIC'))


def state_dir():
    return os.environ.get('SMARTSIP_STATE_DIR') or '/var/lib/smartsip'


def db():
    c = sqlite3.connect(os.path.join(state_dir(), 'smartsip.db'), timeout=5, isolation_level=None)
    c.row_factory = sqlite3.Row
    return c


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def raw_signature(der):
    """openssl-in DER imzasını (SEQUENCE{r, s}) JWT-nin tələb etdiyi 64 baytlıq r||s formasına salır."""
    out, i = b'', 2
    for _ in range(2):
        n = der[i + 1]
        out += der[i + 2:i + 2 + n].lstrip(b'\0').rjust(32, b'\0')
        i += 2 + n
    return out


def jwt():
    """Apple üçün imzalı açar; fayl yaddaşında saxlanılır, çünki çox tez-tez yenilənəni Apple rədd edir."""
    cache = os.path.join(state_dir(), 'apns.jwt')
    ident = '%s %s' % (conf('TEAM_ID'), conf('KEY_ID'))
    try:
        with open(cache) as f:
            at, who, tok = f.read().split('\n')[:3]
        if who == ident and 0 <= time.time() - int(at) < JWT_TTL:
            return tok
    except (OSError, ValueError):
        pass
    now = int(time.time())
    head = b64(json.dumps({'alg': 'ES256', 'kid': conf('KEY_ID')}).encode())
    body = head + '.' + b64(json.dumps({'iss': conf('TEAM_ID'), 'iat': now}).encode())
    r = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', conf('KEY')], input=body.encode(),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    if r.returncode:
        raise RuntimeError('APNs açarı oxunmadı: ' + r.stderr.decode('utf-8', 'replace').strip()[:200])
    tok = body + '.' + b64(raw_signature(r.stdout))
    fd, tmp = tempfile.mkstemp(dir=state_dir())     # 600 hüquqla yaranır
    with os.fdopen(fd, 'w') as f:
        f.write('%d\n%s\n%s\n' % (now, ident, tok))
    os.replace(tmp, cache)
    return tok


def curl_quote(s):
    return '"' + s.replace('\\', '\\\\').replace('"', '\\"') + '"'


def post(token, payload, sandbox):
    """Push göndərir, (HTTP kodu, səbəb) qaytarır. Açar əmr sətrində görünməsin deyə curl-ə stdin ilə verilir."""
    host = conf('HOST') or ('https://api.sandbox.push.apple.com' if sandbox else 'https://api.push.apple.com')
    heads = {'authorization': 'bearer ' + jwt(), 'apns-topic': conf('TOPIC'), 'apns-push-type': 'voip',
             'apns-priority': '10', 'apns-expiration': str(int(time.time()) + WAIT)}
    lines = ['url = ' + curl_quote('%s/3/device/%s' % (host, token)), 'data = ' + curl_quote(json.dumps(payload))]
    lines += ['header = ' + curl_quote('%s: %s' % h) for h in heads.items()]
    r = subprocess.run(['curl', '-sS', '--http2', '--max-time', '8', '-w', '\n%{http_code}', '-K', '-'],
                       input='\n'.join(lines).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
    body, _, code = r.stdout.decode('utf-8', 'replace').rpartition('\n')
    try:
        reason = json.loads(body)['reason'] if body else ''
    except (ValueError, KeyError, TypeError):
        reason = body[:100]
    return int(code or 0), reason or r.stderr.decode('utf-8', 'replace').strip()[:200]


def send(c, row, payload):
    """Bir telefona göndərir. Tətbiq silinibsə və ya istifadəçi çıxış edibsə, token bazadan silinir."""
    token, sandbox = row['token'], row['sandbox']
    code, reason = post(token, payload, sandbox)
    if code == 400 and reason == 'BadDeviceToken':      # token digər mühitə aid ola bilər (test / mağaza yığımı)
        code, reason = post(token, payload, not sandbox)
        if code == 200:
            c.execute('UPDATE push_tokens SET sandbox=? WHERE token=?', (0 if sandbox else 1, token))
    if code == 410 or reason == 'BadDeviceToken':
        c.execute('DELETE FROM push_tokens WHERE token=?', (token,))
    return code, reason


class Agi:
    def __init__(self):
        self.env = {}
        for line in iter(sys.stdin.readline, ''):
            if not line.strip():
                break
            k, _, v = line.partition(':')
            self.env[k.strip()] = v.strip()

    def cmd(self, text):
        sys.stdout.write(text + '\n')
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line or line.startswith('HANGUP'):
            raise SystemExit(0)                          # zəng edən dəstəyi asıb
        m = re.match(r'200 result=-?\d+(?: \((.*)\))?\s*$', line)
        return (m.group(1) or '') if m else ''

    def log(self, text):
        self.cmd('VERBOSE "SmartSIP push: %s" 1' % re.sub(r'["\\\r\n]', ' ', text))


def contacts(agi, ext, tokens):
    """Nömrənin bu token-lərlə qoşulmuş iPhone ünvanları."""
    found = agi.cmd('GET FULL VARIABLE "${PJSIP_DIAL_CONTACTS(%s)}"' % ext).split('&')
    return {x for x in found if any('pn-prid=' + t in x for t in tokens)}


def main(ext):
    agi = Agi()
    with closing(db()) as c:
        phones = c.execute('SELECT * FROM push_tokens WHERE ext=?', (ext,)).fetchall()
        if not phones or not configured():
            return
        tokens = [p['token'] for p in phones]
        before = contacts(agi, ext, tokens)
        number = agi.env.get('agi_callerid', '')
        name = agi.env.get('agi_calleridname', '')
        payload = {'aps': {}, 'uuid': str(uuid.uuid4()),
                   'number': '' if number == 'unknown' else number[:40], 'name': '' if name == 'unknown' else name[:60]}
        sent = 0
        for p in phones:
            try:
                code, reason = send(c, p, payload)
            except (RuntimeError, OSError, subprocess.SubprocessError) as e:
                code, reason = 0, str(e)
            sent += code == 200
            agi.log('%s …%s: %s %s' % (ext, p['token'][-6:], code, reason))
    end = time.time() + WAIT
    while sent and time.time() < end:
        new = contacts(agi, ext, tokens) - before
        if new:
            agi.cmd('SET VARIABLE SSNEW "%s"' % '&'.join(sorted(new)))
            return
        time.sleep(0.25)


if __name__ == '__main__':
    load_env()
    if len(sys.argv) != 2 or not re.fullmatch(r'\d{3,5}', sys.argv[1]):
        raise SystemExit('Bu fayl Asterisk tərəfindən işə salınır: AGI(push.py,NÖMRƏ)')
    main(sys.argv[1])
