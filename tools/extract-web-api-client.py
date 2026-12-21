import json, re
src = open("index-5adade4455f7f250dcdeee42edfe4481.js", encoding="utf-8", errors="replace").read()

# apisauce is the app's HTTP client. Every API call is
#   this.apisauce.<verb>(`<path>` [, <body>] [, <config>])
call = re.compile(r"apisauce\.(get|post|put|patch|delete)\(\s*`([^`]*)`([^\n]{0,90})")
rows = {}
for m in call.finditer(src):
    verb, path, tail = m.group(1).upper(), m.group(2), m.group(3)
    # normalise ${...} interpolations to {} so paths collapse
    norm = re.sub(r"\$\{[^}]*\}", "{}", path).lstrip("/")
    norm = norm.split("?")[0].rstrip("/")
    body = ""
    t = tail.lstrip()
    if t.startswith(","):
        inner = t[1:].strip()
        if inner.startswith("{"):
            keys = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*:", inner[:80])
            body = "{" + ",".join(dict.fromkeys(keys)) + "…}" if keys else "{…}"
        else:
            body = inner.split(")")[0][:26]
    rows.setdefault((verb, norm), set()).add(body)

print(f"{len(rows)} distinct method+path pairs in the app's API client\n")
for (verb, path), bodies in sorted(rows.items(), key=lambda kv: (kv[0][1], kv[0][0])):
    b = sorted(x for x in bodies if x)
    print(f"  {verb:<6} /{path:<52} {b[0] if b else ''}")
