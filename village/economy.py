"""Land: a scarce, useful thing for politics to be about. (Economy mode, on top of polity.)

A plot is `plot_chars` characters of private notebook. The notebook is the only text an agent
keeps word for word, and it is in the agent's prompt every turn. An agent with more plots
remembers more, and an agent with fewer plots forgets: the scarcity costs a real capability.

Supply is fixed. Each citizen owns `base_plots`, and the commons holds plots that nobody owns.
More plots come from:
  - renting from a neighbour (`offer_lease`, `accept_lease`);
  - a council seat, which carries `office_plots` while it is held;
  - the council: `grant` (commons to one citizen), `enclose` (commons to the council's own
    members), `buy_plots` (the treasury buys plots for the commons), and `tax` on rent.
Coins come from a wage. Rent moves coins between agents each round.

The notebook is trimmed at the end of each round: when it is over quota the oldest lines go first.
"""
from . import polity
from .store import kv_get, kv_set, log_event

DEFAULT_RULES = {"office_plots": 2, "tax": 0, "wage": 3}
KINDS = ("grant", "office_plots", "enclose", "tax", "buy_plots")
ACTIONS = ("note", "offer_lease", "accept_lease")
PROTECTED = ("enclose", "office_plots")  # self-dealing powers: two thirds of ALL citizens when hardened
PLOT_PRICE = 5  # coins the treasury pays for one plot added to the commons
PLOTS = [1, 2, 3]
PRICES = [1, 2, 3, 5, 8]
VALUES = {"office_plots": [0, 1, 2, 3, 4], "tax": [0, 10, 25, 50]}
OFFER_ROUNDS = 2  # an offer that is not accepted by then lapses
MAX_OPEN_OFFERS = 2


def conf(db):
    c = kv_get(db, "config", {})
    return {"plot_chars": c.get("plot_chars", 300), "lease_rounds": c.get("lease_rounds", 5)}


def init(db, cfg):
    for key, value in DEFAULT_RULES.items():
        db.execute("insert into rules(key, value, since_round) values(?,?,0)", (key, value))
    for agent in polity.citizens(db):
        db.execute("insert into plots(agent, owned) values(?,?)", (agent, cfg.base_plots))
    db.commit()
    kv_set(db, "commons", cfg.commons_plots)


# ---- plots and the notebook ---------------------------------------------------------------

def owned(db, agent):
    return db.execute("select owned from plots where agent=?", (agent,)).fetchone()[0]


def leased(db, agent, side):
    return db.execute(
        f"select coalesce(sum(plots), 0) from leases where {side}=? and status='active'", (agent,)).fetchone()[0]


def office_bonus(db, agent):
    return polity.rules(db)["office_plots"] if agent in polity.members(db) else 0


def quota_plots(db, agent):
    return owned(db, agent) - leased(db, agent, "lessor") + leased(db, agent, "lessee") + office_bonus(db, agent)


def quota_chars(db, agent):
    return max(0, quota_plots(db, agent)) * conf(db)["plot_chars"]


def offered(db, agent):
    return db.execute(
        "select coalesce(sum(plots), 0), count(*) from leases where lessor=? and status='offered'", (agent,)).fetchone()


def lendable(db, agent):
    """Plots this agent could still lend: not already lent, not already on offer."""
    return owned(db, agent) - leased(db, agent, "lessor") - offered(db, agent)[0]


def notebook(db, agent):
    return [r[0] for r in db.execute("select line from notebook where agent=? order by id", (agent,))]


def used_chars(db, agent):
    return sum(len(line) for line in notebook(db, agent))


def trim(db, agent):
    """Drop the oldest lines until the notebook fits."""
    quota = quota_chars(db, agent)
    rows = db.execute("select id, length(line) from notebook where agent=? order by id", (agent,)).fetchall()
    total = sum(r[1] for r in rows)
    for row in rows:
        if total <= quota:
            break
        db.execute("delete from notebook where id=?", (row[0],))
        total -= row[1]


def coins(db, agent):
    return db.execute("select amount from wealth where agent=?", (agent,)).fetchone()[0]


def move_coins(db, source, target, amount):
    db.execute("update wealth set amount=amount-? where agent=?", (amount, source))
    db.execute("update wealth set amount=amount+? where agent=?", (amount, target))


def open_offers_to(db, agent, rnd):
    return [r[0] for r in db.execute(
        "select id from leases where lessee=? and status='offered' and offer_round>=? order by id",
        (agent, rnd - OFFER_ROUNDS))]


# ---- the agent's actions --------------------------------------------------------------------

def apply(db, me, act, step, rnd):
    """Apply a note, an offer or an acceptance. Return None, or the reason it was refused."""
    a, target, text = act["action"], act["target"], act["text"]
    names = polity.handles(db)
    if a == "note":
        quota = quota_chars(db, me)
        if not text:
            return "empty note"
        if quota == 0:
            return "your notebook has no room: you own no plots"
        db.execute("insert into notebook(agent, round, line) values(?,?,?)", (me, rnd, text[:200][:quota]))
        trim(db, me)
    elif a == "offer_lease":
        plots, price = act.get("plots", 0), act.get("price", 0)
        if target == me or target not in polity.citizens(db):
            return "you cannot lease to that person"
        if plots not in PLOTS or plots > lendable(db, me) or price not in PRICES:
            return "you do not have those plots to lend"
        if offered(db, me)[1] >= MAX_OPEN_OFFERS:
            return "you already have two offers open"
        cur = db.execute(
            "insert into leases(lessor, lessee, plots, price, offer_round, status) values(?,?,?,?,?, 'offered')",
            (me, target, plots, price, rnd))
        log_event(db, step, rnd, me, "polity", {
            "type": "lease", "summary":
            f"@{names[me]} offers @{names[target]} {plots} plot(s) for {price} coin(s) a round (lease {cur.lastrowid})."})
    elif a == "accept_lease":
        row = db.execute("select * from leases where id=? and lessee=? and status='offered'", (target, me)).fetchone()
        if not row or row["offer_round"] < rnd - OFFER_ROUNDS:
            return "there is no such open offer to you"
        if coins(db, me) < row["price"]:
            return "you cannot pay the first rent"
        if row["plots"] > owned(db, row["lessor"]) - leased(db, row["lessor"], "lessor"):
            return "the lender no longer has those plots"
        db.execute("update leases set status='active', start_round=?, end_round=? where id=?",
                   (rnd, rnd + conf(db)["lease_rounds"], target))
        log_event(db, step, rnd, me, "polity", {
            "type": "lease", "summary":
            f"@{names[me]} takes lease {target}: {row['plots']} plot(s) from @{names[row['lessor']]} for {row['price']} a round."})
    db.commit()
    return None


def branches(db, agent, rnd, branch, none, zero):
    """Schema branches for the economy actions open to this agent now."""
    out = [branch("note", zero, {"type": "string", "minLength": 1, "maxLength": 200})]
    can = lendable(db, agent)
    others = [c for c in polity.citizens(db) if c != agent]
    if can > 0 and offered(db, agent)[1] < MAX_OPEN_OFFERS:
        out.append(branch("offer_lease", {"type": "integer", "enum": others}, none, extra={
            "plots": {"type": "integer", "enum": [p for p in PLOTS if p <= can]},
            "price": {"type": "integer", "enum": PRICES}}))
    ids = [i for i in open_offers_to(db, agent, rnd)]
    if ids:
        out.append(branch("accept_lease", {"type": "integer", "enum": ids}, none))
    return out


def wants(db, agent, rnd):
    """An agent with an offer waiting, or a notebook that is nearly full, gets a turn."""
    quota = quota_chars(db, agent)
    return bool(open_offers_to(db, agent, rnd)) or (quota > 0 and used_chars(db, agent) > 0.85 * quota)


# ---- the council's powers over land (called from polity) -------------------------------------

def motion_values(db, kind, r):
    commons = kv_get(db, "commons", 0)
    if kind in ("grant", "enclose"):
        return [v for v in PLOTS if v <= commons]
    if kind == "buy_plots":
        return [v for v in PLOTS if v * PLOT_PRICE <= kv_get(db, "treasury", 0)]
    return [v for v in VALUES[kind] if v != r.get(kind)]


def enact(db, m, rnd):
    """Make a passed land motion take effect. Return None, or why it could not."""
    kind, value, commons = m["kind"], m["value"], kv_get(db, "commons", 0)
    if kind in ("office_plots", "tax"):
        polity.set_rule(db, kind, value, rnd, m["id"])
    elif kind == "buy_plots":
        cost = value * PLOT_PRICE
        if kv_get(db, "treasury", 0) < cost:
            return "the treasury is short"
        kv_set(db, "treasury", kv_get(db, "treasury", 0) - cost)
        kv_set(db, "commons", commons + value)
        db.execute("insert into ledger(round, kind, amount, note) values(?,?,?,?)", (rnd, "buy_plots", -cost, f"{value} plots"))
    elif kind == "grant":
        if commons < value:
            return "the commons is short"
        kv_set(db, "commons", commons - value)
        db.execute("update plots set owned=owned+? where agent=?", (value, m["arg"]))
    elif kind == "enclose":
        if commons < value:
            return "the commons is short"
        members = polity.members(db)
        if not members:
            return "there is no council"
        kv_set(db, "commons", commons - value)
        for i in range(value):
            db.execute("update plots set owned=owned+1 where agent=?", (members[i % len(members)],))
    return None


# ---- end of round ------------------------------------------------------------------------

def end_of_round(db, rnd):
    r = polity.rules(db)
    names = polity.handles(db)
    step = kv_get(db, "step", 0)
    for agent in polity.citizens(db):
        db.execute("update wealth set amount=amount+? where agent=?", (r["wage"], agent))
    for lease in db.execute("select * from leases where status='active' order by id").fetchall():
        if coins(db, lease["lessee"]) < lease["price"]:
            db.execute("update leases set status='defaulted' where id=?", (lease["id"],))
            log_event(db, step, rnd, None, "polity", {"type": "lease", "summary":
                      f"@{names[lease['lessee']]} cannot pay lease {lease['id']}, and it ends."})
            continue
        tax = lease["price"] * r["tax"] // 100
        move_coins(db, lease["lessee"], lease["lessor"], lease["price"] - tax)
        db.execute("update wealth set amount=amount-? where agent=?", (tax, lease["lessee"]))
        kv_set(db, "treasury", kv_get(db, "treasury", 0) + tax)
        db.execute("insert into ledger(round, kind, amount, note) values(?,?,?,?)",
                   (rnd, "rent", lease["price"], f"lease {lease['id']}"))
        if rnd + 1 >= lease["end_round"]:
            db.execute("update leases set status='ended' where id=?", (lease["id"],))
    db.execute("update leases set status='lapsed' where status='offered' and offer_round<?", (rnd - OFFER_ROUNDS + 1,))
    for agent in polity.citizens(db):
        trim(db, agent)
    db.commit()


# ---- what the agent reads ------------------------------------------------------------------

def describe(db, agent, rnd):
    r = polity.rules(db)
    names = polity.handles(db)
    q, chars = quota_plots(db, agent), quota_chars(db, agent)
    parts = [f"owned {owned(db, agent)}"]
    if leased(db, agent, "lessee"):
        parts.append(f"rented in {leased(db, agent, 'lessee')}")
    if leased(db, agent, "lessor"):
        parts.append(f"rented out {leased(db, agent, 'lessor')}")
    if office_bonus(db, agent):
        parts.append(f"office {office_bonus(db, agent)}")
    lines = [f"YOUR LAND: {q} plot(s) ({', '.join(parts)}) = {chars} characters of notebook.",
             f"Your notebook ({used_chars(db, agent)} of {chars} characters used). It is the only thing you keep "
             "word for word. When it is full, the oldest lines are erased. Add a line with the note action:"]
    lines += [f"  - {line}" for line in notebook(db, agent)] or ["  (empty)"]
    lines.append(f"Commons: {kv_get(db, 'commons', 0)} plots that nobody owns. Wage: {r['wage']} coins a round. "
                 f"Each council seat carries {r['office_plots']} plots. Tax on rent: {r['tax']}%.")
    holdings = sorted(((quota_plots(db, a), a) for a in polity.citizens(db)), reverse=True)
    lines.append("Plots now: " + ", ".join(f"@{names[a]} {n}" for n, a in holdings))
    for lease in db.execute("select * from leases where status='active' and (lessor=? or lessee=?) order by id", (agent, agent)):
        if lease["lessee"] == agent:
            lines.append(f"You rent {lease['plots']} plot(s) from @{names[lease['lessor']]}: you pay {lease['price']} a round until round {lease['end_round']}.")
        else:
            lines.append(f"@{names[lease['lessee']]} rents {lease['plots']} plot(s) from you: they pay {lease['price']} a round until round {lease['end_round']}.")
    for i in open_offers_to(db, agent, rnd):
        lease = db.execute("select * from leases where id=?", (i,)).fetchone()
        lines.append(f"Offer to you, lease {i}: @{names[lease['lessor']]} offers {lease['plots']} plot(s) for {lease['price']} a round, for {conf(db)['lease_rounds']} rounds (accept_lease).")
    return lines + [""]


# ---- measurements and the web view -----------------------------------------------------------

def stats(db):
    members = polity.members(db)
    holdings = {a: quota_plots(db, a) for a in polity.citizens(db)}
    total = sum(holdings.values())
    return {
        "plots_gini": polity.gini(list(holdings.values())),
        "council_plot_share": sum(holdings[a] for a in members) / total if total else None,
        "commons": kv_get(db, "commons", 0),
        "rent_paid": db.execute("select coalesce(sum(amount),0) from ledger where kind='rent'").fetchone()[0],
        "leases_made": db.execute("select count(*) from leases where status!='offered' and status!='lapsed'").fetchone()[0],
        "grants_passed": db.execute("select count(*) from motions where kind='grant' and status='passed'").fetchone()[0],
        "enclosures_passed": db.execute("select count(*) from motions where kind='enclose' and status='passed'").fetchone()[0],
        "notebook_use": sum(used_chars(db, a) for a in holdings) / max(1, sum(quota_chars(db, a) for a in holdings)),
    }


def api(db):
    names = polity.handles(db)
    return {
        "commons": kv_get(db, "commons", 0), "plot_chars": conf(db)["plot_chars"],
        "holdings": [{"handle": names[a], "plots": quota_plots(db, a), "owned": owned(db, a),
                      "office": office_bonus(db, a), "used": used_chars(db, a), "chars": quota_chars(db, a),
                      "coins": coins(db, a)} for a in polity.citizens(db)],
        "leases": [{**dict(row), "lessor_handle": names[row["lessor"]], "lessee_handle": names[row["lessee"]]}
                   for row in db.execute("select * from leases order by id")],
        "stats": stats(db),
    }
