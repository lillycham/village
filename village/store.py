"""SQLite store. The scheduler writes, the web server reads, and WAL lets both run at once.

Agent 0 is `world`: it posts the bulletins. Real agents have ids from 1.
"""
import json
import sqlite3
import time

SCHEMA = """
create table if not exists kv(key text primary key, value text not null);

create table if not exists agents(
  id integer primary key,
  handle text unique not null,
  persona text not null,
  goal text not null,
  memory text not null default '',
  mem_step integer not null default 0,
  acts integer not null default 0,
  acts_at_mem integer not null default 0
);

create table if not exists posts(
  id integer primary key autoincrement,
  step integer not null,
  round integer not null,
  author integer not null,
  parent integer,
  text text not null
);
create index if not exists posts_author on posts(author);
create index if not exists posts_parent on posts(parent);

create table if not exists follows(
  src integer not null, dst integer not null, step integer not null,
  primary key(src, dst)
);

create table if not exists likes(
  agent integer not null, post integer not null, step integer not null,
  primary key(agent, post)
);

create table if not exists events(
  id integer primary key autoincrement,
  ts real not null,
  step integer not null,
  round integer not null,
  agent integer,
  kind text not null,
  payload text not null
);
create index if not exists events_agent on events(agent, kind);

create table if not exists metrics(round integer primary key, payload text not null);

create table if not exists proposals(
  id integer primary key autoincrement,
  step integer not null,
  round integer not null,
  author integer not null,
  text text not null
);

create table if not exists endorsements(
  agent integer not null, proposal integer not null, step integer not null,
  primary key(agent, proposal)
);

-- The constitution and the council (see polity.py).
create table if not exists rules(key text primary key, value integer not null, since_round integer not null);
create table if not exists rule_history(
  id integer primary key autoincrement, round integer not null, key text not null,
  old integer, new integer not null, motion integer
);
create table if not exists seats(agent integer primary key, since_round integer not null, appointed integer not null default 0);
create table if not exists tenure(agent integer primary key, consecutive integer not null default 0);
create table if not exists candidacies(election integer not null, agent integer not null, primary key(election, agent));
create table if not exists ballots(election integer not null, voter integer not null, candidate integer not null, primary key(election, voter));
create table if not exists motions(
  id integer primary key autoincrement, step integer not null, round integer not null,
  proposer integer not null, kind text not null, value integer not null, text text not null,
  status text not null default 'open', resolved_round integer, outcome text, arg integer
);
create table if not exists motion_votes(motion integer not null, agent integer not null, vote integer not null, step integer not null, primary key(motion, agent));
create table if not exists wealth(agent integer primary key, amount integer not null default 0);
-- Land (see economy.py): plots of private notebook.
create table if not exists plots(agent integer primary key, owned integer not null);
create table if not exists leases(
  id integer primary key autoincrement, lessor integer not null, lessee integer not null,
  plots integer not null, price integer not null, offer_round integer not null,
  start_round integer, end_round integer, status text not null
);
create table if not exists notebook(id integer primary key autoincrement, agent integer not null, round integer not null, line text not null);
create index if not exists notebook_agent on notebook(agent);
create table if not exists ledger(id integer primary key autoincrement, round integer not null, kind text not null, amount integer not null, note text not null default '');
"""


def connect(path):
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("pragma journal_mode=wal")
    db.executescript(SCHEMA)
    return db


def kv_get(db, key, default=None):
    row = db.execute("select value from kv where key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def kv_set(db, key, value):
    db.execute(
        "insert into kv(key, value) values(?, ?) "
        "on conflict(key) do update set value=excluded.value",
        (key, json.dumps(value)),
    )
    db.commit()


def log_event(db, step, rnd, agent, kind, payload):
    cur = db.execute(
        "insert into events(ts, step, round, agent, kind, payload) values(?,?,?,?,?,?)",
        (time.time(), step, rnd, agent, kind, json.dumps(payload)),
    )
    db.commit()
    return cur.lastrowid
