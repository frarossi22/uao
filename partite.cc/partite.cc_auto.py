import asyncio
import hashlib
import json
import os
import re
import socket
import sys
import time
import traceback
from datetime import datetime
from urllib.parse import urljoin, urlparse
from playwright.async_api import async_playwright
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ═══════════════════════════════════════════════════════════════
#  CONFIGURAZIONE
# ═══════════════════════════════════════════════════════════════
EMAIL        = 'erciciola@yahoo.it'
PASSWORD     = 'franchino'

OUTPUT_FILE         = 'partite.cc_italy.m3u'
FALLBACK_LINKS_FILE = 'partite_link.txt'

DRIVE_FILE_ID = '1H1dE3rnPqyVAVxgpm9qJ7mESqGXkYriC'
TOKEN_FILE    = 'token.json'

# Rate limit su get-stream-token: 30 req/60s -> parametri conservativi
PARALLEL     = 4
WAIT_SEC     = 10
HARD_TIMEOUT = 20
DELAY_SEC    = 0.4
PAGE_TIMEOUT = 15000
HEADLESS     = True
EXP_MARGIN_S = 15

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
      'AppleWebKit/537.36 (KHTML, like Gecko) '
      'Chrome/120.0.0.0 Safari/537.36')

HOST = 'www.partite.cc'
BASE = f'https://{HOST}'

ITALY_PATTERN = re.compile(
    r'(?:^|[^a-z0-9])(ita|italia|sky|dazn|serie[-_ ]?[ab]|coppa[-_ ]italia|supercoppa)(?:$|[^a-z0-9])',
    re.IGNORECASE,
)
STREAM_PATH_PATTERN = re.compile(
    r'/(tv-calcio-live|campionato-calcio-diretta|streaming-calcio-partita-in-diretta-hd|channels?)/',
    re.IGNORECASE,
)
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
#  RISOLUZIONE IPv4
# ═══════════════════════════════════════════════════════════════
DNS_BLACKLIST = {
    '1.1.1.1', '1.0.0.1', '8.8.8.8', '8.8.4.4',
    '9.9.9.9', '208.67.222.222', '208.67.220.220',
    '127.0.0.1', '0.0.0.0',
}


def is_valid_site_ip(ip):
    if ip in DNS_BLACKLIST:
        return False
    if ip.startswith('127.') or ip.startswith('0.'):
        return False
    if ip.startswith('10.') or ip.startswith('192.168.'):
        return False
    if ip.startswith('172.'):
        try:
            if 16 <= int(ip.split('.')[1]) <= 31:
                return False
        except Exception:
            pass
    return True


def resolve_ipv4(host):
    ips = []
    try:
        import subprocess
        for dns in ('1.1.1.1', '8.8.8.8'):
            try:
                out = subprocess.check_output(
                    ['nslookup', '-type=A', host, dns],
                    stderr=subprocess.DEVNULL, timeout=4,
                ).decode('utf-8', errors='ignore')
                for m in re.finditer(r'Addresses?:\s+((?:\d{1,3}\.){3}\d{1,3})', out):
                    ip = m.group(1)
                    if is_valid_site_ip(ip) and ip not in ips:
                        ips.append(ip)
                for m in re.finditer(r'^Address:\s+((?:\d{1,3}\.){3}\d{1,3})', out, re.M):
                    ip = m.group(1)
                    if is_valid_site_ip(ip) and ip not in ips:
                        ips.append(ip)
                if ips:
                    break
            except Exception:
                continue
    except Exception:
        pass

    if not ips:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            for _, _, _, _, addr in infos:
                if is_valid_site_ip(addr[0]) and addr[0] not in ips:
                    ips.append(addr[0])
        except Exception:
            pass
    return ips


RESOLVED_IPS = resolve_ipv4(HOST)


# ═══════════════════════════════════════════════════════════════
#  TOKEN & REGIONE
# ═══════════════════════════════════════════════════════════════
def fix_url_region(url):
    m = re.search(r'[?&]ark_r=([^&]+)', url)
    if not m:
        return url
    region = m.group(1).strip()
    if not region:
        return url
    return re.sub(
        r'^https?://[^.]+\.streamhostingcdn\.top',
        f'https://{region}.streamhostingcdn.top',
        url,
    )


def get_url_exp(url):
    m = re.search(r'[?&]exp=(\d+)', url or '')
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def is_url_expired(url, margin_sec=EXP_MARGIN_S):
    exp = get_url_exp(url)
    if exp is None:
        return False
    return exp <= (int(time.time()) + margin_sec)


def has_valid_token_param(url):
    m = re.search(r'[?&]token=([^&]+)', url or '')
    if not m:
        return False
    tok = m.group(1).strip()
    return bool(tok and tok.lower() not in ('null', 'none', 'undefined', 'expired'))


def _extract_token_from_payload(payload):
    """Estrae token/exp/url da una risposta JSON/testo di get-stream-token se presente."""
    token = None
    exp = None
    m3u8_url = None

    if isinstance(payload, dict):
        for k in ('token', 'stream_token', 'streamToken', 'access_token', 'jwt'):
            v = payload.get(k)
            if isinstance(v, str) and v.strip():
                token = v.strip()
                break
        for k in ('exp', 'expires_at', 'expiresAt', 'expiry'):
            v = payload.get(k)
            if isinstance(v, (int, float)) and v > 0:
                exp = int(v)
                break
            if isinstance(v, str) and v.isdigit():
                exp = int(v)
                break
        for k in ('url', 'm3u8', 'm3u8_url', 'stream_url', 'playlist_url'):
            v = payload.get(k)
            if isinstance(v, str) and '.m3u8' in v.lower():
                m3u8_url = v.strip()
                break
        if isinstance(payload.get('data'), dict):
            sub_tok, sub_exp, sub_url = _extract_token_from_payload(payload['data'])
            token = token or sub_tok
            exp = exp or sub_exp
            m3u8_url = m3u8_url or sub_url
    elif isinstance(payload, str):
        m = re.search(r'https?://[^\s"\'<>]+\.m3u8[^\s"\'<>]*', payload, re.I)
        if m:
            m3u8_url = m.group(0)

    return token, exp, m3u8_url


def _inject_token_into_m3u8(m3u8_url, token, exp=None):
    if not m3u8_url or not token:
        return m3u8_url
    out = m3u8_url
    if re.search(r'([?&])token=[^&]*', out):
        out = re.sub(r'([?&])token=[^&]*', rf'\g<1>token={token}', out)
    else:
        sep = '&' if '?' in out else '?'
        out = f'{out}{sep}token={token}'

    if exp:
        if re.search(r'([?&])exp=[^&]*', out):
            out = re.sub(r'([?&])exp=[^&]*', rf'\g<1>exp={exp}', out)
        else:
            sep = '&' if '?' in out else '?'
            out = f'{out}{sep}exp={exp}'
    return out


# ═══════════════════════════════════════════════════════════════
#  SCRAPER
# ═══════════════════════════════════════════════════════════════
async def do_login(context):
    page = await context.new_page()
    try:
        resp = await page.goto(f'{BASE}/login', wait_until='domcontentloaded', timeout=25000)
        if not resp or resp.status >= 400:
            return False
        await page.wait_for_timeout(1200)

        for sel in ['input[name="username"]', 'input[name="email"]', 'input[type="email"]', 'input[type="text"]']:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    await loc.first.fill(EMAIL, timeout=3000)
                    break
            except Exception:
                continue

        for sel in ['input[name="password"]', 'input[type="password"]']:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    await loc.first.fill(PASSWORD, timeout=3000)
                    break
            except Exception:
                continue

        clicked = False
        for sel in ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Accedi")', 'button:has-text("Login")']:
            try:
                loc = page.locator(sel)
                if await loc.count() > 0:
                    await loc.first.click(timeout=3000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            await page.keyboard.press('Enter')

        await page.wait_for_timeout(2200)
        cookies = await context.cookies()
        names = [c['name'].lower() for c in cookies]
        return any(('session' in n or 'auth' in n or 'token' in n or 'user' in n) and n != 'ark_vid' for n in names)
    except Exception:
        return False
    finally:
        await page.close()


def _normalize_internal_url(href):
    if not href:
        return None
    full = urljoin(f'{BASE}/', href.strip())
    parsed = urlparse(full)
    if parsed.scheme not in ('http', 'https'):
        return None
    if parsed.netloc.lower() not in (HOST, HOST.removeprefix('www.')):
        return None
    clean = f'https://{HOST}{parsed.path}'
    if parsed.query:
        clean += f'?{parsed.query}'
    return clean


def _slug_to_name(url):
    path = urlparse(url).path.strip('/')
    last = path.split('/')[-1] if path else 'Canale'
    return re.sub(r'[-_]+', ' ', last).strip().title()


async def get_channels(context):
    discovered = {}

    def add_item(raw_url, raw_name=None):
        norm = _normalize_internal_url(raw_url)
        if not norm:
            return
        if not STREAM_PATH_PATTERN.search(urlparse(norm).path) and not ITALY_PATTERN.search(norm):
            return
        name = (raw_name or '').strip()
        if not name or len(name) < 2:
            name = _slug_to_name(norm)
        if norm not in discovered:
            discovered[norm] = {'url': norm, 'name': name}

    page = await context.new_page()
    try:
        for target in (f'{BASE}/channels', f'{BASE}/'):
            try:
                await page.goto(target, wait_until='domcontentloaded', timeout=25000)
                await page.wait_for_timeout(1500)
                items = await page.evaluate('''() => {
                    const out = [];
                    document.querySelectorAll('.chp-card').forEach(c => {
                        const a = c.querySelector('.chp-b, a[href]');
                        const n = c.querySelector('.chp-n');
                        if (a && a.href) {
                            out.push({
                                url: a.href,
                                name: n ? n.textContent.trim() : (a.textContent || '').trim()
                            });
                        }
                    });
                    document.querySelectorAll('a[href]').forEach(a => {
                        out.push({
                            url: a.href,
                            name: (a.getAttribute('title') || a.textContent || '').trim()
                        });
                    });
                    return out;
                }''')
                for item in items:
                    add_item(item.get('url'), item.get('name'))
            except Exception:
                continue
    finally:
        await page.close()

    if os.path.exists(FALLBACK_LINKS_FILE):
        try:
            with open(FALLBACK_LINKS_FILE, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f:
                    line = line.strip()
                    if line:
                        add_item(line)
        except Exception:
            pass

    return list(discovered.values())


async def extract_one(context, ch, results, lock, progress):
    name = ch['name']
    url  = ch['url']

    page = await context.new_page()

    captured_valid = []
    captured_any   = []
    token_info     = {'token': None, 'exp': None, 'm3u8_url': None}
    pending_tasks  = set()

    def register_m3u8(u):
        if not u or '.m3u8' not in u.lower():
            return
        if u not in captured_any:
            captured_any.append(u)
        if has_valid_token_param(u) and not is_url_expired(u) and u not in captured_valid:
            captured_valid.append(u)

    def on_request(req):
        try:
            register_m3u8(req.url)
        except Exception:
            pass

    async def handle_response(resp):
        try:
            u = resp.url or ''
            if '.m3u8' in u.lower() and resp.status in (200, 206):
                register_m3u8(u)
            if 'get-stream-token' in u.lower() and resp.status == 200:
                txt = await resp.text()
                try:
                    parsed = json.loads(txt)
                except Exception:
                    parsed = txt
                tok, exp, m_url = _extract_token_from_payload(parsed)
                if tok:
                    token_info['token'] = tok
                if exp:
                    token_info['exp'] = exp
                if m_url:
                    token_info['m3u8_url'] = m_url
                if token_info['token'] and token_info['m3u8_url']:
                    merged = _inject_token_into_m3u8(
                        token_info['m3u8_url'], token_info['token'], token_info['exp']
                    )
                    register_m3u8(merged)
        except Exception:
            pass

    def on_response(resp):
        task = asyncio.create_task(handle_response(resp))
        pending_tasks.add(task)
        task.add_done_callback(pending_tasks.discard)

    page.on('request', on_request)
    page.on('response', on_response)

    try:
        await page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)

        waited_ms = 0
        while waited_ms < WAIT_SEC * 1000:
            if captured_valid:
                break
            if token_info['token'] and captured_any:
                for cand in captured_any:
                    merged = _inject_token_into_m3u8(cand, token_info['token'], token_info['exp'])
                    register_m3u8(merged)
                if captured_valid:
                    break
            await page.wait_for_timeout(250)
            waited_ms += 250

        if pending_tasks:
            await asyncio.gather(*list(pending_tasks), return_exceptions=True)

        chosen = captured_valid[0] if captured_valid else None

        if chosen:
            fixed = fix_url_region(chosen)
            exp_val = get_url_exp(fixed)
            exp_txt = f"exp={exp_val}" if exp_val else "no-exp"
            async with lock:
                results.append((name, fixed))
                progress['ok'] += 1
                n = progress['ok'] + progress['ko']
            print(f"  OK  [{n:02d}/{progress['total']}] {name} ({exp_txt})")
        else:
            async with lock:
                progress['ko'] += 1
                n = progress['ok'] + progress['ko']
            reason = "token scaduto/mancante" if captured_any else "nessun .m3u8 rilevato"
            print(f"  XX  [{n:02d}/{progress['total']}] {name} ({reason})")

    except Exception as e:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        print(f"  !!  [{n:02d}/{progress['total']}] {name} ({type(e).__name__})")
    finally:
        for t in list(pending_tasks):
            t.cancel()
        try:
            await page.close()
        except Exception:
            pass


async def extract_with_timeout(context, ch, results, lock, progress):
    try:
        await asyncio.wait_for(
            extract_one(context, ch, results, lock, progress),
            timeout=HARD_TIMEOUT,
        )
    except asyncio.TimeoutError:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        print(f"  T!  [{n:02d}/{progress['total']}] {ch['name']} (timeout)")


async def run_scraper():
    results  = []
    lock     = asyncio.Lock()
    progress = {'ok': 0, 'ko': 0, 'total': 0}

    async with async_playwright() as p:
        launch_args = [
            '--disable-ipv6',
            '--disable-features=UseDnsHttpsSvcb',
        ]
        if RESOLVED_IPS:
            host_rules = ','.join(f'MAP {HOST} {ip}' for ip in RESOLVED_IPS)
            launch_args.append(f'--host-resolver-rules={host_rules}')

        browser = await p.chromium.launch(headless=HEADLESS, args=launch_args)
        context = await browser.new_context(
            user_agent=UA,
            viewport={'width': 1280, 'height': 720},
            ignore_https_errors=True,
        )

        ok = await do_login(context)
        print(f"{'Login OK' if ok else 'Login non eseguito / ospite'}")

        channels_all = await get_channels(context)
        channels = [
            c for c in channels_all
            if ITALY_PATTERN.search(c['url']) or ITALY_PATTERN.search(c['name'])
        ]
        print(f"Canali italiani: {len(channels)} / {len(channels_all)} totali")

        progress['total'] = len(channels)

        if not channels:
            print("Nessun canale da elaborare.")
            await browser.close()
            return []

        sem = asyncio.Semaphore(PARALLEL)

        async def worker(ch):
            async with sem:
                await extract_with_timeout(context, ch, results, lock, progress)
                if DELAY_SEC > 0:
                    await asyncio.sleep(DELAY_SEC)

        await asyncio.gather(*[worker(ch) for ch in channels])
        await browser.close()

    return results


# ═══════════════════════════════════════════════════════════════
#  SALVATAGGIO M3U
# ═══════════════════════════════════════════════════════════════
def save_m3u(results, path):
    with open(path, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for name, url in results:
            f.write(f'#EXTINF:-1 group-title="Partitecc", {name}\n')
            f.write(f'#EXTVLCOPT:http-user-agent={UA}\n')
            f.write(f'{url}\n')


def file_hash(path):
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()


# ═══════════════════════════════════════════════════════════════
#  GOOGLE DRIVE
# ═══════════════════════════════════════════════════════════════
def get_drive_service():
    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE)
    if creds and not creds.valid and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(TOKEN_FILE, 'w', encoding='utf-8') as f:
            f.write(creds.to_json())
    if not creds or not creds.valid:
        raise RuntimeError(f"Credenziali Drive non valide o assenti in '{TOKEN_FILE}'.")
    return build('drive', 'v3', credentials=creds)


def drive_file_hash(service, file_id):
    try:
        request = service.files().get_media(fileId=file_id)
        content = request.execute()
        return hashlib.sha256(content).hexdigest()
    except Exception as e:
        print(f"  (impossibile leggere da Drive: {e})")
        return None


def upload_to_drive(service, file_id, local_path):
    media = MediaFileUpload(local_path, mimetype='audio/x-mpegurl', resumable=False)
    service.files().update(fileId=file_id, media_body=media).execute()


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════
async def main():
    print("=" * 50)
    print(f" Partite.cc scraper - ITALY - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50)

    if not RESOLVED_IPS:
        print("Attenzione: nessun IP IPv4 esplicito risolto, uso DNS predefinito del browser.")

    results = await run_scraper()

    if not results:
        print("Nessun risultato valido (tutti i token scaduti o non trovati). Stop.")
        return

    save_m3u(results, OUTPUT_FILE)
    local_hash = file_hash(OUTPUT_FILE)
    print(f"\nFile salvato: {OUTPUT_FILE} ({len(results)} canali)")
    print(f"Hash locale:  {local_hash[:16]}...")

    print("\nControllo se il file su Drive e' cambiato...")
    service = get_drive_service()
    remote_hash = drive_file_hash(service, DRIVE_FILE_ID)

    if remote_hash and remote_hash == local_hash:
        print("Contenuto IDENTICO. Nessun upload necessario.")
        return

    print("Contenuto DIVERSO (o file assente). Carico su Drive...")
    upload_to_drive(service, DRIVE_FILE_ID, OUTPUT_FILE)
    print("Upload completato!")


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print("\nERRORE FATALE:\n")
        print(traceback.format_exc())
