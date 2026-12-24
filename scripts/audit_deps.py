"""Print upload date, project URLs and summary for every pinned package.

Usage: python scripts/audit_deps.py backend/requirements.txt [--max-age-days N]
A quick human check against typosquats and freshly-published (possibly
compromised) releases. Requires network access to pypi.org.
"""
import json, re, sys, urllib.request
from datetime import datetime, timezone

path = sys.argv[1]
pins = re.findall(r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([^\s\\]+)", open(path).read(), re.M)
now = datetime.now(timezone.utc)
for name, ver in pins:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{ver}/json", timeout=20) as r:
        d = json.load(r)
    info = d["info"]
    times = [u["upload_time_iso_8601"] for u in d["urls"]]
    first = min(times) if times else "?"
    age = (now - datetime.fromisoformat(first.replace("Z", "+00:00"))).days if times else -1
    urls = info.get("project_urls") or {}
    src = urls.get("Source") or urls.get("Repository") or urls.get("Homepage") or info.get("home_page") or next(iter(urls.values()), "")
    print(f"{name:20} {ver:12} {age:4}d  {src[:60]:60} {(info.get('summary') or '')[:50]}")
