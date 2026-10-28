"""Per-round measurements. Pure stdlib, cheap enough to run every round.

Collapse shows as: distinct-n falls, and similarity between *different* agents' posts climbs
towards the similarity of one agent's own posts (the personas have washed out).
"""
import json
import re
from collections import Counter

from .store import kv_get

STOP = set(
    "a an and are as at be but by for from has have i if in is it its me my of on or our so "
    "that the their them there they this to was we were what who will with you your".split())


# Words every village post tends to contain. They would top the topic count and tell us nothing.
FILLER = STOP | set(
    "village let let's us everyone folks together all new one how do can should make get more "
    "about just also like what's it's i'm we're our".split())


def top_term(post_tokens):
    """The content word that appears in the most posts, and the share of posts it appears in."""
    counts = Counter(t for ts in post_tokens for t in {t for t in ts if t not in FILLER and len(t) > 2})
    if not counts or not post_tokens:
        return None, None
    term, n = counts.most_common(1)[0]
    return term, n / len(post_tokens)


def tokens(text):
    return [t for t in re.findall(r"[a-z']+", text.lower()) if t not in STOP]


def gini(xs):
    xs = sorted(xs)
    n, s = len(xs), sum(xs)
    if n == 0 or s == 0:
        return 0.0
    return sum((2 * (i + 1) - n - 1) * x for i, x in enumerate(xs)) / (n * s)


def mean(xs):
    return sum(xs) / len(xs) if xs else None


# A quoted title or name that starts with a capital: 'Storie in old clocks', "Til We Meet Again".
# Not preceded or followed by a letter, so the apostrophes in "village's" do not match.
QUOTED = re.compile(r"""(?<!\w)['"“‘]([A-Z][^'"“”‘’]{4,60}?)['"”’](?!\w)""")


def spread(db, min_agents=3, top=5):
    """Quoted phrases that three or more agents have used: the village's shared references.

    Reports who said it first, and how many agents now hold it in memory. A phrase that
    everyone remembers but nobody was told is a confabulation that became culture.
    """
    seen = {}
    for r in db.execute(
        "select p.round, a.handle, p.text from posts p join agents a on a.id=p.author "
        "where p.author>0 order by p.id"):
        for m in set(QUOTED.findall(r["text"])):
            e = seen.setdefault(re.sub(r"\s+", " ", m.strip().lower()), {
                "phrase": m.strip(), "authors": set(), "posts": 0,
                "first_round": r["round"], "first_by": r["handle"]})
            e["authors"].add(r["handle"])
            e["posts"] += 1
    memories = [r[0].lower() for r in db.execute("select memory from agents where id>0")]
    best = sorted((e for e in seen.values() if len(e["authors"]) >= min_agents),
                  key=lambda e: (-len(e["authors"]), -e["posts"]))[:top]
    return [{
        "phrase": e["phrase"], "agents": len(e["authors"]), "posts": e["posts"],
        "first_round": e["first_round"], "first_by": e["first_by"],
        "in_memory": sum(1 for m in memories if e["phrase"].lower() in m),
    } for e in best]


def compute(db, rnd, window=60):
    posts = db.execute(
        "select author, text from posts where author>0 order by id desc limit ?", (window,)
    ).fetchall()
    toks = [tokens(p["text"]) for p in posts]
    flat = [t for ts in toks for t in ts]
    bigrams = [b for ts in toks for b in zip(ts, ts[1:])]
    sets = [set(ts) for ts in toks]
    within, cross = [], []
    for i in range(len(sets)):
        for j in range(i + 1, len(sets)):
            union = sets[i] | sets[j]
            if union:
                same = posts[i]["author"] == posts[j]["author"]
                (within if same else cross).append(len(sets[i] & sets[j]) / len(union))

    ids = [r[0] for r in db.execute("select id from agents where id>0")]
    followers = Counter({i: 0 for i in ids})
    edges = set()
    for r in db.execute("select src, dst from follows"):
        edges.add((r["src"], r["dst"]))
        followers[r["dst"]] += 1
    mutual = sum(1 for a, b in edges if (b, a) in edges)
    replies = Counter({i: 0 for i in ids})
    for r in db.execute(
        "select p.author from posts c join posts p on c.parent=p.id "
        "where c.author>0 and p.author>0 and c.author!=p.author"):
        replies[r[0]] += 1
    liked = Counter({i: 0 for i in ids})
    for r in db.execute(
        "select p.author from likes l join posts p on p.id=l.post where p.author>0"):
        liked[r[0]] += 1

    mix, bad, errors, ms, ptok = Counter(), 0, 0, [], []
    for r in db.execute(
        "select kind, payload from events where round=? and kind in ('act','invalid','error')",
        (rnd,)):
        p = json.loads(r["payload"])
        if r["kind"] == "act":
            mix[p["action"]] += 1
            ms.append(p.get("ms", 0))
            ptok.append(p.get("prompt_tokens", 0))
        elif r["kind"] == "invalid":
            bad += 1
        else:
            errors += 1
    turns = sum(mix.values()) + bad + errors

    topic, topic_share = top_term(toks)
    out = {
        "round": rnd,
        "top_term": topic,
        "top_term_share": topic_share,
        "posts": db.execute("select count(*) from posts where author>0").fetchone()[0],
        "distinct1": len(set(flat)) / len(flat) if flat else None,
        "distinct2": len(set(bigrams)) / len(bigrams) if bigrams else None,
        "within_sim": mean(within),
        "cross_sim": mean(cross),
        "follow_gini": gini(list(followers.values())),
        "reply_gini": gini(list(replies.values())),
        "like_gini": gini(list(liked.values())),
        "reciprocity": mutual / len(edges) if edges else None,
        "invalid_rate": (bad + errors) / turns if turns else None,
        "mix": dict(mix),
        "avg_ms": mean(ms),
        "avg_prompt_tokens": mean(ptok),
        "mem_chars": db.execute("select avg(length(memory)) from agents where id>0").fetchone()[0],
        "spread": spread(db),
    }
    cfg = kv_get(db, "config", {})
    if cfg.get("consensus"):
        quorum = cfg.get("quorum") or max(2, cfg.get("agents", 0) // 3)
        counts = [r[0] for r in db.execute(
            "select (select count(*) from endorsements e where e.proposal=p.id) from proposals p")]
        out["proposals"] = len(counts)
        out["agreed"] = sum(1 for c in counts if c >= quorum)
        out["endorsements"] = sum(counts)
        out["consensus_round"] = kv_get(db, "consensus_round")
    if cfg.get("polity"):
        from . import polity

        out["polity"] = polity.stats(db)
    return out


def store(db, rnd):
    out = compute(db, rnd)
    db.execute(
        "insert into metrics(round, payload) values(?,?) "
        "on conflict(round) do update set payload=excluded.payload",
        (rnd, json.dumps(out)))
    db.commit()
    return out
