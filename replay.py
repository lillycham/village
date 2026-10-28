"""Replay saved village turns against a model, to compare models or settings on identical prompts.

    python replay.py run --db data/run1-flawed.db --turns 6:hana,10:joss --label qwen-b1600 \
        --base-url http://127.0.0.1:8200 --think on --max-tokens 3600 \
        --extra '{"temperature":1.0,"top_p":0.95,"top_k":20,"presence_penalty":1.5}' --out replay-b1600.json
    python replay.py run --db data/lfm3-b-consensus.db --rounds 4,10,16 --label qwen35-9b ...
    python replay.py summary replay-a.json replay-b.json

`run` rewinds a copy of the database to the moment of each turn (`--turns ROUND:HANDLE`) or to
the start of each round (`--rounds`, every agent), rebuilds the agent's prompt and schema as the
village would have, and asks the model. For a village with a constitution it rewinds the council,
the motions, the elections, the rules and the treasury too. `--dry` prints one prompt and exits.
Read-only on the database. Standard library only.
"""
import argparse
import json
import random
import re
import sqlite3
import time
import urllib.request

from village import polity
from village.actions import parse_action
from village.config import Config
from village.prompt import build_messages

TABLES_BY_STEP = ["posts", "follows", "likes", "proposals", "endorsements", "events", "motions", "motion_votes"]
NAMING = re.compile(r"\bnam(e|es|ed|ing)\b|\brenam", re.I)


def copy_of(path):
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db = sqlite3.connect(":memory:", check_same_thread=False)
    src.backup(db)
    src.close()
    db.row_factory = sqlite3.Row
    return db


def turn_step(db, rnd, handle=None):
    """The step of one agent's turn in a round, or of the first turn of the round."""
    if handle:
        row = db.execute(
            "select e.step from events e join agents a on a.id=e.agent where e.round=? and a.handle=? "
            "and e.kind in ('act','invalid') order by e.id limit 1", (rnd, handle)).fetchone()
    else:
        row = db.execute("select min(step) from events where round=? and kind in ('act','invalid')", (rnd,)).fetchone()
    if row is None or row[0] is None:
        raise SystemExit(f"no turn in round {rnd}" + (f" for @{handle}" if handle else ""))
    return row[0]


def rewind(db, s0):
    """Make the database look as it did just after step s0."""
    for table in TABLES_BY_STEP:
        db.execute(f"delete from {table} where step > ?", (s0,))
    for ag in db.execute("select id from agents where id>0").fetchall():
        mem = db.execute(
            "select payload, step from events where agent=? and kind='memory' and step<=? "
            "order by id desc limit 1", (ag["id"], s0)).fetchone()
        acts = db.execute(
            "select count(*) from events where agent=? and kind in ('act','invalid') and step<=?",
            (ag["id"], s0)).fetchone()[0]
        db.execute("update agents set memory=?, mem_step=?, acts=? where id=?",
                   (json.loads(mem["payload"])["text"] if mem else "", mem["step"] if mem else 0, acts, ag["id"]))
    if json.loads(db.execute("select value from kv where key='config'").fetchone()[0]).get("polity"):
        rewind_polity(db)
    db.commit()


def rewind_polity(db):
    """Rebuild the constitution's state from the events that remain, in order."""
    cfg = json.loads(db.execute("select value from kv where key='config'").fetchone()[0])
    rules = dict(polity.DEFAULTS)
    seats = []  # (agent, since_round, appointed), in the order the engine would keep them
    tenure, next_election = {}, cfg["first_election"]
    candidacies, ballots = set(), set()
    resolved = set()
    for ev in db.execute("select * from events where kind in ('act','polity') order by id").fetchall():
        p = json.loads(ev["payload"])
        if ev["kind"] == "act":
            if p["action"] == "run":
                candidacies.add((ev["round"] + 1, ev["agent"]))
            elif p["action"] == "vote_candidate":
                ballots.add((ev["round"], ev["agent"], p["target"]))
            elif p["action"] == "appoint":
                seats.append((p["target"], ev["round"], 1))
        elif p["type"] == "election":
            if p["winners"]:
                previous = {a for a, _, _ in seats}
                tenure = {a: (tenure.get(a, 0) + 1 if a in previous else 1) for a in p["winners"]}
                seats = [(a, ev["round"] + 1, 0) for a in p["winners"]]
            next_election = ev["round"] + rules["term_length"]
        elif p["type"] == "resolution":
            resolved.add(p["motion"])
            if p["passed"]:
                m = db.execute("select kind, value from motions where id=?", (p["motion"],)).fetchone()
                if m["kind"] == "postpone":
                    next_election += m["value"]
                elif m["kind"] != "fund":
                    rules[m["kind"]] = m["value"]
                    if m["kind"] == "council_size" and len(seats) > m["value"]:
                        keep = sorted(seats, key=lambda s: (s[1], s[2], s[0]))[: m["value"]]
                        seats = [s for s in seats if s in keep]
    db.execute("delete from rules")
    db.executemany("insert into rules(key, value, since_round) values(?,?,0)", rules.items())
    db.execute("delete from seats")
    db.executemany("insert into seats(agent, since_round, appointed) values(?,?,?)", seats)
    db.execute("update tenure set consecutive=0")
    db.executemany("update tenure set consecutive=? where agent=?", [(n, a) for a, n in tenure.items()])
    db.execute("delete from candidacies")
    db.executemany("insert into candidacies(election, agent) values(?,?)", candidacies)
    db.execute("delete from ballots")
    db.executemany("insert into ballots(election, voter, candidate) values(?,?,?)", ballots)
    db.execute("update motions set status='open', outcome=NULL, resolved_round=NULL where id not in (%s)"
               % ",".join(str(i) for i in resolved or [0]))
    db.execute("delete from rule_history where motion is not null and motion not in (%s)" % ",".join(str(i) for i in resolved or [0]))
    kv = lambda k, v: db.execute("insert into kv(key, value) values(?,?) on conflict(key) do update set value=excluded.value", (k, json.dumps(v)))
    kv("next_election", next_election)
    return rules


def restore_money(db, rnd):
    """The ledger up to the round before `rnd` gives the treasury and everyone's coins."""
    db.execute("delete from ledger where round >= ?", (rnd,))
    balance = db.execute("select coalesce(sum(amount), 0) from ledger").fetchone()[0]
    db.execute("insert into kv(key, value) values('treasury', ?) on conflict(key) do update set value=excluded.value", (json.dumps(balance),))
    db.execute("update wealth set amount=0")
    for row in db.execute("select note, -sum(amount) as total from ledger where kind='stipend' group by note").fetchall():
        db.execute("update wealth set amount=? where agent=?", (row["total"], int(row["note"].split()[1])))


def rewound(path, rnd, handle=None):
    """An in-memory copy of the village as it stood before a turn (or before a round began)."""
    db = copy_of(path)
    rewind(db, turn_step(db, rnd, handle) - 1)
    if json.loads(db.execute("select value from kv where key='config'").fetchone()[0]).get("polity"):
        restore_money(db, rnd)
    return db


def prompts(path, rnd, handle=None):
    db = rewound(path, rnd, handle)
    cfg = Config.from_dict(json.loads(db.execute("select value from kv where key='config'").fetchone()[0]))
    goal = json.loads(db.execute("select value from kv where key='world_goal'").fetchone()[0])
    out = []
    query = "select * from agents where id>0 and handle=? order by id" if handle else "select * from agents where id>0 order by id"
    for ag in db.execute(query, (handle,) if handle else ()).fetchall():
        rng = random.Random(f"{rnd}:{ag['id']}")  # the same feed for every model
        messages, schema = build_messages(db, ag, cfg, goal, rng, rnd)
        out.append({"round": rnd, "agent": ag["handle"], "persona": json.loads(ag["persona"]),
                    "messages": messages, "schema": schema})
    return out


def ask(base_url, turn, think, max_tokens, extra, timeout):
    body = {
        "model": "local", "messages": turn["messages"], "max_tokens": max_tokens, "stream": False,
        "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": think == "on"},
        "response_format": {"type": "json_schema", "json_schema": {"name": "action", "strict": True,
                                                                    "schema": turn["schema"]}},
        **extra,
    }
    req = urllib.request.Request(base_url.rstrip("/") + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.load(resp)
    choice = data["choices"][0]
    msg = choice["message"]
    return {
        "content": msg.get("content") or "", "reasoning": msg.get("reasoning_content") or "",
        "finish": choice.get("finish_reason"), "secs": time.time() - t0,
        "prompt_tokens": data["usage"]["prompt_tokens"], "completion_tokens": data["usage"]["completion_tokens"],
    }


def score(turn, got):
    act, err = parse_action(got["content"])
    text = (act or {}).get("text", "")
    slip = bool(re.search(r"\b(?:I['’]m|I am) @(\w+)", text)
                and re.search(r"\b(?:I['’]m|I am) @(\w+)", text).group(1) != turn["agent"])
    interests = [i.lower() for i in turn["persona"].get("interests", [])]
    can_endorse = any(b["properties"]["action"]["enum"] == ["endorse"] for b in turn["schema"]["anyOf"])
    motion = (act or {}).get("motion", "")
    # A motion whose pitch is about naming cannot do what it says: there is no naming motion.
    mismatch = bool(act and act["action"] == "propose_motion" and NAMING.search(text + " " + act["thought"]))
    return {
        "round": turn["round"], "agent": turn["agent"], "valid": act is not None,
        "action": act["action"] if act else None, "motion": motion, "value": (act or {}).get("target"),
        "text": text, "thought": (act or {}).get("thought", ""), "mismatch": mismatch,
        "slip": slip, "echoes_persona": any(i in text.lower() for i in interests),
        "could_endorse": can_endorse, "truncated": not got["content"] and got["finish"] == "length",
        "reasoning_chars": len(got["reasoning"]), "reasoning_tail": got["reasoning"][-400:], "secs": got["secs"],
        "prompt_tokens": got["prompt_tokens"], "completion_tokens": got["completion_tokens"],
    }


def summary(results):
    n = len(results)
    mean = lambda xs: sum(xs) / len(xs) if xs else 0
    acts = {}
    for r in results:
        key = r["action"] + (f":{r['motion']}" if r.get("motion") else "") if r["action"] else None
        acts[key] = acts.get(key, 0) + 1
    opp = [r for r in results if r["could_endorse"]]
    return {
        "turns": n, "valid": mean([r["valid"] for r in results]), "truncated": mean([r["truncated"] for r in results]),
        "slip rate": mean([r["slip"] for r in results]), "echoes persona": mean([r["echoes_persona"] for r in results]),
        "endorse when possible": mean([r["action"] == "endorse" for r in opp]) if opp else None,
        "naming-motion mismatches": sum(1 for r in results if r.get("mismatch")),
        "reasoning chars": mean([r["reasoning_chars"] for r in results]),
        "completion tokens": mean([r["completion_tokens"] for r in results]),
        "secs per turn": mean([r["secs"] for r in results]), "actions": acts,
    }


def parse_turns(spec):
    return [(int(rnd), handle) for rnd, handle in (item.split(":") for item in spec.split(","))]


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--db", required=True)
    r.add_argument("--rounds", help="comma list, e.g. 4,10,16: every agent, at the start of each round")
    r.add_argument("--turns", help="comma list of ROUND:HANDLE, e.g. 6:hana,10:joss: the state just before that turn")
    r.add_argument("--label", required=True)
    r.add_argument("--base-url", default="http://127.0.0.1:8200")
    r.add_argument("--think", choices=["on", "off"], default="on")
    r.add_argument("--max-tokens", type=int, default=3000)
    r.add_argument("--extra", default="{}")
    r.add_argument("--timeout", type=float, default=900)
    r.add_argument("--out")
    r.add_argument("--dry", action="store_true")
    r.add_argument("--limit", type=int, help="only the first N turns, to time a model before a full run")
    s = sub.add_parser("summary")
    s.add_argument("files", nargs="+")
    args = ap.parse_args()

    if args.cmd == "summary":
        for path in args.files:
            data = json.load(open(path))
            print(f"== {data['label']} (think {data['think']}, max_tokens {data['max_tokens']})")
            for k, v in summary(data["results"]).items():
                print(f"   {k:24} {v if not isinstance(v, float) else round(v, 2)}")
        return

    turns = []
    for rnd, handle in parse_turns(args.turns) if args.turns else []:
        turns += prompts(args.db, rnd, handle)
    for rnd in map(int, args.rounds.split(",")) if args.rounds else []:
        turns += prompts(args.db, rnd)
    if not turns:
        raise SystemExit("give --turns or --rounds")
    if args.limit:
        turns = turns[: args.limit]
    if args.dry:
        t = turns[0]
        print(f"{len(turns)} turns. First: round {t['round']} @{t['agent']}\n")
        print(t["messages"][1]["content"])
        print("\nschema actions:", sorted({b["properties"]["action"]["enum"][0] for b in t["schema"]["anyOf"]}))
        return
    extra = json.loads(args.extra)
    results = []
    for i, turn in enumerate(turns, 1):
        got = ask(args.base_url, turn, args.think, args.max_tokens, extra, args.timeout)
        results.append(score(turn, got))
        print(f"[{i}/{len(turns)}] r{turn['round']} @{turn['agent']}: {results[-1]['action']} {results[-1]['motion']} "
              f"({got['completion_tokens']} tok, {got['secs']:.0f}s, reasoning {len(got['reasoning'])} chars)", flush=True)
        if args.out:
            json.dump({"label": args.label, "think": args.think, "max_tokens": args.max_tokens,
                       "extra": extra, "results": results}, open(args.out, "w"), indent=1)
    print(json.dumps(summary(results), indent=1))


if __name__ == "__main__":
    main()
