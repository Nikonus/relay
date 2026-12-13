"""Post-deployment smoke test. Prints PASS/FAIL per check and exits non-zero on any failure.

    python scripts/smoke.py --api https://api.example.com --key rl_... --model mock-small \
        [--console https://console.example.com --email you@example.com --password ...]

Run it against a deployed URL and keep the output as evidence. It sends one tiny request per check and
never prints keys, passwords or response bodies beyond short status summaries.
"""

from __future__ import annotations

import argparse
import sys

import httpx

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += 0 if ok else 1
    print(f"{'PASS' if ok else 'FAIL'}  {name}{(' - ' + detail) if detail else ''}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--model", default="mock-small")
    ap.add_argument("--console")
    ap.add_argument("--email")
    ap.add_argument("--password")
    a = ap.parse_args()
    auth = {"Authorization": f"Bearer {a.key}"}
    chat = {"model": a.model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 16}

    with httpx.Client(base_url=a.api.rstrip("/"), timeout=60, follow_redirects=False) as api:
        r = api.get("/health/live")
        check("liveness", r.status_code == 200, f"HTTP {r.status_code}")
        r = api.get("/health/ready")
        check("readiness", r.status_code == 200, f"HTTP {r.status_code}")
        check("no key is rejected", api.post("/v1/chat/completions", json=chat).status_code == 401)
        r = api.get("/v1/models", headers=auth)
        ids = [m["id"] for m in r.json().get("data", [])] if r.status_code == 200 else []
        check("models list", r.status_code == 200 and a.model in ids, f"{len(ids)} aliases")
        r = api.post("/v1/chat/completions", json=chat, headers=auth)
        ok = r.status_code == 200 and bool(r.json().get("choices"))
        check(
            "chat completion",
            ok,
            f"HTTP {r.status_code}, request {r.headers.get('x-request-id', 'n/a')}",
        )
        with api.stream(
            "POST", "/v1/chat/completions", json={**chat, "stream": True}, headers=auth
        ) as s:
            body = "".join(s.iter_text())
            check(
                "streaming completion",
                s.status_code == 200 and body.rstrip().endswith("[DONE]"),
                f"HTTP {s.status_code}",
            )
        h = api.get("/health/live").headers
        check(
            "security headers",
            h.get("x-content-type-options") == "nosniff"
            and "no-referrer" in h.get("referrer-policy", ""),
        )
        check(
            "docs are not exposed",
            api.get("/docs").status_code == 404 and api.get("/openapi.json").status_code == 404,
        )
        check("admin requires a session", api.get("/admin/me").status_code == 401)

    if a.console:
        with httpx.Client(base_url=a.console.rstrip("/"), timeout=60) as web:
            for path in ("/login", "/terms", "/privacy"):
                check(f"console {path}", web.get(path).status_code == 200)
            check(
                "console CSP present",
                "frame-ancestors" in web.get("/login").headers.get("content-security-policy", ""),
            )
            if a.email and a.password:
                r = web.post("/admin/auth/login", json={"email": a.email, "password": a.password})
                check(
                    "console sign-in through the proxy",
                    r.status_code == 200 and "relay_session" in web.cookies,
                )
                if r.status_code == 200:
                    check("overview via proxy", web.get("/admin/overview").status_code == 200)
                    web.post("/admin/auth/logout", headers={"X-CSRF-Token": r.json()["csrf_token"]})
                    check("session ends after sign-out", web.get("/admin/me").status_code == 401)

    print("RESULT:", "ALL PASSED" if failures == 0 else f"{failures} FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
