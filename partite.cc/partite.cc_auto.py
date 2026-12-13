import asyncio
import os
import re
import socket
import traceback
from datetime import datetime
from playwright.async_api import async_playwright

EMAIL = os.environ.get('PARTITECC_EMAIL', 'erciciola@yahoo.it')
PASSWORD = os.environ.get('PARTITECC_PASSWORD', 'franchino')

LIVE_URL = 'https://www.partite.cc/live-sports?sport=Football'
UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) '
    'Chrome/120.0.0.0 Safari/537.36'
)
HOST = 'www.partite.cc'
BASE = f'https://{HOST}'


def is_valid_site_ip(ip):
    blacklist = {
        '1.1.1.1', '1.0.0.1', '8.8.8.8', '8.8.4.4',
        '9.9.9.9', '208.67.222.222', '208.67.220.220',
        '127.0.0.1', '0.0.0.0'
    }
    if ip in blacklist or ip.startswith(('127.', '0.', '10.', '192.168.')):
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


async def main():
    ips = resolve_ipv4(HOST)
    print("IP:", ips, flush=True)
    async with async_playwright() as p:
        host_rules = ','.join(f'MAP {HOST} {ip}' for ip in ips)
        browser = await p.chromium.launch(
            headless=True,
            args=[
                '--disable-ipv6',
                '--disable-features=UseDnsHttpsSvcb',
                '--disable-blink-features=AutomationControlled',
                f'--host-resolver-rules={host_rules}',
            ],
        )
        context = await browser.new_context(
            user_agent=UA,
            viewport={'width': 1280, 'height': 720},
            ignore_https_errors=True,
            locale='it-IT',
            timezone_id='Europe/Rome',
        )
        page = await context.new_page()
        await page.goto(f'{BASE}/login', wait_until='domcontentloaded', timeout=30000)
        await page.wait_for_timeout(1200)
        for sel in ['input[name="username"]', 'input[name="email"]', 'input[type="text"]']:
            try:
                await page.fill(sel, EMAIL, timeout=2000)
                break
            except Exception:
                continue
        for sel in ['input[name="password"]', 'input[type="password"]']:
            try:
                await page.fill(sel, PASSWORD, timeout=2000)
                break
            except Exception:
                continue
        for sel in ['button[type="submit"]', 'input[type="submit"]', 'button:has-text("Accedi")']:
            try:
                await page.click(sel, timeout=2000)
                break
            except Exception:
                continue
        await page.wait_for_timeout(2000)

        await page.goto(LIVE_URL, wait_until='domcontentloaded', timeout=30000)
        try:
            await page.wait_for_load_state('networkidle', timeout=7000)
        except Exception:
            pass
        await page.wait_for_timeout(2500)

        info = await page.evaluate('''() => {
            const secs = [...document.querySelectorAll('section.gl-cmp')].map(s => ({
                league: s.getAttribute('data-gl-league') || '',
                sport: s.getAttribute('data-gl-sport') || '',
                evAll: s.querySelectorAll('a.gl-ev').length,
                evLive: s.querySelectorAll('a.gl-ev.gl-live').length,
                sample: [...s.querySelectorAll('a.gl-ev')].slice(0, 3).map(a => ({
                    cls: a.className,
                    href: a.getAttribute('href'),
                    txt: (a.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 90)
                }))
            }));
            return {
                title: document.title,
                url: location.href,
                secCount: secs.length,
                secsWithLive: secs.filter(x => x.evLive > 0),
                secsSample: secs.slice(0, 12)
            };
        }''')
        print("TITLE:", info['title'], "| URL:", info['url'], flush=True)
        print("SEZIONI TOTALI:", info['secCount'], "| CON LIVE:", len(info['secsWithLive']), flush=True)
        for s in info['secsWithLive']:
            print("  LIVE SEC:", s['league'], s['evLive'], "->", s['sample'], flush=True)
        print("PRIMI 12 SEC:", flush=True)
        for s in info['secsSample']:
            print("  SEC:", s['league'], "all=", s['evAll'], "live=", s['evLive'], "->", s['sample'], flush=True)
        await browser.close()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except Exception:
        print(traceback.format_exc(), flush=True)
