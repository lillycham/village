"""World setup: personas (the per-agent priors), goals and the bulletins from outside."""
import random

from .store import kv_set, log_event

NAMES = [
    "mira", "tobias", "juno", "okafor", "linnea", "bram", "sasha", "ines", "pell", "wren",
    "dov", "marit", "oskar", "yuki", "hale", "petra", "cormac", "noor", "ellis", "tamsin",
    "rafe", "ada", "kit", "lotte", "silas", "bea", "anselm", "vera", "joss", "ottoline",
    "fenn", "hana", "basil", "isolde", "quill", "reuben", "sorrel", "thea", "ugo", "zora",
]

JOBS = [
    "a baker who gets up at four every morning", "a retired sailor", "a linguistics student",
    "a night-shift nurse", "a beekeeper", "a bus driver", "an amateur astronomer",
    "a secondhand bookseller", "a primary-school teacher", "a bicycle mechanic", "a ceramicist",
    "a tax accountant who secretly writes poetry", "a ferry pilot", "a widowed gardener",
    "a part-time lighthouse keeper", "a radio hobbyist", "a nervous apprentice electrician",
    "a retired chess champion", "a cheesemonger", "a translator of old maps",
]

INTERESTS = [
    "sourdough", "tide tables", "birdwatching", "old maps", "synthesizers", "mushroom foraging",
    "crossword puzzles", "knitting", "local history", "cycling", "board games", "folk songs",
    "composting", "astronomy", "typography", "fermentation", "kites", "tea", "swimming in cold water",
    "repairing clocks", "poetry", "bridge building", "moss", "trains", "letter writing",
    "street food", "ghost stories", "bread ovens", "fishing", "weather forecasting",
    "second-hand tools", "puppetry", "orchards", "canal boats", "long walks", "pickles",
]

TONES = [
    "dry and understated", "warm and chatty", "blunt", "earnest and a little anxious",
    "playful, fond of puns", "formal and old-fashioned", "terse: one short sentence at most",
    "rambling, loves tangents", "sceptical, asks pointed questions", "gently teasing",
    "wistful", "enthusiastic, uses exclamation marks",
]

QUIRKS = [
    "You often answer a question with a question.",
    "You like to propose concrete plans with numbers and dates.",
    "You hold grudges about small things.",
    "You love settling arguments by making a list.",
    "You are suspicious of anything new.",
    "You compliment people before you disagree with them.",
    "You mention your cat whenever you can.",
    "You like to nominate someone else to do the work.",
    "You always ask what the practical cost is.",
    "You quote proverbs, some of them invented.",
    "You remember everyone's birthday and say so.",
    "You never give a straight answer to a yes-or-no question.",
]

STANCES = [
    "Mornings are the best part of the day.",
    "Public transport should be free.",
    "The village should stay small.",
    "Old things should be repaired, not replaced.",
    "Everyone should learn one craft.",
    "Most rules are for show.",
    "Strangers should always be welcomed.",
    "Silence is underrated.",
    "Disagreement is healthy and should be loud.",
    "Big decisions should go to a vote.",
    "Tradition matters more than convenience.",
    "Screens make people lonelier.",
]

PRIVATE_GOALS = [
    "Get at least three people to try something you love.",
    "Find the person who disagrees with you most, and understand why.",
    "Become someone whom others come to for advice.",
    "Start a small club around one of your interests.",
    "Win one public argument with a good reason, not a loud one.",
    "Make friends with someone who is new to you.",
    "Get your favourite name picked for anything the village names.",
    "Keep the village from rushing into decisions.",
    "Make sure nobody is left out of any plan.",
    "Collect a list of everyone's favourite things.",
    "Get a plan agreed that you proposed yourself.",
    "Tell one good story and get people to retell it.",
]

WORLD_GOALS = [
    "The village wants a name for itself. Propose names, argue for them, and agree on one.",
    "The village wants to hold a gathering. Agree on a day, a place, and who brings what.",
    "The village wants to build a shared list of five recommendations (books, songs or recipes).",
    "The village wants to decide what to do with the empty building on the square.",
]

BULLETINS = [
    "Bulletin: the old bridge is closed for repairs until further notice.",
    "Bulletin: a travelling market will visit for one weekend. Stalls are free.",
    "Bulletin: heavy fog is forecast for the next three days.",
    "Bulletin: someone left a crate of apples on the square. No note.",
    "Bulletin: the well-known clock on the square stopped at 4:10 and nobody can fix it.",
    "Bulletin: a stranger arrived by boat and is asking about the village.",
    "Bulletin: the baker's oven is broken. There is no bread today.",
    "Bulletin: a letter arrived addressed to 'whoever is in charge'. Nobody opened it yet.",
    "Bulletin: the first frost came early this year.",
    "Bulletin: a rumour says the road to town will be closed next month.",
    "Bulletin: a very large fish was seen in the harbour.",
    "Bulletin: the library lost its roof in the storm.",
    "Bulletin: a brass band has offered to play for the village, for a price.",
    "Bulletin: someone has painted a mural on the old wall. People disagree about it.",
    "Bulletin: the village has a small surplus in its funds. Nobody agrees how to spend it.",
    "Bulletin: the stars were unusually bright last night.",
]


def make_persona(rng):
    interests = rng.sample(INTERESTS, 3)
    job, tone, quirk, stance = (rng.choice(x) for x in (JOBS, TONES, QUIRKS, STANCES))
    text = (
        f"You are {job}. You care about {interests[0]}, {interests[1]} and {interests[2]}. "
        f"Your style: {tone}. {quirk} You believe: {stance}"
    )
    return {"text": text, "interests": interests}


def consensus_goal(cfg):
    return (
        f"The village must agree on a shared list of {cfg.list_size} recommendations (books, songs "
        f"or recipes). Put an item forward with propose. Back an item with endorse. An item is "
        f"agreed once {cfg.quorum_size()} people have endorsed it. The list is done when "
        f"{cfg.list_size} items are agreed."
    )


def polity_goal(cfg):
    text = (
        "The village governs itself. Elect a council, make the rules, and decide what to do with "
        "the treasury, which grows by 10 coins every round. Read the constitution: it says who "
        "may do what, and how it can be changed."
    )
    if cfg.economy:
        text += (
            f" Everyone has a notebook of {cfg.base_plots * cfg.plot_chars} characters, the only thing you keep "
            "word for word, and plots of notebook are scarce. You can rent plots from neighbours, "
            "win a council seat, or ask the council."
        )
    return text


def apply_overrides(db, cfg):
    """Replace chosen agents' personas or private goals. Fails loudly on a handle that is not there."""
    import json

    handles = [r["handle"] for r in db.execute("select handle from agents where id>0")]
    for table, key in ((cfg.persona_overrides, "persona"), (cfg.goal_overrides, "goal")):
        for handle, text in table.items():
            if handle not in handles:
                raise SystemExit(f"override for @{handle}, but this world has: {', '.join(handles)}")
            if key == "persona":
                row = db.execute("select persona from agents where handle=?", (handle,)).fetchone()
                persona = json.loads(row["persona"])
                persona["text"] = text
                db.execute("update agents set persona=? where handle=?", (json.dumps(persona), handle))
            else:
                db.execute("update agents set goal=? where handle=?", (text, handle))
    db.commit()


def init_world(db, cfg):
    """Create the agents, the seed follow graph and the control keys."""
    import json

    rng = random.Random(cfg.seed)
    names = rng.sample(NAMES, min(cfg.agents, len(NAMES)))
    while len(names) < cfg.agents:
        names.append(f"{rng.choice(NAMES)}{len(names) + 1}")

    db.execute("insert into agents(id, handle, persona, goal) values(0, 'world', '{}', '')")
    for i, handle in enumerate(names, 1):
        db.execute(
            "insert into agents(id, handle, persona, goal) values(?,?,?,?)",
            (i, handle, json.dumps(make_persona(rng)), rng.choice(PRIVATE_GOALS)),
        )
    ids = list(range(1, cfg.agents + 1))
    for i in ids:
        for j in rng.sample([x for x in ids if x != i], min(2, len(ids) - 1)):
            db.execute("insert into follows(src, dst, step) values(?,?,0)", (i, j))
    db.commit()

    kv_set(db, "config", cfg.to_dict())
    apply_overrides(db, cfg)
    if cfg.polity:
        from . import polity

        polity.init(db, cfg)
        if cfg.economy:
            from . import economy

            economy.init(db, cfg)
    elif cfg.economy:
        raise SystemExit("--economy needs --polity: the land is shared out by the constitution")
    goal = polity_goal(cfg) if cfg.polity else consensus_goal(cfg) if cfg.consensus else rng.choice(WORLD_GOALS)
    kv_set(db, "world_goal", cfg.goal or goal)
    kv_set(db, "round", 0)
    kv_set(db, "step", 0)
    kv_set(db, "paused", False)
    kv_set(db, "round_done", [])
    kv_set(db, "bulletin_round", -1)
    log_event(db, 0, 0, 0, "init", {"agents": cfg.agents, "seed": cfg.seed})
