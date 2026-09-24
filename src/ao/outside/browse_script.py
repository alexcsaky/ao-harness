"""Runs INSIDE the browser container (Playwright image), one call per page. Written by us; no agent loop.

Read-only by construction:
  - every request goes through the run's logging proxy;
  - only GET and HEAD requests leave; anything else (form posts, beacons, fetch/XHR writes) is aborted;
  - WebSockets are closed, service workers blocked, downloads refused, permissions denied, WebRTC kept off
    non-proxied UDP;
  - after our one navigation, the page may not navigate the main frame anywhere else.
Prints one JSON object: final URL, status, title, visible text, and the full request log. A screenshot is saved
to the mounted workspace (the harness logs it; the agent never sees it).
Usage: python ao_browse.py '<json: {"url", "wait_for_text", "shot", "caller", "proxy"}>'
"""

import json
import sys

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

ALLOWED = ("GET", "HEAD")


def main() -> None:
    a = json.loads(sys.argv[1])
    log, state = [], {"navigated": False, "started": False}
    out = {"url": a["url"], "final_url": None, "status": None, "title": "", "text": "", "requests": log,
           "error": None}
    with sync_playwright() as p:
        browser = p.chromium.launch(
            proxy={"server": a["proxy"], "username": a["caller"], "password": "x"},
            args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-background-networking"])
        ctx = browser.new_context(service_workers="block", accept_downloads=False, ignore_https_errors=True,
                                  permissions=[], java_script_enabled=True)

        def route(r):
            req = r.request
            entry = {"method": req.method, "url": req.url[:500], "type": req.resource_type}
            main_nav = req.is_navigation_request() and req.frame == page.main_frame
            if req.method not in ALLOWED:
                entry["blocked"] = "method"
                log.append(entry)
                return r.abort()
            if req.is_navigation_request() and req.frame.parent_frame is None and req.frame.page != page:
                entry["blocked"] = "popup"
                log.append(entry)
                return r.abort()
            if main_nav:
                # Only our one navigation, and the server redirects that answer it. Anything else (a script
                # sending the page elsewhere, before or after it loads) is refused.
                ours = not state["started"] or (req.redirected_from is not None and not state["navigated"])
                state["started"] = True
                if not ours:
                    entry["blocked"] = "navigation not started by the harness"
                    log.append(entry)
                    return r.abort()
            log.append(entry)
            return r.continue_()

        ctx.route("**/*", route)
        ctx.route_web_socket("**/*", lambda ws: (log.append({"method": "WEBSOCKET", "url": ws.url[:500],
                                                               "blocked": "websocket"}), ws.close()))
        page = ctx.new_page()
        # Popups and new windows are closed at once (they would be navigations we did not start).
        ctx.on("page", lambda popup: (log.append({"method": "POPUP", "url": popup.url[:500], "blocked": "popup"}),
                                      popup.close()))
        page.on("download", lambda d: (log.append({"method": "DOWNLOAD", "url": d.url[:500], "blocked": "download"}),
                                       d.cancel()))
        try:
            resp = page.goto(a["url"], wait_until="domcontentloaded", timeout=30000)
            state["navigated"] = True
            out["status"] = resp.status if resp else None
            try:
                if a.get("wait_for_text"):
                    page.get_by_text(a["wait_for_text"]).first.wait_for(timeout=10000)
                else:
                    page.wait_for_load_state("networkidle", timeout=8000)
            except PlaywrightError:
                pass  # take what has rendered
            out["final_url"], out["title"] = page.url, page.title()
            out["text"] = page.inner_text("body")
            if a.get("shot"):
                page.screenshot(path=a["shot"], full_page=False)
        except PlaywrightError as e:
            out["error"] = str(e).split("\n")[0][:300]
        browser.close()
    print(json.dumps(out))


if __name__ == "__main__":
    main()
