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

WORLD = ["agents", "seed", "goal", "consensus", "list_size", "quorum"]  # only used when the world is made
RUNTIME = [
    "base_url", "model", "temperature", "max_tokens", "timeout", "feed", "compact_every",
    "memory_chars", "max_proposals", "item_format", "event_every", "event_first", "bulletin_ttl", "bulletin_reach", "delay",
    "max_rounds", "mock",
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
