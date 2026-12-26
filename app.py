"""Fusion SQL Developer - simple Python backend.

Serves the UI and one JSON endpoint (/api) that implements the same actions the
UI used to send to Oracle APEX. All data (connections, scripts, snippets,
history) lives in one local file: data/store.json.

Run:  pip install -r requirements.txt  &&  python app.py   ->  http://127.0.0.1:5000
"""
import csv
import io
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

import fusion
import runner

DEMO = os.environ.get("SF_DEMO") == "1"  # SF_DEMO=1 -> fake data, no Fusion pod needed

ROOT = Path(__file__).parent
STORE = ROOT / "data" / "store.json"
LOCK = threading.Lock()
app = Flask(__name__, static_folder=str(ROOT / "static"), static_url_path="/static")


# ---------------------------------------------------------------- storage
def load():
    if STORE.exists():
        return json.loads(STORE.read_text(encoding="utf-8"))
    return {"conns": [], "scripts": [], "snips": [], "hist": []}


def save(db):
    STORE.parent.mkdir(exist_ok=True)
    STORE.write_text(json.dumps(db, indent=1), encoding="utf-8")


def new_id():
    return int(time.time() * 1000)


def now():
    return datetime.now().isoformat(timespec="seconds")


def find(items, id_):
    return next((x for x in items if x["id"] == id_), None)


def public_conn(c):
    """What the browser may see: never the password or the token."""
    out = {k: v for k, v in c.items() if k not in ("password", "token", "tokenExpires", "signinOrigin", "signinReady")}
    out["hasPassword"] = bool(c.get("password"))
    left = int(c.get("tokenExpires", 0) - time.time())
    if c.get("authType") == "SSO":
        out["signedIn"] = bool(c.get("token")) and left > 0
        if left > 0:
            out["expiresIn"] = left
        if c.get("signinReady"):
            folder = (c.get("folderPath") or "").rstrip("/") or f"/~{c.get('username')}/{fusion.HELPER_FOLDER}"
            out["signInPath"] = folder + "/" + fusion.SI_RP_NAME
    else:
        out["signedIn"] = False
    return out


# ---------------------------------------------------------------- actions
def conn_list(db, p, sql):
    return {"ok": True, "redirectUri": request.host_url + "oauth-callback",
            "user": "local", "connections": [public_conn(c) for c in db["conns"]]}


def conn_save(db, p, sql):
    c = find(db["conns"], p.get("conn")) if p.get("conn") else None
    if not c:
        c = {"id": new_id()}
        db["conns"].append(c)
    for k in ("name", "podUrl", "authType", "username", "folderPath", "sessionSetup",
              "clientId", "authzUrl", "tokenUrl", "scope"):
        if k in p:
            c[k] = p[k]
    if p.get("password"):
        c["password"] = p["password"]  # stored in data/store.json - keep that file private
    return {"ok": True, "id": c["id"]}


def conn_delete(db, p, sql):
    db["conns"] = [c for c in db["conns"] if c["id"] != p.get("conn")]
    return {"ok": True}


def sso_save(db, p, sql):
    """The sign-in page (or the bookmark) hands over a short-lived token; keep it with the connection."""
    c = find(db["conns"], p.get("conn"))
    if not c or c.get("authType") != "SSO":
        return {"ok": False, "error": "This connection is not set to browser sign-in."}
    origin, pod = (p.get("origin") or "").rstrip("/").lower(), (c.get("podUrl") or "").rstrip("/").lower()
    if not origin or origin != pod:  # a token only belongs to the pod it came from
        return {"ok": False, "error": f"That token came from {origin[:200]}, but this connection is for {pod}. Open the right pod and try again."}
    t = (sql or "").strip()
    if len(t) < 50 or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*", t):
        return {"ok": False, "error": "That does not look like a Fusion sign-in token."}
    secs = min(max(int(p.get("expiresIn") or 3000), 60), 86400)
    c["token"], c["tokenExpires"] = t, time.time() + secs
    if (p.get("principal") or "").strip():
        c["username"] = p["principal"].strip()[:255]
    return {"ok": True}


def hist_add(db, p, sql):
    db["hist"].insert(0, {"id": new_id(), "conn": p.get("connName"), "sql": sql, "rows": p.get("rows"),
                          "ms": p.get("ms"), "status": p.get("status"), "error": p.get("error"), "at": now()})
    del db["hist"][500:]
    return {"ok": True}


def hist_list(db, p, sql):
    return {"ok": True, "items": db["hist"]}


def hist_clear(db, p, sql):
    db["hist"] = []
    return {"ok": True}


def script_list(db, p, sql):
    return {"ok": True, "items": [{"id": s["id"], "name": s["name"], "updated": s["updated"]} for s in db["scripts"]]}


def script_get(db, p, sql):
    s = find(db["scripts"], p.get("conn"))
    return {"ok": True, "body": s["body"]} if s else {"ok": False, "error": "That script was not found."}


def script_save(db, p, sql):
    s = find(db["scripts"], p.get("conn"))
    if not s:
        s = {"id": new_id()}
        db["scripts"].append(s)
    s.update(name=p.get("name"), body=sql, updated=now())
    return {"ok": True, "id": s["id"]}


def script_delete(db, p, sql):
    db["scripts"] = [s for s in db["scripts"] if s["id"] != p.get("conn")]
    return {"ok": True}


def snip_list(db, p, sql):
    return {"ok": True, "items": db["snips"]}


def snip_save(db, p, sql):
    db["snips"].append({"id": new_id(), "title": p.get("title"), "body": sql})
    return {"ok": True}


def snip_delete(db, p, sql):
    db["snips"] = [s for s in db["snips"] if s["id"] != p.get("conn")]
    return {"ok": True}


def run(db, p, sql):
    conn = find(db["conns"], p.get("conn"))
    start, end = int(p.get("from", 0)), int(p.get("to", 99))
    t0 = time.time()
    if DEMO:
        try:
            cols, rows, ms, trace = runner.run_query(conn, sql or "", start, end)
        except runner.QueryError as e:
            return {"ok": False, "error": str(e)}
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        w.writerows(rows)
        return {"ok": True, "ms": ms, "trace": trace, "csv": buf.getvalue()}
    if not conn:
        return {"ok": False, "error": "Choose a connection first (top right)."}
    if not re.match(r"(?is)^\s*(--[^\n]*\n|/\*.*?\*/|\s)*(select|with)\b", sql or ""):
        return {"ok": False, "error": "Only SELECT / WITH statements are supported on Fusion (read-only)."}
    trace = []
    try:
        text, unpaged = fusion.run(conn, sql, start, end, trace)
    except fusion.FusionError as e:
        return {"ok": False, "error": str(e), "code": e.code, "trace": trace}
    out = {"ok": True, "ms": int((time.time() - t0) * 1000), "csv": text, "delim": "|", "trace": trace}
    if unpaged:
        out["unpaged"] = True
    return out


def helper_install(db, p, sql):
    """'Check connection': create the helper report in BI Publisher, then test it."""
    if DEMO:
        return {"ok": True, "path": "/~demo/FusionSQL/FusionSQL_Report.xdo"}
    conn = find(db["conns"], p.get("conn"))
    if not conn:
        return {"ok": False, "error": "Save the connection first."}
    origin = (p.get("appOrigin") or "").rstrip("/")
    if fusion.valid_origin(origin):
        conn["signinOrigin"] = origin
    trace = []
    try:
        path = fusion.install_helper(conn, trace)
    except fusion.FusionError as e:
        return {"ok": False, "error": str(e), "code": e.code, "trace": trace}
    return {"ok": True, "path": path, "trace": trace}


def unsupported(db, p, sql):
    return {"ok": False, "error": "Not available in this version: " + str(p.get("action"))}


ACTIONS = {f.__name__: f for f in (conn_list, conn_save, conn_delete, hist_add, hist_list, hist_clear,
                                   script_list, script_get, script_save, script_delete,
                                   snip_list, snip_save, snip_delete, run, helper_install, sso_save)}
# OAuth (admin-registered app) is not part of this version; use Local or SSO
for a in ("oauth_url", "oauth_finish"):
    ACTIONS[a] = unsupported


# ---------------------------------------------------------------- routes
@app.post("/api")
def api():
    # Only our own page may call this: a JSON content type forces a CORS preflight, and Origin/Host must be local.
    host = request.host.split(":")[0]
    origin = request.headers.get("Origin")
    if not request.is_json or host not in ("127.0.0.1", "localhost") or (origin and origin != request.host_url.rstrip("/")):
        return jsonify({"ok": False, "error": "Request refused."}), 403
    body = request.get_json()
    p, sql = body.get("params") or {}, body.get("sql")
    fn = ACTIONS.get(p.get("action"), unsupported)
    with LOCK:
        db = load()
        try:
            out = fn(db, p, sql)
        except Exception as e:  # keep the UI alive, show the message
            return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"})
        save(db)
    return jsonify(out)


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
