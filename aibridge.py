#!/usr/bin/env python3
"""SmartSIP AI körpüsü: Asterisk zəngini Gemini Live ilə danışdırır.

Asterisk səsi Dial(UnicastRTP/127.0.0.1:<port>/c(slin)) ilə bura göndərir: 8 kHz L16. (slin16 olmaz: Asterisk 16 gələn
RTP-də onun dinamik tipini tanımır və səsi atır.) Hər zəng ayrı RTP portundan gəlir,
ona görə zənglər göndərən ünvana görə ayrılır. Yalnız standart kitabxana istifadə olunur.
"""
import base64
import collections
import json
import math
import os
import select
import socket
import ssl
import struct
import sys
import threading
import time
from array import array
from datetime import datetime, timedelta, timezone
from operator import mul


def env(name, default=''):
    return os.environ.get('SMARTSIP_AI_' + name) or default


KEY = os.environ.get('GEMINI_API_KEY', '').strip()
MODEL = env('MODEL', 'gemini-4-live')
VOICE = env('VOICE', 'Kore')
PORT = int(env('PORT', '9092'))
MAX_CALLS = int(env('MAX_CALLS', '3'))
MAX_SECONDS = int(env('MAX_SECONDS', '600'))
PROMPT = env('PROMPT', 'Sən ofisin telefon köməkçisisən. Azərbaycan dilində, nəzakətli və qısa danış: bir cavabda bir-iki '
                       'cümlə. Bilmədiyin şeyi uydurma, bilmədiyini de. Siyahı və simvol işlətmə, çünki cavabın səslə oxunur.')
GREETING = env('GREETING', 'Zəng qoşuldu. Salam ver və necə kömək edə biləcəyini soruş.')

TZ = timezone(timedelta(hours=int(os.environ.get('SMARTSIP_TZ_HOURS') or 4)))
DAYS = ('bazar ertəsi', 'çərşənbə axşamı', 'çərşənbə', 'cümə axşamı', 'cümə', 'şənbə', 'bazar')

HOST = 'generativelanguage.googleapis.com'
PATH = '/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent'
TICK = 0.02                 # RTP paketi: 20 ms
SAMPLES = 160               # 8 kHz-də 20 ms
IDLE = 8.0                  # bu qədər paket gəlmirsə, zəng bitib
SWAP = sys.byteorder == 'little'


def instruction():
    n = datetime.now(TZ)        # model tarixi özü bilmir
    return '%s\n\nZəngin başladığı vaxt: %s, %s.' % (PROMPT, n.strftime('%d.%m.%Y %H:%M'), DAYS[n.weekday()])


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- WebSocket (RFC 6455, yalnız klient)

class WSClosed(Exception):
    pass


class WebSocket:
    """Bir axından işlədilir: SSL obyektini iki axın paylaşmır."""

    def __init__(self, host, path, headers, timeout=10):
        raw = socket.create_connection((host, 443), timeout=timeout)
        try:
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
            nonce = base64.b64encode(os.urandom(16)).decode()
            req = ['GET %s HTTP/1.1' % path, 'Host: ' + host, 'Upgrade: websocket', 'Connection: Upgrade',
                   'Sec-WebSocket-Key: ' + nonce, 'Sec-WebSocket-Version: 13'] + ['%s: %s' % h for h in headers]
            self.s.sendall(('\r\n'.join(req) + '\r\n\r\n').encode())
            self.buf = bytearray()
            while b'\r\n\r\n' not in self.buf:
                d = self.s.recv(4096)
                if not d or len(self.buf) > 65536:
                    raise WSClosed('əl sıxma alınmadı')
                self.buf += d
            head, _, rest = bytes(self.buf).partition(b'\r\n\r\n')
            status = head.split(b'\r\n', 1)[0].decode('latin-1')
            if ' 101' not in status:
                raise WSClosed(status)
            self.buf = bytearray(rest)
            self.parts = bytearray()
            self.s.setblocking(False)
        except BaseException:
            raw.close()
            raise

    def fileno(self):
        return self.s.fileno()

    def _frame(self, op, data):
        n, mask = len(data), os.urandom(4)
        if n < 126:
            h = struct.pack('!BB', 0x80 | op, 0x80 | n)
        elif n < 65536:
            h = struct.pack('!BBH', 0x80 | op, 0x80 | 126, n)
        else:
            h = struct.pack('!BBQ', 0x80 | op, 0x80 | 127, n)
        if n:
            key = (mask * (n // 4 + 1))[:n]
            data = (int.from_bytes(data, 'big') ^ int.from_bytes(key, 'big')).to_bytes(n, 'big')
        out, end = memoryview(h + mask + data), time.monotonic() + 5
        while out:
            try:
                out = out[self.s.send(out):]
            except (ssl.SSLWantWriteError, ssl.SSLWantReadError) as e:
                if time.monotonic() > end:
                    raise WSClosed('göndərmə vaxtı bitdi')
                want_write = isinstance(e, ssl.SSLWantWriteError)
                select.select([] if want_write else [self.s], [self.s] if want_write else [], [], 0.2)

    def send(self, obj):
        self._frame(1, json.dumps(obj).encode())

    def _fill(self):
        while True:
            try:
                d = self.s.recv(65536)
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return
            if not d:
                raise WSClosed('bağlantı kəsildi')
            self.buf += d

    def poll(self):
        """Gəlmiş bütün mesajları qaytarır, gözləmir."""
        closed, out = None, []
        try:
            self._fill()
        except (OSError, WSClosed) as e:
            closed = WSClosed(str(e))
        while len(self.buf) >= 2:
            b, n, i = self.buf[0], self.buf[1] & 127, 2
            if n == 126:
                if len(self.buf) < 4:
                    break
                n, i = struct.unpack_from('!H', self.buf, 2)[0], 4
            elif n == 127:
                if len(self.buf) < 10:
                    break
                n, i = struct.unpack_from('!Q', self.buf, 2)[0], 10
            if n > 16 << 20:
                raise WSClosed('çox böyük mesaj')
            if len(self.buf) < i + n:
                break
            data, op = bytes(self.buf[i:i + n]), b & 15
            del self.buf[:i + n]
            if op == 9:
                self._frame(10, data)
            elif op == 8:
                code = struct.unpack('!H', data[:2])[0] if n >= 2 else 0
                closed = WSClosed('%d %s' % (code, data[2:].decode('utf-8', 'replace')[:200]))
                break
            elif op in (0, 1, 2):
                self.parts += data
                if b & 0x80:
                    out.append(json.loads(self.parts.decode('utf-8')))
                    self.parts = bytearray()
        if closed and not out:
            raise closed
        return out

    def close(self):
        try:
            self._frame(8, struct.pack('!H', 1000))
        except (OSError, WSClosed):
            pass
        try:
            self.s.close()
        except OSError:
            pass


# ---------------------------------------------------------------- Səs

def lowpass(taps=21, cut=3600 / 24000):
    """Hemminq pəncərəli süzgəc: 4 kHz-dən yuxarı səslər 8 kHz-də küyə çevrilməsin."""
    m = (taps - 1) / 2
    h = [(2 * cut if i == m else math.sin(2 * math.pi * cut * (i - m)) / (math.pi * (i - m))) *
         (0.54 - 0.46 * math.cos(2 * math.pi * i / (taps - 1))) for i in range(taps)]
    return [x / sum(h) for x in h]


FIR = lowpass()


class Down24to8:
    """24 kHz → 8 kHz. Parçalar arasında qalığı saxlayır."""

    def __init__(self):
        self.odd, self.x = b'', array('h', [0] * (len(FIR) - 1))

    def feed(self, data):
        data = self.odd + data
        cut = len(data) // 2 * 2
        self.odd = data[cut:]
        a = array('h')
        a.frombytes(data[:cut])
        if not SWAP:
            a.byteswap()
        x, n = self.x + a, len(FIR)
        count = max(0, (len(x) - n) // 3 + 1)
        out = array('h', [max(-32768, min(32767, int(sum(map(mul, FIR, x[i:i + n]))))) for i in range(0, count * 3, 3)])
        self.x = x[count * 3:]
        if SWAP:
            out.byteswap()      # RTP-də L16 böyük-endian olur
        return out.tobytes()


def busy_tone():
    a = array('h', [int(6000 * math.sin(2 * math.pi * 425 * i / 8000)) for i in range(2800)] + [0] * 2800)
    if SWAP:
        a.byteswap()
    return a.tobytes()


BUSY = busy_tone()
SILENCE = bytes(SAMPLES * 2)


def parse_rtp(p):
    """(pt, ssrc, səs) və ya None."""
    if len(p) < 12 or p[0] >> 6 != 2:
        return None
    i, end = 12 + 4 * (p[0] & 15), len(p)
    if p[0] & 0x10:
        if len(p) < i + 4:
            return None
        i += 4 + 4 * struct.unpack_from('!H', p, i + 2)[0]
    if p[0] & 0x20:
        end -= p[-1]
    if i >= end or (p[1] & 127) in range(72, 77):       # boş paket və ya RTCP
        return None
    return p[1] & 127, p[8:12], p[i:i + (end - i) // 2 * 2]


# ---------------------------------------------------------------- Zəng

class Call(threading.Thread):
    def __init__(self, sock, addr, pt, ssrc, refuse=False):
        super().__init__(daemon=True)
        self.sock, self.addr, self.pt, self.ssrc, self.refuse = sock, addr, pt, ssrc, refuse
        self.mic = collections.deque(maxlen=150)        # ən çox 3 s: qoşulma vaxtı itən söz olmasın
        self.last = self.start_at = time.monotonic()
        self.out = bytearray()
        self.down = Down24to8()
        self.seq, self.ts = struct.unpack('!HI', os.urandom(6))
        self.my_ssrc = os.urandom(4)
        self.ws = self.handle = None
        self.ready = self.greeted = self.moving = self.answered = False
        self.tokens = collections.Counter()

    # Asterisk tərəfi
    def rtp_out(self):
        if self.out:
            chunk = bytes(self.out[:SAMPLES * 2])
            del self.out[:SAMPLES * 2]
            chunk += bytes(SAMPLES * 2 - len(chunk))
        else:
            chunk = SILENCE
        self.seq, self.ts = (self.seq + 1) & 0xffff, (self.ts + SAMPLES) & 0xffffffff
        try:
            self.sock.sendto(struct.pack('!BBHI', 0x80, self.pt, self.seq, self.ts) + self.my_ssrc + chunk, self.addr)
        except OSError:
            pass

    # Gemini tərəfi
    def connect(self):
        self.ready = self.moving = False
        self.ws = WebSocket(HOST, PATH, [('x-goog-api-key', KEY)])
        self.ws.send({'setup': {
            'model': 'models/' + MODEL,
            'generationConfig': {'responseModalities': ['AUDIO'], 'speechConfig': {
                'voiceConfig': {'prebuiltVoiceConfig': {'voiceName': VOICE}}}},
            'systemInstruction': {'parts': [{'text': instruction()}]},
            'realtimeInputConfig': {'automaticActivityDetection': {
                'startOfSpeechSensitivity': 'START_SENSITIVITY_LOW', 'silenceDurationMs': 500}},
            'contextWindowCompression': {'slidingWindow': {}},
            'sessionResumption': {'handle': self.handle} if self.handle else {},
        }})

    def send_mic(self):
        if not self.ready or len(self.mic) < 2:
            return
        a = array('h')
        a.frombytes(b''.join(self.mic.popleft() for _ in range(len(self.mic))))
        if SWAP:
            a.byteswap()
        self.ws.send({'realtimeInput': {'audio': {'data': base64.b64encode(a.tobytes()).decode(),
                                                  'mimeType': 'audio/pcm;rate=8000'}}})

    def on_message(self, m):
        if 'setupComplete' in m:
            self.ready = True
            if not self.greeted:
                self.greeted = True
                self.ws.send({'realtimeInput': {'text': GREETING}})
        c = m.get('serverContent') or {}
        if c.get('interrupted'):                        # zəng edən sözünü kəsdi: növbədəki səsi at
            self.out.clear()
        for p in (c.get('modelTurn') or {}).get('parts') or []:
            d = p.get('inlineData')
            if d and d.get('mimeType', '').startswith('audio/pcm'):
                if not self.answered:
                    self.answered = True
                    log('zəng %d: ilk səs %.1f s' % (self.addr[1], time.monotonic() - self.start_at))
                self.out += self.down.feed(base64.b64decode(d['data']))
        h = m.get('sessionResumptionUpdate') or {}
        if h.get('resumable') and h.get('newHandle'):
            self.handle = h['newHandle']
        if 'goAway' in m:
            self.moving = True
        u = m.get('usageMetadata') or {}
        for k in ('promptTokenCount', 'responseTokenCount'):
            self.tokens[k] += u.get(k) or 0

    def alive(self):
        return time.monotonic() - self.last < IDLE

    def talk(self):
        fails, tick = 0, time.monotonic()
        while self.alive():
            if time.monotonic() - self.start_at > MAX_SECONDS:
                return 'vaxt limiti'
            try:
                if self.ws is None:
                    self.connect()
                    began = tick = time.monotonic()
                wait = tick - time.monotonic()
                if wait > 0:
                    select.select([self.ws], [], [], wait)
                for m in self.ws.poll():
                    self.on_message(m)
                if not self.ready and time.monotonic() - began > 10:
                    raise WSClosed('setup cavabı gəlmədi')
                if self.ready and time.monotonic() - began > 30:
                    fails = 0
                self.send_mic()
                if self.moving and self.handle and not self.out:
                    self.ws.close()
                    self.ws = None
                    continue
            except (OSError, WSClosed, ValueError) as e:
                fails += 1
                log('zəng %d: Gemini bağlantısı: %s' % (self.addr[1], e))
                if self.ws:
                    self.ws.close()
                self.ws = None
                if fails >= 3:
                    return 'Gemini xətası'
                time.sleep(0.3 * fails)
                tick = time.monotonic()
                continue
            now = time.monotonic()
            if now - tick > 0.5:                        # uzun fasilədən sonra paketləri yığın göndərmə
                tick = now
            while tick <= now:
                self.rtp_out()
                tick += TICK
        return 'dəstək asıldı'

    def run(self):
        log('zəng %d: başladı%s' % (self.addr[1], ' (limit dolub)' if self.refuse else ''))
        why = 'limit dolub'
        try:
            if not self.refuse:
                why = self.talk()
        except Exception as e:
            why = 'daxili xəta: %r' % e
        finally:
            if self.ws:
                self.ws.close()
        log('zəng %d: bitdi (%s), %d s, token giriş/çıxış %d/%d' % (
            self.addr[1], why, time.monotonic() - self.start_at,
            self.tokens['promptTokenCount'], self.tokens['responseTokenCount']))
        self.out.clear()
        while self.alive():                             # xətt hələ açıqdır: məşğul tonu
            if not self.out:
                self.out += BUSY
            self.rtp_out()
            time.sleep(TICK)


def main():
    if not KEY:
        sys.exit('GEMINI_API_KEY təyin olunmayıb (/opt/smartsip/.env).')
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(('127.0.0.1', PORT))
    log('SmartSIP AI körpüsü: 127.0.0.1:%d, model %s, səs %s, eyni anda %d zəng' % (PORT, MODEL, VOICE, MAX_CALLS))
    calls = {}
    while True:
        try:
            data, addr = sock.recvfrom(4096)
        except ConnectionError:                         # qarşı port bağlanıb (ICMP)
            continue
        p = parse_rtp(data)
        if not p:
            continue
        pt, ssrc, audio = p
        call, now = calls.get(addr), time.monotonic()
        # Eyni port yeni zəngə verilibsə, köhnəsi susub və SSRC dəyişib.
        if call is None or not call.is_alive() or (ssrc != call.ssrc and now - call.last > 1):
            if call:
                call.last = 0
            calls = {a: c for a, c in calls.items() if c.is_alive() and c.last}
            busy = sum(1 for c in calls.values() if not c.refuse)
            call = calls[addr] = Call(sock, addr, pt, ssrc, refuse=busy >= MAX_CALLS)
            call.start()
        call.last, call.ssrc = now, ssrc
        call.mic.append(audio)


if __name__ == '__main__':
    main()
