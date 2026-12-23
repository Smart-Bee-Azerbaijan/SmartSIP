# SmartSIP

A lightweight web admin for [Asterisk](https://www.asterisk.org/) PBX on small boxes (Raspberry Pi, mini PCs, VMs).

The goal: take a bare Debian / Raspberry Pi OS machine to a working office PBX — install, configure, monitor and troubleshoot — entirely from a browser, without hand-editing `pjsip.conf`.

> Status: **v0.1 — read-only admin panel.** It monitors and diagnoses; changing configuration is on the roadmap below and not implemented yet.
> The interface is currently in Azerbaijani.

## What works today (v0.3)

A sidebar admin panel with these pages:

- **Trunks** — every SIP trunk and whether its registration is up; **add, edit and delete trunks** (server, proxy, number, credentials, transport, registration on/off).
- **Call routing** — **inbound routes** (which extensions ring for each external number; several extensions ring together) and **outbound rules** (dial pattern → strip digits → prepend prefix → trunk), with calls recorded from the start.
- **Extensions** — state of each endpoint, the device IP and round-trip time; **create, rename, change the password of, and delete extensions** from the browser (names can be edited all at once in the table; the AI assistant uses them to transfer calls), with the settings a phone needs shown next to each one.
- **Live calls** — who is talking to whom, and for how long.
- **Call history** — search and filter the CDR by number, name, direction, result and date.
- **Recordings** — play or download call recordings in the browser.
- **AI voice assistant** (optional) — call an extension (900 by default) and talk to Google Gemini Live or an ElevenLabs agent; it can be interrupted mid-sentence. See [AI assistant](#ai-assistant).
- **Diagnostics** — one-click health check: Asterisk service, trunk registration, network path to the provider's SIP server, gateway, internet, DNS, time sync, power, temperature, disk and memory — each with a plain-language hint when something is wrong.
- **System** — device model, OS, Asterisk version, IP addresses, load, memory and disk.
- **Asterisk log** — the latest lines of the Asterisk message log, filterable by text and level.

### How management works

SmartSIP keeps extensions, trunks and routing rules in its own SQLite database (`/var/lib/smartsip/smartsip.db`) and generates Asterisk configuration from it into `/etc/asterisk/smartsip/`. Your `pjsip.conf` and `extensions.conf` only `#include` those files; global settings, transports and anything else in your dialplan (IVR, custom contexts) stay yours.

Management is off until you hand your existing configuration over, once:

```sh
sudo python3 /opt/smartsip/smartsip.py adopt --dry-run   # shows what would change, touches nothing
sudo python3 /opt/smartsip/smartsip.py adopt
```

`adopt` backs up both files, imports every numeric endpoint with its auth and AOR (options are kept verbatim), replaces those sections with an `#include`, reloads Asterisk, and then compares every parameter of every imported endpoint, auth and AOR with what Asterisk reported before. If anything differs, it restores the backup and reloads again. Extensions with an unusual layout are left where they are.

The same command then does the same for trunks and routing: each trunk (endpoint, identify, auth, AOR, registration and any extra sections with the same name) is imported only if SmartSIP can rebuild exactly the same options from its form fields; simple inbound rules (number → `Dial` an extension) and outbound rules (`Set` the number → `Dial` through a trunk) are imported, everything else in those contexts is left in place. Run `adopt` again after upgrading from 0.2 to hand over trunks and routing.

After that, each change made in the panel is written to the database, the include files are regenerated (the previous ones are kept under `/var/lib/smartsip/backups/`), Asterisk is reloaded and the result is checked; if Asterisk does not accept it, the previous files and database state are restored. Every change is recorded in an audit table.

Monitoring never writes to Asterisk: it runs fixed `asterisk -rx "… show …"` commands and reads the CDR, recording and log files.

## Requirements

- Asterisk 16 or newer, using PJSIP
- Python 3.7+ (standard library only — nothing to `pip install`)
- CSV call records enabled (`cdr_csv`, with `loguniqueid=yes` so recordings can be matched to calls)
- Recordings named `<UNIQUEID>-….wav`, e.g. `MixMonitor(${UNIQUEID}-${CALLERID(num)}-${EXTEN}.wav)`

## Install

On the Asterisk machine:

```sh
git clone https://github.com/Smart-Bee-Azerbaijan/SmartSIP.git
cd SmartSIP
sudo ./install.sh
```

The installer copies SmartSIP to `/opt/smartsip`, creates `/opt/smartsip/.env` with a random admin password (printed once at the end), and starts the `smartsip` systemd service as the `asterisk` user.

Then open `http://<server-ip>:8090` and sign in as `admin`.

## Configuration

Settings live in `/opt/smartsip/.env`; see [.env.example](.env.example). Restart after changes: `sudo systemctl restart smartsip`.

| Variable | Default | Meaning |
|---|---|---|
| `SMARTSIP_USER` | `admin` | Login name |
| `SMARTSIP_PASSWORD` | — (required) | Login password |
| `SMARTSIP_PORT` | `8090` | HTTP port |
| `SMARTSIP_ALLOW` | `127.0.0.0/8,192.168.1.0/24` | Networks allowed to connect (comma-separated CIDRs) |
| `SMARTSIP_TZ_HOURS` | `4` | Offset from UTC used to display call times (CDR is read as UTC) |
| `SMARTSIP_CDR` | `/var/log/asterisk/cdr-csv/Master.csv` | CDR file |
| `SMARTSIP_MONITOR` | `/var/spool/asterisk/monitor` | Recordings directory |
| `SMARTSIP_LOG` | `/var/log/asterisk/messages` | Asterisk log file |
| `SMARTSIP_STATE_DIR` | `/var/lib/smartsip` | SmartSIP database and config backups |
| `SMARTSIP_ASTERISK_ETC` | `/etc/asterisk` | Asterisk configuration directory |

## AI assistant

`aibridge.py` (service `smartsip-ai`) connects a call to the [Gemini Live API](https://ai.google.dev/gemini-api/docs/live) or to an [ElevenLabs agent](https://elevenlabs.io/docs/eleven-agents). Asterisk sends the audio to it over local RTP with the stock `UnicastRTP` channel, so no extra Asterisk module is needed. It listens on `127.0.0.1` only and makes one outgoing TLS connection per call; no router ports have to be opened.

On the **AI assistant** page you write *skills*: plain-text facts and rules (services, prices, opening hours, FAQ) that are added to the assistant's instructions from the next call on. During a call the assistant can also **transfer** the caller to an extension (if nobody answers within 25 seconds, the caller comes back to it), **take a message**, which then appears on the same page, and **hang up** after saying goodbye. Dialling a number that matches no extension and no rule also reaches the assistant, which says that the number is not assigned and offers help. Anything in a skill can be told to any caller, so keep secrets out. The assistant knows colleagues by the names set in the panel or, if empty, by the name their phone shows when it calls; it does not transfer to a phone that is not registered, treats a call from an extension as a colleague, can use the caller's visible number for a call back, and refuses to save a message with an incomplete number. With ElevenLabs, a caller who comes back from an unanswered transfer continues the same conversation.

**Staff directory.** The assistant takes names from the panel, or from the caller ID a phone shows. To give it the exact name and company of each person, put lines like these in a skill. They win over both, and `-` hides a name:

```
101: Jane Smith, Sales
104: -
```

If two people share a first name, the assistant asks which one is meant before it transfers.

**Recorded answers.** To cut the cost of routine questions, put ready answers in a skill:

```
@address when the caller asks where the office is
az: Ünvanımız …
ru: Наш адрес …
en: Our address is …
```

Each answer is voiced once (within a minute of saving, while no AI call is running) and then played from `/var/lib/smartsip/sounds/ai`. The model only picks the answer, so it costs about 20 output tokens, and the answer's text stays out of the instructions. The opening sentence, goodbye, transfer and "message saved" phrases are recorded the same way; override the last three with `@sagol`, `@kocurme` and `@mesaj`. Delete a file there to record it again.

Set these in `/opt/smartsip/.env`, then run `sudo ./install.sh` again (extension management must be active, see `adopt` above):

| Variable | Default | Meaning |
|---|---|---|
| `GEMINI_API_KEY` | — | Gemini API key; assistant is off if this and `ELEVENLABS_AGENT_ID` are both empty |
| `ELEVENLABS_AGENT_ID` | — | ElevenLabs agent that answers instead of Gemini, see below |
| `SMARTSIP_AI_FIRST_MESSAGE` | greet and offer help | ElevenLabs only: first sentence, spoken as written |
| `SMARTSIP_AI_EXTENSION` | — (`900` in `.env.example`) | Extension to call, 900–999 |
| `SMARTSIP_AI_MODEL` | `gemini-4-live` | Live model |
| `SMARTSIP_AI_VOICE` | `Kore` | Prebuilt voice |
| `SMARTSIP_AI_PROMPT` | generic office assistant, Azerbaijani | What the assistant is and knows |
| `SMARTSIP_AI_GREETING` | greet and offer help | Instruction sent when the call connects |
| `SMARTSIP_AI_WELCOME` | — | Welcome recording (absolute path without extension, 8 kHz mono WAV). While it plays and for 4 seconds after, the caller can dial a 3-digit extension; otherwise the assistant answers |
| `SMARTSIP_AI_MAX_CALLS` | `3` | Simultaneous calls; further callers hear a busy tone |
| `SMARTSIP_AI_RING` | `2` | Seconds of ringing the caller hears before the assistant answers; `0` answers at once |
| `SMARTSIP_AI_MAX_SECONDS` | `600` | Longest call |

**ElevenLabs instead of Gemini.** Create an agent in ElevenLabs, choose its voice and model there, and put its ID in `ELEVENLABS_AGENT_ID`. The agent needs:

- TTS output format `pcm_24000` and user input audio format `pcm_8000`;
- overrides enabled for *System prompt* and *First message* (SmartSIP sends both on every call);
- the `end_call` system tool and two client tools that wait for a response: `take_message` (`message` required, `name`, `phone`) and `transfer_call` (`extension` required);
- authentication off. The ID alone is then enough to start a paid conversation, so keep it private and set a daily call limit on the agent.

Recorded answers are not played in this mode: the agent says them itself. `SMARTSIP_AI_MODEL`, `SMARTSIP_AI_VOICE` and `SMARTSIP_AI_GREETING` are ignored.

The caller's voice is sent to Google or ElevenLabs, and the call is recorded like any other. Token usage per call is written to `journalctl -u smartsip-ai`.

## iPhone calls (VoIP push)

iOS does not let an app keep a connection open in the background, so a closed softphone is not registered and cannot ring. SmartSIP wakes it with an Apple VoIP push:

1. The app registers with its push token in the Contact URI: `sip:…;transport=ws;pn-provider=apns;pn-prid=<token>` (the RFC 8599 parameters). SmartSIP remembers which extension the token belongs to; SIP authentication is the only login needed.
2. When that extension is called, `push.py` (run by Asterisk as an AGI script) sends the push while the caller hears ringing and the extension's other devices already ring.
3. The app wakes, registers again, and the call is sent to that new contact. If it does not register within 20 seconds, this branch gives up.

The push payload is `{"uuid", "number", "name"}`: a call ID for CallKit and the caller. It passes through Apple. Tokens that Apple reports as unregistered are deleted.

Create an APNs key at developer.apple.com (*Keys*, *Apple Push Notifications service*), copy the `.p8` file to the server, and set `SMARTSIP_APNS_KEY`, `SMARTSIP_APNS_KEY_ID`, `SMARTSIP_APNS_TEAM_ID` and `SMARTSIP_APNS_TOPIC` in `/opt/smartsip/.env`. The server needs `curl` with HTTP/2 and `openssl`, and outgoing access to `api.push.apple.com:443`. Results are written to the Asterisk log as `SmartSIP push: …`.

A team can hold only two APNs keys. When both are taken, use the app's VoIP Services certificate instead: create it under *Certificates* for the app's bundle ID, convert it to PEM, and set `SMARTSIP_APNS_CERT`, `SMARTSIP_APNS_CERT_KEY` and `SMARTSIP_APNS_TOPIC`. The certificate is valid for 13 months and has to be renewed.

An extension that is registered on several devices rings on all of them, with or without push.

## Android calls (Firebase push)

An Android softphone can hold its connection in the background, but that costs battery. With Firebase configured it does not have to: away from the office network the app unregisters when it leaves the screen, and SmartSIP wakes it the same way as an iPhone.

1. The app registers with its Firebase token: `sip:…;transport=ws;pn-provider=fcm;pn-prid=<token>`.
2. SmartSIP greets each new token with a `{"type": "hello"}` data message. The app drops its background connection only after a push from this server has reached it, so a server without Firebase, or a phone without Google services, simply stays connected as before.
3. When the extension is called, `push.py` sends a high-priority `{"type": "wake", "number", "name"}` data message, waits up to 20 seconds for the app to register and adds it to the call.

Create a service-account key in the Firebase console (*Project settings*, *Service accounts*, *Generate new private key*) for the project the app is built with, copy the JSON file to the server (owner `root:asterisk`, mode `640`) and set `SMARTSIP_FCM_KEY` to its path in `/opt/smartsip/.env`. The server needs `openssl` and outgoing access to `oauth2.googleapis.com:443` and `fcm.googleapis.com:443`. Tokens that Firebase reports as unregistered are deleted.

## SMS notices

`sms.py` sends a short text message through an msm.az-compatible HTTP gateway, for notices such as "your office number had a call" or "you have a message". Nothing is sent automatically: it is a building block. Set `SMARTSIP_SMS_URL`, `SMARTSIP_SMS_USER`, `SMARTSIP_SMS_KEY` and `SMARTSIP_SMS_FROM` in `/opt/smartsip/.env`, then:

```sh
sudo python3 /opt/smartsip/sms.py 0501234567 "Ofis nömrənizə zəng gəlib"
```

**Text message on request.** Once the gateway is configured, the AI operator can text a caller who asks for it ("send me the link"): it confirms the mobile number, then sends a short message and says so. Guard rails: local mobile numbers only, at most 300 characters, links only to sites that appear in the operator's skills, and limits of 2 per call, 3 per number per day and 50 per day (`SMARTSIP_AI_SMS_PER_CALL`, `_SMS_PER_NUMBER`, `_SMS_PER_DAY`). Every message is kept in the `ai_sms` table.

**Receipt for a message.** When the operator takes a message and the callback number is a local mobile, the caller also gets a one-line text that the request was recorded (in the caller's language; the same daily limits apply). Turn it off with `SMARTSIP_AI_SMS_NOTICE=0`.

**Skills opened on demand.** A skill marked "only when needed" in the panel leaves just its first paragraph in the instructions; the operator fetches the full text during the call when the caller touches that topic. The model is billed for the whole instruction on every answer, so product descriptions are best kept this way; general rules and the staff list should stay always-on.

**Call summaries and memory.** After each AI call a two-sentence summary (what the caller wanted, how it ended) is written to `ai_calls` and shown in the panel; the conversation itself is not stored. A caller who rings again within `SMARTSIP_AI_RECALL_DAYS` (default 14) is recognised by number and the operator sees the earlier summaries. Set `SMARTSIP_AI_SUMMARY_MODEL=0` to turn summaries off.

**Callers by name.** On every operator line, a caller who says their name is addressed by first name with «bəy» or «xanım», chosen from the name, a clearly male or female voice, or the caller's own correction (the strongest). The name is kept per line and number (`ai_names`), the title in `ai_titles`, and the next call opens with a greeting by name. Set `SMARTSIP_AI_REMEMBER=0` on an outbound line, where the number may not belong to the person speaking: nothing is stored there.

**Office hours.** With `SMARTSIP_AI_HOURS="1-5 10:00-18:00"` (1 = Monday) the operator stops transferring outside callers when the office is closed: it says so, answers what it can and takes a message. Staff extensions are always transferred.

**Weekly summary.** With `SMARTSIP_REPORT_PHONE` set (and the SMS gateway configured), a one-message summary of the past week is sent on Monday morning.

**Daily report.** The overview page shows, per day, the call traffic (calls, answered, incoming, outgoing, internal, talk time) next to what the AI operator used: its calls, talk time, tokens and an estimated cost. Every AI call is kept in the `ai_calls` table with the token counts the model reported; the cost is those tokens times a price list in US dollars per million tokens, which you keep current in `.env` (`SMARTSIP_AI_PRICE_IN_TEXT`, `_IN_AUDIO`, `_OUT_TEXT`, `_OUT_AUDIO`; `SMARTSIP_AI_USD_RATE` converts to local currency). It is an estimate, not the provider's invoice.

From Python: `import sms; ok, info = sms.send(number, text)`. Local numbers are converted to international form (`SMARTSIP_SMS_COUNTRY`, default `994`). Texts are limited to 480 characters; the key is never logged.

## Security

SIP passwords are stored in SmartSIP's database (mode 600, owner `asterisk`) because Asterisk needs them in plain text in its configuration; anyone who can sign in to the panel can read them. Requests that change anything must come from the panel itself (custom header and same-origin check).

SmartSIP serves plain HTTP with Basic authentication. Keep it on a trusted LAN: restrict `SMARTSIP_ALLOW` to your office network and do not expose the port to the internet. Put it behind a TLS reverse proxy if you need remote access.

## Roadmap

| Version | Scope |
|---|---|
| 0.1 | Read-only admin panel: trunks, extensions, live calls, call history, recordings, diagnostics, system, log ✅ |
| 0.2 | **Extensions** — own database, generated config, create / edit / delete / reset passwords; every change backed up, validated and reloaded, with automatic rollback ✅ |
| 0.3 | **Trunks and call routing** — SIP trunks, inbound routes (number → one or several extensions), outbound rules ✅ |
| 0.3.x | Ring groups with strategies, IVR menus, time conditions, recording policy |
| 0.4 | **AI assistant** — talk to Gemini Live from any extension ✅; next: answer inbound calls, transfer to a person |
| 0.4.x | **Deeper diagnostics** — route and ARP trace to the provider, SIP trace, NAT check, failed-login report |
| 0.5 | **System** — network and IP settings, hostname, time zone, TLS certificates, firewall, backup and restore |
| 0.6 | **Installer** — bare OS to working PBX: installs or builds Asterisk, applies a sane default configuration, first-run wizard |
| 0.7 | **Kubernetes** — container image and Helm chart to deploy Asterisk + SmartSIP on a cluster (host networking for SIP/RTP, persistent config and recordings) |
| later | Browser softphone (WebRTC), REST API, roles, English and Russian UI |

## Built on Asterisk

SmartSIP is a management layer for [Asterisk](https://www.asterisk.org/), the open-source communications toolkit ([source on GitHub](https://github.com/asterisk/asterisk)). SmartSIP does not include or modify Asterisk; it talks to an Asterisk you install separately. Asterisk is a registered trademark of Sangoma Technologies; this project is independent and not affiliated with or endorsed by Sangoma.

## License

[MIT](LICENSE)
