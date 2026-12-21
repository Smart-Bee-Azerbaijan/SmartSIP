#!/usr/bin/env python3
"""SmartSIP push — zəng gələndə telefonu push ilə oyadır: iPhone-u Apple VoIP push (APNs), Android-i Firebase (FCM) ilə.

iOS fonda açıq bağlantı saxlamağa icazə vermir, Android tətbiqi isə batareyaya qənaət üçün fonda qeydiyyatdan çıxır.
Dialplan ([smartsip-push]) bu faylı AGI kimi işə salır: telefona push göndərilir, tətbiq oyanıb yenidən qoşulanadək
gözlənilir və yeni qoşulmanın ünvanı SSNEW dəyişənində qaytarılır. Token-ləri SmartSIP (smartsip.py) qeydiyyat
ünvanındakı pn-provider / pn-prid parametrlərindən yığır.
Asılılıq yoxdur: APNs HTTP/2 tələb etdiyinə görə curl, imza üçün openssl əmri işlədilir. Ayarlar: .env.example.
"""
import base64, json, os, re, sqlite3, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request, uuid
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


def fcm_key():
    """Firebase xidmət hesabının açarı (JSON); yoxdursa və ya oxunmursa None."""
    path = (os.environ.get('SMARTSIP_FCM_KEY') or '').strip()
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as f:
            key = json.load(f)
        return key if all(key.get(k) for k in ('client_email', 'private_key', 'project_id')) else None
    except (OSError, ValueError, AttributeError):
        return None


def configured(provider='apns'):
    if provider == 'fcm':
        return fcm_key() is not None
    return bool(conf('TOPIC')) and (by_cert() or all(conf(k) for k in ('KEY', 'KEY_ID', 'TEAM_ID')))


def by_cert():
    """Apple-a açar (.p8) əvəzinə tətbiqin VoIP Services sertifikatı ilə qoşulur: komandada açar limiti dolanda."""
    return bool(conf('CERT') and conf('CERT_KEY'))


def providers():
    return [p for p in ('apns', 'fcm') if configured(p)]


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
    heads = {'apns-topic': conf('TOPIC'), 'apns-push-type': 'voip',
             'apns-priority': '10', 'apns-expiration': str(int(time.time()) + WAIT)}
    lines = ['url = ' + curl_quote('%s/3/device/%s' % (host, token)), 'data = ' + curl_quote(json.dumps(payload))]
    if by_cert():
        lines += ['cert = ' + curl_quote(conf('CERT')), 'key = ' + curl_quote(conf('CERT_KEY'))]
    else:
        heads['authorization'] = 'bearer ' + jwt()
    lines += ['header = ' + curl_quote('%s: %s' % h) for h in heads.items()]
    r = subprocess.run(['curl', '-sS', '--http2', '--max-time', '8', '-w', '\n%{http_code}', '-K', '-'],
                       input='\n'.join(lines).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=12)
    body, _, code = r.stdout.decode('utf-8', 'replace').rpartition('\n')
    try:
        reason = json.loads(body)['reason'] if body else ''
    except (ValueError, KeyError, TypeError):
        reason = body[:100]
    return int(code or 0), reason or r.stderr.decode('utf-8', 'replace').strip()[:200]


def fcm_access(key):
    """Google üçün giriş açarı (1 saatlıq); fayl yaddaşında saxlanılır ki, hər zəngdə yenidən alınmasın."""
    cache = os.path.join(state_dir(), 'fcm.token')
    try:
        with open(cache) as f:
            until, who, tok = f.read().split('\n')[:3]
        if who == key['client_email'] and time.time() < int(until) - 120:
            return tok
    except (OSError, ValueError):
        pass
    now = int(time.time())
    head = b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}).encode())
    body = head + '.' + b64(json.dumps({
        'iss': key['client_email'], 'scope': 'https://www.googleapis.com/auth/firebase.messaging',
        'aud': 'https://oauth2.googleapis.com/token', 'iat': now, 'exp': now + 3600}).encode())
    fd, pem = tempfile.mkstemp(dir=state_dir())         # openssl açarı fayldan oxuyur; 600 hüquqla yaranır, dərhal silinir
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(key['private_key'])
        r = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', pem], input=body.encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    finally:
        os.unlink(pem)
    if r.returncode:
        raise RuntimeError('FCM açarı oxunmadı: ' + r.stderr.decode('utf-8', 'replace').strip()[:200])
    form = urllib.parse.urlencode({'grant_type': 'urn:ietf:params:oauth:grant-type:jwt-bearer',
                                   'assertion': body + '.' + b64(r.stdout)}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request('https://oauth2.googleapis.com/token', form), timeout=8) as res:
            got = json.loads(res.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError('Google giriş açarı vermədi: %s %s' % (e.code, e.read().decode('utf-8', 'replace')[:200]))
    fd, tmp = tempfile.mkstemp(dir=state_dir())
    with os.fdopen(fd, 'w') as f:
        f.write('%d\n%s\n%s\n' % (now + int(got.get('expires_in', 3600)), key['client_email'], got['access_token']))
    os.replace(tmp, cache)
    return got['access_token']


def post_fcm(token, data):
    """Android telefona yüksək prioritetli data mesajı göndərir, (HTTP kodu, səbəb) qaytarır.
    Bildiriş göstərilmir: mesaj tətbiqi oyadır, zəng ekranını tətbiq özü açır."""
    key = fcm_key()
    if not key:
        return 0, 'FCM ayarlanmayıb'
    body = json.dumps({'message': {'token': token, 'data': {k: str(v) for k, v in data.items()},
                                   'android': {'priority': 'HIGH', 'ttl': '%ds' % WAIT}}}).encode()
    try:
        access = fcm_access(key)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        return 0, str(e)[:200]
    req = urllib.request.Request('https://fcm.googleapis.com/v1/projects/%s/messages:send' % key['project_id'], body,
                                 {'authorization': 'Bearer ' + access, 'content-type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            return res.status, ''
    except urllib.error.HTTPError as e:
        text = e.read().decode('utf-8', 'replace')
        try:
            err = json.loads(text)['error']
            codes = [d.get('errorCode') for d in err.get('details', []) if d.get('errorCode')]
            return e.code, (codes or [err.get('status', '')])[0]
        except (ValueError, KeyError, TypeError, AttributeError):
            return e.code, text[:100]
    except (urllib.error.URLError, OSError) as e:
        return 0, str(e)[:200]


def send(c, row, payload):
    """Bir telefona göndərir. Tətbiq silinibsə və ya istifadəçi çıxış edibsə, token bazadan silinir."""
    token, sandbox = row['token'], row['sandbox']
    if row['provider'] == 'fcm':
        code, reason = post_fcm(token, {'type': 'wake', 'number': payload['number'], 'name': payload['name']})
        if reason == 'UNREGISTERED':
            c.execute('DELETE FROM push_tokens WHERE token=?', (token,))
        return code, reason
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
    """Nömrənin bu token-lərlə qoşulmuş telefon ünvanları."""
    found = agi.cmd('GET FULL VARIABLE "${PJSIP_DIAL_CONTACTS(%s)}"' % ext).split('&')
    return {x for x in found if any('pn-prid=' + t in x for t in tokens)}


def main(ext):
    agi = Agi()
    with closing(db()) as c:
        ready = providers()
        phones = [p for p in c.execute('SELECT * FROM push_tokens WHERE ext=?', (ext,)).fetchall() if p['provider'] in ready]
        if not phones:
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
