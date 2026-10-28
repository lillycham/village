"""Command line: `python -m village up` runs the scheduler and the web view together."""
import argparse
import json
import threading

from .config import Config
from .llm import make_llm
from .scheduler import Village
from .store import connect, kv_get, kv_set
from .web import make_server
from .world import init_world

WORLD = ["agents", "seed", "goal", "consensus", "list_size", "quorum", "polity", "constitution",
         "first_election", "economy", "base_plots", "commons_plots"]  # only used when the world is made
RUNTIME = [
    "base_url", "model", "temperature", "max_tokens", "timeout", "feed", "compact_every",
    "memory_chars", "max_proposals", "item_format", "event_every", "event_first", "bulletin_ttl", "bulletin_reach", "delay",
    "max_rounds", "mock", "social_turn_p",
]


def parser():
    p = argparse.ArgumentParser(prog="village", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(s):
        s.add_argument("--db", default="village.db")

    def sim(s):
        common(s)
        s.add_argument("--agents", type=int, help="number of agents (new worlds only)")
        s.add_argument("--seed", type=int, help="random seed (new worlds only)")
        s.add_argument("--goal", help="the village goal (new worlds only)")
        s.add_argument("--consensus", action="store_true", default=None,
                       help="give the village a shared list with propose and endorse (new worlds only)")
        s.add_argument("--list-size", dest="list_size", type=int,
                       help="agreed items that finish the list (new worlds only)")
        s.add_argument("--max-proposals", dest="max_proposals", type=int,
                       help="items one agent may propose (0 = no limit)")
        s.add_argument("--item-format", dest="item_format", choices=["title", "free"],
                       help="list items: Title Case only (default), or free text up to 80 characters")
        s.add_argument("--quorum", type=int,
                       help="endorsements that make an item agreed; default a third of the agents")
        s.add_argument("--polity", action="store_true", default=None,
                       help="a constitution, a council, elections and a treasury (new worlds only)")
        s.add_argument("--constitution", choices=["flawed", "hardened"],
                       help="flawed: the council can change the rules by a simple majority. "
                            "hardened: rule changes need two thirds of all citizens (new worlds only)")
        s.add_argument("--economy", action="store_true", default=None,
                       help="land: scarce plots of private notebook to rent, win or be granted (needs --polity; new worlds only)")
        s.add_argument("--base-plots", dest="base_plots", type=int, help="plots each citizen starts with (new worlds only)")
        s.add_argument("--commons-plots", dest="commons_plots", type=int,
                       help="plots that nobody owns at the start (new worlds only)")
        s.add_argument("--first-election", dest="first_election", type=int,
                       help="round of the first vote; the campaign is the round before (new worlds only)")
        s.add_argument("--social-turn-p", dest="social_turn_p", type=float,
                       help="chance that an agent with nothing to decide still gets a turn")
        s.add_argument("--persona-override", dest="persona_override", action="append", metavar="HANDLE=TEXT",
                       help="replace one agent's persona (new worlds only; repeat for more agents)")
        s.add_argument("--goal-override", dest="goal_override", action="append", metavar="HANDLE=TEXT",
                       help="replace one agent's private goal (new worlds only)")
        s.add_argument("--mock", action="store_true", default=None, help="no model: fake answers")
        s.add_argument("--base-url", dest="base_url", help="OpenAI-style server, default :8080")
        s.add_argument("--model", help="model name sent to the server")
        s.add_argument("--temperature", type=float)
        s.add_argument("--max-tokens", dest="max_tokens", type=int)
        s.add_argument("--timeout", type=float, help="seconds to wait for one answer")
        s.add_argument("--extra", help='JSON of sampler options, e.g. {"min_p":0.1,"repeat_penalty":1.1}')
        s.add_argument("--no-constrain", action="store_true",
                       help="do not send a JSON schema (for servers that cannot use one)")
        s.add_argument("--feed", type=int, help="posts shown per turn")
        s.add_argument("--compact-every", dest="compact_every", type=int,
                       help="turns between memory compactions")
        s.add_argument("--memory-chars", dest="memory_chars", type=int)
        s.add_argument("--event-every", dest="event_every", type=int,
                       help="rounds between world bulletins (0 = never)")
        s.add_argument("--event-first", dest="event_first", type=int,
                       help="round of the first bulletin (0 = before anyone speaks)")
        s.add_argument("--bulletin-ttl", dest="bulletin_ttl", type=int,
                       help="rounds a bulletin stays on timelines (0 = for ever)")
        s.add_argument("--bulletin-reach", dest="bulletin_reach", type=float,
                       help="share of agents who see a bulletin directly (1 = everyone)")
        s.add_argument("--delay", type=float, help="seconds between turns")
        s.add_argument("--rounds", dest="max_rounds", type=int, help="stop after N rounds")

    s = sub.add_parser("up", help="run the scheduler and the web view")
    sim(s)
    s.add_argument("--port", type=int, default=8700)
    s.add_argument("--paused", action="store_true", help="start paused")
    sim(sub.add_parser("run", help="run the scheduler only"))
    s = sub.add_parser("web", help="run the web view only")
    common(s)
    s.add_argument("--port", type=int, default=8700)
    return p


def load(args):
    """Open the database. Make the world if it is new; take run-time flags either way."""
    db = connect(args.db)
    stored = kv_get(db, "config")
    cfg = Config.from_dict(stored or {})
    for key in (WORLD if stored is None else []) + RUNTIME:
        value = getattr(args, key, None)
        if value is not None:
            setattr(cfg, key, value)
    if args.extra:
        cfg.extra = json.loads(args.extra)
    if args.no_constrain:
        cfg.constrain = "none"
    if stored is None:
        if cfg.polity and cfg.consensus:
            raise SystemExit("--polity and --consensus are two different experiments: pick one")
        for flag, attr in (("persona_override", "persona_overrides"), ("goal_override", "goal_overrides")):
            pairs = getattr(args, flag, None) or []
            setattr(cfg, attr, dict(p.split("=", 1) for p in pairs))
        init_world(db, cfg)
    else:
        kv_set(db, "config", cfg.to_dict())
    return db, cfg


def main():
    args = parser().parse_args()
    if args.cmd == "web":
        server = make_server(args.db, args.port)
        print(f"http://127.0.0.1:{args.port}")
        server.serve_forever()
        return

    db, cfg = load(args)
    if getattr(args, "paused", False):
        kv_set(db, "paused", True)
    elif args.cmd in ("up", "run") and kv_get(db, "paused") and kv_get(db, "round", 0) == 0:
        kv_set(db, "paused", False)

    stop = threading.Event()
    village = Village(db, cfg, make_llm(cfg))
    worker = threading.Thread(target=village.run, args=(stop,), name="scheduler")
    worker.start()
    server = None
    if args.cmd == "up":
        server = make_server(args.db, args.port)
        print(f"http://127.0.0.1:{args.port}")
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        while worker.is_alive():
            worker.join(0.5)
    except KeyboardInterrupt:
        print("stopping after the current turn…")
    finally:
        stop.set()
        worker.join()
        if server:
            server.shutdown()


if __name__ == "__main__":
    main()
