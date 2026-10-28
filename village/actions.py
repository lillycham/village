"""The agents' tool interface: one JSON action per turn.

With a server that can constrain decoding to a JSON schema (llama-server can), the model
always returns a valid object and only chooses the content. For other servers, the lenient
parser below recovers what it can, and the scheduler counts what it cannot.
"""
import json
import re
import sqlite3

from .metrics import QUOTED, STOP

POLITY_ACTIONS = ["run", "vote_candidate", "propose_motion", "motion_yes", "motion_no", "appoint"]
ECONOMY_ACTIONS = ["note", "offer_lease", "accept_lease"]
ACTIONS = ["post", "reply", "like", "follow", "idle", "propose", "endorse"] + POLITY_ACTIONS + ECONOMY_ACTIONS

ACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string", "maxLength": 160},
        "action": {"type": "string", "enum": ACTIONS},
        "target": {"type": "integer"},
        "text": {"type": "string", "maxLength": 280},
    },
    "required": ["thought", "action", "target", "text"],
    "additionalProperties": False,
}

# Title Case: capitalised words, with a few small connectors ("The Tides of Change").
# A length limit only cuts a sentence off. This pattern rules a sentence out.
TITLE = r"^[A-Z][a-z]+(( (of|the|and|for|in|on|to|a|an|at|by|with|from))? [A-Z][a-z]+){1,6}$"


def action_schema(reply_ids, like_ids, follow_ids, endorse_ids=None, can_propose=True,
                  item_format="title", polity=None):
    """A schema that allows only actions that would succeed this turn.

    One `anyOf` branch per action. Targets are enums of the ids the agent can really use,
    so a small model cannot like post 0 or follow nobody. Text is required for post and
    reply, and must be empty for the rest.
    """
    def branch(action, target, text, motion=None, extra=None):
        props = {
            "thought": {"type": "string", "maxLength": 160},
            "action": {"type": "string", "enum": [action]},
        }
        if motion:  # a motion names the rule it would change
            props["motion"] = {"type": "string", "enum": [motion]}
        props.update(extra or {})  # more numbers for the action: who, how many plots, what price
        props.update({"target": target, "text": text})
        return {
            "type": "object",
            "properties": props,
            "required": list(props),
            "additionalProperties": False,
        }

    zero = {"type": "integer", "enum": [0]}
    say = {"type": "string", "minLength": 1, "maxLength": 280}
    none = {"type": "string", "enum": [""]}
    branches = [branch("post", zero, say), branch("idle", zero, none)]
    for action, ids, text in (("reply", reply_ids, say), ("like", like_ids, none),
                              ("follow", follow_ids, none)):
        if ids:
            branches.append(branch(action, {"type": "integer", "enum": list(ids)}, text))
    if endorse_ids is not None:  # the village has a shared list
        if can_propose:
            title = ({"type": "string", "pattern": TITLE} if item_format == "title"
                     else {"type": "string", "minLength": 1, "maxLength": 80})
            branches.append(branch("propose", zero, title))
        if endorse_ids:
            branches.append(branch("endorse", {"type": "integer", "enum": list(endorse_ids)}, none))
    if polity:  # a builder from polity.branch_builder: the actions the constitution allows now
        branches += polity(branch, none, zero)
    return {"anyOf": branches}


_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


def strip_think(raw):
    return _THINK.sub("", raw).strip()


def clean(s, n=None):
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n] if n else s


def extract_json(raw):
    """Return the first balanced JSON object in `raw`, or None."""
    raw = _FENCE.sub("", strip_think(raw)).strip()
    start = raw.find("{")
    if start < 0:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(raw)):
        c = raw[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(raw[start : i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def parse_action(raw):
    """Return (action, None) or (None, reason)."""
    obj = extract_json(raw)
    if not isinstance(obj, dict):
        return None, "no JSON object"
    action = str(obj.get("action", "")).strip().lower()
    if action not in ACTIONS:
        return None, f"unknown action {action!r}"
    try:
        target = int(obj.get("target") or 0)
    except (TypeError, ValueError):
        return None, "target is not an integer"
    return {
        "action": action,
        "target": target,
        "motion": str(obj.get("motion") or ""),
        **{key: int(obj.get(key) or 0) for key in ("to", "plots", "price") if isinstance(obj.get(key), (int, float))},
        "text": clean(str(obj.get("text") or ""), 280),
        "thought": clean(str(obj.get("thought") or ""), 200),
    }, None


def norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def similar(a, b):
    """Do two list items name the same thing? A shared quoted title, or mostly the same words."""
    if {norm(x) for x in QUOTED.findall(a)} & {norm(x) for x in QUOTED.findall(b)}:
        return True
    ta, tb = ({w for w in norm(x).split() if len(w) > 2 and w not in STOP} for x in (a, b))
    if not ta or not tb:
        return False
    both = len(ta & tb)
    return both / len(ta | tb) >= 0.5 or (both >= 2 and both / min(len(ta), len(tb)) >= 0.8)


def apply(db, me, act, step, rnd, consensus=False, max_proposals=0):
    """Apply a parsed action to the world. Return None, or the reason it was refused."""
    a, target, text = act["action"], act["target"], act["text"]
    if a == "idle":
        return None
    if a in POLITY_ACTIONS:
        from . import polity

        return polity.apply(db, me, act, step, rnd)
    if a in ECONOMY_ACTIONS:
        from . import economy

        return economy.apply(db, me, act, step, rnd)
    if a in ("propose", "endorse") and not consensus:
        return "there is no shared list in this village"
    if a in ("post", "reply", "propose") and not text:
        return "empty text"

    if a == "post":
        db.execute(
            "insert into posts(step, round, author, parent, text) values(?,?,?,NULL,?)",
            (step, rnd, me, text),
        )
    elif a in ("reply", "like"):
        row = db.execute("select author from posts where id=?", (target,)).fetchone()
        if not row:
            return f"no post #{target}"
        if row["author"] == me:
            return "that is your own post"
        if a == "reply":
            db.execute(
                "insert into posts(step, round, author, parent, text) values(?,?,?,?,?)",
                (step, rnd, me, target, text),
            )
        else:
            try:
                db.execute("insert into likes(agent, post, step) values(?,?,?)", (me, target, step))
            except sqlite3.IntegrityError:
                return "already liked"
    elif a == "follow":
        if target == me:
            return "cannot follow yourself"
        if not db.execute("select 1 from agents where id=? and id>0", (target,)).fetchone():
            return f"no person with id {target}"
        try:
            db.execute("insert into follows(src, dst, step) values(?,?,?)", (me, target, step))
        except sqlite3.IntegrityError:
            return "already following"
    elif a == "propose":
        text = text[:140]
        # Proposing something already on the list endorses it, so votes do not split.
        match = next((r["id"] for r in db.execute("select id, text from proposals")
                      if similar(text, r["text"])), None)
        if match is not None:
            try:
                db.execute("insert into endorsements(agent, proposal, step) values(?,?,?)", (me, match, step))
            except sqlite3.IntegrityError:
                return "already on the list"
        else:
            if max_proposals and db.execute(
                    "select count(*) from proposals where author=?", (me,)).fetchone()[0] >= max_proposals:
                return "you have used your proposals"
            cur = db.execute(
                "insert into proposals(step, round, author, text) values(?,?,?,?)", (step, rnd, me, text))
            db.execute(  # the author backs their own item
                "insert into endorsements(agent, proposal, step) values(?,?,?)", (me, cur.lastrowid, step))
    elif a == "endorse":
        if not db.execute("select 1 from proposals where id=?", (target,)).fetchone():
            return f"no list item {target}"
        try:
            db.execute("insert into endorsements(agent, proposal, step) values(?,?,?)", (me, target, step))
        except sqlite3.IntegrityError:
            return "already endorsed"
    db.commit()
    return None
