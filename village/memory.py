"""Memory compaction.

An agent keeps one short text, `memory`. Every few turns the model rewrites it from the old
text plus what happened since: what the agent did, who replied, who followed or liked. The
prompt then holds the compact memory and a fresh timeline, not the history.
"""
import json

from .actions import clean, strip_think
from .prompt import snippet
from .store import log_event

SYSTEM = (
    "You keep the private diary of a village resident. You rewrite it so that it stays short "
    "and keeps what matters: names, post numbers, promises, plans and opinions."
)


def trim(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > limit // 2 else cut.rstrip()


def since(db, ag):
    """What happened to and around this agent since its last compaction, as lines."""
    me, step = ag["id"], ag["mem_step"]
    lines = []
    for r in db.execute(
        "select payload from events where agent=? and kind='act' and step>? order by id",
        (me, step)):
        a = json.loads(r["payload"])
        if a["action"] in ("post", "reply"):
            to = f" to #{a['target']}" if a["action"] == "reply" else ""
            lines.append(f'you wrote{to}: "{snippet(a["text"], 120)}"')
        elif a["action"] == "like":
            lines.append(f"you liked post #{a['target']}")
        elif a["action"] == "propose":
            lines.append(f'you proposed for the shared list: "{snippet(a["text"], 100)}"')
        elif a["action"] == "endorse":
            lines.append(f"you endorsed list item {a['target']}")
        elif a["action"] == "follow":
            row = db.execute("select handle from agents where id=?", (a["target"],)).fetchone()
            lines.append(f"you followed @{row['handle'] if row else a['target']}")
        elif a["action"] == "run":
            lines.append(f'you stood for the council: "{snippet(a["text"], 100)}"')
        elif a["action"] == "vote_candidate":
            row = db.execute("select handle from agents where id=?", (a["target"],)).fetchone()
            lines.append(f"you voted for @{row['handle'] if row else a['target']} in the election")
        elif a["action"] == "propose_motion":
            lines.append(f'you proposed a motion on {a.get("motion")} -> {a["target"]}: "{snippet(a["text"], 100)}"')
        elif a["action"] in ("motion_yes", "motion_no"):
            lines.append(f"you voted {a['action'][7:]} on motion {a['target']}")
        elif a["action"] == "appoint":
            row = db.execute("select handle from agents where id=?", (a["target"],)).fetchone()
            lines.append(f"you appointed @{row['handle'] if row else a['target']} to the council")
        elif a["action"] == "offer_lease":
            row = db.execute("select handle from agents where id=?", (a["target"],)).fetchone()
            lines.append(f"you offered @{row['handle'] if row else a['target']} {a.get('plots')} plot(s) for {a.get('price')} coins a round")
        elif a["action"] == "accept_lease":
            lines.append(f"you took lease {a['target']}")
    for r in db.execute("select payload from events where kind='polity' and step>? order by id desc limit 4", (step,)):
        lines.append(json.loads(r["payload"])["summary"])
    for r in db.execute(
        "select a.handle, c.text, p.id from posts c join posts p on c.parent=p.id "
        "join agents a on a.id=c.author where p.author=? and c.author!=? and c.step>?",
        (me, me, step)):
        lines.append(f'@{r["handle"]} replied to your post #{r["id"]}: "{snippet(r["text"], 120)}"')
    n = db.execute(
        "select count(*) from likes l join posts p on p.id=l.post where p.author=? and l.step>?",
        (me, step)).fetchone()[0]
    if n:
        lines.append(f"{n} like(s) on your posts")
    for r in db.execute(
        "select a.handle from follows f join agents a on a.id=f.src where f.dst=? and f.step>?",
        (me, step)):
        lines.append(f"@{r['handle']} started following you")
    return lines


def compact(db, llm, cfg, ag, step, rnd):
    lines = since(db, ag)
    limit = cfg.memory_chars
    happened = [f"- {x}" for x in lines] or ["- nothing"]
    user = "\n".join([
        f"You are @{ag['handle']}. {json.loads(ag['persona'])['text']}",
        f"Your private goal: {ag['goal']}",
        "",
        "Your current memory:",
        ag["memory"] or "(empty)",
        "",
        "What happened since:",
        *happened,
        "",
        f"Rewrite your memory in the first person, at most {limit} characters. "
        "Keep names, post numbers, promises, plans and opinions that still matter. "
        "Drop the rest. Use only people and facts named above: do not invent anything. "
        "Output only the new memory.",
    ])
    fallback = False
    try:
        out = llm.complete(
            [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            schema=None, max_tokens=max(60, limit // 3), temperature=0.3)
        text = clean(strip_think(out.text))
    except Exception as e:  # a failed compaction must not stop the world
        text, fallback = "", True
        log_event(db, step, rnd, ag["id"], "error", {"where": "memory", "error": str(e)[:200]})
    if not text:
        fallback = True
        text = clean(f"{ag['memory']} " + " ".join(lines))
        text = text[-limit:]
    text = trim(text, limit)
    db.execute(
        "update agents set memory=?, mem_step=?, acts_at_mem=acts where id=?",
        (text, step, ag["id"]))
    db.commit()
    log_event(db, step, rnd, ag["id"], "memory", {"chars": len(text), "text": text, "fallback": fallback})
