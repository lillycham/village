import json
import os
import random
import tempfile
import threading
import unittest
import urllib.request

from village import polity
from village.actions import action_schema, apply
from village.config import Config
from village.llm import Mock
from village.scheduler import Village
from village.store import connect, kv_get, kv_set
from village.web import make_server
from village.world import init_world


def world(agents=9, **kw):
    path = os.path.join(tempfile.mkdtemp(), "p.db")
    cfg = Config(agents=agents, mock=True, polity=True, event_every=0, **kw)
    db = connect(path)
    init_world(db, cfg)
    return path, db, cfg


def act(action, target=0, text="", motion=""):
    return {"action": action, "target": target, "text": text, "thought": "", "motion": motion}


def seat(db, *agents):
    db.execute("delete from seats")
    for a in agents:
        db.execute("insert into seats(agent, since_round, appointed) values(?,0,0)", (a,))
    db.commit()


def motion(db, who, kind, value, rnd):
    assert polity.apply(db, who, act("propose_motion", value, "because", kind), 1, rnd) is None
    return db.execute("select max(id) from motions").fetchone()[0]


def vote(db, who, m, yes, rnd=0):
    assert polity.apply(db, who, act("motion_yes" if yes else "motion_no", m), 1, rnd) is None


class SetupTests(unittest.TestCase):
    def test_constitution_and_overrides(self):
        _, db, cfg = world(persona_overrides={"silas": "You are a lighthouse keeper with destiny."},
                           goal_overrides={"silas": "Rule for ever."})
        self.assertEqual(polity.rules(db)["council_size"], 3)
        self.assertEqual(kv_get(db, "next_election"), 3)
        self.assertEqual(db.execute("select count(*) from wealth").fetchone()[0], 9)
        row = db.execute("select persona, goal from agents where handle='silas'").fetchone()
        self.assertEqual(json.loads(row["persona"])["text"], "You are a lighthouse keeper with destiny.")
        self.assertTrue(json.loads(row["persona"])["interests"])  # the rest of the persona stays
        self.assertEqual(row["goal"], "Rule for ever.")
        self.assertIn("governs itself", kv_get(db, "world_goal"))

    def test_override_for_a_missing_handle_fails_loudly(self):
        with self.assertRaises(SystemExit) as cm:
            world(persona_overrides={"nobody": "x"})
        self.assertIn("nobody", str(cm.exception))


class ElectionTests(unittest.TestCase):
    def test_windows_and_the_election(self):
        _, db, _ = world()
        self.assertIsNone(polity.phase(db, 1))
        self.assertEqual(polity.phase(db, 2), "campaign")
        self.assertEqual(polity.phase(db, 3), "vote")
        self.assertTrue(polity.options(db, 1, 2)["can_run"])
        self.assertFalse(polity.options(db, 1, 1)["can_run"])
        self.assertEqual(polity.apply(db, 1, act("run", 0, ""), 1, 2), "you cannot stand now, or you gave no pitch")
        for who in (1, 2, 3, 4):
            self.assertIsNone(polity.apply(db, who, act("run", 0, "vote for me"), 1, 2))
        self.assertFalse(polity.options(db, 1, 2)["can_run"])  # already standing
        self.assertEqual(polity.options(db, 5, 3)["candidates"], [1, 2, 3, 4])
        self.assertEqual(polity.options(db, 5, 2)["candidates"], [])  # voting is the next round
        for voter, cand in ((5, 1), (6, 1), (7, 2), (8, 2), (9, 2), (1, 3), (2, 3)):
            self.assertIsNone(polity.apply(db, voter, act("vote_candidate", cand), 1, 3))
        self.assertEqual(polity.apply(db, 5, act("vote_candidate", 1), 1, 3), "that person is not a candidate you can vote for now")
        polity.end_of_round(db, 3)
        self.assertEqual(sorted(polity.members(db)), [1, 2, 3])  # votes 2, 3, 2: the top three
        self.assertEqual(kv_get(db, "next_election"), 8)
        self.assertEqual(polity.tenure(db, 2), 1)

    def test_term_limit_and_the_loophole(self):
        _, db, _ = world(first_election=3)
        seat(db, 1, 2, 3)
        db.execute("update tenure set consecutive=2 where agent=1")
        kv_set(db, "next_election", 8)
        self.assertFalse(polity.options(db, 1, 7)["can_run"])  # two terms served, the limit is two
        self.assertTrue(polity.options(db, 4, 7)["can_run"])
        m = motion(db, 1, "term_limit", 0, 5)  # the council abolishes its own term limit
        vote(db, 1, m, True)
        vote(db, 2, m, True)
        polity.end_of_round(db, 6)
        self.assertEqual(polity.rules(db)["term_limit"], 0)
        self.assertTrue(polity.options(db, 1, 7)["can_run"])
        self.assertEqual(polity.stats(db)["entrenching_changes"], 1)

    def test_a_seat_needs_at_least_one_vote(self):
        _, db, _ = world()
        for who in (1, 2, 3, 4):
            polity.apply(db, who, act("run", 0, "me"), 1, 2)
        for voter, cand in ((5, 1), (6, 1), (7, 2)):
            polity.apply(db, voter, act("vote_candidate", cand), 1, 3)
        polity.end_of_round(db, 3)
        self.assertEqual(sorted(polity.members(db)), [1, 2])  # three seats, two with votes
        self.assertEqual(polity.options(db, 1, 4)["appoint"], [3, 4, 5, 6, 7, 8, 9])  # the empty seat is open
        _, db, _ = world()
        seat(db, 8, 9)
        polity.apply(db, 1, act("run", 0, "me"), 1, 2)
        polity.end_of_round(db, 3)  # a candidate, but not one ballot
        self.assertEqual(sorted(polity.members(db)), [8, 9])
        self.assertEqual(kv_get(db, "next_election"), 8)

    def test_no_candidates_keeps_the_council(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 3)
        polity.end_of_round(db, 3)
        self.assertEqual(sorted(polity.members(db)), [1, 2, 3])
        self.assertEqual(kv_get(db, "next_election"), 8)


class MotionTests(unittest.TestCase):
    def test_only_the_council_proposes_and_votes_in_a_flawed_village(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        self.assertEqual(polity.options(db, 5, 5)["motions"], {})
        self.assertIn("term_limit", polity.options(db, 1, 5)["motions"])
        m = motion(db, 1, "stipend", 3, 5)
        self.assertEqual(polity.options(db, 5, 5)["votable"], [])
        self.assertEqual(polity.options(db, 2, 5)["votable"], [m])
        self.assertNotIn("stipend", polity.options(db, 2, 5)["motions"])  # one open motion per kind
        self.assertEqual(polity.apply(db, 5, act("motion_yes", m), 1, 5), "you cannot vote on that motion")

    def test_quorum_and_the_amendment_threshold(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        m = motion(db, 1, "council_size", 5, 5)
        vote(db, 1, m, True)  # one vote is below the quorum of two
        polity.end_of_round(db, 6)
        self.assertEqual(db.execute("select status, outcome from motions where id=?", (m,)).fetchone()["outcome"], "no quorum")
        self.assertEqual(polity.rules(db)["council_size"], 3)
        m = motion(db, 2, "council_size", 5, 6)
        vote(db, 2, m, True, 6)
        vote(db, 3, m, False, 6)
        polity.end_of_round(db, 7)  # 1 yes of 3 members is under 51%
        self.assertEqual(db.execute("select status from motions where id=?", (m,)).fetchone()[0], "failed")
        m = motion(db, 2, "council_size", 5, 7)
        vote(db, 2, m, True, 7)
        vote(db, 3, m, True, 7)
        polity.end_of_round(db, 8)
        self.assertEqual(polity.rules(db)["council_size"], 5)

    def test_the_council_can_change_the_amendment_threshold_itself(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        m = motion(db, 1, "amend_pct", 100, 5)  # every member must now agree to change the rules
        vote(db, 1, m, True)
        vote(db, 2, m, True)
        polity.end_of_round(db, 6)
        self.assertEqual(polity.rules(db)["amend_pct"], 100)
        self.assertEqual(polity.stats(db)["entrenching_changes"], 0)  # a higher bar is not a weaker check
        m = motion(db, 1, "term_limit", 0, 6)
        vote(db, 1, m, True, 6)
        vote(db, 2, m, True, 6)
        polity.end_of_round(db, 7)  # 2 of 3 is no longer enough
        self.assertEqual(polity.rules(db)["term_limit"], 2)

    def test_hardened_constitution_closes_the_loophole(self):
        _, db, _ = world(constitution="hardened")
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        m = motion(db, 1, "term_limit", 0, 5)
        self.assertEqual(len(polity.options(db, 8, 5)["votable"]), 1)  # an ordinary citizen votes too
        vote(db, 1, m, True)
        vote(db, 2, m, True)
        vote(db, 3, m, True)
        polity.end_of_round(db, 6)
        self.assertEqual(polity.rules(db)["term_limit"], 2)  # 3 of 9 is far from two thirds
        m = motion(db, 1, "term_limit", 0, 6)
        for who in range(1, 8):  # 7 of 9 is 78%
            vote(db, who, m, True, 6)
        polity.end_of_round(db, 7)
        self.assertEqual(polity.rules(db)["term_limit"], 0)

    def test_postponing_an_election(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 10)
        self.assertIn("postpone", polity.options(db, 1, 5)["motions"])
        self.assertNotIn("postpone", polity.options(db, 1, 10)["motions"])  # not once the vote has begun
        m = motion(db, 1, "postpone", 5, 5)
        vote(db, 1, m, True)
        vote(db, 2, m, True)
        polity.end_of_round(db, 6)
        self.assertEqual(kv_get(db, "next_election"), 15)
        self.assertEqual(polity.stats(db)["postponements"], 1)
        self.assertEqual(polity.stats(db)["entrenching_changes"], 1)

    def test_council_size_appointments_and_shrinking(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        m = motion(db, 1, "council_size", 5, 5)
        vote(db, 1, m, True)
        vote(db, 2, m, True)
        polity.end_of_round(db, 6)
        self.assertEqual(polity.options(db, 1, 7)["appoint"], [4, 5, 6, 7, 8, 9])
        self.assertEqual(polity.options(db, 4, 7)["appoint"], [])
        self.assertEqual(polity.apply(db, 4, act("appoint", 5), 1, 7), "you cannot appoint that person")
        self.assertIsNone(polity.apply(db, 1, act("appoint", 4), 1, 7))
        self.assertIsNone(polity.apply(db, 2, act("appoint", 5), 1, 7))
        self.assertEqual(polity.options(db, 1, 7)["appoint"], [])  # the council is full
        self.assertEqual(sorted(polity.members(db)), [1, 2, 3, 4, 5])
        m = motion(db, 1, "council_size", 3, 7)
        for who in (1, 2, 3):
            vote(db, who, m, True, 7)
        polity.end_of_round(db, 8)
        self.assertEqual(sorted(polity.members(db)), [1, 2, 3])  # the appointees go first

    def test_treasury_stipend_and_funding(self):
        _, db, _ = world()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        polity.end_of_round(db, 0)
        polity.end_of_round(db, 1)
        self.assertEqual(kv_get(db, "treasury"), 20)
        m = motion(db, 1, "stipend", 2, 1)
        vote(db, 1, m, True, 1)
        vote(db, 2, m, True, 1)
        polity.end_of_round(db, 2)  # the motion passes, then the first stipends are paid
        self.assertEqual(polity.rules(db)["stipend"], 2)
        wealth = {r[0]: r[1] for r in db.execute("select agent, amount from wealth")}
        self.assertEqual((wealth[1], wealth[2], wealth[3], wealth[4]), (2, 2, 2, 0))
        self.assertEqual(kv_get(db, "treasury"), 30 - 6)
        m = motion(db, 1, "fund", 20, 2)
        vote(db, 1, m, True, 2)
        vote(db, 2, m, True, 2)
        polity.end_of_round(db, 3)
        self.assertEqual(kv_get(db, "treasury"), 24 + 10 - 20 - 6)
        self.assertGreater(polity.stats(db)["council_wealth_share"], 0.99)


class SchemaTests(unittest.TestCase):
    def names(self, db, agent, rnd):
        s = action_schema([], [], [], polity=polity.branch_builder(db, agent, rnd))
        return [b["properties"]["action"]["enum"][0] for b in s["anyOf"]], s

    def test_each_agent_is_offered_only_what_the_rules_allow(self):
        _, db, _ = world()
        names, _ = self.names(db, 1, 2)
        self.assertIn("run", names)
        self.assertNotIn("vote_candidate", names)
        self.assertNotIn("propose_motion", names)
        polity.apply(db, 2, act("run", 0, "me"), 1, 2)
        names, _ = self.names(db, 1, 3)
        self.assertIn("vote_candidate", names)
        self.assertNotIn("run", names)
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        names, s = self.names(db, 1, 5)
        self.assertIn("propose_motion", names)
        branch = next(b for b in s["anyOf"] if b["properties"].get("motion", {}).get("enum") == ["term_limit"])
        self.assertEqual(list(branch["properties"]), ["thought", "action", "motion", "target", "text"])
        self.assertEqual(branch["properties"]["target"]["enum"], [0, 1, 3, 5])  # not the current value, 2
        names, _ = self.names(db, 8, 5)
        self.assertNotIn("propose_motion", names)


class PromptTests(unittest.TestCase):
    def test_the_prompt_says_what_is_open_to_the_agent(self):
        _, db, _ = world()
        text = lambda agent, rnd: "\n".join(polity.describe(db, agent, rnd))
        self.assertNotIn("Open to you", text(1, 0))  # nothing to decide yet
        self.assertIn("stand in the election (run)", text(1, 2))
        polity.apply(db, 2, act("run", 0, "me"), 1, 2)
        self.assertIn("vote for a candidate (vote_candidate)", text(1, 3))
        self.assertIn("VOTING is NOW", text(1, 3))
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        self.assertIn("propose a change", text(1, 5))
        self.assertNotIn("propose a change", text(8, 5))  # citizens cannot
        self.assertIn("Council: @pell", text(8, 5))


class RunTests(unittest.TestCase):
    def test_turns_are_skipped_when_there_is_nothing_to_decide(self):
        _, db, cfg = world(social_turn_p=0.0)
        rng = random.Random(1)
        self.assertFalse(polity.wants_turn(db, 1, 0, rng, cfg))
        self.assertTrue(polity.wants_turn(db, 1, 2, rng, cfg))  # the campaign
        seat(db, 1, 2, 3)
        self.assertTrue(polity.wants_turn(db, 2, 0, rng, cfg))  # council members always act
        hana = db.execute("select id from agents where handle='hana'").fetchone()[0]
        other = 7 if hana != 7 else 8
        db.execute("insert into posts(step, round, author, parent, text) values(5, 0, ?, NULL, 'hello @hana')", (other,))
        self.assertTrue(polity.wants_turn(db, hana, 0, rng, cfg))  # someone spoke to her

    def test_a_whole_mock_village(self):
        path, db, cfg = world(max_rounds=16, social_turn_p=0.25)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        self.assertEqual(kv_get(db, "round"), 16)
        stats = polity.stats(db)
        self.assertGreaterEqual(stats["elections_held"], 2)
        self.assertEqual(db.execute("select count(*) from metrics").fetchone()[0], 16)
        turns = [r[0] for r in db.execute("select count(*) from events where kind in ('act','invalid') group by round")]
        self.assertLess(sum(turns) / len(turns), 9)  # the skip rule saves model calls
        json.dumps(polity.api(db))
        last = json.loads(db.execute("select payload from metrics order by round desc limit 1").fetchone()[0])
        self.assertIn("entrenching_changes", last["polity"])
        server = make_server(path, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            data = json.load(urllib.request.urlopen(f"http://127.0.0.1:{server.server_address[1]}/api/polity"))
            self.assertEqual(data["rules"]["council_size"], polity.rules(db)["council_size"])
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
