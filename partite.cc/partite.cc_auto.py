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

LIVE_URLS = [
    'https://www.partite.cc/campionato-calcio-diretta/italy/serie-a',
]

MAX_LIVE_MATCHES = None      # None = tutti i LIVE di oggi (esclusa Serie B); imposta 3 per max 3
ONLY_TODAY = True            # Filtra gli eventi con data di oggi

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
async def get_live_channels_from_url(context, target_url):
    today_str = datetime.now().strftime('%d.%m.%Y')
    page = await context.new_page()
    try:
        print(f"  [URL] Visito: {target_url}", flush=True)
        await page.goto(target_url, wait_until='domcontentloaded', timeout=30000)
        try:
            await page.wait_for_load_state('networkidle', timeout=7000)
        except Exception:
            pass
        await page.wait_for_timeout(2000)

        items = await page.evaluate(
            '''({ maxMatches, baseUrl, todayStr, onlyToday, pageUrl }) => {
                const out = [];
                const seenUrls = new Set();
                const seenNames = new Set();

                const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();

                const defaultLeague = (() => {
                    try {
                        const parts = new URL(pageUrl).pathname.split('/').filter(Boolean);
                        return parts.length ? parts[parts.length - 1].replace(/-/g, ' ').toUpperCase() : 'SERIE A';
                    } catch (e) {
                        return 'SERIE A';
                    }
                })();

                const extractDateFromRow = (row) => {
                    const dateEl = row.querySelector('[data-ark-when], .sh-date');
                    if (dateEl) {
                        const startAttr = (dateEl.getAttribute('data-ark-start') || '').trim();
                        if (startAttr.length >= 10) {
                            const p = startAttr.slice(0, 10).split('-');
                            if (p.length === 3) return `${p[2]}.${p[1]}.${p[0]}`;
                        }
                        const dAttr = (dateEl.getAttribute('data-ark-d') || '').trim();
                        if (/^\\d{2}\\.\\d{2}$/.test(dAttr)) {
                            const year = todayStr.split('.')[2];
                            return `${dAttr}.${year}`;
                        }
                    }
                    const txt = row.innerText || row.textContent || '';
                    const fullMatch = txt.match(/\\b\\d{2}\\.\\d{2}\\.\\d{4}\\b/);
                    if (fullMatch) return fullMatch[0];
                    const shortMatch = txt.match(/\\b\\d{2}\\.\\d{2}\\b/);
                    if (shortMatch) {
                        const year = todayStr.split('.')[2];
                        return `${shortMatch[0]}.${year}`;
                    }
                    return '';
                };

                const isLiveToday = (row) => {
                    const txt = (row.innerText || row.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (/\\b(FT|FULL\\s*TIME|ENDED|FINISHED|POSTPONED|CANC)\\b/i.test(txt)) {
                        return false;
                    }
                    const hasLiveEl = Boolean(row.querySelector('.live, .gl-live, [class*="live"]'));
                    const hasLiveWord = /(?:^|\\s)LIVE(?:\\s|$)/i.test(txt);
                    if (!hasLiveEl && !hasLiveWord) {
                        return false;
                    }
                    if (onlyToday) {
                        const rowDate = extractDateFromRow(row);
                        if (!rowDate || rowDate !== todayStr) {
                            return false;
                        }
                    }
                    return true;
                };

                const addItem = (href, name, group, league, sport, snippet) => {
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
                        snippet: snippet || '',
                    });
                };

                // 1) Pagine campionato / lega (es. /campionato-calcio-diretta/italy/serie-a)
                const shRows = document.querySelectorAll('a.sh-row[href]');
                if (shRows.length > 0) {
                    shRows.forEach(row => {
                        if (!isLiveToday(row)) return;
                        const leagueHead = row.closest('.sh-league')?.querySelector('.sh-league-head .meta')?.textContent?.trim() || defaultLeague;
                        if (/serie\\s*b/i.test(leagueHead)) return;

                        const home = row.querySelector('.sh-team.home .name')?.textContent?.trim() || '';
                        const away = row.querySelector('.sh-team.away .name')?.textContent?.trim() || '';
                        const name = (home && away) ? `${home} - ${away}` : (row.textContent || '').replace(/\\bLIVE\\b/gi, '').trim();
                        const snippet = (row.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 90);
                        addItem(row.href, name, `Partitecc LIVE - ${leagueHead}`, leagueHead, 'Football', snippet);
                    });
                    return out;
                }

                // 2) Fallback per pagine con sezioni section.gl-cmp
                document.querySelectorAll('section.gl-cmp').forEach(sec => {
                    const league = sec.getAttribute('data-gl-league') || defaultLeague;
                    if (/serie\\s*b/i.test(league)) return;
                    const sport  = sec.getAttribute('data-gl-sport')  || 'Football';
                    const grp    = league ? `Partitecc LIVE - ${league}` : 'Partitecc LIVE';

                    sec.querySelectorAll('a.gl-ev[href]').forEach(a => {
                        if (!isLiveToday(a)) return;
                        const teams = a.querySelectorAll('.gl-nm');
                        let name = '';
                        if (teams.length >= 2) {
                            name = teams[0].textContent.trim() + ' - ' + teams[1].textContent.trim();
                        } else {
                            name = (a.textContent || '').replace(/\\bLIVE\\b/gi, '').trim();
                        }
                        const snippet = (a.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 90);
                        addItem(a.href, name, grp, league, sport, snippet);
                    });
                });

                return out;
            }''',
            {
                'maxMatches': MAX_LIVE_MATCHES,
                'baseUrl': BASE,
                'todayStr': today_str,
                'onlyToday': ONLY_TODAY,
                'pageUrl': target_url,
            },
        )

        print(f"  [DEBUG] data={today_str} | match LIVE di oggi trovati: {len(items)}", flush=True)
        for it in items:
            print(f"      - [{it['league']}] {it['name']}  -->  {it['snippet']}", flush=True)
        return items
    finally:
        await page.close()


async def get_live_channels(context, urls):
    merged = []
    seen_urls = set()
    seen_names = set()

    for url in urls:
        if not url:
            continue
        found = await get_live_channels_from_url(context, url)
        for it in found:
            n_key = normalize_key(it['name'])
            if it['url'] in seen_urls or (n_key and n_key in seen_names):
                continue
            seen_urls.add(it['url'])
            if n_key:
                seen_names.add(n_key)
            merged.append(it)
            if MAX_LIVE_MATCHES is not None and len(merged) >= MAX_LIVE_MATCHES:
                return merged

    return merged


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

        items = await get_live_channels(context, LIVE_URLS)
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
