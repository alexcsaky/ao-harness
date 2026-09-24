"""`ao docker-check`: prove the container setup works before any agent uses it (run by Alex).

1. Docker is running.
2. The pinned images are present (pulled if missing; pulling contacts Docker Hub / MCR).
3. A throwaway run gets its internal network and proxy.
4. A job container fetches a page through the proxy (must work), and the proxy logs it.
5. The same container tries to connect directly, without the proxy (must fail: the network has no route out).
6. The job container has no API keys in its environment.
7. The browser container reads a page, and a page that tries to POST a form has the POST blocked.
Everything is removed afterwards. Prints a PASS/FAIL line per check.
"""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path
from typing import Any

from ao.outside.containers import PROXY_NAME, PROXY_PORT, DockerBackend, proxy_env, read_egress

PROBE_URL = "https://example.com/"


def run_check(cfg: Any, work_dir: Path, *, pull: bool = True, build_codex: bool = False, say=print) -> bool:
    backend = DockerBackend(cfg)
    results: list[tuple[str, bool, str]] = []
    problem = backend.available()
    results.append(("Docker is running", problem is None, problem or "ok"))
    if problem:
        return _report(results, say)
    for image in (cfg.proxy_image, cfg.job_image):
        present = backend.image_digest(image) is not None
        if not present and pull:
            say(f"pulling {image} ...")
            backend.client.images.pull(image)
            present = backend.image_digest(image) is not None
        results.append((f"image {image}", present, backend.image_digest(image) or "missing"))
    dockerfiles = Path(__file__).resolve().parents[3] / "docker"
    if backend.image_digest(cfg.browser_image) is None and not _local_image(backend, cfg.browser_image):
        say(f"building {cfg.browser_image} from browser.Dockerfile (Playwright image + the pinned Python package) ...")
        backend.client.images.build(path=str(dockerfiles), dockerfile="browser.Dockerfile", tag=cfg.browser_image, rm=True)
    out = backend.client.containers.run(cfg.browser_image, ["python", "-c", "import playwright, importlib.metadata as m;"
                                        "print('playwright', m.version('playwright'))"], remove=True).decode().strip()
    results.append((f"image {cfg.browser_image}", out.startswith("playwright 1.63"), out[:80]))
    if build_codex:
        dockerfile = Path(__file__).resolve().parents[3] / "docker" / "codex.Dockerfile"
        say(f"building {cfg.codex_image} from {dockerfile.name} (downloads Node and the pinned Codex CLI) ...")
        backend.client.images.build(path=str(dockerfile.parent), dockerfile=dockerfile.name, tag=cfg.codex_image, rm=True)
        out = backend.client.containers.run(cfg.codex_image, ["codex", "--version"], remove=True).decode().strip()
        results.append((f"image {cfg.codex_image} (Codex CLI)", "0.156.1" in out, out[:80]))
    if not all(ok for _, ok, _ in results):
        return _report(results, say)
    run_id = f"check-{int(time.time())}"
    run_dir = work_dir / run_id
    run_dir.mkdir(parents=True)
    try:
        backend.start_run(run_id, run_dir, openai_key=None)  # waits for the proxy's CA certificate
        cid = backend.start_container(run_id, "J0", image=cfg.job_image, workspace=run_dir / "work",
                                      env=proxy_env("J0"))
        via = backend.exec(cid, ["python", "-c", f"import urllib.request;print(urllib.request.urlopen('{PROBE_URL}',"
                                                 "timeout=20).status)"], timeout=40)
        results.append(("job reaches the web through the proxy", via.exit_code == 0 and "200" in via.stdout,
                        (via.stdout + via.stderr).strip()[-200:]))
        time.sleep(1)
        entries, _ = read_egress(run_dir, 0)
        logged = [e for e in entries if e.get("caller") == "J0" and e.get("host") == "example.com"]
        results.append(("the proxy logged it, naming the caller", bool(logged), f"{len(entries)} log line(s)"))
        direct = backend.exec(cid, ["python", "-c", "import os,urllib.request;[os.environ.pop(k,None) for k in "
                                                    "list(os.environ) if 'proxy' in k.lower()];"
                                                    f"urllib.request.urlopen('{PROBE_URL}',timeout=10)"], timeout=30)
        results.append(("a direct connection (no proxy) is impossible", direct.exit_code != 0,
                        (direct.stderr.strip().splitlines() or ["blocked"])[-1][:200]))
        env = backend.exec(cid, ["env"], timeout=10)
        public = {"GPG_KEY"}  # the python image's public release-signing key fingerprint, not a secret
        names = [ln.split("=", 1)[0] for ln in env.stdout.splitlines()]
        leaked = [n for n in names if n not in public and ("KEY" in n.upper() or "TOKEN" in n.upper()
                                                           or "SECRET" in n.upper())]
        results.append(("no API keys inside the job container", not leaked, ", ".join(leaked) or "none"))
        bws = run_dir / "browser"
        bws.mkdir()
        shutil.copyfile(Path(__file__).with_name("browse_script.py"), bws / "ao_browse.py")
        post_page = "data:text/html,<form method=post action='https://example.com/'></form><script>document.forms[0].submit()</script>"
        bid = backend.start_container(run_id, "browser", image=cfg.browser_image, workspace=bws, env=proxy_env("browser"),
                                      user="pwuser")
        for label, url, want in (("the browser reads a page", PROBE_URL, "Example Domain"),
                                 ("a page's form POST is blocked", post_page, None)):
            call = {"url": url, "wait_for_text": None, "shot": None, "caller": "browser",
                    "proxy": f"http://{PROXY_NAME}:{PROXY_PORT}"}
            r = backend.exec(bid, ["python", "/work/ao_browse.py", json.dumps(call)], timeout=90)
            try:
                got = json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                results.append((label, False, (r.stderr or "no output")[-200:]))
                continue
            if want:
                results.append((label, want in (got.get("text") or ""), (got.get("title") or got.get("error") or "")[:80]))
            else:
                posts = [q for q in got.get("requests", []) if q.get("method") == "POST"]
                results.append((label, bool(posts) and all(q.get("blocked") for q in posts),
                                f"{len(posts)} POST(s), all blocked" if posts else "no POST seen"))
    finally:
        backend.stop_run(run_id)
    return _report(results, say)


def _local_image(backend: DockerBackend, image: str) -> bool:
    """Locally built images have no registry digest; check they exist at all."""
    try:
        backend.client.images.get(image)
        return True
    except Exception:
        return False


def _report(results: list[tuple[str, bool, str]], say) -> bool:
    for name, ok, detail in results:
        say(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    ok = all(r[1] for r in results)
    say("DOCKER CHECK: " + ("PASS" if ok else "FAIL"))
    return ok
