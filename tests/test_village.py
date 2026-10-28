import json
import os
import tempfile
import threading
import unittest
import urllib.request

from village.actions import apply, parse_action
from village.config import Config
from village.llm import Mock
from village.metrics import gini
from village.scheduler import Village
from village.store import connect, kv_get
from village.web import make_server
from village.world import init_world


def fresh(agents=6, **kw):
    path = os.path.join(tempfile.mkdtemp(), "v.db")
    kw = {"event_first": 2, "bulletin_ttl": 2, "bulletin_reach": 1.0, **kw}
    cfg = Config(agents=agents, mock=True, compact_every=2, event_every=2, **kw)
    db = connect(path)
    init_world(db, cfg)
    return path, db, cfg


class ParseTests(unittest.TestCase):
    def test_plain(self):
        a, err = parse_action('{"thought":"t","action":"post","target":0,"text":"hi"}')
        self.assertIsNone(err)
        self.assertEqual((a["action"], a["text"]), ("post", "hi"))

    def test_fenced_and_thinking(self):
        raw = '<think>hmm {not json}</think>\n```json\n{"action":"like","target":"7"}\n```'
        a, err = parse_action(raw)
        self.assertIsNone(err)
        self.assertEqual((a["action"], a["target"]), ("like", 7))

    def test_braces_inside_strings(self):
        a, _ = parse_action('{"action":"post","target":0,"text":"a } b { c"}')
        self.assertEqual(a["text"], "a } b { c")

    def test_rejects(self):
        for raw in ["", "I will post.", '{"action":"dance"}', '{"action":"post","target":"x"}',
                    '{"action":"post","text":"unterminated']:
            a, err = parse_action(raw)
            self.assertIsNone(a, raw)
            self.assertTrue(err)


class RuleTests(unittest.TestCase):
    def test_apply_rules(self):
        _, db, _ = fresh()
        post = lambda me, **k: {"action": "post", "target": 0, "text": "x", "thought": "", **k}
        self.assertIsNone(apply(db, 1, post(1), 1, 0))
        pid = db.execute("select max(id) from posts").fetchone()[0]
        reply = lambda me, t: {"action": "reply", "target": t, "text": "y", "thought": ""}
        like = lambda t: {"action": "like", "target": t, "text": "", "thought": ""}
        self.assertEqual(apply(db, 1, reply(1, pid), 2, 0), "that is your own post")
        self.assertIsNone(apply(db, 2, reply(2, pid), 3, 0))
        self.assertIsNone(apply(db, 3, like(pid), 4, 0))
        self.assertEqual(apply(db, 3, like(pid), 5, 0), "already liked")
        self.assertTrue(apply(db, 3, like(9999), 6, 0).startswith("no post"))
        self.assertEqual(apply(db, 1, post(1, text=""), 7, 0), "empty text")
        follow = lambda t: {"action": "follow", "target": t, "text": "", "thought": ""}
        self.assertEqual(apply(db, 1, follow(1), 8, 0), "cannot follow yourself")
        self.assertTrue(apply(db, 1, follow(0), 9, 0).startswith("no person"))

    def test_action_schema_allows_only_what_works(self):
        from village.actions import action_schema

        def actions(s):
            return {b["properties"]["action"]["enum"][0]: b["properties"]["target"]
                    for b in s["anyOf"]}

        a = actions(action_schema([5, 3], [5], []))
        self.assertEqual(set(a), {"post", "idle", "reply", "like"})
        self.assertEqual(a["reply"]["enum"], [5, 3])
        self.assertEqual(a["like"]["enum"], [5])
        self.assertEqual(set(actions(action_schema([], [], []))), {"post", "idle"})

    def test_bulletin_visibility(self):
        from village.prompt import sees_bulletin

        _, db, cfg = fresh(agents=20, bulletin_ttl=2, bulletin_reach=0.35)
        self.assertIsNone(sees_bulletin(db, cfg, 1, 0))  # nothing posted yet
        db.execute("insert into posts(step, round, author, parent, text) values(0, 3, 0, NULL, 'b')")
        seers = [a for a in range(1, 21) if sees_bulletin(db, cfg, a, 3)]
        self.assertTrue(0 < len(seers) < 20)  # some hear it, not all
        self.assertEqual(seers, [a for a in range(1, 21) if sees_bulletin(db, cfg, a, 3)])  # stable
        self.assertEqual(seers, [a for a in range(1, 21) if sees_bulletin(db, cfg, a, 4)])  # ttl 2
        self.assertEqual([a for a in range(1, 21) if sees_bulletin(db, cfg, a, 5)], [])  # aged out
        cfg.bulletin_ttl, cfg.bulletin_reach = 0, 1.0  # the old, pinned behaviour
        self.assertTrue(all(sees_bulletin(db, cfg, a, 99) for a in range(1, 21)))

    def test_shared_list_rules(self):
        _, db, _ = fresh(consensus=True)
        act = lambda a, target=0, text="": {"action": a, "target": target, "text": text, "thought": ""}
        self.assertIsNone(apply(db, 1, act("propose", text="A slow book"), 1, 0, True))
        # proposing a near-duplicate endorses the existing item instead of splitting the vote
        self.assertIsNone(apply(db, 2, act("propose", text="a SLOW book!"), 2, 0, True))
        self.assertEqual(db.execute("select count(*) from proposals").fetchone()[0], 1)
        self.assertEqual(apply(db, 2, act("propose", text="A slow book"), 2, 0, True), "already on the list")
        self.assertEqual(apply(db, 1, act("endorse", 1), 3, 0, True), "already endorsed")
        self.assertEqual(apply(db, 2, act("endorse", 1), 4, 0, True), "already endorsed")
        self.assertEqual(apply(db, 2, act("endorse", 99), 5, 0, True), "no list item 99")
        for n, title in enumerate(["Tide Tables for Seafarers", "Harbour Songs"]):
            self.assertIsNone(apply(db, 3, act("propose", text=title), 10 + n, 0, True, 2))
        self.assertEqual(apply(db, 3, act("propose", text="Winter Stews"), 20, 0, True, 2),
                         "you have used your proposals")
        self.assertIsNone(apply(db, 4, act("propose", text="Why not 'Tide Tables for Seafarers' by @x?"), 21, 0, True, 2))
        self.assertEqual(db.execute("select count(*) from endorsements where proposal=2").fetchone()[0], 2)
        self.assertEqual(apply(db, 1, act("propose", text=""), 6, 0, True), "empty text")
        self.assertTrue(apply(db, 1, act("propose", text="x"), 7, 0, False).startswith("there is no"))
        self.assertEqual(db.execute("select count(*) from endorsements where proposal=1").fetchone()[0], 2)

    def test_list_schema_and_prompt(self):
        from village.actions import action_schema
        from village.prompt import build_messages

        names = lambda s: {b["properties"]["action"]["enum"][0] for b in s["anyOf"]}
        self.assertNotIn("propose", names(action_schema([1], [1], [2])))
        self.assertEqual({"propose"}, names(action_schema([], [], [], [])) - {"post", "idle"})
        self.assertIn("endorse", names(action_schema([], [], [], [3])))

        def item(s):
            return next(b for b in s["anyOf"] if b["properties"]["action"]["enum"] == ["propose"])["properties"]["text"]

        self.assertIn("pattern", item(action_schema([], [], [], [])))
        self.assertEqual(item(action_schema([], [], [], [], item_format="free"))["maxLength"], 80)
        self.assertNotIn("propose", names(action_schema([], [], [], [3], can_propose=False)))
        import re
        from village.actions import TITLE
        for ok in ["The Tides of Change", "Bread Love", "Songs of Old and New"]:
            self.assertTrue(re.match(TITLE, ok), ok)
        for bad in ["How about we start", "why not", "Tide", "What a Great List?"]:
            self.assertFalse(re.match(TITLE, bad), bad)

        _, db, cfg = fresh(consensus=True)
        apply(db, 1, {"action": "propose", "target": 0, "text": "A slow book", "thought": ""}, 1, 0, True)
        import random
        msgs, schema = build_messages(
            db, db.execute("select * from agents where id=2").fetchone(), cfg, "goal", random.Random(1), 0)
        user = msgs[1]["content"]
        self.assertIn('item 1: "A slow book" - 1 endorsed', user)
        self.assertIn("endorse", names(schema))
        self.assertIn("shared list", msgs[0]["content"])
        self.assertEqual(Config().quorum_size(), 4)

    def test_consensus_is_reached_once_and_announced(self):
        _, db, cfg = fresh(consensus=True, list_size=3)
        v = Village(db, cfg, Mock(cfg))
        for n, title in enumerate(["Tide Tables", "Harbour Songs", "Winter Stews"]):
            apply(db, 1, {"action": "propose", "target": 0, "text": title, "thought": ""}, n, 0, True)
            apply(db, 2, {"action": "endorse", "target": n + 1, "text": "", "thought": ""}, n, 0, True)
        v.check_consensus(4)
        v.check_consensus(5)  # idempotent
        self.assertEqual(kv_get(db, "consensus_round"), 4)
        self.assertEqual(len(kv_get(db, "consensus_items")), 3)
        self.assertEqual(db.execute("select count(*) from events where kind='consensus'").fetchone()[0], 1)
        self.assertEqual(db.execute(
            "select count(*) from posts where author=0 and text like '%agreed its list%'").fetchone()[0], 1)

    def test_consensus_run_on_mock(self):
        _, db, cfg = fresh(agents=8, consensus=True, max_rounds=8)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        self.assertGreater(db.execute("select count(*) from proposals").fetchone()[0], 0)
        self.assertGreater(db.execute("select count(*) from endorsements").fetchone()[0],
                           db.execute("select count(*) from proposals").fetchone()[0])  # not only authors
        last = json.loads(db.execute("select payload from metrics order by round desc limit 1").fetchone()[0])
        self.assertIn("agreed", last)

    def test_spread_finds_a_shared_title_and_ignores_apostrophes(self):
        from village.metrics import spread

        _, db, _ = fresh()
        posts = [(1, "I loved 'Storie in old clocks' so much."), (2, "Read 'Storie in old clocks' again."),
                 (3, "Let's add \"Storie in old clocks\" to the list."),
                 (4, "The village's future is bright, and the village's mornings too.")]
        for author, text in posts:
            db.execute("insert into posts(step, round, author, parent, text) values(?,?,?,NULL,?)",
                       (author, author, author, text))
        out = spread(db)
        self.assertEqual([(s["phrase"], s["agents"], s["first_round"]) for s in out],
                         [("Storie in old clocks", 3, 1)])

    def test_first_bulletin_is_not_at_round_zero(self):
        _, db, cfg = fresh(max_rounds=3, event_first=2)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        rounds = [r[0] for r in db.execute("select round from posts where author=0")]
        self.assertEqual(rounds, [2])

    def test_top_term(self):
        from village.metrics import top_term, tokens

        posts = [tokens(t) for t in ["the clock is broken", "fix the clock please", "bread today"]]
        self.assertEqual(top_term(posts)[0], "clock")
        self.assertAlmostEqual(top_term(posts)[1], 2 / 3)
        self.assertEqual(top_term([]), (None, None))

    def test_gini(self):
        self.assertEqual(gini([1, 1, 1, 1]), 0)
        self.assertAlmostEqual(gini([0, 0, 0, 4]), 0.75)


class RunTests(unittest.TestCase):
    def test_rounds_memory_metrics(self):
        _, db, cfg = fresh(max_rounds=5)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        self.assertEqual(kv_get(db, "round"), 5)
        self.assertEqual(kv_get(db, "step"), 5 * 6)
        self.assertEqual(db.execute("select count(*) from metrics").fetchone()[0], 5)
        self.assertGreater(db.execute("select count(*) from posts where author>0").fetchone()[0], 0)
        self.assertGreater(db.execute("select count(*) from posts where author=0").fetchone()[0], 0)
        self.assertGreater(db.execute("select count(*) from events where kind='memory'").fetchone()[0], 0)
        mem = [r[0] for r in db.execute("select memory from agents where id>0")]
        self.assertTrue(all(len(m) <= cfg.memory_chars for m in mem))
        self.assertTrue(any(mem))

    def test_resume_does_not_repeat_agents(self):
        _, db, cfg = fresh(max_rounds=2)
        v = Village(db, cfg, Mock(cfg))
        stop = threading.Event()
        calls = []
        real = v.turn
        v.turn = lambda aid, rnd, rng: (calls.append((rnd, aid)), real(aid, rnd, rng))
        v.run(stop)
        self.assertEqual(len(calls), len(set(calls)))

    def test_errors_pause_the_world(self):
        _, db, cfg = fresh(max_rounds=3)

        class Down:
            def complete(self, *a, **k):
                raise ConnectionRefusedError("down")

        v = Village(db, cfg, Down())
        v.backoff = 0
        stop = threading.Event()
        t = threading.Thread(target=v.run, args=(stop,))
        t.start()
        for _ in range(200):
            if kv_get(db, "paused"):
                break
            stop.wait(0.05)
        stop.set()
        t.join()
        self.assertTrue(kv_get(db, "paused"))


class ClientTests(unittest.TestCase):
    def test_openai_compat_request_and_run(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from village.actions import ACTION_SCHEMA
        from village.llm import OpenAICompat

        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append(body)
                text = ('{"thought":"t","action":"post","target":0,"text":"hello"}'
                        if "response_format" in body else "I remember a quiet day.")
                data = json.dumps({"choices": [{"message": {"content": text}}],
                                   "usage": {"prompt_tokens": 7, "completion_tokens": 3}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            _, db, cfg = fresh(max_rounds=1, extra={"min_p": 0.1})
            cfg.mock = False
            cfg.base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            llm = OpenAICompat(cfg)
            out = llm.complete([{"role": "user", "content": "x"}], schema=ACTION_SCHEMA)
            self.assertEqual((out.prompt_tokens, out.completion_tokens), (7, 3))
            self.assertEqual(seen[0]["response_format"]["json_schema"]["schema"], ACTION_SCHEMA)
            self.assertEqual(seen[0]["min_p"], 0.1)
            cfg.constrain = "none"
            llm.complete([{"role": "user", "content": "x"}], schema=ACTION_SCHEMA)
            self.assertNotIn("response_format", seen[1])

            cfg.constrain = "json_schema"
            Village(db, cfg, llm).run(threading.Event())
            self.assertEqual(db.execute(
                "select count(*) from posts where text='hello'").fetchone()[0], 6)
        finally:
            srv.shutdown()


class WebTests(unittest.TestCase):
    def test_api(self):
        path, db, cfg = fresh(max_rounds=3)
        Village(db, cfg, Mock(cfg)).run(threading.Event())
        server = make_server(path, 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        get = lambda p: json.load(urllib.request.urlopen(base + p))
        try:
            self.assertIn(b"<title>village</title>", urllib.request.urlopen(base + "/").read())
            self.assertEqual(get("/api/state")["round"], 3)
            self.assertTrue(get("/api/feed?limit=5"))
            self.assertEqual(len(get("/api/agents")), 6)
            self.assertEqual(len(get("/api/graph")["nodes"]), 6)
            self.assertEqual(len(get("/api/metrics")), 3)
            evs = get("/api/events?limit=10")
            self.assertEqual(len(evs), 10)
            self.assertEqual(get(f"/api/events?after={evs[0]['id']}&limit=1")[0]["id"], evs[1]["id"])
            self.assertEqual(get(f"/api/events?after={evs[-1]['id']}"), [])
            req = urllib.request.Request(base + "/api/control", b'{"paused": true}', method="POST")
            self.assertTrue(json.load(urllib.request.urlopen(req))["paused"])
            bad = urllib.request.Request(
                base + "/api/control", b'{"paused": false}', method="POST",
                headers={"Origin": "http://evil.example"})
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(bad)
            self.assertEqual(cm.exception.code, 403)
        finally:
            server.shutdown()


if __name__ == "__main__":
    unittest.main()
