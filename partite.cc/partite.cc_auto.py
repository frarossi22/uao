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

LIVE_URL = 'https://www.partite.cc/live-sports?sport=Football'
MAX_LIVE_MATCHES = None      # None = tutti i LIVE di oggi (esclusa Serie B); imposta 3 per max 3
ONLY_TODAY = True            # Filtra gli eventi con data di oggi se presente

PARALLEL = 1
WAIT_SEC = 20
HARD_TIMEOUT = 35
DELAY_SEC = 0.25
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


def normalize_key(s):
    return re.sub(r'\s+', ' ', (s or '').strip().lower())


def is_web_page_url(u):
    if not u:
        return True
    low = u.lower()
    if low.startswith(('http://', 'https://')) and ('m3u8' not in low and 'mpd' not in low):
        return True
    return False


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
#  ESTRAZIONE EVENTI LIVE DI OGGI (SOLO LIVE, ESCLUSA SERIE B)
# ═══════════════════════════════════════════════════════════════
async def get_live_channels(context):
    today_str = datetime.now().strftime('%d.%m.%Y')
    page = await context.new_page()
    try:
        await page.goto(LIVE_URL, wait_until='domcontentloaded', timeout=30000)
        try:
            await page.wait_for_load_state('networkidle', timeout=7000)
        except Exception:
            pass
        await page.wait_for_timeout(2500)

        total_sec = await page.locator('section.gl-cmp').count()
        live_count = await page.locator('a.gl-ev.gl-live').count()
        print(f"  [DEBUG football] data={today_str} | sezioni={total_sec} | LIVE={live_count}", flush=True)

        items = await page.evaluate(
            '''({ maxMatches, baseUrl, todayStr, onlyToday }) => {
                const out = [];
                const seenUrls = new Set();
                const seenNames = new Set();

                const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();

                const isMatchLiveToday = (el, sec) => {
                    const elText = (el.innerText || el.textContent || '');
                    const secText = (sec ? (sec.innerText || sec.textContent || '') : '');
                    const combined = `${elText} ${secText}`;

                    // Esclude esplicitamente eventi terminati
                    if (/\\b(FT|FULL\\s*TIME|ENDED|FINISHED)\\b/i.test(elText)) {
                        return false;
                    }

                    // Deve essere marcato come LIVE
                    const hasLiveClass = el.classList.contains('gl-live') || Boolean(el.querySelector('.gl-live, [class*="live"]'));
                    const hasLiveText = /\\bLIVE\\b/i.test(elText);
                    if (!hasLiveClass && !hasLiveText) {
                        return false;
                    }

                    // Se richiesto, verifica che eventuali date presenti corrispondano a oggi
                    if (onlyToday) {
                        const datesInEl = elText.match(/\\b\\d{2}\\.\\d{2}\\.\\d{4}\\b/g) || [];
                        if (datesInEl.length > 0 && !datesInEl.includes(todayStr)) {
                            return false;
                        }
                        const datesInSec = secText.match(/\\b\\d{2}\\.\\d{2}\\.\\d{4}\\b/g) || [];
                        if (datesInEl.length === 0 && datesInSec.length > 0 && !datesInSec.includes(todayStr)) {
                            return false;
                        }
                    }

                    return true;
                };

                const addItem = (href, name, group, league, sport) => {
                    if (!href) return;
                    if (/serie\\s*b/i.test(league) || /serie\\s*b/i.test(name)) return;
                    if (maxMatches !== null && out.length >= maxMatches) return;
                    let abs = href;
                    try { abs = new URL(href, baseUrl).href; } catch (e) {}

                    const clean = (name || '').replace(/\\s+/g, ' ').trim() || (abs.split('/').pop() || abs);
                    const nKey = norm(clean);

                    if (seenUrls.has(abs) || (nKey && seenNames.has(nKey))) return;
                    seenUrls.add(abs);
                    if (nKey) seenNames.add(nKey);

                    out.push({
                        url: abs,
                        name: clean,
                        group: group || 'Partitecc LIVE',
                        league: league || '',
                        sport: sport || 'Football',
                    });
                };

                document.querySelectorAll('section.gl-cmp').forEach(sec => {
                    const league = sec.getAttribute('data-gl-league') || '';
                    if (/serie\\s*b/i.test(league)) return;
                    const sport  = sec.getAttribute('data-gl-sport')  || 'Football';
                    const grp    = league ? `Partitecc LIVE - ${league}` : 'Partitecc LIVE';

                    sec.querySelectorAll('a.gl-ev[href]').forEach(a => {
                        if (!isMatchLiveToday(a, sec)) return;

                        const teams = a.querySelectorAll('.gl-nm');
                        let name = '';
                        if (teams.length >= 2) {
                            name = teams[0].textContent.trim() + ' - ' + teams[1].textContent.trim();
                        } else {
                            name = (a.textContent || '').replace(/\\bLIVE\\b/gi, '').trim();
                        }
                        addItem(a.href, name, grp, league, sport);
                    });
                });

                return out;
            }''',
            {
                'maxMatches': MAX_LIVE_MATCHES,
                'baseUrl': BASE,
                'todayStr': today_str,
                'onlyToday': ONLY_TODAY,
            },
        )

        print(f"  [DEBUG football] match LIVE di oggi trovati: {len(items)}", flush=True)
        for it in items:
            print(f"      - [{it['league']}] {it['name']}", flush=True)
        return items
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  VALIDAZIONE STREAM
# ═══════════════════════════════════════════════════════════════
def is_valid_stream_url(u):
    if not u or is_web_page_url(u):
        return False
    low = u.lower()
    if 'm3u8' not in low and 'mpd' not in low:
        return False
    if 'token=' in low:
        m = re.search(r'token=([^&]*)', u, re.I)
        if not m or not m.group(1).strip():
            return False
    if 'exp=0' in low:
        return False
    return True


# ═══════════════════════════════════════════════════════════════
#  ESTRAZIONE STREAM DEDICATA PER SINGOLO MATCH
# ═══════════════════════════════════════════════════════════════
async def trigger_player_in_page(page):
    targets = [page] + [fr for fr in page.frames if fr != page.main_frame]
    for tgt in targets:
        for sel in ['button.vjs-big-play-button', 'button[class*="play"]', '.jw-icon-display', 'video']:
            try:
                loc = tgt.locator(sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=700)
                    break
            except Exception:
                continue


async def extract_one(context, ch, results, lock, progress):
    name = ch['name']
    url = ch['url']
    group = ch.get('group', 'Partitecc LIVE')

    page = await context.new_page()
    armed = {'value': False}
    captured = []
    response_ok = []

    def on_request(req):
        if not armed['value']:
            return
        try:
            u = req.url
            if is_valid_stream_url(u) and u not in captured:
                captured.append(u)
        except Exception:
            pass

    def on_response(resp):
        if not armed['value']:
            return
        try:
            u = resp.url
            if is_valid_stream_url(u) and resp.status in (200, 206) and u not in response_ok:
                response_ok.append(u)
        except Exception:
            pass

    page.on('request', on_request)
    page.on('response', on_response)

    try:
        await page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)
        await page.wait_for_timeout(1200)

        armed['value'] = True
        await trigger_player_in_page(page)

        waited_ms = 0
        while waited_ms < WAIT_SEC * 1000:
            if response_ok:
                break
            if captured:
                await page.wait_for_timeout(800)
                break
            if waited_ms in (2500, 6500, 11000):
                await trigger_player_in_page(page)
            await page.wait_for_timeout(250)
            waited_ms += 250

        chosen = None
        if response_ok:
            chosen = response_ok[0]
        elif captured:
            for u in captured:
                if is_valid_stream_url(u):
                    chosen = u
                    break

        if chosen and is_valid_stream_url(chosen):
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

        items = await get_live_channels(context)
        print(f"Match LIVE di oggi selezionati: {len(items)}", flush=True)
        progress['total'] = len(items)

        if not items:
            print("Nessun match LIVE di oggi trovato.", flush=True)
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
#  SALVATAGGIO M3U (SOLO STREAM VALIDI, NO LINK WEB, UNA VOLTA)
# ═══════════════════════════════════════════════════════════════
def save_m3u(results, path):
    seen_names = set()
    unique = []

    for name, url, group in results:
        if not is_valid_stream_url(url):
            continue
        n_key = normalize_key(name)
        if n_key in seen_names:
            continue
        seen_names.add(n_key)
        unique.append((name, url, group))

    with open(path, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for name, url, group in unique:
            f.write(f'#EXTINF:-1 group-title="{group}", {name}\n')
            f.write(f'#EXTVLCOPT:http-user-agent={UA}\n')
            f.write(f'{url}\n')
    print(f"File salvato: {path} ({len(unique)} unici su {len(results)} estratti)", flush=True)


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


def upload_to_drive(service, file_id, local_path):
    media = MediaFileUpload(local_path, mimetype='audio/x-mpegurl', resumable=False)
    service.files().update(fileId=file_id, media_body=media).execute()


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════
async def main():
    print("=" * 50, flush=True)
    print(f" Partite.cc LIVE scraper - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print("=" * 50, flush=True)

    resolved_ips = resolve_ipv4(HOST)
    print(f"IP risolti: {resolved_ips}", flush=True)

    if not resolved_ips:
        print("Nessun IP IPv4 valido trovato.", flush=True)
        return

    results = await run_scraper(resolved_ips)

    if not results:
        print("Nessuno stream LIVE di oggi trovato. Stop.", flush=True)
        return

    save_m3u(results, OUTPUT_FILE)
    local_hash = file_hash(OUTPUT_FILE)
    print(f"\nFile salvato: {OUTPUT_FILE}", flush=True)
    print(f"Hash locale:  {local_hash[:16]}...", flush=True)

    print("\nSovrascrivo il file su Drive...", flush=True)
    service = get_drive_service()
    upload_to_drive(service, DRIVE_FILE_ID, OUTPUT_FILE)
    print("Upload completato!", flush=True)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print("\nERRORE FATALE:\n", flush=True)
        print(traceback.format_exc(), flush=True)
