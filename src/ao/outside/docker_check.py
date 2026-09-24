"""`ao docker-check`: prove the container setup works before any agent uses it (run by Alex).

1. Docker is running.
2. The pinned images are present (pulled if missing; pulling contacts Docker Hub / MCR).
3. A throwaway run gets its internal network and proxy.
4. A job container fetches a page through the proxy (must work), and the proxy logs it.
5. The same container tries to connect directly, without the proxy (must fail: the network has no route out).
6. The job container has no API keys in its environment.
Everything is removed afterwards. Prints a PASS/FAIL line per check.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from ao.outside.containers import DockerBackend, proxy_env, read_egress

PROBE_URL = "https://example.com/"


def run_check(cfg: Any, work_dir: Path, *, pull: bool = True, say=print) -> bool:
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
    if not all(ok for _, ok, _ in results):
        return _report(results, say)
    run_id = f"check-{int(time.time())}"
    run_dir = work_dir / run_id
    run_dir.mkdir(parents=True)
    try:
        backend.start_run(run_id, run_dir, key_secret="check-secret", openai_key=None)
        time.sleep(3)  # mitmproxy writes its CA on start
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
        leaked = [ln.split("=", 1)[0] for ln in env.stdout.splitlines() if "KEY" in ln.split("=", 1)[0].upper()
                  or "TOKEN" in ln.split("=", 1)[0].upper()]
        results.append(("no API keys inside the job container", not leaked, ", ".join(leaked) or "none"))
    finally:
        backend.stop_run(run_id)
    return _report(results, say)


def _report(results: list[tuple[str, bool, str]], say) -> bool:
    for name, ok, detail in results:
        say(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")
    ok = all(r[1] for r in results)
    say("DOCKER CHECK: " + ("PASS" if ok else "FAIL"))
    return ok
