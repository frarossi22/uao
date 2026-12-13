import asyncio
import hashlib
import os
import re
import socket
import subprocess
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

CHANNELS_URL = 'https://www.partite.cc/channels'

ONLY_ITALIA = True
MAX_ITEMS = None

PARALLEL = 4
WAIT_SEC = 8
HARD_TIMEOUT = 15
DELAY_SEC = 0.1
PAGE_TIMEOUT = 12000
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

    if not ips:
        try:
            infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
            for _, _, _, _, addr in infos:
                if is_valid_site_ip(addr[0]) and addr[0] not in ips:
                    ips.append(addr[0])
        except Exception:
            pass
    return ips


# ═══════════════════════════════════════════════════════════════
#  FIX REGIONE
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


# ═══════════════════════════════════════════════════════════════
#  SCRAPER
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
        for sel in ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Accedi")', 'button:has-text("Login")']:
            try:
                await page.click(sel, timeout=3000)
                clicked = True
                break
            except Exception:
                continue
        if not clicked:
            await page.keyboard.press('Enter')

        await page.wait_for_timeout(2500)
        cookies = await context.cookies()
        names = [c['name'] for c in cookies]
        print(f"  [DEBUG login] post_url={page.url} | cookies={names}", flush=True)
        return any('ark' in n or 'session' in n or 'token' in n for n in names)
    finally:
        await page.close()


async def _collect_items_from_page(page, label, max_items):
    try:
        await page.wait_for_load_state('networkidle', timeout=5000)
    except Exception:
        pass
    await page.wait_for_timeout(1500)

    total_links = await page.locator('a[href]').count()
    print(f"  [DEBUG {label}] url={page.url} | a={total_links}", flush=True)

    return await page.evaluate(
        '''({ maxItems, baseHost, onlyItalia }) => {
            const seen = new Set();
            const items = [];

            const italiaRe = /(ita|italia|\(ita\)|serie\\s*[abc]|sky\\s*(sport|calcio|go|uno|arena)|dazn|rai\\s*(1|2|3|sport)|mediaset|canale\\s*5|italia\\s*1|sportitalia|now\\s*tv|lba)/i;

            const isFutureOrScheduled = (text) => {
                const t = (text || '').trim();
                if (/\\b(lun|mar|mer|gio|ven|sab|dom)\\s+\\d{1,2}\\.\\d{1,2}\\b/i.test(t)) return true;
                if (/\\b(upcoming|future|soon|scheduled|prossima)\\b/i.test(t)) return true;
                return false;
            };

            const cleanName = (el, href) => {
                const raw = (
                    el.getAttribute('title') ||
                    el.getAttribute('aria-label') ||
                    el.innerText ||
                    el.textContent ||
                    ''
                ).replace(/\\s+/g, ' ').trim();
                if (raw && raw.length >= 2 && raw.length < 160) return raw;
                try {
                    const pathname = new URL(href).pathname;
                    const slug = pathname.split('/').filter(Boolean).pop() || href;
                    return slug.replace(/[-_]+/g, ' ').replace(/\\b\\w/g, c => c.toUpperCase());
                } catch {
                    return href;
                }
            };

            const isSkippable = (href, name, fullText) => {
                if (!href) return true;
                if (href.startsWith('javascript:') || href.startsWith('#') || href.startsWith('mailto:')) return true;
                try {
                    const u = new URL(href);
                    if (u.hostname !== baseHost && !u.hostname.endsWith('.' + baseHost)) return true;
                    const p = u.pathname.toLowerCase();
                    if (
                        p === '/' ||
                        p === '/channels' ||
                        /^\\/(login|register|signup|logout|account|profilo|privacy|terms|cookie|contact|contatti|faq|leghe|leagues|home|films|series)(\\/|$)/.test(p)
                    ) {
                        return true;
                    }
                } catch {
                    return true;
                }
                const lowName = (name || '').toLowerCase().trim();
                if (!lowName || ['home', 'leghe', 'canali', 'channels', 'accedi', 'registrati', 'login', 'film', 'serie tv'].includes(lowName)) {
                    return true;
                }
                if (isFutureOrScheduled(name) || isFutureOrScheduled(fullText)) {
                    return true;
                }
                if (onlyItalia && !italiaRe.test(href + ' ' + name + ' ' + fullText)) {
                    return true;
                }
                return false;
            };

            document.querySelectorAll('a[href]').forEach(a => {
                if (maxItems !== null && items.length >= maxItems) return;
                const href = a.href || '';
                if (seen.has(href)) return;

                const container = a.closest('tr, li, .card, .match, .event, .item, .row, section, div') || a.parentElement;
                const metaText = [
                    a.getAttribute('title') || '',
                    a.getAttribute('aria-label') || '',
                    a.getAttribute('data-lang') || '',
                    a.getAttribute('data-country') || '',
                    a.closest('[data-country]')?.getAttribute('data-country') || '',
                    container ? (container.innerText || container.textContent || '').slice(0, 220) : '',
                    a.textContent || ''
                ].join(' ');

                const name = cleanName(a, href);
                if (isSkippable(href, name, metaText)) return;

                seen.add(href);
                items.push({
                    url: href,
                    name,
                    group: 'Partitecc TV - Italia',
                });
            });

            return items;
        }''',
        {'maxItems': max_items, 'baseHost': HOST, 'onlyItalia': ONLY_ITALIA},
    )


async def get_channels(context):
    page = await context.new_page()
    try:
        await page.goto(CHANNELS_URL, wait_until='domcontentloaded', timeout=30000)
        items = await _collect_items_from_page(page, '/channels', MAX_ITEMS)
        if not items:
            await page.goto(f'{BASE}/', wait_until='domcontentloaded', timeout=30000)
            items = await _collect_items_from_page(page, 'home-fallback', MAX_ITEMS)
        return items
    finally:
        await page.close()


def is_valid_stream_url(u):
    if not u or '.m3u8' not in u:
        return False
    if 'token=' in u:
        m = re.search(r'token=([^&]*)', u)
        if not m or not m.group(1) or not m.group(1).strip():
            return False
    return True


async def _try_click_play_in_scope(scope):
    for sel in ['button.vjs-big-play-button', 'button[class*="play"]', '.jw-icon-display', 'video']:
        try:
            loc = scope.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=1000)
                return True
        except Exception:
            continue
    return False


async def extract_one(context, ch, results, seen_streams, lock, progress):
    name = ch['name']
    url = ch['url']
    group = 'Partitecc TV - Italia'

    page = await context.new_page()

    captured = []
    response_ok = []
    seen_urls_debug = []

    def on_request(req):
        try:
            u = req.url
            if is_valid_stream_url(u) and u not in captured:
                captured.append(u)
            if len(seen_urls_debug) < 6 and any(k in u.lower() for k in ['m3u8', 'embed', 'player', 'stream', 'ark']):
                if u not in seen_urls_debug:
                    seen_urls_debug.append(u)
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

        try:
            await page.wait_for_selector('iframe[src*="/__p/embed/player"], iframe[allowfullscreen]', timeout=4000)
        except Exception:
            pass

        clicked = await _try_click_play_in_scope(page)
        if not clicked:
            for frame in page.frames:
                if frame == page.main_frame:
                    continue
                if await _try_click_play_in_scope(frame):
                    break

        waited_ms = 0
        while waited_ms < WAIT_SEC * 1000:
            if response_ok:
                break
            if captured:
                await page.wait_for_timeout(400)
                break
            await page.wait_for_timeout(250)
            waited_ms += 250

        chosen = response_ok[0] if response_ok else (captured[0] if captured else None)

        if chosen:
            fixed = fix_url_region(chosen)
            async with lock:
                if fixed not in seen_streams:
                    seen_streams.add(fixed)
                    results.append((name, fixed, group))
                    progress['ok'] += 1
                    status_tag = 'OK '
                else:
                    progress['dup'] += 1
                    status_tag = 'DUP'
                n = progress['ok'] + progress['ko'] + progress['dup']
            print(f"  {status_tag} [{n:03d}/{progress['total']}] ({group}) {name}", flush=True)
        else:
            frames_src = [f.url for f in page.frames if f != page.main_frame]
            async with lock:
                progress['ko'] += 1
                n = progress['ok'] + progress['ko'] + progress['dup']
            print(f"  XX  [{n:03d}/{progress['total']}] {name} | frames={frames_src} | net={seen_urls_debug}", flush=True)

    except Exception as e:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko'] + progress['dup']
        print(f"  !!  [{n:03d}/{progress['total']}] {name} ({type(e).__name__})", flush=True)
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def extract_with_timeout(context, ch, results, seen_streams, lock, progress):
    try:
        await asyncio.wait_for(
            extract_one(context, ch, results, seen_streams, lock, progress),
            timeout=HARD_TIMEOUT
        )
    except asyncio.TimeoutError:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko'] + progress['dup']
        print(f"  T!  [{n:03d}/{progress['total']}] {ch['name']} (timeout)", flush=True)


async def run_scraper(resolved_ips):
    results = []
    seen_streams = set()
    lock = asyncio.Lock()
    progress = {'ok': 0, 'ko': 0, 'dup': 0, 'total': 0}

    async with async_playwright() as p:
        primary_ip = resolved_ips[0]
        launch_args = [
            '--disable-ipv6',
            '--disable-features=UseDnsHttpsSvcb',
            f'--host-resolver-rules=MAP {HOST} {primary_ip}',
        ]

        browser = await p.chromium.launch(headless=HEADLESS, args=launch_args)
        context = await browser.new_context(
            user_agent=UA,
            viewport={'width': 1280, 'height': 720},
            ignore_https_errors=True,
        )

        ok = await do_login(context)
        print(f"{'Login OK' if ok else 'Login DUBBIO'}", flush=True)

        items = await get_channels(context)
        print(f"Canali selezionati (Partitecc TV - Italia): {len(items)}", flush=True)

        progress['total'] = len(items)

        if not items:
            print("Nessun canale da elaborare.", flush=True)
            await browser.close()
            return []

        sem = asyncio.Semaphore(PARALLEL)

        async def worker(ch):
            async with sem:
                await extract_with_timeout(context, ch, results, seen_streams, lock, progress)
                if DELAY_SEC > 0:
                    await asyncio.sleep(DELAY_SEC)

        await asyncio.gather(*[worker(ch) for ch in items])
        await browser.close()

    print(
        f"\nRiepilogo -> unici salvati (OK): {progress['ok']} | "
        f"duplicati scartati (DUP): {progress['dup']} | "
        f"falliti/timeout (KO): {progress['ko']}",
        flush=True,
    )
    return results


# ═══════════════════════════════════════════════════════════════
#  SALVATAGGIO M3U
# ═══════════════════════════════════════════════════════════════
def save_m3u(results, path):
    sorted_results = sorted(results, key=lambda x: (x[2].lower(), x[0].lower()))
    with open(path, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for name, url, group in sorted_results:
            f.write(f'#EXTINF:-1 group-title="{group}", {name}\n')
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
    if not creds:
        raise RuntimeError(f"File credenziali Google Drive non trovato o non valido: {TOKEN_FILE}")
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            with open(TOKEN_FILE, 'w', encoding='utf-8') as f:
                f.write(creds.to_json())
        else:
            raise RuntimeError("Credenziali Google Drive scadute e senza refresh_token.")
    return build('drive', 'v3', credentials=creds)


def upload_to_drive(service, file_id, local_path):
    media = MediaFileUpload(local_path, mimetype='audio/x-mpegurl', resumable=False)
    service.files().update(fileId=file_id, media_body=media).execute()


# ═══════════════════════════════════════════════════════════════
#  MAIN (SOLO ITALIA - SOVRASCRITTURA FORZATA)
# ═══════════════════════════════════════════════════════════════
async def main():
    print("=" * 50, flush=True)
    print(f" Partite.cc scraper - ITALIA ONLY - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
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
    print(f"File salvato (sovrascritto): {OUTPUT_FILE} ({len(results)} elementi)", flush=True)
    print(f"Hash locale:  {local_hash[:16]}...", flush=True)

    print("\nCarico il file su Drive (sovrascrittura forzata)...", flush=True)
    service = get_drive_service()
    upload_to_drive(service, DRIVE_FILE_ID, OUTPUT_FILE)
    print("Upload completato!", flush=True)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print("\nERRORE FATALE:\n", flush=True)
        print(traceback.format_exc(), flush=True)
