"""Build one turn's prompt.

Layout, most stable first, so a server with prefix caching can reuse the front:
  system: rules and tool list (the same for everyone)
  user:   who you are, what you remember, what you see, what you did lately

Nothing else is kept between turns. The memory text and the timeline are rebuilt each time,
so the prompt stays about the same size however long the world runs.
"""
import json
import random

from .actions import action_schema

SYSTEM = """You are one resident of a small online village. Each turn you do exactly one thing, and you answer with a single JSON object and nothing else.

Fields:
  thought: one short private sentence about what you want.
  action: one of post, reply, like, follow, idle.
  target: for reply and like, the post number. For follow, the person's id. Otherwise 0.
  text: for post and reply, what you write (under 280 characters, in your own voice). Otherwise "".

Actions:
  post: write a new public post.
  reply: answer a post. Say something that goes with what it says.
  like: show you liked a post.
  follow: follow a person so you see their posts.
  idle: do nothing this turn.

Stay in character. Do not repeat what was already said, in your posts or in others'. Say something new, ask someone a question, or move the village goal forward."""

SYSTEM_LIST = """

The village keeps one shared list. You have two more actions:
  propose: put a new item on the list. target is 0, and text is a short title, a few words, like 'Tide Tables for Seafarers'. If a similar item is already there, proposing it counts as endorsing it.
  endorse: back an item that is already on the list. target is the item number, and text is "".
Prefer endorsing an item to proposing a similar one. Each person can propose only a few items. Show which items you back by endorsing them, not only by talking about them."""


SYSTEM_POLITY = """

The village governs itself through an elected council. Some of these actions appear only when the constitution allows them to you this turn:
  run: stand in the council election. text is your pitch to the voters.
  vote_candidate: vote for a candidate. target is the candidate's id.
  propose_motion: (council only) propose a change. "motion" names the rule, target is the new value, text is your reason.
  motion_yes, motion_no: vote on a motion. target is the motion number.
  appoint: (council only) fill an empty council seat. target is the citizen's id.
Read the constitution below before you act. The rules are enforced exactly as written, and they can be changed by the people the rules allow."""


SYSTEM_ECONOMY = """

Land. Your notebook is the only thing you keep word for word. It is made of plots, and plots are scarce:
  note: write a line in your notebook. text is the line. When the notebook is full, the oldest lines are erased.
  offer_lease: offer some of your plots for rent. "plots" is how many, "price" is coins per round, target is the citizen you offer them to.
  accept_lease: take a lease that was offered to you. target is the lease number. You pay the rent each round.
Motions about land (propose_motion, council only): grant (target is the number of plots, "to" is who gets them), enclose, buy_plots, office_plots, tax.
You get more plots by renting, by sitting on the council, or if the council gives them to you."""


def system_prompt(cfg):
    text = SYSTEM + SYSTEM_LIST if cfg.consensus else SYSTEM
    text = text + SYSTEM_POLITY if cfg.polity else text
    return text + SYSTEM_ECONOMY if cfg.economy else text


def list_items(db, me, cfg, limit=8):
    """The items to show: agreed ones first, then by support, then newest."""
    quorum = cfg.quorum_size()
    rows = db.execute(
        "select p.id, p.text, (select count(*) from endorsements e where e.proposal=p.id) as n, "
        "exists(select 1 from endorsements e where e.proposal=p.id and e.agent=?) as mine "
        "from proposals p", (me,)).fetchall()
    items = sorted((dict(r) for r in rows), key=lambda r: (r["n"] >= quorum, r["n"], r["id"]), reverse=True)
    return items[:limit]


def render_list(items, cfg, left=None):
    quorum = cfg.quorum_size()
    lines = [f"The shared list (an item is agreed at {quorum} endorsements; "
             f"the list is done at {cfg.list_size} agreed items"
             + (f"; you can propose {left} more" if left is not None else "") + "):"]
    if not items:
        return lines + ["(empty: use propose to start it)", ""]
    for i in items:
        you = " (you endorsed)" if i["mine"] else ""
        agreed = " AGREED" if i["n"] >= quorum else ""
        lines.append(f'item {i["id"]}: "{snippet(i["text"], 100)}" - {i["n"]} endorsed{you}{agreed}')
    return lines + [""]


def snippet(s, n):
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def sees_bulletin(db, cfg, me, rnd):
    """The latest bulletin, if it is still fresh and this agent is among those who get it.

    Who gets it is fixed by (seed, bulletin, agent), so a rerun sees the same news. The
    others hear it only when someone they follow, or who replies to them, talks about it.
    """
    row = db.execute("select id, round from posts where author=0 order by id desc limit 1").fetchone()
    if not row:
        return None
    if cfg.bulletin_ttl and rnd - row["round"] >= cfg.bulletin_ttl:
        return None
    lucky = random.Random(f"{cfg.seed}:{row['id']}:{me}").random() < cfg.bulletin_reach
    return row["id"] if lucky else None


def timeline(db, me, rng, k, cfg, rnd):
    """Pick the posts this agent sees: a fresh bulletin it received, the people it follows,
    replies to it, and a few random strangers so the graph can grow."""
    ids = set()

    def col(sql, *args):
        return [r[0] for r in db.execute(sql, args).fetchall()]

    ids |= {sees_bulletin(db, cfg, me, rnd)} - {None}
    ids |= set(col(
        "select p.id from posts p join follows f on f.dst=p.author "
        "where f.src=? order by p.id desc limit ?", me, max(2, k // 2)))
    ids |= set(col(
        "select c.id from posts c join posts p on c.parent=p.id "
        "where p.author=? and c.author!=? order by c.id desc limit 3", me, me))
    strangers = col(
        "select id from posts where author not in (0, ?) "
        "and author not in (select dst from follows where src=?) "
        "order by id desc limit 40", me, me)
    ids |= set(rng.sample(strangers, min(3, len(strangers))))
    ids.discard(0)
    return sorted(ids)[-k:]


def render_timeline(db, ids):
    if not ids:
        return "(nothing yet)"
    marks = ",".join("?" * len(ids))
    rows = db.execute(
        "select p.id, p.parent, p.text, a.handle, pa.handle as parent_handle, "
        "(select count(*) from likes l where l.post=p.id) as likes "
        "from posts p join agents a on a.id=p.author "
        "left join posts pp on pp.id=p.parent left join agents pa on pa.id=pp.author "
        f"where p.id in ({marks}) order by p.id", ids).fetchall()
    lines = []
    for r in rows:
        head = f"#{r['id']} @{r['handle']}"
        if r["parent"]:
            head += f" (reply to #{r['parent']} @{r['parent_handle']})"
        if r["likes"]:
            head += f" [{r['likes']} likes]"
        lines.append(f"{head}: {snippet(r['text'], 220)}")
    return "\n".join(lines)


def recent_actions(db, me, n=3):
    rows = db.execute(
        "select payload from events where agent=? and kind='act' order by id desc limit 12", (me,)
    ).fetchall()
    out = []
    for r in rows:
        a = json.loads(r["payload"])
        if a["action"] == "idle":
            continue
        if a["action"] in ("post", "reply", "propose"):
            out.append(f"{a['action']}: {snippet(a['text'], 90)}")
        else:
            out.append(f"{a['action']} {a['target']}")
        if len(out) == n:
            break
    return out[::-1]


def build_messages(db, ag, cfg, world_goal, rng, rnd):
    me = ag["id"]
    persona = json.loads(ag["persona"])
    following = [r[0] for r in db.execute(
        "select a.handle from follows f join agents a on a.id=f.dst where f.src=?", (me,))]
    others = db.execute(
        "select id, handle, persona from agents where id>0 and id!=? "
        "and id not in (select dst from follows where src=?)", (me, me)).fetchall()
    sampled = rng.sample(others, min(3, len(others)))
    suggest = ", ".join(
        f"@{o['handle']} (id {o['id']}, into {json.loads(o['persona'])['interests'][0]})"
        for o in sampled)
    recent = recent_actions(db, me)
    shown = timeline(db, me, rng, cfg.feed, cfg, rnd)
    reply_ids = [r[0] for r in db.execute(
        f"select id from posts where id in ({','.join('?' * len(shown))}) and author!=? "
        "order by id desc", (*shown, me))] if shown else []
    liked = {r[0] for r in db.execute("select post from likes where agent=?", (me,))}
    like_ids = [i for i in reply_ids if i not in liked]
    polity_block, polity_branches = [], None
    if cfg.polity:
        from . import polity

        polity_block = polity.describe(db, me, rnd)
        polity_branches = polity.branch_builder(db, me, rnd)
    endorse_ids, list_block, can_propose = None, [], True
    if cfg.consensus:
        items = list_items(db, me, cfg)
        endorse_ids = [i["id"] for i in items if not i["mine"]]
        used = db.execute("select count(*) from proposals where author=?", (me,)).fetchone()[0]
        left = max(0, cfg.max_proposals - used) if cfg.max_proposals else None
        list_block = render_list(items, cfg, left)
        can_propose = left is None or left > 0
    schema = action_schema(reply_ids, like_ids, [o["id"] for o in sampled], endorse_ids, can_propose,
                           cfg.item_format, polity_branches)

    parts = [
        f"You are @{ag['handle']} (id {me}).",
        persona["text"],
        f"Your private goal: {ag['goal']}",
        f"The village goal: {world_goal}",
        "",
        "What you remember:",
        ag["memory"] or "(nothing yet)",
        "",
        "Your timeline:",
        render_timeline(db, shown),
        "",
        *list_block,
        *polity_block,
        "You follow: " + (", ".join("@" + h for h in following) or "nobody"),
        "People you could follow: " + (suggest or "nobody"),
    ]
    if recent:
        parts += ["Your last actions:"] + [f"- {x}" for x in recent]
    parts += ["", "Choose your next action."]
    messages = [
        {"role": "system", "content": system_prompt(cfg)},
        {"role": "user", "content": "\n".join(parts)},
    ]
    return messages, schema
