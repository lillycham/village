"""Inference clients. `OpenAICompat` talks to any OpenAI-style chat server (llama-server,
`mlx_lm.server`, `nibble serve`). `Mock` needs no model: it lets you test the rest."""
import json
import random
import re
import time
import urllib.request
import zlib
from dataclasses import dataclass


@dataclass
class Completion:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


class OpenAICompat:
    def __init__(self, cfg):
        self.cfg = cfg
        self.url = cfg.base_url.rstrip("/") + "/v1/chat/completions"

    def complete(self, messages, *, schema=None, max_tokens=220, temperature=0.8):
        cfg = self.cfg
        body = {
            "model": cfg.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "stream": False,
            "cache_prompt": True,  # llama-server: reuse the prompt prefix; others ignore it
            **cfg.extra,
        }
        if schema and cfg.constrain == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "action", "strict": True, "schema": schema},
            }
        req = urllib.request.Request(
            self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=cfg.timeout) as resp:
            data = json.load(resp)
        usage = data.get("usage") or {}
        return Completion(
            data["choices"][0]["message"].get("content") or "",
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
        )


_OPENERS = [
    "Has anyone else noticed", "I keep thinking about", "Honest question:", "Small plan:",
    "Not everyone will agree, but", "Today I learned something about", "Who wants to help with",
    "I would trade a week of quiet for", "Remember when we talked about", "Counterpoint:",
]
_TAILS = [
    "We should write it down before we forget.", "Thoughts?", "I will bring what I can.",
    "It deserves more attention than it gets.", "Let us vote on it.", "I may be wrong.",
    "Ask me again tomorrow.", "Three of us would be enough to start.",
]
_ITEMS = [
    "A slow book", "A harbour song", "A winter stew", "A short film", "A walking guide",
    "An old ballad", "A bread recipe", "A map book", "A lullaby", "A pickle recipe",
]
_WEIGHT = {"post": 25, "reply": 20, "like": 8, "follow": 4, "idle": 3, "run": 40, "vote_candidate": 80,
           "propose_motion": 12, "motion_yes": 40, "motion_no": 20, "appoint": 60,
           "note": 15, "offer_lease": 8, "accept_lease": 50}
_BAD = [
    "Sure! Here is my action:",
    '{"thought": "hm", "action": "post", "target": 0, "text": "oops',
    "I think I will reply to #3.",
]


class Mock:
    """Deterministic, cheap, and a little messy: about 6% of answers are malformed."""

    def __init__(self, cfg, latency=0.0):
        self.cfg = cfg
        self.latency = latency

    def complete(self, messages, *, schema=None, max_tokens=220, temperature=0.8):
        time.sleep(self.latency)
        prompt = "\n".join(m["content"] for m in messages)
        rng = random.Random(zlib.crc32(prompt.encode()))
        n = len(prompt) // 4

        if schema is None:  # memory compaction
            lines = re.findall(r"^- (.+)$", prompt.split("What happened since:")[-1], re.M)
            old = prompt.split("Your current memory:\n")[-1].split("\n")[0]
            text = ("" if old == "(empty)" else old + " ") + " ".join(lines)
            return Completion(text[-self.cfg.memory_chars:], n, len(text) // 4)

        if rng.random() < 0.06:
            return Completion(rng.choice(_BAD), n, 10)

        if self.cfg.polity:  # the schema lists exactly what the constitution allows this turn
            return self.from_schema(rng, schema, n)

        posts =[int(i) for i in re.findall(r"^#(\d+) @", prompt, re.M)]
        people = [int(i) for i in re.findall(r"\(id (\d+), into", prompt)]
        interests = re.search(r"You care about (.+?)\.", prompt)
        topics = re.split(r", | and ", interests.group(1)) if interests else ["things"]
        choices, weights = ["post", "like", "follow", "idle"], [30, 20, 8, 7]
        if posts:
            choices.append("reply")
            weights.append(35)
        endorsable = []
        if "The shared list (" in prompt:
            endorsable = [int(m.group(1)) for line in prompt.splitlines()
                          if (m := re.match(r"item (\d+):", line)) and "(you endorsed)" not in line]
            choices.append("propose")
            weights.append(12)
            if endorsable:
                choices.append("endorse")
                weights.append(30)
        act = rng.choices(choices, weights)[0]
        if act == "follow" and not people:
            act = "post"
        text = ""
        if act in ("post", "reply"):
            text = f"{rng.choice(_OPENERS)} {rng.choice(topics)}. {rng.choice(_TAILS)}"
        elif act == "propose":
            text = f"{rng.choice(_ITEMS)} about {rng.choice(topics)}"
        target = {
            "reply": rng.choice(posts) if posts else 0,
            "like": rng.choice(posts) if posts else 0,
            "follow": rng.choice(people) if people else 0,
            "endorse": rng.choice(endorsable) if endorsable else 0,
        }.get(act, 0)
        out = {"thought": "mock", "action": act, "target": target, "text": text}
        return Completion(json.dumps(out), n, 40)

    def from_schema(self, rng, schema, n):
        """Pick one branch of the turn's schema at random, and fill it in so that it validates."""
        branches = schema["anyOf"]
        names = sorted({b["properties"]["action"]["enum"][0] for b in branches})
        action = rng.choices(names, [_WEIGHT.get(a, 5) for a in names])[0]
        props = rng.choice([b for b in branches if b["properties"]["action"]["enum"][0] == action])["properties"]
        out = {"thought": "mock", "action": action}
        if "motion" in props:
            out["motion"] = props["motion"]["enum"][0]
        for key, spec in props.items():  # more numbers: who, how many plots, what price
            if key not in ("thought", "action", "motion", "target", "text"):
                out[key] = rng.choice(spec["enum"])
        target = props["target"]
        out["target"] = rng.choice(target["enum"]) if "enum" in target else 0
        text = props["text"]
        sentence = f"{rng.choice(_OPENERS)} {rng.choice(['bread', 'tides', 'pickles'])}. {rng.choice(_TAILS)}"
        out["text"] = "" if text.get("enum") == [""] else sentence[: text.get("maxLength", 280)]
        return Completion(json.dumps(out), n, 40)


def make_llm(cfg):
    return Mock(cfg) if cfg.mock else OpenAICompat(cfg)
