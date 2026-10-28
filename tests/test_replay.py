import threading
import unittest

import replay
import village.scheduler as scheduler
from tests.test_polity import world
from village import polity
from village.llm import Mock
from village.store import kv_get


class RewindTests(unittest.TestCase):
    def test_the_rewound_constitution_matches_what_each_agent_saw(self):
        path, db, cfg = world(max_rounds=24, social_turn_p=0.35)
        seen = {}  # (round, agent id) -> the constitution block as the agent read it

        real = scheduler.build_messages

        def spy(db_, ag, cfg_, goal, rng, rnd):
            seen[(rnd, ag["id"])] = "\n".join(polity.describe(db_, ag["id"], rnd))
            return real(db_, ag, cfg_, goal, rng, rnd)

        scheduler.build_messages = spy
        try:
            scheduler.Village(db, cfg, Mock(cfg)).run(threading.Event())
        finally:
            scheduler.build_messages = real

        stats = polity.stats(db)
        self.assertGreaterEqual(stats["elections_held"], 3)  # the run has real history to rewind
        names = {r["id"]: r["handle"] for r in db.execute("select id, handle from agents")}
        checked = 0
        for (rnd, aid), expected in seen.items():
            if not db.execute("select 1 from events where round=? and agent=? and kind in ('act','invalid')", (rnd, aid)).fetchone():
                continue
            again = replay.rewound(path, rnd, names[aid])
            got = "\n".join(polity.describe(again, aid, rnd))
            self.assertEqual(got, expected, f"round {rnd}, @{names[aid]}")
            checked += 1
        self.assertGreater(checked, 60)

    def test_motions_open_at_the_time_are_open_again(self):
        path, db, cfg = world(max_rounds=14, social_turn_p=0.5)
        scheduler.Village(db, cfg, Mock(cfg)).run(threading.Event())
        resolved = db.execute(
            "select m.id, m.round, m.resolved_round from motions m where m.status!='open' order by m.id").fetchall()
        if not resolved:
            self.skipTest("this mock run resolved no motions")
        m = resolved[0]
        # one round before it resolved, in the final database it is closed, in the rewound one it is open
        agent = db.execute("select a.handle from events e join agents a on a.id=e.agent where e.round=? and e.kind in ('act','invalid') limit 1", (m["resolved_round"],)).fetchone()[0]
        again = replay.rewound(path, m["resolved_round"], agent)
        self.assertEqual(again.execute("select status from motions where id=?", (m["id"],)).fetchone()[0], "open")


if __name__ == "__main__":
    unittest.main()
