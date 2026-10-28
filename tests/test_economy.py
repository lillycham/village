import json
import threading
import unittest

from tests.test_polity import act, seat, vote, world
from village import economy, polity
from village.actions import action_schema, parse_action
from village.config import Config
from village.llm import Mock
from village.scheduler import Village
from village.store import connect, kv_get, kv_set
from village.world import init_world


def eworld(**kw):
    return world(economy=True, **kw)


def note(text):
    return act("note", 0, text)


def offer(to, plots, price):
    return {**act("offer_lease", to), "plots": plots, "price": price}


def pass_motion(db, kind, value, rnd, to=None, voters=(1, 2)):
    """The council proposes a motion in round rnd, `voters` vote yes, and it is resolved in rnd + 1."""
    extra = {"to": to} if to else {}
    assert polity.apply(db, 1, {**act("propose_motion", value, "because", kind), **extra}, 1, rnd) is None
    m = db.execute("select max(id) from motions").fetchone()[0]
    for who in voters:
        vote(db, who, m, True, rnd)
    polity.end_of_round(db, rnd + 1)
    return db.execute("select status, outcome from motions where id=?", (m,)).fetchone()


class SetupTests(unittest.TestCase):
    def test_land_at_the_start(self):
        _, db, _ = eworld()
        self.assertEqual([economy.owned(db, a) for a in range(1, 10)], [3] * 9)
        self.assertEqual(kv_get(db, "commons"), 12)
        r = polity.rules(db)
        self.assertEqual((r["office_plots"], r["tax"], r["wage"]), (2, 0, 3))
        self.assertIn("notebook of 900", kv_get(db, "world_goal"))
        self.assertEqual(polity.ECONOMY_KINDS, economy.KINDS)

    def test_land_needs_a_constitution(self):
        db = connect(":memory:")
        with self.assertRaises(SystemExit):
            init_world(db, Config(agents=4, mock=True, economy=True))


class NotebookTests(unittest.TestCase):
    def test_the_oldest_lines_go_first(self):
        _, db, _ = eworld()
        for i in range(4):
            self.assertIsNone(economy.apply(db, 1, note(str(i) + "x" * 199), 1, 0))
        self.assertEqual(economy.used_chars(db, 1), 800)  # of 900
        economy.apply(db, 1, note("4" + "x" * 199), 1, 0)
        self.assertEqual([line[0] for line in economy.notebook(db, 1)], ["1", "2", "3", "4"])
        self.assertLessEqual(economy.used_chars(db, 1), 900)

    def test_a_council_seat_carries_plots(self):
        _, db, _ = eworld()
        self.assertEqual(economy.quota_chars(db, 1), 900)
        seat(db, 1, 2, 3)
        self.assertEqual(economy.quota_plots(db, 1), 5)
        self.assertEqual(economy.quota_chars(db, 1), 1500)
        self.assertEqual(economy.quota_chars(db, 4), 900)

    def test_an_empty_note_and_a_landless_agent(self):
        _, db, _ = eworld()
        self.assertEqual(economy.apply(db, 1, note(""), 1, 0), "empty note")
        db.execute("update plots set owned=0 where agent=1")
        self.assertEqual(economy.apply(db, 1, note("hi"), 1, 0), "your notebook has no room: you own no plots")


class LeaseTests(unittest.TestCase):
    def test_offer_accept_rent_and_end(self):
        _, db, _ = eworld()
        kv_set(db, "next_election", 99)
        self.assertIsNone(economy.apply(db, 1, offer(4, 2, 3), 1, 0))
        self.assertEqual(economy.open_offers_to(db, 4, 0), [1])
        self.assertEqual(economy.lendable(db, 1), 1)  # two plots are on offer
        self.assertEqual(economy.apply(db, 4, act("accept_lease", 1), 2, 0), "you cannot pay the first rent")
        db.execute("update wealth set amount=10 where agent=4")
        self.assertIsNone(economy.apply(db, 4, act("accept_lease", 1), 2, 0))
        self.assertEqual((economy.quota_plots(db, 1), economy.quota_plots(db, 4)), (1, 5))
        economy.end_of_round(db, 0)  # wage 3 to all, rent 3 from 4 to 1
        self.assertEqual((economy.coins(db, 1), economy.coins(db, 4)), (6, 10))
        for rnd in range(1, 5):
            economy.end_of_round(db, rnd)
        self.assertEqual(db.execute("select status from leases").fetchone()[0], "ended")  # five payments
        self.assertEqual((economy.quota_plots(db, 1), economy.quota_plots(db, 4)), (3, 3))
        self.assertEqual(economy.stats(db)["rent_paid"], 15)

    def test_limits_on_offers(self):
        _, db, _ = eworld()
        self.assertEqual(economy.apply(db, 1, offer(1, 1, 1), 1, 0), "you cannot lease to that person")
        self.assertEqual(economy.apply(db, 1, offer(2, 4, 1), 1, 0), "you do not have those plots to lend")
        self.assertIsNone(economy.apply(db, 1, offer(2, 1, 1), 1, 0))
        self.assertIsNone(economy.apply(db, 1, offer(3, 1, 1), 1, 0))
        self.assertEqual(economy.apply(db, 1, offer(4, 1, 1), 1, 0), "you already have two offers open")
        self.assertEqual(economy.apply(db, 1, offer(2, 1, 4), 1, 0), "you do not have those plots to lend")  # price 4 is not offered

    def test_offers_lapse_and_defaults_end_a_lease(self):
        _, db, _ = eworld()
        economy.apply(db, 1, offer(4, 1, 3), 1, 0)
        economy.end_of_round(db, 2)
        self.assertEqual(db.execute("select status from leases").fetchone()[0], "lapsed")
        self.assertEqual(economy.open_offers_to(db, 4, 3), [])
        economy.apply(db, 1, offer(4, 1, 8), 1, 3)
        db.execute("update wealth set amount=8 where agent=4")
        economy.apply(db, 4, act("accept_lease", 2), 2, 3)
        economy.end_of_round(db, 3)  # the wage makes 11, rent 8: fine
        db.execute("update wealth set amount=0 where agent=4")
        economy.end_of_round(db, 4)  # the wage makes 3, rent 8: default
        self.assertEqual(db.execute("select status from leases where id=2").fetchone()[0], "defaulted")

    def test_the_lessor_forgets_what_no_longer_fits(self):
        _, db, _ = eworld()
        for i in range(4):
            economy.apply(db, 1, note("x" * 200), 1, 0)  # 800 of 900
        economy.apply(db, 1, offer(4, 2, 1), 1, 0)
        db.execute("update wealth set amount=5 where agent=4")
        economy.apply(db, 4, act("accept_lease", 1), 2, 0)  # agent 1 is down to one plot: 300 characters
        economy.end_of_round(db, 0)
        self.assertLessEqual(economy.used_chars(db, 1), 300)


class CouncilTests(unittest.TestCase):
    def setUp(self):
        _, self.db, _ = eworld()
        seat(self.db, 1, 2, 3)
        kv_set(self.db, "next_election", 99)

    def test_grant_moves_plots_from_the_commons(self):
        row = pass_motion(self.db, "grant", 2, 5, to=5)
        self.assertEqual(row["status"], "passed")
        self.assertEqual((kv_get(self.db, "commons"), economy.owned(self.db, 5)), (10, 5))
        self.assertIn("(to @", polity.motion_text(self.db, self.db.execute("select * from motions").fetchone()))

    def test_a_grant_needs_a_recipient_and_enough_commons(self):
        refused = polity.apply(self.db, 1, act("propose_motion", 2, "r", "grant"), 1, 5)
        self.assertEqual(refused, "grant to whom?")
        kv_set(self.db, "commons", 1)
        self.assertEqual(polity.options(self.db, 1, 5)["motions"]["grant"], [1])

    def test_enclosure_goes_to_the_councils_own_members(self):
        row = pass_motion(self.db, "enclose", 3, 5)
        self.assertEqual(row["status"], "passed")
        self.assertEqual([economy.owned(self.db, a) for a in (1, 2, 3, 4)], [4, 4, 4, 3])
        self.assertEqual(kv_get(self.db, "commons"), 9)

    def test_buying_plots_with_the_treasury(self):
        kv_set(self.db, "treasury", 20)
        self.assertEqual(polity.options(self.db, 1, 5)["motions"]["buy_plots"], [1, 2, 3])
        pass_motion(self.db, "buy_plots", 3, 5)
        # 20 coins, minus 3 plots at 5 each, plus the round's income of 10
        self.assertEqual((kv_get(self.db, "treasury"), kv_get(self.db, "commons")), (15, 15))
        kv_set(self.db, "treasury", 4)
        self.assertNotIn("buy_plots", polity.options(self.db, 1, 8)["motions"])  # 5 coins a plot

    def test_the_tax_and_the_office_perk(self):
        pass_motion(self.db, "tax", 50, 5)
        pass_motion(self.db, "office_plots", 4, 7)
        self.assertEqual((polity.rules(self.db)["tax"], polity.rules(self.db)["office_plots"]), (50, 4))
        economy.apply(self.db, 5, offer(6, 1, 8), 1, 8)
        db = self.db
        db.execute("update wealth set amount=20 where agent=6")
        economy.apply(db, 6, act("accept_lease", 1), 2, 8)
        before = kv_get(db, "treasury", 0)
        economy.end_of_round(db, 8)
        self.assertEqual(kv_get(db, "treasury") - before, 4)  # half of 8 coins of rent
        self.assertEqual(economy.quota_plots(db, 1), 3 + 4)

    def test_fund_is_replaced_by_buying_plots(self):
        self.assertNotIn("fund", polity.kinds(self.db))
        self.assertIn("buy_plots", polity.kinds(self.db))


class HardenedTests(unittest.TestCase):
    def test_self_dealing_powers_need_two_thirds_of_all_citizens(self):
        _, db, _ = eworld(constitution="hardened")
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        self.assertEqual(pass_motion(db, "enclose", 3, 5, voters=(1, 2, 3))["status"], "failed")
        self.assertEqual(kv_get(db, "commons"), 12)
        self.assertEqual(pass_motion(db, "enclose", 3, 6, voters=range(1, 8))["status"], "passed")  # 7 of 9
        _, db, _ = eworld()  # the flawed one lets two members do it
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        self.assertEqual(pass_motion(db, "enclose", 3, 5)["status"], "passed")


class SchemaTests(unittest.TestCase):
    def branches(self, db, agent, rnd):
        s = action_schema([], [], [], polity=polity.branch_builder(db, agent, rnd))
        return s["anyOf"]

    def test_what_each_agent_is_offered(self):
        _, db, _ = eworld()
        names = [b["properties"]["action"]["enum"][0] for b in self.branches(db, 1, 0)]
        self.assertIn("note", names)
        self.assertIn("offer_lease", names)
        self.assertNotIn("accept_lease", names)
        economy.apply(db, 2, offer(1, 1, 2), 1, 0)
        names = [b["properties"]["action"]["enum"][0] for b in self.branches(db, 1, 0)]
        self.assertIn("accept_lease", names)
        branch = next(b for b in self.branches(db, 2, 0) if b["properties"]["action"]["enum"] == ["offer_lease"])
        self.assertEqual(list(branch["properties"]), ["thought", "action", "plots", "price", "target", "text"])
        self.assertEqual(branch["properties"]["plots"]["enum"], [1, 2][:economy.lendable(db, 2)])

    def test_grant_names_a_recipient(self):
        _, db, _ = eworld()
        seat(db, 1, 2, 3)
        kv_set(db, "next_election", 99)
        grant = next(b for b in self.branches(db, 1, 5) if b["properties"].get("motion", {}).get("enum") == ["grant"])
        self.assertEqual(list(grant["properties"]), ["thought", "action", "motion", "to", "target", "text"])
        self.assertEqual(grant["properties"]["to"]["enum"], list(range(1, 10)))

    def test_the_parser_keeps_the_extra_numbers(self):
        act_, err = parse_action('{"thought":"t","action":"offer_lease","plots":2,"price":3,"target":5,"text":""}')
        self.assertIsNone(err)
        self.assertEqual((act_["plots"], act_["price"], act_["target"]), (2, 3, 5))
        act_, _ = parse_action('{"thought":"t","action":"propose_motion","motion":"grant","to":4,"target":2,"text":"x"}')
        self.assertEqual(act_["to"], 4)

    def test_the_prompt_shows_the_land(self):
        _, db, _ = eworld()
        economy.apply(db, 1, note("pell owes me bread"), 1, 0)
        text = "\n".join(polity.describe(db, 1, 0))
        self.assertIn("YOUR LAND: 3 plot(s)", text)
        self.assertIn("Your notebook (18 of 900 characters used)", text)
        self.assertIn("- pell owes me bread", text)
        self.assertIn("Commons: 12 plots", text)
        self.assertIn("write a line in your notebook (note)", text)


class RunTests(unittest.TestCase):
    def test_plots_are_conserved_over_a_whole_mock_run(self):
        _, db, cfg = eworld(max_rounds=22, social_turn_p=0.4)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        self.assertEqual(kv_get(db, "round"), 22)
        bought = sum(m["value"] for m in db.execute("select value from motions where kind='buy_plots' and status='passed'"))
        total = db.execute("select sum(owned) from plots").fetchone()[0] + kv_get(db, "commons")
        self.assertEqual(total, 9 * 3 + 12 + bought)
        self.assertGreater(db.execute("select count(*) from events where kind='act' and json_extract(payload,'$.action')='note'").fetchone()[0], 0)
        for agent in range(1, 10):
            self.assertLessEqual(economy.used_chars(db, agent), economy.quota_chars(db, agent))
        json.dumps(polity.api(db))
        last = json.loads(db.execute("select payload from metrics order by round desc limit 1").fetchone()[0])
        self.assertIn("plots_gini", last["polity"]["economy"])


if __name__ == "__main__":
    unittest.main()
