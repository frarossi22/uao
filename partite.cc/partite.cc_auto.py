import asyncio
import hashlib
import os
import re
import socket
import traceback
from datetime import datetime
from playwright.async_api import async_playwright

# ═══════════════════════════════════════════════════════════════
#  CONFIGURAZIONE
# ═══════════════════════════════════════════════════════════════
EMAIL    = os.environ.get('PARTITECC_EMAIL', 'erciciola@yahoo.it')
PASSWORD = os.environ.get('PARTITECC_PASSWORD', 'franchino')

OUTPUT_FILE = 'partite.cc_italy.m3u'
DEBUG_DIR   = 'debug_dump'          # cartella dove salvare HTML/screenshot di debug

MAX_CHANNELS = 12
MAX_MATCHES  = 19

PARALLEL      = 6
WAIT_SEC      = 15
HARD_TIMEOUT  = 25
DELAY_SEC     = 0.2
PAGE_TIMEOUT  = 25000
HEADLESS      = True

UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/120.0.0.0 Safari/537.36'
)

HOST = 'www.partite.cc'
BASE = f'https://{HOST}'
# ═══════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════
#  DEBUG HELPERS
# ═══════════════════════════════════════════════════════════════
def log(msg):
    print(msg, flush=True)


def ensure_debug_dir():
    os.makedirs(DEBUG_DIR, exist_ok=True)


async def dump_page(page, tag):
    """Salva HTML + screenshot per debug."""
    try:
        ensure_debug_dir()
        html = await page.content()
        with open(f'{DEBUG_DIR}/{tag}.html', 'w', encoding='utf-8') as f:
            f.write(html)
        await page.screenshot(path=f'{DEBUG_DIR}/{tag}.png', full_page=False)
        log(f"  [DEBUG] dump salvato: {DEBUG_DIR}/{tag}.html|png")
    except Exception as e:
        log(f"  [DEBUG] dump fallito: {e}")


async def probe_site(context):
    """Diagnostica: cosa c'è davvero nella pagina /channels oggi."""
    log("\n" + "=" * 60)
    log(" FASE 0 — DIAGNOSTICA SITO")
    log("=" * 60)
    page = await context.new_page()
    try:
        log(f"→ GET {BASE}/channels")
        await page.goto(f'{BASE}/channels', wait_until='domcontentloaded', timeout=30000)
        await page.wait_for_timeout(4000)

        log(f"  URL finale : {page.url}")
        log(f"  Titolo     : {await page.title()}")

        n_sections  = await page.locator('section.gl-cmp').count()
        n_italy     = await page.locator('section.gl-cmp[data-gl-country="Italy"]').count()
        n_gl_ev     = await page.locator('a.gl-ev').count()
        n_all_a     = await page.locator('a[href]').count()
        n_m3u8      = await page.locator('a[href*="m3u8"]').count()

        log(f"  section.gl-cmp         : {n_sections}")
        log(f"  section[Italy]         : {n_italy}")
        log(f"  a.gl-ev                : {n_gl_ev}")
        log(f"  a[href] totali         : {n_all_a}")
        log(f"  a[href*='m3u8']        : {n_m3u8}")

        # Cloudflare / login wall
        html = await page.content()
        cf = ('Just a moment' in html
              or 'cf-browser-verification' in html
              or 'cf-chl' in html)
        log(f"  Cloudflare challenge?  : {cf}")

        # Primi 8 link per capire la forma
        links = await page.eval_on_selector_all(
            'a[href]',
            'els => els.slice(0, 8).map(e => ({href: e.getAttribute("href"), cls: e.className}))'
        )
        log("  Primi 8 <a href>:")
        for l in links:
            log(f"    [{l['cls'] or '-'}] {l['href']}")

        # Sezione Italy: mostra le prime 3
        if n_italy > 0:
            log("\n  Prime 3 sezioni Italy (league + primi 3 match):")
            data = await page.evaluate('''() => {
                return [...document.querySelectorAll('section.gl-cmp[data-gl-country="Italy"]')]
                  .slice(0, 3)
                  .map(sec => ({
                    league: sec.getAttribute('data-gl-league'),
                    sport:  sec.getAttribute('data-gl-sport'),
                    n:      sec.querySelectorAll('a.gl-ev').length,
                    first:  [...sec.querySelectorAll('a.gl-ev')].slice(0,3).map(a => ({
                        href: a.getAttribute('href'),
                        name: (a.querySelector('.gl-nm')?.textContent || '').trim()
                    }))
                  }));
            }''')
            for s in data:
                log(f"    - {s['sport']} | {s['league']} | {s['n']} match")
                for m in s['first']:
                    log(f"        * {m['name']} → {m['href']}")

        await dump_page(page, 'channels')
        return {
            'n_sections': n_sections,
            'n_italy': n_italy,
            'n_gl_ev': n_gl_ev,
            'cloudflare': cf,
        }
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  RISOLUZIONE IPv4 (invariata)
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
    log("\n" + "=" * 60)
    log(" FASE 1 — LOGIN")
    log("=" * 60)
    page = await context.new_page()
    try:
        log(f"→ GET {BASE}/login")
        await page.goto(f'{BASE}/login', wait_until='domcontentloaded', timeout=30000)
        await page.wait_for_timeout(1500)
        log(f"  URL: {page.url}")

        # Compila email/username
        filled_user = False
        for sel in ['input[name="username"]', 'input[name="email"]', 'input[type="text"]', 'input[type="email"]']:
            try:
                if await page.locator(sel).count() > 0:
                    await page.fill(sel, EMAIL, timeout=3000)
                    log(f"  ✓ email → {sel}")
                    filled_user = True
                    break
            except Exception:
                continue
        if not filled_user:
            log("  ✗ nessun campo email/username trovato")
            await dump_page(page, 'login_fail')

        # Compila password
        for sel in ['input[name="password"]', 'input[type="password"]']:
            try:
                if await page.locator(sel).count() > 0:
                    await page.fill(sel, PASSWORD, timeout=3000)
                    log(f"  ✓ password → {sel}")
                    break
            except Exception:
                continue

        # Submit
        clicked = False
        for sel in ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Accedi")', 'button:has-text("Login")']:
            try:
                if await page.locator(sel).count() > 0:
                    await page.click(sel, timeout=3000)
                    log(f"  ✓ submit → {sel}")
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked:
            await page.keyboard.press('Enter')
            log("  ✓ submit → Enter")

        await page.wait_for_timeout(3000)
        log(f"  URL post-login: {page.url}")

        cookies = await context.cookies()
        names = [c['name'] for c in cookies]
        log(f"  Cookies: {names}")
        ok = any('ark' in n or 'session' in n or 'token' in n for n in names)
        log(f"  Login {'OK' if ok else 'DUBBIO (potrebbe essere pubblico)'}")
        return ok
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  ESTRAZIONE MATCH ITALIANI
# ═══════════════════════════════════════════════════════════════
async def _collect_italy_items(page, label, max_items):
    try:
        await page.wait_for_load_state('networkidle', timeout=6000)
    except Exception:
        pass
    await page.wait_for_timeout(2000)

    n_italy = await page.locator('section.gl-cmp[data-gl-country="Italy"]').count()
    log(f"  [{label}] sezioni Italy: {n_italy}")

    items = await page.evaluate(
        '''({ maxItems }) => {
            const out = [];
            const seen = new Set();
            document.querySelectorAll('section.gl-cmp[data-gl-country="Italy"]').forEach(sec => {
                const league = sec.getAttribute('data-gl-league') || '';
                const sport  = sec.getAttribute('data-gl-sport')  || 'Sport';
                sec.querySelectorAll('a.gl-ev[href]').forEach(a => {
                    if (out.length >= maxItems) return;
                    const href = a.href || '';
                    if (!href || seen.has(href)) return;
                    const teams = a.querySelectorAll('.gl-nm');
                    let name = teams.length >= 2
                        ? teams[0].textContent.trim() + ' - ' + teams[1].textContent.trim()
                        : (a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
                    const tEl = a.querySelector('.gl-t');
                    const timeStr = tEl ? tEl.textContent.trim() : '';
                    if (timeStr) name = `${name} (${timeStr})`;
                    if (!name) name = href.split('/').pop() || href;
                    seen.add(href);
                    out.push({ url: href, name, group: 'Partitecc Italia', league, sport });
                });
            });
            return out;
        }''',
        {'maxItems': max_items},
    )

    log(f"  [{label}] match italiani trovati: {len(items)}")
    for i, it in enumerate(items[:20], 1):
        log(f"      {i:02d}. [{it['sport']}/{it['league']}] {it['name']}")
    return items


async def get_channels(context):
    log("\n" + "=" * 60)
    log(" FASE 2 — ESTRAZIONE MATCH ITALIANI")
    log("=" * 60)
    page = await context.new_page()
    try:
        # Tentativo 1: /channels
        log(f"→ GET {BASE}/channels")
        await page.goto(f'{BASE}/channels', wait_until='domcontentloaded', timeout=30000)
        items = await _collect_italy_items(page, '/channels', MAX_CHANNELS)
        if items:
            return items

        # Tentativo 2: home
        log(f"  [INFO] /channels vuoto, provo home")
        log(f"→ GET {BASE}/")
        await page.goto(f'{BASE}/', wait_until='domcontentloaded', timeout=30000)
        items = await _collect_italy_items(page, 'home', MAX_CHANNELS)
        if items:
            return items

        # Tentativo 3: /leagues
        log(f"  [INFO] home vuoto, provo /leagues")
        log(f"→ GET {BASE}/leagues")
        await page.goto(f'{BASE}/leagues', wait_until='domcontentloaded', timeout=30000)
        items = await _collect_italy_items(page, '/leagues', MAX_CHANNELS)

        if not items:
            await dump_page(page, 'no_italy_found')
        return items
    finally:
        await page.close()


# ═══════════════════════════════════════════════════════════════
#  ESTRAZIONE STREAM
# ═══════════════════════════════════════════════════════════════
def is_valid_stream_url(u):
    if not u:
        return False
    if not any(x in u for x in ('.m3u8', '.mpd', '/hls/', '/dash/', 'playlist')):
        return False
    if 'token=' in u:
        m = re.search(r'token=([^&]*)', u)
        if not m or not m.group(1).strip():
            return False
    return True


async def extract_one(context, ch, results, lock, progress, idx):
    name  = ch['name']
    url   = ch['url']
    group = ch.get('group', 'Partitecc')

    page = await context.new_page()
    captured   = []
    responses  = []
    iframes    = []

    def on_request(req):
        try:
            u = req.url
            if any(x in u for x in ('.m3u8', '.mpd', '/hls/', '/dash/', 'playlist')):
                if u not in captured:
                    captured.append(u)
        except Exception:
            pass

    def on_response(resp):
        try:
            u = resp.url
            if is_valid_stream_url(u) and resp.status == 200 and u not in responses:
                responses.append(u)
        except Exception:
            pass

    page.on('request', on_request)
    page.on('response', on_response)

    try:
        log(f"  [{idx:02d}] → {url}")
        await page.goto(url, wait_until='domcontentloaded', timeout=PAGE_TIMEOUT)
        await page.wait_for_timeout(1000)

        # Prova click play
        clicked_sel = None
        for sel in ['button.vjs-big-play-button', 'button[class*="play"]',
                    '.jw-icon-display', 'video', '[class*="player"]']:
            try:
                loc = page.locator(sel).first
                if await loc.count() > 0:
                    await loc.click(timeout=1000)
                    clicked_sel = sel
                    break
            except Exception:
                continue
        if clicked_sel:
            log(f"    play cliccato: {clicked_sel}")
        else:
            log(f"    nessun selettore play trovato")

        # Attesa
        waited = 0
        while waited < WAIT_SEC * 1000:
            if responses:
                break
            if captured:
                await page.wait_for_timeout(700)
                break
            await page.wait_for_timeout(250)
            waited += 250

        # Frames
        iframes = [f.url for f in page.frames if f.url and f.url != url]

        log(f"    richieste stream: {len(captured)} | risposte OK: {len(responses)} | iframes: {len(iframes)}")
        if captured:
            for u in captured[:3]:
                log(f"      req: {u[:120]}")
        if responses:
            for u in responses[:3]:
                log(f"      res: {u[:120]}")
        if iframes:
            for f in iframes[:3]:
                log(f"      ifr: {f[:120]}")

        chosen = responses[0] if responses else (captured[0] if captured else None)

        if chosen:
            fixed = fix_url_region(chosen)
            async with lock:
                results.append((name, fixed, group))
                progress['ok'] += 1
                n = progress['ok'] + progress['ko']
            log(f"    ✓ OK  [{n:02d}/{progress['total']}] {name}")
        else:
            async with lock:
                progress['ko'] += 1
                n = progress['ok'] + progress['ko']
            log(f"    ✗ XX  [{n:02d}/{progress['total']}] {name}")
            await dump_page(page, f'fail_{idx:02d}')

    except Exception as e:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        log(f"    !! ERR [{n:02d}/{progress['total']}] {name} ({type(e).__name__}: {e})")
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def extract_with_timeout(context, ch, results, lock, progress, idx):
    try:
        await asyncio.wait_for(
            extract_one(context, ch, results, lock, progress, idx),
            timeout=HARD_TIMEOUT
        )
    except asyncio.TimeoutError:
        async with lock:
            progress['ko'] += 1
            n = progress['ok'] + progress['ko']
        log(f"    T! TIMEOUT [{n:02d}/{progress['total']}] {ch['name']}")


# ═══════════════════════════════════════════════════════════════
#  RUN
# ═══════════════════════════════════════════════════════════════
async def run_scraper(resolved_ips, skip_probe=False):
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

        # Fase 0 — Diagnostica
        if not skip_probe:
            try:
                await probe_site(context)
            except Exception as e:
                log(f"  [WARN] probe_site fallito: {e}")

        # Fase 1 — Login
        await do_login(context)

        # Fase 2 — Match
        items = await get_channels(context)
        log(f"\nElementi italiani selezionati: {len(items)}")
        progress['total'] = len(items)

        if not items:
            log("Nessun elemento da elaborare. STOP.")
            await browser.close()
            return []

        # Fase 3 — Stream
        log("\n" + "=" * 60)
        log(" FASE 3 — ESTRAZIONE STREAM")
        log("=" * 60)
        sem = asyncio.Semaphore(PARALLEL)

        async def worker(i, ch):
            async with sem:
                await extract_with_timeout(context, ch, results, lock, progress, i)
                if DELAY_SEC > 0:
                    await asyncio.sleep(DELAY_SEC)

        await asyncio.gather(*[worker(i + 1, ch) for i, ch in enumerate(items)])
        await browser.close()

    return results


# ═══════════════════════════════════════════════════════════════
#  SALVATAGGIO M3U
# ═══════════════════════════════════════════════════════════════
def save_m3u(results, path):
    with open(path, 'w', encoding='utf-8') as f:
        f.write('#EXTM3U\n')
        for name, url, group in results:
            f.write(f'#EXTINF:-1 group-title="{group}", {name}\n')
            f.write(f'#EXTVLCOPT:http-user-agent={UA}\n')
            f.write(f'{url}\n')
    log(f"File salvato: {path} ({len(results)} elementi)")


def file_hash(path):
    if not os.path.exists(path):
        return None
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()


# ═══════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════
async def main():
    log("=" * 60)
    log(f" Partite.cc scraper - DEBUG - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log("=" * 60)

    resolved_ips = resolve_ipv4(HOST)
    log(f"IP risolti per {HOST}: {resolved_ips}")
    if not resolved_ips:
        log("Nessun IP IPv4 valido. STOP.")
        return

    results = await run_scraper(resolved_ips)

    if not results:
        log("\nNessun risultato. Niente M3U.")
        log(f"Controlla la cartella {DEBUG_DIR}/ per HTML e screenshot.")
        return

    save_m3u(results, OUTPUT_FILE)
    local_hash = file_hash(OUTPUT_FILE)
    log(f"Hash locale: {local_hash[:16]}...")

    # Drive disabilitato per debug — riabilita se serve
    # from google.oauth2.credentials import Credentials
    # from google.auth.transport.requests import Request
    # from googleapiclient.discovery import build
    # from googleapiclient.http import MediaFileUpload
    # ... (la tua funzione upload originale)


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        log("\nERRORE FATALE:")
        log(traceback.format_exc())
