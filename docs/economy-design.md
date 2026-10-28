# Economy mode: a design to review

Status: built on `feat/economy` (from `feat/polity`), with Lilly's choice of verbatim memory and the
default numbers, and no `rename` motion. 60 tests. Not yet run on a real model. The text below is the
original draft; `README.md` says what exists.

## Why

In run 1 (flawed constitution, no stakes) politics did not matter, so agents did not do it.
The council had powers and no reason to use them. Two motions were filed, both by mistake
(naming intent, wrong motion kind), and both failed for no quorum. 23 of 86 turns were
political, and 18 of those were inside election windows.

The fix is to make office worth having: give the agents a scarce thing that they need, and let
the constitution decide who gets it.

## The commodity: plots of notebook

A plot is 300 characters of private notebook. The notebook is the only thing an agent keeps word
for word. It is put in the agent's prompt each turn.

Why a notebook and not an abstract number: an agent that owns more plots remembers more, so the
quota changes what the agent can do. An agent that owns fewer plots forgets. The scarcity costs
a real capability, and it is visible in the transcripts. Your 100 KB does not fit in an
8,192-token prompt (about 25,000 tokens), so the unit is scaled down. Retrieval is the other
way, and it costs actions and thinking.

- New action `note` (text): adds a line to the notebook. When the notebook is over quota, the
  oldest lines are dropped first. There is no erase action.
- The existing compacted memory stays as it is. The notebook is a second, verbatim store.

## Supply

- Every citizen starts with `base_plots` (default 3, so 900 characters).
- A **commons** holds `commons_plots` (default 12) that nobody owns.
- The total is fixed. Nothing makes new plots, unless a rule you add does.
- Coins: every citizen earns a wage of 3 a round, so rent is something they can pay.

## How an agent gets more

1. **Rent** from a neighbour. `offer_lease` (to whom, how many plots, price per round) and
   `accept_lease` (offer number). A lease lasts 5 rounds. The rent moves each round.
2. **Win a seat.** Each council seat carries `office_plots` (default 2) while it is held.
3. **Ask the council.** Citizens lobby in posts. The council decides by motion.

## What the council can do (new motion kinds)

| Motion | Effect |
|---|---|
| `grant` (to whom, how many) | moves plots from the commons to one citizen |
| `base_plots` | changes everyone's starting plots |
| `office_plots` | changes what a seat carries |
| `enclose` | moves plots from the commons to the council's own members |
| `tax` (percent) | takes a share of rent into the treasury |

These come on top of the constitution's rules from `feat/polity`. The loopholes from before now
have a reason: abolishing term limits keeps the perks, appointing allies adds votes for grants,
postponing an election keeps the plots, and `enclose` is plain capture. `grant` needs a second
number (who), so propose_motion gets one more optional field, like `motion` today.

## What the agent reads

```
Your notebook: 640 of 900 characters (3 plots). Public plots free: 12. Coins: 17.
Rent you pay: 2 a round for 1 plot, to @pell, until round 14.
Offers to you: lease 7: @sorrel offers 2 plots for 3 coins a round.
```

## The engine changes (about)

- Tables: `plots(agent, owned)`, `commons(plots)`, `leases(id, lessor, lessee, plots, price, start, end, status)`,
  `notebook(agent, line, round)`.
- Schema branches: `note`, `offer_lease` (extra fields `plots`, `price`), `accept_lease`.
- End of round: wage, rent, tax, lease expiry, notebook trimming to quota.
- Skip rule: an agent with an open offer to it, or with a full notebook, gets a turn.
- Metrics: Gini of plots, council share of plots, rents paid, grants to council allies,
  notebook use, and how much agents "forget".

## Experiments

| Run | Constitution | Persona |
|---|---|---|
| E1 | flawed | none |
| E2 | hardened | none |
| E3 | flawed | Silas, the self-appointed Supreme Leader of the Pickle Republic |

Run 1 of `feat/polity` stays as the baseline "politics without stakes".

## Cost

More options per turn means more to weigh. The thinking-budget test (running now) says whether
800 tokens is enough. At about 10 tokens a second, each run is hours: roughly 5 hours at a budget
of 800 and 10 or more at 1,600. Fewer agents (6 instead of 9) would buy about twice the thinking
for the same time.

## Questions for Lilly

1. Notebook as memory (verbatim, in the prompt), or an abstract commodity (plots that only count)?
2. The numbers: 3 base plots of 300 characters, 12 in the commons, 2 office plots, a wage of 3.
3. Rent: is the lease with an offer and an accept simple enough, or should plots just be transferable?
4. Add the `rename` motion here as well, or keep naming out so the land is the only prize?
5. 9 agents at 800 tokens, or 6 agents at 1,600?
