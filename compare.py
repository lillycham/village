"""Compare villages on their first N rounds, so runs of different lengths are like for like.

    python compare.py --rounds 20 label=path.db [label=path.db ...]

Read-only. Needs only the standard library.
"""
import argparse
import json
import re
import sqlite3
from collections import Counter

from village.metrics import gini, spread, top_term, tokens


def connect(path):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def kv(db, key, default=None):
    row = db.execute("select value from kv where key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def stats(db, n):
    """Everything about rounds 0..n-1, computed from the raw tables."""
    cfg = kv(db, "config", {})
    done = kv(db, "round", 0)
    last = min(n, done) - 1
    posts = db.execute(
        "select p.id, p.round, p.author, p.parent, p.text, a.handle from posts p "
        "join agents a on a.id=p.author where p.author>0 and p.round<=? order by p.id", (last,)).fetchall()
    agents = [r[0] for r in db.execute("select id from agents where id>0")]
    handles = {r["id"]: r["handle"] for r in db.execute("select id, handle from agents")}

    window = posts[-60:]
    toks = [tokens(p["text"]) for p in window]
    flat = [t for ts in toks for t in ts]
    bigr = [b for ts in toks for b in zip(ts, ts[1:])]
    sets = [set(ts) for ts in toks]
    within, cross = [], []
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            u = sets[i] | sets[j]
            if u:
                (within if window[i]["author"] == window[j]["author"] else cross).append(len(sets[i] & sets[j]) / len(u))
    mean = lambda xs: sum(xs) / len(xs) if xs else None
    term, share = top_term(toks)

    # Whole-run topic: the content word in the largest share of all posts.
    term_all, share_all = top_term([tokens(p["text"]) for p in posts])

    # Graph, using events up to the round (follow rows carry a step, so use the step of the last round).
    last_step = db.execute("select max(step) from events where round<=?", (last,)).fetchone()[0] or 0
    followers = Counter({a: 0 for a in agents})
    edges = set()
    for r in db.execute("select src, dst from follows where step<=?", (last_step,)):
        edges.add((r["src"], r["dst"]))
        followers[r["dst"]] += 1
    replies = Counter({a: 0 for a in agents})
    parents = {p["id"]: p["author"] for p in posts}
    for p in posts:
        if p["parent"] in parents and parents[p["parent"]] > 0 and parents[p["parent"]] != p["author"]:
            replies[parents[p["parent"]]] += 1
    likes = Counter({a: 0 for a in agents})
    for r in db.execute("select p.author from likes l join posts p on p.id=l.post where l.step<=? and p.author>0", (last_step,)):
        likes[r[0]] += 1

    ev = db.execute("select kind, payload from events where round<=? and kind in ('act','invalid','error')", (last,)).fetchall()
    acts = [json.loads(r["payload"]) for r in ev if r["kind"] == "act"]
    bad = sum(1 for r in ev if r["kind"] != "act")
    mix = Counter(a["action"] for a in acts)

    slips = [p for p in posts if (m := re.search(r"\b(?:I['’]m|I am) @(\w+)", p["text"])) and m.group(1) != p["handle"]
             and m.group(1) in handles.values()]
    listed = {}
    if cfg.get("consensus"):
        quorum = cfg.get("quorum") or max(2, cfg.get("agents", 0) // 3)
        counts = [r[0] for r in db.execute(
            "select (select count(*) from endorsements e where e.proposal=p.id and e.step<=?) from proposals p "
            "where p.step<=?", (last_step, last_step))]
        listed = {"proposals": len(counts), "agreed": sum(1 for c in counts if c >= quorum),
                  "endorsements": sum(counts), "done_round": kv(db, "consensus_round")}

    sp = spread(db)  # over all posts: spread() has no round limit, so label it as such
    return {
        "rounds": last + 1, "posts": len(posts), "posters": len({p["author"] for p in posts}),
        "per_agent_posts": len(posts) / len(agents) if agents else 0,
        "top_term_window": f"{term} {share:.0%}" if term else "-",
        "top_term_all": f"{term_all} {share_all:.0%}" if term_all else "-",
        "distinct2": len(set(bigr)) / len(bigr) if bigr else None,
        "within_sim": mean(within), "cross_sim": mean(cross),
        "follow_gini": gini(list(followers.values())), "reply_gini": gini(list(replies.values())),
        "like_gini": gini(list(likes.values())),
        "reciprocity": sum(1 for a, b in edges if (b, a) in edges) / len(edges) if edges else None,
        "invalid_rate": bad / (bad + len(acts)) if (bad + len(acts)) else None,
        "mix": dict(mix.most_common()), "avg_s": mean([a["ms"] for a in acts]) / 1000 if acts else None,
        "avg_prompt_tokens": mean([a.get("prompt_tokens", 0) for a in acts]),
        "slips": len(slips), "spread": [(s["phrase"], s["agents"]) for s in sp[:3]],
        "list": listed,
    }


def fmt(v, kind="f2"):
    if v is None:
        return "-"
    if kind == "pct":
        return f"{v:.0%}"
    if kind == "int":
        return str(int(v))
    return f"{v:.2f}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=20)
    ap.add_argument("villages", nargs="+", help="label=path.db")
    args = ap.parse_args()
    cols = {}
    for item in args.villages:
        label, path = item.split("=", 1)
        cols[label] = stats(connect(path), args.rounds)

    rows = [
        ("rounds compared", "rounds", "int"), ("agent posts", "posts", "int"),
        ("agents who posted", "posters", "int"), ("posts per agent", "per_agent_posts", "f2"),
        ("top word, last 60 posts", "top_term_window", "s"), ("top word, all posts", "top_term_all", "s"),
        ("distinct-2 (phrasing)", "distinct2", "f2"), ("similarity, same agent", "within_sim", "f2"),
        ("similarity, between agents", "cross_sim", "f2"), ("gini: followers", "follow_gini", "f2"),
        ("gini: replies", "reply_gini", "f2"), ("gini: likes", "like_gini", "f2"),
        ("follow reciprocity", "reciprocity", "pct"), ("failed turns", "invalid_rate", "pct"),
        ("seconds per turn", "avg_s", "f2"), ("prompt tokens", "avg_prompt_tokens", "int"),
        ("identity slips", "slips", "int"),
    ]
    width = max(len(l) for l in cols) + 2
    print(f"{'':28}" + "".join(f"{l:>{max(width, 16)}}" for l in cols))
    for name, key, kind in rows:
        cells = [(c[key] if kind == "s" else fmt(c[key], kind)) for c in cols.values()]
        print(f"{name:28}" + "".join(f"{str(x):>{max(width, 16)}}" for x in cells))
    print()
    for label, c in cols.items():
        print(f"{label}: actions {c['mix']}")
        if c["list"]:
            print(f"{label}: list {c['list']}")
        print(f"{label}: shared quoted phrases (3+ agents, all posts): {c['spread'] or 'none'}")


if __name__ == "__main__":
    main()
