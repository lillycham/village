"""The scheduler: one agent at a time, one round after another.

A round is every agent taking one turn, in a shuffled order. The loop is resumable: the
agents that already acted this round are kept in the store, so a stop loses nothing.
"""
import json
import random
import time

from . import economy, metrics, polity
from .actions import apply, parse_action
from .memory import compact
from .prompt import build_messages
from .store import kv_get, kv_set, log_event
from .world import BULLETINS

MAX_ERRORS_IN_A_ROW = 5


class Village:
    def __init__(self, db, cfg, llm):
        self.db, self.cfg, self.llm = db, cfg, llm
        self.world_goal = kv_get(db, "world_goal", "")
        self.errors = 0
        self.backoff = 1.0  # seconds to wait after a failed call

    def paused(self):
        return kv_get(self.db, "paused", False)

    def run(self, stop):
        while not stop.is_set():
            if self.cfg.max_rounds and kv_get(self.db, "round", 0) >= self.cfg.max_rounds:
                break
            if self.paused():
                stop.wait(0.5)
                continue
            self.play_round(stop)

    def play_round(self, stop):
        db, cfg = self.db, self.cfg
        rnd = kv_get(db, "round", 0)
        rng = random.Random(cfg.seed * 1_000_003 + rnd)
        if (cfg.event_every and rnd >= cfg.event_first
                and (rnd - cfg.event_first) % cfg.event_every == 0
                and kv_get(db, "bulletin_round") != rnd):
            self.bulletin(rnd)

        order = [r[0] for r in db.execute("select id from agents where id>0 order by id")]
        rng.shuffle(order)
        done = kv_get(db, "round_done", [])
        for aid in order:
            if aid in done:
                continue
            while self.paused() and not stop.is_set():
                stop.wait(0.5)
            if stop.is_set():
                return
            if cfg.polity and not polity.wants_turn(db, aid, rnd, rng, cfg):
                done.append(aid)  # nothing to decide, so no model call
                kv_set(db, "round_done", done)
                continue
            self.turn(aid, rnd, rng)
            done.append(aid)
            kv_set(db, "round_done", done)
            if cfg.delay:
                stop.wait(cfg.delay)
        if cfg.polity and kv_get(db, "polity_round") != rnd:  # once per round, even after a restart
            polity.end_of_round(db, rnd)
            if cfg.economy:
                economy.end_of_round(db, rnd)
            kv_set(db, "polity_round", rnd)
        self.check_consensus(rnd)
        metrics.store(db, rnd)
        kv_set(db, "round_done", [])
        kv_set(db, "round", rnd + 1)

    def bulletin(self, rnd):
        db, cfg = self.db, self.cfg
        order = random.Random(cfg.seed).sample(BULLETINS, len(BULLETINS))
        text = order[((rnd - cfg.event_first) // cfg.event_every) % len(order)]
        step = kv_get(db, "step", 0)
        db.execute(
            "insert into posts(step, round, author, parent, text) values(?,?,0,NULL,?)",
            (step, rnd, text))
        db.commit()
        log_event(db, step, rnd, 0, "bulletin", {"text": text})
        kv_set(db, "bulletin_round", rnd)

    def check_consensus(self, rnd):
        """Once enough items are agreed, record it and have @world announce the list."""
        db, cfg = self.db, self.cfg
        if not cfg.consensus or kv_get(db, "consensus_round") is not None:
            return
        agreed = [r["text"] for r in db.execute(
            "select p.text from proposals p where "
            "(select count(*) from endorsements e where e.proposal=p.id) >= ? order by p.id",
            (cfg.quorum_size(),))]
        if len(agreed) < cfg.list_size:
            return
        items = agreed[: cfg.list_size]
        step = kv_get(db, "step", 0)
        db.execute(
            "insert into posts(step, round, author, parent, text) values(?,?,0,NULL,?)",
            (step, rnd, "Bulletin: the village has agreed its list: " + "; ".join(items) + "."))
        db.commit()
        kv_set(db, "consensus_round", rnd)
        kv_set(db, "consensus_items", items)
        log_event(db, step, rnd, 0, "consensus", {"items": items})

    def turn(self, aid, rnd, rng):
        db, cfg = self.db, self.cfg
        step = kv_get(db, "step", 0) + 1
        kv_set(db, "step", step)
        ag = db.execute("select * from agents where id=?", (aid,)).fetchone()
        messages, schema = build_messages(db, ag, cfg, self.world_goal, rng, rnd)

        t0 = time.time()
        try:
            out = self.llm.complete(
                messages, schema=schema, max_tokens=cfg.max_tokens,
                temperature=cfg.temperature)
        except Exception as e:
            self.errors += 1
            log_event(db, step, rnd, aid, "error", {"where": "act", "error": str(e)[:300]})
            if self.errors >= MAX_ERRORS_IN_A_ROW:
                kv_set(db, "paused", True)
                log_event(db, step, rnd, None, "paused",
                          {"reason": f"{self.errors} errors in a row; is the model server up?"})
                self.errors = 0
            time.sleep(self.backoff)
            return
        self.errors = 0
        ms = int((time.time() - t0) * 1000)

        act, err = parse_action(out.text)
        if act and not err:
            err = apply(db, aid, act, step, rnd, cfg.consensus, cfg.max_proposals)
        if err:
            log_event(db, step, rnd, aid, "invalid",
                      {"error": err, "raw": out.text[:300], "ms": ms})
        else:
            log_event(db, step, rnd, aid, "act", {
                **act, "ms": ms,
                "prompt_tokens": out.prompt_tokens, "completion_tokens": out.completion_tokens,
                "prompt_chars": sum(len(m["content"]) for m in messages),
            })

        db.execute("update agents set acts=acts+1 where id=?", (aid,))
        db.commit()
        ag = db.execute("select * from agents where id=?", (aid,)).fetchone()
        if ag["acts"] - ag["acts_at_mem"] >= cfg.compact_every:
            compact(db, self.llm, cfg, ag, step, rnd)
