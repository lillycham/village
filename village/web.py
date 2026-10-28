"""A read-mostly web view over the store. Plain JSON API, polled by one static page.

It binds to 127.0.0.1 only. The one write is pause/resume, and it refuses cross-origin posts.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .store import connect, kv_get, kv_set

INDEX = Path(__file__).parent / "static" / "index.html"


def one(q, key, default, cast=int):
    try:
        return cast(q[key][0])
    except (KeyError, ValueError, IndexError):
        return default


def state(db, q):
    last = db.execute(
        "select payload from events where kind in ('act','invalid') order by id desc limit 1"
    ).fetchone()
    return {
        "round": kv_get(db, "round", 0),
        "step": kv_get(db, "step", 0),
        "paused": kv_get(db, "paused", False),
        "world_goal": kv_get(db, "world_goal", ""),
        "config": kv_get(db, "config", {}),
        "agents": db.execute("select count(*) from agents where id>0").fetchone()[0],
        "posts": db.execute("select count(*) from posts").fetchone()[0],
        "last_ms": json.loads(last["payload"]).get("ms") if last else None,
        "problem": (db.execute(
            "select payload from events where kind='paused' order by id desc limit 1"
        ).fetchone() or [None])[0] if kv_get(db, "paused", False) else None,
    }


def feed(db, q):
    rows = db.execute(
        "select p.id, p.round, p.author, a.handle, p.parent, pa.handle as parent_handle, p.text, "
        "(select count(*) from likes l where l.post=p.id) as likes "
        "from posts p join agents a on a.id=p.author "
        "left join posts pp on pp.id=p.parent left join agents pa on pa.id=pp.author "
        "order by p.id desc limit ?", (one(q, "limit", 80),)).fetchall()
    return [dict(r) for r in rows]


def agents(db, q):
    out = []
    for r in db.execute("select * from agents where id>0 order by id"):
        p = json.loads(r["persona"])
        out.append({
            "id": r["id"], "handle": r["handle"], "persona": p["text"], "goal": r["goal"],
            "memory": r["memory"], "acts": r["acts"],
            "posts": db.execute("select count(*) from posts where author=?", (r["id"],)).fetchone()[0],
            "followers": db.execute("select count(*) from follows where dst=?", (r["id"],)).fetchone()[0],
            "following": db.execute("select count(*) from follows where src=?", (r["id"],)).fetchone()[0],
        })
    return out


def graph(db, q):
    return {
        "nodes": [dict(r) for r in db.execute(
            "select a.id, a.handle, (select count(*) from follows f where f.dst=a.id) as followers "
            "from agents a where a.id>0 order by a.id")],
        "follows": [[r["src"], r["dst"]] for r in db.execute("select src, dst from follows")],
        "replies": [[r["s"], r["d"], r["n"]] for r in db.execute(
            "select c.author as s, p.author as d, count(*) as n from posts c "
            "join posts p on c.parent=p.id where c.author>0 and p.author>0 and c.author!=p.author "
            "group by 1, 2")],
    }


def metrics(db, q):
    return [json.loads(r["payload"]) for r in db.execute("select payload from metrics order by round")]


def events(db, q):
    limit = one(q, "limit", 200)
    after = one(q, "after", None)
    if after is None:
        rows = db.execute(
            "select * from (select * from events order by id desc limit ?) order by id", (limit,))
    else:
        rows = db.execute("select * from events where id>? order by id limit ?", (after, limit))
    handles = {r["id"]: r["handle"] for r in db.execute("select id, handle from agents")}
    return [{
        "id": r["id"], "step": r["step"], "round": r["round"], "kind": r["kind"],
        "agent": r["agent"], "handle": handles.get(r["agent"]),
        "payload": json.loads(r["payload"]),
    } for r in rows]


def shared_list(db, q):
    cfg = kv_get(db, "config", {})
    quorum = cfg.get("quorum") or max(2, cfg.get("agents", 0) // 3)
    items = []
    for r in db.execute(
        "select p.id, p.round, a.handle, p.text from proposals p join agents a on a.id=p.author "
        "order by p.id"):
        endorsers = [x[0] for x in db.execute(
            "select a.handle from endorsements e join agents a on a.id=e.agent "
            "where e.proposal=? order by e.step", (r["id"],))]
        items.append({**dict(r), "endorsers": endorsers, "agreed": len(endorsers) >= quorum})
    return {"quorum": quorum, "size": cfg.get("list_size", 5),
            "done": kv_get(db, "consensus_round"), "items": items}


def polity_view(db, q):
    from . import polity

    return polity.api(db) if kv_get(db, "config", {}).get("polity") else {}


ROUTES = {
    "/api/polity": polity_view,
    "/api/state": state, "/api/feed": feed, "/api/agents": agents,
    "/api/graph": graph, "/api/metrics": metrics, "/api/events": events,
    "/api/list": shared_list,
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def db(self):
        local = self.server.local
        if not hasattr(local, "db"):
            local.db = connect(self.server.db_path)
        return local.db

    def send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            return self.send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
        route = ROUTES.get(url.path)
        if not route:
            return self.send(404, {"error": "not found"})
        self.send(200, route(self.db(), parse_qs(url.query)))

    def do_POST(self):
        if urlparse(self.path).path != "/api/control":
            return self.send(404, {"error": "not found"})
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self.send(403, {"error": "cross-origin"})
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        db = self.db()
        if "paused" in body:
            kv_set(db, "paused", bool(body["paused"]))
        self.send(200, state(db, {}))


def make_server(db_path, port=8700):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.db_path = db_path
    server.local = threading.local()
    server.daemon_threads = True
    return server
