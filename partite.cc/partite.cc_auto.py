import asyncio
import hashlib
import os
import re
import socket
import traceback
from datetime import datetime
from playwright.async_api import async_playwright
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ═══════════════════════════════════════════════════════════════
#  CONFIGURAZIONE
# ═══════════════════════════════════════════════════════════════
EMAIL = os.environ.get('PARTITECC_EMAIL', 'erciciola@yahoo.it')
PASSWORD = os.environ.get('PARTITECC_PASSWORD', 'franchino')

OUTPUT_FILE = 'partite.cc_italy.m3u'
DRIVE_FILE_ID = '1H1dE3rnPqyVAVxgpm9qJ7mESqGXkYriC'
TOKEN_FILE = 'token.json'

MAX_CHANNELS = 12
MAX_MATCHES = 19

PARALLEL = 6
WAIT_SEC = 15
HARD_TIMEOUT = 25
DELAY_SEC = 0.2
PAGE_TIMEOUT = 25000
HEADLESS = True

UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/120.0.0.0 Safari/537.36'
)

HOST = 'www.partite.cc'
BASE = f'https://{HOST}'
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
#  RISOLUZIONE IPv4
# ═══════════════════════════════════════════════════════════════
DNS_BLACKLIST = {
    '1.1.1.1', '1.0.0.1', '8.8.8.8', '8.8.4.4',
    '9.9.9.9', '208.67.222.222', '208.67.220.220',
    '127.0.0.1', '0.0.0.0'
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


def fix_url_region(url):
    m = re.search(r'[?&]ark_r=([^&]+)', url)
    if not m:
        return url
    region = m.group(1)
    return re.sub(
        r'^https?://[^.]+\.streamhostingcdn\.top',
        f'https://{region}.streamhostingcdn.top',
        url,
    )


# ═══════════════════════════════════════════════════════════════
#  LOGIN
# ═══════════════════════════════════════════════════════════════
async def do_login(context):
    page = await context.new_page()
    try:
        await page.goto(f'{BASE}/login', wait_until='domcontentloaded', timeout=30000)
        await page.wait_for_timeout(1200)

        for sel in ['input[name="username"]', 'input[name="email"]', 'input[type="text"]']:
            try:
                await page.fill(sel, EMAIL, timeout=3000)
                break
            except Exception:
                continue

        for sel in ['input[name="password"]', 'input[type="password"]']:
            try:
                await page.fill(sel, PASSWORD, timeout=3000)
                break
            except Exception:
                continue

        clicked = False
        for sel in ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Accedi")']:
            try:
                await page.click(sel, timeout=3000)
                clicked = True
                break
            except Exception:
                continue
        if not clicked:
            await page.keyboard.press('Enter')

        await page.wait_for_timeout(2200)
        cookies = await context.cookies()
        names = [c['name'] for c in cookies]
        return any('ark' in n or 'session' in n or 'token' in n for n in names)
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  ESTRAZIONE MATCH ITALIANI
# ═══════════════════════════════════════════════════════════════
async def _collect_italy_items(page, label, max_matches):
    try:
        await page.wait_for_load_state('networkidle', timeout=6000)
    except Exception:
        pass
    await page.wait_for_timeout(2000)

    total_sec = await page.locator('section.gl-cmp').count()
    italy_sec = await page.locator('section.gl-cmp[data-gl-country="Italy"]').count()
    print(f"  [DEBUG {label}] sezioni={total_sec} | Italy={italy_sec}", flush=True)

    items = await page.evaluate(
        '''({ maxMatches }) => {
            const out = [];
            const seen = new Set();

            document.querySelectorAll('section.gl-cmp[data-gl-country="Italy"]').forEach(sec => {
                const league = sec.getAttribute('data-gl-league') || '';
                const sport  = sec.getAttribute('data-gl-sport')  || 'Football';

                sec.querySelectorAll('a.gl-ev[href]').forEach(a => {
                    const href = a.href || '';
                    if (!href || seen.has(href)) return;
                    if (out.length >= maxMatches) return;

                    const teams = a.querySelectorAll('.gl-nm');
                    let name = '';
                    if (teams.length >= 2) {
                        name = teams[0].textContent.trim() + ' - ' + teams[1].textContent.trim();
                    } else {
                        name = (a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
                    }

                    const tEl = a.querySelector('.gl-t');
                    const timeStr = tEl ? tEl.textContent.trim() : '';
                    if (timeStr) name = `${name} (${timeStr})`;

                    if (!name) name = href.split('/').pop() || href;

                    seen.add(href);
                    out.push({
                        url: href,
                        name: name,
                        group: 'Partitecc Italia',
                        league: league,
                        sport: sport,
                    });
                });
            });

            return out;
        }''',
        {'maxMatches': max_matches},
    )

    print(f"  [DEBUG {label}] match italiani trovati: {len(items)}", flush=True)
    return items


async def get_channels(context):
    page = await context.new_page()
    try:
        await page.goto(f'{BASE}/', wait_until='domcontentloaded', timeout=30000)
        try:
            pill = page.locator('button.gl-pill[data-gl-v="Italy"]').first
            if await pill.count() > 0:
                try:
                    await pill.click(timeout=2000)
                    await page.wait_for_timeout(1200)
                    print("  [INFO] filtro 'Italia' cliccato", flush=True)
                except Exception as e:
                    print(f"  [WARN] click filtro: {e}", flush=True)
        except Exception:
            pass

        items = await _collect_italy_items(page, 'home', MAX_MATCHES)
        if items:
            return items

        print("  [INFO] nessun match in home, provo /leagues", flush=True)
        await page.goto(f'{BASE}/leagues', wait_until='domcontentloaded', timeout=30000)
        items = await _collect_italy_items(page, '/leagues', MAX_MATCHES)
        return items
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  VALIDAZIONE STREAM (CORRETTA)
# ═══════════════════════════════════════════════════════════════
def is_valid_stream_url(u):
    if not u:
        return False
    if '.m3u8' not in u and '.mpd' not in u:
        return False
    # Scarta token vuoto
    if 'token=' in u:
        m = re.search(r'token=([^&]*)', u)
        if not m or not m.group(1).strip():
            return False
    # Scarta exp=0 (stream non attivo)
    if 'exp=0' in u:
        return False
    return True


# ═══════════════════════════════════════════════════════════════
#  ESTRAZIONE STREAM (CON SELEZIONE MIGLIORATA)
# ═══════════════════════════════════════════════════════════════
async def extract_one(context, ch, results, lock, progress):
    name = ch['name']
    url = ch['url']
    group = ch.get('group', 'Partitecc')

    page = await context.new_page()
    captured = []
    response_ok = []

    def on_request(req):
        try:
            u = req.url
            if is_valid_stream_url(u) and u not in captured:
                captured.append(u)
        except Exception:
            pass

    def on_response(resp):
        try:
            u = resp.url
            if is_valid_stream_url(u) and resp.status == 200 and u not in response_ok:
                response_ok.append(u)
        except Exception:
            pass

    page.on('request', on_request)
    page.on('response', on_response)

    try:
        await page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)

        for sel in ['button.vjs-big-play-button', 'button[class*="play"]', '.jw-icon-display', 'video']:
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=1000)
                    break
            except Exception:
                continue

        waited_ms = 0
        while waited_ms < WAIT_SEC * 1000:
            if response_ok:
                break
            if captured:
                await page.wait_for_timeout(700)
                break
            await page.wait_for_timeout(250)
            waited_ms += 250

        # CORREZIONE: preferisci response_ok, altrimenti captured valido
        chosen = None
        if response_ok:
            chosen = response_ok[0]
        elif captured:
            for u in captured:
                if is_valid_stream_url(u):
                    chosen = u
                    break

        if chosen:
            fixed = fix_url_region(chosen)
            async with lock:
                results.append((name, fixed, group))
                progress['ok'] += 1
                n = progress['ok'] + progress['ko']
            print(f"  OK  [{n:02d}/{progress['total']}] {name}", flush=True)
        else:
            async with lock:
                progress['ko'] += 1
                n = progress['ok'] + progress['ko']
            print(f"  XX  [{n:02d}/{progress['total']}] {name}", flush=True)

    except Exception as e:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        print(f"  !!  [{n:02d}/{progress['total']}] {name} ({type(e).__name__})", flush=True)
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def extract_with_timeout(context, ch, results, lock, progress):
    try:
        await asyncio.wait_for(
            extract_one(context, ch, results, lock, progress),
            timeout=HARD_TIMEOUT
        )
    except asyncio.TimeoutError:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        print(f"  T!  [{n:02d}/{progress['total']}] {ch['name']} (timeout)", flush=True)


async def run_scraper(resolved_ips):
    results = []
    lock = asyncio.Lock()
    progress = {'ok': 0, 'ko': 0, 'total': 0}

    async with async_playwright() as p:
        host_rules = ','.join(f'MAP {HOST} {ip}' for ip in resolved_ips)
        launch_args = [
            '--disable-ipv6',
            '--disable-features=UseDnsHttpsSvcb',
            '--disable-blink-features=AutomationControlled',
            f'--host-resolver-rules={host_rules}',
        ]

        browser = await p.chromium.launch(headless=HEADLESS, args=launch_args)
        context = await browser.new_context(
            user_agent=UA,
            viewport={'width': 1280, 'height': 720},
            ignore_https_errors=True,
            locale='it-IT',
            timezone_id='Europe/Rome',
        )

        ok = await do_login(context)
        print(f"{'Login OK' if ok else 'Login DUBBIO'}", flush=True)

        items = await get_channels(context)
        print(f"Elementi italiani selezionati: {len(items)}", flush=True)
        progress['total'] = len(items)

        if not items:
            print("Nessun elemento da elaborare.", flush=True)
            await browser.close()
            return []

        sem = asyncio.Semaphore(PARALLEL)

        async def worker(ch):
            async with sem:
                await extract_with_timeout(context, ch, results, lock, progress)
                if DELAY_SEC > 0:
                    await asyncio.sleep(DELAY_SEC)

        await asyncio.gather(*[worker(ch) for ch in items])
        await browser.close()

    return results


# ═══════════════════════════════════════════════════════════════
#  SALVATAGGIO M3U (CON DEDUPLICAZIONE)
# ═══════════════════════════════════════════════════════════════
def save_m3u(results, path):
    seen = set()
    unique = []
    for name, url, group in results:
        # Chiave di dedup: rimuovi token e exp (cambiano ad ogni run)
        key = re.sub(r'token=[^&]*', 'token=X', url)
        key = re.sub(r'exp=\d+', 'exp=X', key)
        if key in seen:
            continue
        seen.add(key)
        unique.append((name, url, group))

    with open(path, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for name, url, group in unique:
            f.write(f'#EXTINF:-1 group-title="{group}", {name}\n')
            f.write(f'#EXTVLCOPT:http-user-agent={UA}\n')
            f.write(f'{url}\n')
    print(f"File salvato: {path} ({len(unique)} unici su {len(results)} totali)", flush=True)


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
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(TOKEN_FILE, 'w') as f:
                f.write(creds.to_json())
    return build('drive', 'v3', credentials=creds)


def drive_file_hash(service, file_id):
    try:
        request = service.files().get_media(fileId=file_id)
        content = request.execute()
        return hashlib.sha256(content).hexdigest()
    except Exception as e:
        print(f"  (impossibile leggere da Drive: {e})", flush=True)
        return None


def upload_to_drive(service, file_id, local_path):
    media = MediaFileUpload(local_path, mimetype='audio/x-mpegurl', resumable=False)
    service.files().update(fileId=file_id, media_body=media).execute()


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════
async def main():
    print("=" * 50, flush=True)
    print(f" Partite.cc scraper - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print("=" * 50, flush=True)

    resolved_ips = resolve_ipv4(HOST)
    print(f"IP risolti: {resolved_ips}", flush=True)

    if not resolved_ips:
        print("Nessun IP IPv4 valido trovato.", flush=True)
        return

    results = await run_scraper(resolved_ips)

    if not results:
        print("Nessun risultato. Stop.", flush=True)
        return

    save_m3u(results, OUTPUT_FILE)
    local_hash = file_hash(OUTPUT_FILE)
    print(f"\nFile salvato: {OUTPUT_FILE} ({len(results)} elementi)", flush=True)
    print(f"Hash locale:  {local_hash[:16]}...", flush=True)

    print("\nControllo se il file su Drive e' cambiato...", flush=True)
    service = get_drive_service()
    remote_hash = drive_file_hash(service, DRIVE_FILE_ID)

    if remote_hash and remote_hash == local_hash:
        print("Contenuto IDENTICO. Nessun upload necessario.", flush=True)
        return

    print("Contenuto DIVERSO (o file assente). Carico su Drive...", flush=True)
    upload_to_drive(service, DRIVE_FILE_ID, OUTPUT_FILE)
    print("Upload completato!", flush=True)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print("\nERRORE FATALE:\n", flush=True)
        print(traceback.format_exc(), flush=True)
