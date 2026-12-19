#!/usr/bin/env python3
"""SmartSIP SMS — SMS şlüzü ilə qısa bildiriş göndərir («ofis nömrənizə zəng gəlib», «sizə mesaj var» və s.).

Şlüz: msm.az-ın HTTP API-si (GET <URL>/sendsms?user=&password=&gsm=&from=&text=, cavab «errno=100&message_id=…»).
Heç nə özü-özünə göndərilmir: bu fayl yalnız imkandır. Koddan `import sms; sms.send('0501234567', 'mətn')`,
əmr sətrindən `sms.py 0501234567 "mətn"`. Asılılıq yoxdur. Ayarlar: .env.example (SMARTSIP_SMS_*).
"""
import os, re, sys, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MAX = 480           # ən uzun mətn: 3 hissəli kiril / Azərbaycan hərfli SMS-dən çox olmasın


def load_env():
    """Əmr sətrindən və ya AGI-dən çağırılanda systemd ayarları vermir: .env özümüz oxunur."""
    try:
        with open(os.path.join(HERE, '.env'), encoding='utf-8') as f:
            for line in f:
                k, eq, v = line.strip().partition('=')
                if eq and not k.startswith('#'):
                    os.environ.setdefault(k.strip(), v.strip().strip('"\''))
    except OSError:
        pass


def conf(name, default=''):
    return (os.environ.get('SMARTSIP_SMS_' + name) or default).strip()


def ready():
    return bool(conf('URL') and conf('USER') and conf('KEY') and conf('FROM'))


def msisdn(number):
    """050 123 45 67, +994 50…, 0099450… → 994501234567. Tanınmayan nömrə üçün boş sətir."""
    d = re.sub(r'\D', '', number or '')
    if d.startswith('00'):
        d = d[2:]
    if len(d) == 10 and d.startswith('0'):
        d = conf('COUNTRY', '994') + d[1:]
    elif len(d) == 9:
        d = conf('COUNTRY', '994') + d
    return d if 11 <= len(d) <= 15 else ''


def send(number, text):
    """(True, mesajın nömrəsi) və ya (False, səbəb). Açar heç yerə yazılmır, xəta mətnində də yoxdur."""
    to, text = msisdn(number), ' '.join((text or '').split())
    if not ready():
        return False, 'SMS ayarları verilməyib (SMARTSIP_SMS_URL, _USER, _KEY, _FROM)'
    if not to:
        return False, 'nömrə tanınmadı'
    if not text or len(text) > MAX:
        return False, 'mətn boşdur və ya %d işarədən uzundur' % MAX
    q = urllib.parse.urlencode({'user': conf('USER'), 'password': conf('KEY'), 'gsm': to, 'from': conf('FROM'), 'text': text},
                               quote_via=urllib.parse.quote)
    try:
        with urllib.request.urlopen(conf('URL').rstrip('/') + '/sendsms?' + q, timeout=15) as r:
            body = r.read(2000).decode('cp1252', 'replace')
    except urllib.error.HTTPError as e:
        return False, 'şlüz HTTP %d qaytardı' % e.code
    except OSError as e:
        return False, 'şlüzə qoşulmaq olmadı: %s' % type(e).__name__
    a = urllib.parse.parse_qs(body.strip())
    code = (a.get('errno') or [''])[0]
    if code == '100':
        return True, (a.get('message_id') or [''])[0]
    return False, 'şlüz qəbul etmədi (errno=%s)' % (code or '?')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('İstifadə: sms.py NÖMRƏ "MƏTN"')
    load_env()
    ok, info = send(sys.argv[1], sys.argv[2])
    print(('Göndərildi, nömrəsi: ' if ok else 'Göndərilmədi: ') + info)
    raise SystemExit(0 if ok else 1)
