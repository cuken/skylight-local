"""
Endpoint override registry for the Skylight self-hosting migration.

Each handler owns ONE endpoint. Anything without a handler falls through to
Skylight's real API untouched, so the app keeps working the whole time.

    from registry import handler

    @handler("GET", r"^/hq/categories$")
    def categories(ctx):
        return {"data": [...], "included": []}      # dict -> 200 JSON
        # or (status, dict) / (status, dict, headers)
        # or None -> fall through to upstream after all

`ctx` gives you: method, path, query(dict), body(parsed json/form/str),
headers(dict), frame(name from the path if present).
"""
import re, json

_ROUTES = []          # (method, compiled_regex, fn, name)

def handler(method, path_regex):
    def deco(fn):
        _ROUTES.append((method.upper(), re.compile(path_regex), fn, fn.__name__))
        return fn
    return deco

class Ctx:
    def __init__(self, method, path, query, body, headers):
        self.method, self.path = method, path
        self.query, self.body, self.headers = query, body, headers
        m = re.search(r"/hq/frames/([^/]+)", path)
        self.frame = m.group(1) if m else None
        self.match = None
    def __repr__(self):
        return f"<Ctx {self.method} {self.path}>"

def dispatch(method, path, query, body, headers):
    """Return (status, payload, headers) or None to proxy upstream."""
    for m, rx, fn, name in _ROUTES:
        if m != method.upper():
            continue
        mt = rx.match(path)
        if not mt:
            continue
        ctx = Ctx(method, path, query, body, headers)
        ctx.match = mt
        out = fn(ctx)
        if out is None:
            return None
        if isinstance(out, tuple):
            if len(out) == 2: return out[0], out[1], {}
            return out
        return 200, out, {}
    return None

def routes():
    return [(m, rx.pattern, name) for m, rx, _, name in _ROUTES]
