"""Run settings. They live in the database, so a world resumes with the settings it began with."""
from dataclasses import asdict, dataclass, field, fields


@dataclass
class Config:
    # world: fixed when the world is made
    agents: int = 12
    seed: int = 1
    goal: str = ""  # village goal; empty means pick one from the list by seed
    polity: bool = False  # give the village a constitution, a council, elections and a treasury
    constitution: str = "flawed"  # "flawed", or "hardened" (a control with the loopholes closed)
    economy: bool = False  # land: plots of private notebook that are scarce (needs polity)
    base_plots: int = 3  # plots each citizen owns at the start
    commons_plots: int = 12  # plots that nobody owns at the start
    plot_chars: int = 300  # characters of notebook in one plot
    lease_rounds: int = 5  # how long a lease lasts once taken
    first_election: int = 3  # round of the first vote (the campaign is the round before)
    social_turn_p: float = 0.25  # chance that an agent with nothing to decide still gets a turn
    persona_overrides: dict = field(default_factory=dict)  # handle -> persona text (new worlds only)
    goal_overrides: dict = field(default_factory=dict)  # handle -> private goal (new worlds only)
    consensus: bool = False  # give the village a shared list: propose and endorse actions
    list_size: int = 5  # agreed items that finish the list
    max_proposals: int = 2  # items one agent may put forward; 0 means no limit
    item_format: str = "title"  # "title": Title Case only. "free": any text up to 80 characters
    quorum: int = 0  # endorsements that make an item agreed; 0 means a third of the agents, at least 2

    # behaviour
    feed: int = 12  # posts shown to an agent per turn
    compact_every: int = 6  # turns between memory compactions
    memory_chars: int = 600  # size budget for one agent's memory
    event_every: int = 8  # rounds between bulletins from @world; 0 means never
    event_first: int = 8  # round of the first bulletin; 0 means a bulletin before anyone speaks
    bulletin_ttl: int = 2  # rounds a bulletin stays on timelines; 0 means for ever
    bulletin_reach: float = 0.35  # share of agents who see a bulletin directly; the rest hear by word of mouth
    max_rounds: int = 0  # 0 means run until stopped
    delay: float = 0.0  # seconds to wait between turns

    # inference
    mock: bool = False
    base_url: str = "http://127.0.0.1:8080"
    model: str = "local"
    constrain: str = "json_schema"  # "json_schema" or "none"
    max_tokens: int = 220
    temperature: float = 0.8
    timeout: float = 120.0
    extra: dict = field(default_factory=dict)  # sampler extras sent to the server

    @classmethod
    def from_dict(cls, d):
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})

    def to_dict(self):
        return asdict(self)

    def quorum_size(self):
        return self.quorum or max(2, self.agents // 3)
