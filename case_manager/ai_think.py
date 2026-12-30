""""Think harder": a Proponent and a Critic argue out an answered question, then the result is written up.

Each turn is a session of its own, so only what is recorded with record_turn is passed on: the Proponent's whole case as
it stands, the Critic's verdict on it, and the passages looked up for them. Opus does the Critic's turns and one in
PROPONENT_OPUS_EVERY of the Proponent's; Sonnet does the rest, the looking up and the writing up. A round is a turn of
each; it ends when the Critic has nothing new to object to, at MAX_ROUNDS, or when the user asks for the result. The user
may then carry it on for MAX_ROUNDS more.
"""

from __future__ import annotations

import json
import re

import ai_full

MAX_ROUNDS = 10
MAX_SESSIONS = 45  # of one job, however it goes
MAX_STALLS = 2  # sessions in a row that record nothing
CASE_CHARS, FOUND_CHARS = 30_000, 30_000
MODELS = {"research": "sonnet", "proponent": "sonnet", "critic": "opus", "write": "sonnet"}
PROPONENT_OPUS_EVERY = 3  # rounds: the Proponent has Opus in rounds 1, 4, 7 and 10
NAMES = {"research": "Looking up passages", "proponent": "Proponent", "critic": "Critic", "write": "Reporter"}

_READING = {"list_materials", "read_pages", "view_page", "page_overview", "search_pages", "run_python", "fetch_page",
            "read_report", "search_literature", "save_note"}

_COMMON = """

This is not an ordinary question: the user has asked for harder thought about an argument for their side. A Proponent \
and a Critic take turns, and you are one turn: only what you record is passed on. The truth matters more than winning; \
an argument that would not survive the other side is worse than none. Do not ask the user anything."""
_TURN = " Finish by calling record_turn, once, and end your turn. Do not use submit_answer."
SYSTEM = {
    "research": _COMMON + """ You find material for the others: what is asked for, or, at the start, the pages, figures, \
standards and papers that bear on the question. Record them with doc_id, page and the exact words, and say what you \
looked for and did not find. Do not argue.""" + _TURN,
    "proponent": _COMMON + """ You are the Proponent. Make the strongest honest argument for the user's side: new lines, \
better evidence, calculations (work them out with run_python where offered), standards in force at the time. Answer the \
Critic: fix, support better or drop each point objected to. Record in "text" your whole case as it now stands, strongest \
first, each point with its pages and exact words; in "dropped", everything given up so far and why, in a line each; in \
"find", anything a helper should look up.""" + _TURN,
    "critic": _COMMON + """ You are the Critic. Find the flaws in the Proponent's case: open the pages relied on; look for \
weak or missing evidence, wrong figures or calculations, standards that came later, causation assumed rather than shown, \
and the other side's best answer. Record in "text" a verdict on each point (holds, holds in part, fails) with the reason \
and what would mend it. Set new_objections to true only if you raise something of substance not already dealt with.""" \
        + _TURN,
    "write": _COMMON + """ You are the Reporter. Write up the result with submit_answer; argue nothing new. Give the points that survived, \
strongest first, each with its evidence, how firmly it stands after the Critic, and the other side's best answer; then \
briefly the points given up and why; then what would strengthen the case. Cite the page for what you rely on, copying \
quotes exactly. """ + ai_full.STYLE,
}


# What a question says when its asker is after a stronger argument.
_ARGUING = re.compile(r"\b(prove[dns]?|proving|proofs?|causation|probabilit\w*|probabilistic\w*|arguments?|argue|"
                      r"strengthen\w*|stronger)\b", re.IGNORECASE)


def offered(content: dict) -> bool:
    """Whether to offer "think harder" on this job's answer: Claude said so, or the question shows it."""
    return bool(content.get("answer") and not content.get("think") and not content.get("full")
                and (content.get("offer_think") or _ARGUING.search(content["question"])))


def new(model: str, question: str) -> dict:
    """`model`: what the question it follows was asked with, for later follow-ups."""
    return {"round": 1, "step": "research", "next": "proponent", "question": question, "model": model, "case": "",
            "critique": "", "dropped": "", "found": "", "find": [], "more": True, "turned": False, "stalls": 0,
            "finish": False, "max": MAX_ROUNDS, "last": None}


def carry_on(think: dict) -> dict:
    """A finished debate taken up again, for MAX_ROUNDS more: whoever had not yet answered speaks next."""
    step = "critic" if think["last"] == "proponent" else "proponent"
    round_ = think["round"] + (step == "proponent")
    return {**think, "step": step, "round": round_, "max": round_ + MAX_ROUNDS - 1, "find": [], "more": True,
            "turned": False, "stalls": 0, "finish": False}


def model(think: dict) -> str:
    if think["step"] == "proponent" and (think["round"] - 1) % PROPONENT_OPUS_EVERY == 0:
        return "opus"
    return MODELS[think["step"]]


def tools(think: dict) -> set:
    return _READING | {"submit_answer" if think["step"] == "write" else "record_turn"}


def title(think: dict) -> str:
    who = NAMES[think["step"]]
    return who if think["step"] == "write" else f"{who}, round {think['round']} of at most {think['max']}"


def record(think: dict, args: dict) -> str | None:
    """Keeps what a turn recorded; says what is missing, if anything."""
    text = str(args.get("text", "")).strip()
    if not text:
        return "Give text."
    step = think["step"]
    if step == "critic" and not isinstance(args.get("new_objections"), bool):
        return "Say whether there are new_objections."
    find = args.get("find") if isinstance(args.get("find"), list) else []
    if step == "research":
        think["found"] = (think["found"] + "\n\n" + text)[-FOUND_CHARS:]
    else:
        think["find"], think["last"] = [str(f)[:500] for f in find[:12]], step
        if step == "proponent":
            think["case"] = text[:CASE_CHARS]
            think["dropped"] = str(args.get("dropped", "")).strip()[:8000] or think["dropped"]
        else:
            think["critique"], think["more"] = text[:CASE_CHARS], args["new_objections"]
    think["turned"] = True
    return None


def advance(think: dict) -> None:
    """Who is next, after a turn that recorded something (or one given up on)."""
    step = think["step"]
    think["turned"], think["stalls"] = False, 0
    if step == "research":
        think["step"], think["find"] = think["next"], []
    else:
        after = "critic"
        if step == "critic":
            after = "proponent" if think["more"] and think["round"] < think["max"] else "write"
            think["round"] += after == "proponent" and not think["finish"]  # one not begun isn't counted
        if after != "write" and think["find"]:
            think["step"], think["next"] = "research", after
        else:
            think["step"] = after
    if think["finish"] and think["case"]:
        think["step"] = "write"


def stalled(think: dict) -> bool:
    """A turn ended with nothing recorded. False if the whole thing should be given up."""
    think["stalls"] += 1
    if think["stalls"] < MAX_STALLS:
        return True
    if think["step"] == "research":
        advance(think)
        return True
    if think["step"] != "write" and think["case"]:
        think["step"], think["stalls"] = "write", 0
        return True
    return False


def prompt(content: dict) -> str:
    think = content["think"]
    step = think["step"]
    parts = ["The question and answer to think harder about, after any earlier ones, with the quotes cited (copy a quote "
             "again if you rely on it):\n" + json.dumps(content.get("history", []), ensure_ascii=False)]
    if content.get("report_names"):
        parts.append("Reports in the material (read with read_report):\n"
                     + "\n".join(f"- {r['id']}: {r['name']}" for r in content["report_names"]))
    if content["notes"]:
        parts.append("Notes on pages read:\n" + "\n".join(
            f"- [{n['doc_id']} pp. {n['pages']}] {n['note']}" for n in content["notes"])[-20_000:])
    if step == "research":
        parts.append("Look up:\n" + ("\n".join(f"- {f}" for f in think["find"]) or
                                     "what bears on the question above, as a start for the Proponent."))
    elif think["found"]:
        parts.append("Passages looked up:\n" + think["found"])
    for key, heading in (("case", "The Proponent's case as it stands"), ("critique", "The Critic's latest verdict"),
                         ("dropped", "Points given up so far")):
        if think[key] and step != "research":
            parts.append(f"{heading}:\n{think[key]}")
    parts.append(f"You are now: {title(think)}.")
    return "\n\n".join(parts)
