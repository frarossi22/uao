import argparse
import json
import logging
import os
import signal
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright


STOP_REQUESTED = False


def handle_signal(signum, _frame):
    """Imposta il flag di arresto ordinato alla ricezione di SIGINT o SIGTERM."""
    global STOP_REQUESTED
    STOP_REQUESTED = True
    logging.warning("Ricevuto segnale %s: completamento del ciclo in corso e chiusura...", signum)


def setup_logging(log_file: Path) -> None:
    """Configura logging su console e su file."""
    log_file.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-8s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    root_logger.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(file_handler)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def collect_dom_diagnostics(page: Page) -> Dict[str, Any]:
    """Esegue script JS nel contesto della pagina per raccogliere metadati e struttura DOM."""
    return page.evaluate(
        """
        () => {
            const safeText = (el) => (el && el.innerText ? el.innerText.trim().slice(0, 120) : '');

            const metaTags = Array.from(document.querySelectorAll('meta')).map(m => ({
                name: m.getAttribute('name') || null,
                property: m.getAttribute('property') || null,
                content: (m.getAttribute('content') || '').slice(0, 200)
            }));

            const scripts = Array.from(document.querySelectorAll('script')).map(s => ({
                src: s.src || null,
                type: s.type || 'text/javascript',
                async: Boolean(s.async),
                defer: Boolean(s.defer),
                inlineLength: s.src ? 0 : (s.textContent || '').length
            }));

            const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({
                id: f.id || null,
                name: f.name || null,
                src: f.src || null,
                sandbox: f.getAttribute('sandbox') || null
            }));

            const links = Array.from(document.querySelectorAll('a[href]')).slice(0, 50).map(a => ({
                text: safeText(a),
                href: a.href
            }));

            const navEntries = performance.getEntriesByType('navigation');
            const navTiming = navEntries && navEntries.length > 0 ? {
                type: navEntries[0].type,
                domContentLoadedMs: Math.round(navEntries[0].domContentLoadedEventEnd),
                loadEventMs: Math.round(navEntries[0].loadEventEnd),
                transferSize: navEntries[0].transferSize
            } : null;

            return Promise.resolve({
                title: document.title,
                url: window.location.href,
                readyState: document.readyState,
                userAgent: navigator.userAgent,
                language: navigator.language,
                viewport: {
                    width: window.innerWidth,
                    height: window.innerHeight
                },
                counts: {
                    links: document.querySelectorAll('a[href]').length,
                    scripts: scripts.length,
                    iframes: iframes.length,
                    images: document.querySelectorAll('img').length,
                    videos: document.querySelectorAll('video').length
                },
                navigationTiming: navTiming,
                metaTags: metaTags.slice(0, 30),
                scripts: scripts.slice(0, 50),
                iframes: iframes.slice(0, 20),
                sampleLinks: links
            });
        }
        """
    )


def summarize_network(events: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Calcola statistiche sintetiche sugli eventi di rete raccolti."""
    by_resource = Counter()
    by_status = Counter()
    by_domain = Counter()

    for ev in events:
        url = ev.get("url", "")
        try:
            host = url.split("://", 1)[1].split("/", 1)[0]
            if host:
                by_domain[host] += 1
        except IndexError:
            pass

        if ev.get("type") == "request" and ev.get("resource_type"):
            by_resource[ev["resource_type"]] += 1
        elif ev.get("type") == "response" and ev.get("status") is not None:
            by_status[str(ev["status"])] += 1

    return {
        "total_events": len(events),
        "by_resource_type": dict(by_resource.most_common()),
        "by_status_code": dict(by_status.most_common()),
        "top_domains": dict(by_domain.most_common(25)),
    }


def run_single_cycle(
    page: Page,
    target_url: str,
    cycle_num: int,
    nav_timeout_ms: int,
    wait_after_load_ms: int,
    max_events_stored: int,
) -> Dict[str, Any]:
    """Esegue un singolo ciclo completo di navigazione e raccolta diagnostica."""
    start_ts = time.monotonic()
    network_events: List[Dict[str, Any]] = []
    console_events: List[Dict[str, Any]] = []
    page_errors: List[str] = []
    failed_requests: List[Dict[str, Any]] = []

    def on_request(req):
        if len(network_events) < max_events_stored:
            network_events.append({
                "ts_utc": utc_now_iso(),
                "type": "request",
                "method": req.method,
                "url": req.url,
                "resource_type": req.resource_type,
            })

    def on_response(res):
        if len(network_events) < max_events_stored:
            headers = res.headers
            network_events.append({
                "ts_utc": utc_now_iso(),
                "type": "response",
                "status": res.status,
                "status_text": res.status_text,
                "url": res.url,
                "content_type": headers.get("content-type"),
                "cache_control": headers.get("cache-control"),
            })

    def on_request_failed(req):
        failure = req.failure
        failed_requests.append({
            "ts_utc": utc_now_iso(),
            "method": req.method,
            "url": req.url,
            "resource_type": req.resource_type,
            "error_text": failure.error_text if failure else None,
        })

    def on_console(msg):
        console_events.append({
            "ts_utc": utc_now_iso(),
            "type": msg.type,
            "text": msg.text[:500],
            "location": msg.location,
        })

    def on_page_error(err):
        page_errors.append(str(err))

    page.on("request", on_request)
    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)
    page.on("console", on_console)
    page.on("pageerror", on_page_error)

    try:
        response = page.goto(target_url, wait_until="domcontentloaded", timeout=nav_timeout_ms)
        if wait_after_load_ms > 0:
            page.wait_for_timeout(wait_after_load_ms)

        dom_data = collect_dom_diagnostics(page)
        elapsed_ms = int((time.monotonic() - start_ts) * 1000)

        return {
            "cycle": cycle_num,
            "timestamp_utc": utc_now_iso(),
            "duration_ms": elapsed_ms,
            "status": "ok",
            "initial_http_status": response.status if response else None,
            "dom": dom_data,
            "network_summary": summarize_network(network_events),
            "counts": {
                "network_events": len(network_events),
                "failed_requests": len(failed_requests),
                "console_events": len(console_events),
                "page_errors": len(page_errors),
            },
            "failed_requests": failed_requests[:100],
            "console_events": console_events[:100],
            "page_errors": page_errors[:50],
            "network_events": network_events,
        }

    finally:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)
        page.remove_listener("requestfailed", on_request_failed)
        page.remove_listener("console", on_console)
        page.remove_listener("pageerror", on_page_error)


def write_summary(summary_path: Path, metadata: Dict[str, Any], history: List[Dict[str, Any]]) -> None:
    """Aggiorna un file JSON riassuntivo con l'andamento di tutti i cicli."""
    ok_cycles = sum(1 for h in history if h.get("status") == "ok")
    fail_cycles = sum(1 for h in history if h.get("status") != "ok")

    payload = {
        "metadata": metadata,
        "totals": {
            "cycles_executed": len(history),
            "cycles_ok": ok_cycles,
            "cycles_failed": fail_cycles,
            "updated_utc": utc_now_iso(),
        },
        "cycles": history,
    }
    summary_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Runner di monitoraggio Playwright con cicli temporizzati e report JSON."
    )
    parser.add_argument(
        "--url",
        default=os.getenv("TARGET_URL", "https://example.com"),
        help="URL di destinazione da analizzare (default: https://example.com).",
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=int(os.getenv("DURATION_SECONDS", "14400")),
        help="Durata totale in secondi (default: 14400 = 4 ore).",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.getenv("SLEEP_SECONDS", "60")),
        help="Pausa in secondi tra un ciclo e il successivo (default: 60).",
    )
    parser.add_argument(
        "--nav-timeout",
        type=int,
        default=30000,
        help="Timeout navigazione in millisecondi (default: 30000).",
    )
    parser.add_argument(
        "--wait-after-load",
        type=int,
        default=2000,
        help="Attesa aggiuntiva dopo il caricamento iniziale in ms (default: 2000).",
    )
    parser.add_argument(
        "--max-events",
        type=int,
        default=1000,
        help="Numero massimo di eventi di rete salvati per singolo ciclo (default: 1000).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(os.getenv("OUT_DIR", "output_monitor")),
        help="Directory di output per report e log (default: output_monitor).",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        default=True,
        help="Avvia il browser in modalità headless (default: True).",
    )
    parser.add_argument(
        "--no-headless",
        dest="headless",
        action="store_false",
        help="Mostra la finestra del browser (utile in debug locale).",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_dir = args.out_dir / f"run_{run_id}"
    cycles_dir = run_dir / "cycles"
    cycles_dir.mkdir(parents=True, exist_ok=True)

    setup_logging(run_dir / "runner.log")
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    start_epoch = time.time()
    end_epoch = start_epoch + max(0, args.duration)
    summary_path = run_dir / "summary.json"

    metadata = {
        "run_id": run_id,
        "target_url": args.url,
        "started_utc": utc_now_iso(),
        "duration_seconds": args.duration,
        "interval_seconds": args.interval,
        "headless": args.headless,
    }

    logging.info("Avvio run=%s | target=%s | durata=%ss | intervallo=%ss", run_id, args.url, args.duration, args.interval)
    history: List[Dict[str, Any]] = []
    cycle = 0

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=args.headless)
            context = browser.new_context(
                viewport={"width": 1280, "height": 720},
                ignore_https_errors=False,
            )
            page = context.new_page()

            try:
                while not STOP_REQUESTED and time.time() < end_epoch:
                    cycle += 1
                    logging.info("Ciclo %d avviato", cycle)

                    try:
                        report = run_single_cycle(
                            page=page,
                            target_url=args.url,
                            cycle_num=cycle,
                            nav_timeout_ms=args.nav_timeout,
                            wait_after_load_ms=args.wait_after_load,
                            max_events_stored=args.max_events,
                        )
                        cycle_file = cycles_dir / f"cycle_{cycle:04d}.json"
                        cycle_file.write_text(
                            json.dumps(report, indent=2, ensure_ascii=False),
                            encoding="utf-8",
                        )
                        history.append({
                            "cycle": cycle,
                            "timestamp_utc": report["timestamp_utc"],
                            "duration_ms": report["duration_ms"],
                            "status": "ok",
                            "http_status": report["initial_http_status"],
                            "network_events": report["counts"]["network_events"],
                            "failed_requests": report["counts"]["failed_requests"],
                            "page_errors": report["counts"]["page_errors"],
                            "file": str(cycle_file.relative_to(run_dir)),
                        })
                        logging.info(
                            "Ciclo %d completato in %dms (HTTP %s, eventi=%d, errori_rete=%d)",
                            cycle,
                            report["duration_ms"],
                            report["initial_http_status"],
                            report["counts"]["network_events"],
                            report["counts"]["failed_requests"],
                        )

                    except (PlaywrightError, TimeoutError, Exception) as exc:
                        logging.warning("Ciclo %d fallito (%s: %s), continuo...", cycle, type(exc).__name__, exc)
                        history.append({
                            "cycle": cycle,
                            "timestamp_utc": utc_now_iso(),
                            "status": "error",
                            "error_type": type(exc).__name__,
                            "error_message": str(exc)[:500],
                        })

                    write_summary(summary_path, metadata, history)

                    if STOP_REQUESTED:
                        break

                    remaining = end_epoch - time.time()
                    if remaining <= 0:
                        break

                    sleep_for = min(args.interval, remaining)
                    slept = 0.0
                    while not STOP_REQUESTED and slept < sleep_for:
                        step = min(1.0, sleep_for - slept)
                        time.sleep(step)
                        slept += step

            finally:
                logging.info("Chiusura contesto e browser Playwright...")
                try:
                    context.close()
                    browser.close()
                except Exception as close_exc:
                    logging.debug("Errore durante la chiusura del browser: %s", close_exc)

    finally:
        write_summary(summary_path, metadata, history)
        logging.info("Run terminata. Riepilogo salvato in %s", summary_path)

    return 0


if __name__ == "__main__":
    sys.exit(main())
