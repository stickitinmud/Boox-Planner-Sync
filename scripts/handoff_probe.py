#!/usr/bin/env python3
"""Handoff transport probe: PUT a schema-1 manifest to Nextcloud, read it back,
compare hashes. Makes no Microsoft call. Run from the repo root."""
import base64, hashlib, json, pathlib, urllib.parse, urllib.request, urllib.error

env = {}
for raw in pathlib.Path(".env").read_text().splitlines():
    line = raw.strip()
    if line and not line.startswith("#") and "=" in line:
        k, _, v = line.partition("=")
        env[k.strip()] = v.strip().strip('"').strip("'")

base = env["BPS_WEBDAV_URL"].rstrip("/")
rel = "Handoff/planner/_probe/manifest.json"
target = base + "/" + urllib.parse.quote(rel)
auth = "Basic " + base64.b64encode(
    (env["BPS_WEBDAV_USER"] + ":" + env["BPS_WEBDAV_PASSWORD"]).encode()).decode()

def go(url, method="GET", data=None):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", auth)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    return urllib.request.urlopen(req, timeout=60)

manifest = {
    "schema": 1, "planner": "2027z",
    "source_etag": "probe00000000000000000000000000ff",
    "generated_at": "PROBE",
    "tz_iana": env.get("BPS_GOOGLE_TIMEZONE", "Europe/Berlin"),
    "objects": [
        {"uid": "probe-allday@boox-planner-sync", "kind": "event", "op": "create",
         "all_day": True, "subject": "PROBE - not real", "start_date": "2027-01-04",
         "end_date": "2027-01-05", "known_graph_id": None},
        {"uid": "probe-timed@boox-planner-sync", "kind": "event", "op": "create",
         "all_day": False, "subject": "PROBE block", "start_local": "2027-01-04T15:00:00",
         "end_local": "2027-01-04T16:00:00", "known_graph_id": None},
        {"uid": "probe-task@boox-planner-sync", "kind": "task", "op": "create",
         "title": "PROBE task", "due_date": "2027-01-04", "force_duplicate": False,
         "known_graph_id": None},
    ],
    "retire": [],
}
body = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()

for parent in ["Handoff", "Handoff/planner", "Handoff/planner/_probe"]:
    try:
        go(base + "/" + urllib.parse.quote(parent), "MKCOL").read()
        print("created", parent)
    except urllib.error.HTTPError as exc:
        print("mkdir skip", parent, exc.code)

try:
    with go(target, "PUT", body) as resp:
        print("PUT status", resp.status)
    with go(target) as resp:
        back = resp.read()
except urllib.error.HTTPError as exc:
    print("PROBE FAIL HTTP", exc.code, exc.reason)
    print("body:", exc.read()[:400].decode("utf-8", "replace"))
    raise SystemExit(1)

want, got = hashlib.sha256(body).hexdigest(), hashlib.sha256(back).hexdigest()
print("sent", len(body), "B  sha", want[:12])
print("read", len(back), "B  sha", got[:12])
print("PROBE PASS" if want == got else "PROBE FAIL - bytes differ")
