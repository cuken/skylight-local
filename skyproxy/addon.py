"""
mitmproxy addon: record every Skylight API call, and serve locally any endpoint
that has a handler registered. Everything else proxies through untouched.

  mitmdump -s addon.py --listen-port 8888 --set confdir=~/.mitmproxy-sky
"""
import json, os, sys, time, urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import registry
import handlers            # noqa: F401  (importing registers the handlers)

from mitmproxy import http

REC = os.path.join(HERE, "recordings.jsonl")
HOSTS = ("ourskylight.com",)
STATS = {"proxied": 0, "served": 0}


def _parse_body(raw, ctype):
    if not raw:
        return None
    if "json" in (ctype or ""):
        try: return json.loads(raw)
        except Exception: return raw
    if "form-urlencoded" in (ctype or ""):
        return dict(urllib.parse.parse_qsl(raw))
    try: return json.loads(raw)
    except Exception: return raw


def request(flow: http.HTTPFlow):
    if not any(h in flow.request.pretty_host for h in HOSTS):
        return
    path = flow.request.path.split("?")[0]
    body = _parse_body(flow.request.get_text(strict=False),
                       flow.request.headers.get("content-type", ""))
    out = registry.dispatch(
        flow.request.method, path, dict(flow.request.query), body,
        dict(flow.request.headers))
    if out is None:
        return                                   # -> upstream
    status, payload, extra = out
    data = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
    hdrs = {"content-type": "application/json", "x-served-by": "skyproxy"}
    hdrs.update(extra or {})
    flow.response = http.Response.make(status, data, hdrs)
    STATS["served"] += 1
    print(f"[LOCAL] {flow.request.method:6} {status} {path}", flush=True)


def response(flow: http.HTTPFlow):
    if not any(h in flow.request.pretty_host for h in HOSTS):
        return
    served = flow.response.headers.get("x-served-by") == "skyproxy"
    if not served:
        STATS["proxied"] += 1
    path = flow.request.path.split("?")[0]
    rec = {
        "ts": time.time(), "served_locally": served,
        "method": flow.request.method, "path": path,
        "query": dict(flow.request.query),
        "req_body": _parse_body(flow.request.get_text(strict=False),
                                flow.request.headers.get("content-type", "")),
        "status": flow.response.status_code,
        "resp_body": _parse_body(flow.response.get_text(strict=False),
                                 flow.response.headers.get("content-type", "")),
    }
    with open(REC, "a") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    if not served:
        print(f"[up   ] {flow.request.method:6} {flow.response.status_code} {path}", flush=True)


def load(loader):
    print("=" * 62, flush=True)
    print("skyproxy — recording reverse-proxy", flush=True)
    r = registry.routes()
    if r:
        print(f"{len(r)} endpoint(s) served LOCALLY:", flush=True)
        for m, pat, name in r:
            print(f"    {m:6} {pat:38} -> {name}()", flush=True)
    else:
        print("no local handlers yet — everything proxies upstream", flush=True)
    print("=" * 62, flush=True)


def done():
    print(f"\n[skyproxy] served={STATS['served']} proxied={STATS['proxied']}", flush=True)
