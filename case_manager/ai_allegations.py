"""The allegations tools of the AI workspace. Claude can read a cause's allegations, add new ones, and add evidence
(which is how a report is linked), and points to prove, to those there. An allegation it added that no person has since
touched it may also rewrite, and take links and items out of. To rewrite any other it can only propose: the user then
chooses to overwrite, to keep the old one and have a new one made, or neither, and nothing is removed.
What it adds is marked as the AI's. These tools are offered only when the user's own words speak of allegations."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

import ai_jobs
import storage

MAX_NEW = 100  # allegations added for one question
MAX_ITEMS = 30  # in one call
lock = None  # app.py's: held while an allegation is read and saved again


class Refused(Exception):
    pass


def _role(user_id: int, allegation: dict) -> str | None:
    cause = storage.get_role(user_id, "cause", allegation["cause_id"])
    own = storage.get_role(user_id, "allegation", allegation["id"])
    for role in ("owner", "editor"):
        if role in (cause, own):
            return role
    return "viewer" if cause or own else None


def _cause(content: dict) -> str:
    return content["scope"]["id"]


def _reports(user_id: int, content: dict) -> list[dict]:
    cases = set(storage.list_case_ids_by_cause(_cause(content)))
    return [r for r in storage.list_reports(user_id)
            if _cause(content) in r["cause_ids"] or cases & set(r["case_ids"])]


def _untouched(allegation: dict) -> bool:
    """Added by AI, with nothing in it that is a person's, and never saved by one."""
    items = (i for kind in ("inculpatory", "exculpatory", "to_prove") for i in allegation[kind])
    return bool(allegation.get("by_ai")) and all(i.get("by_ai") for i in items) \
        and not storage.allegation_saved_by_hand(allegation["id"])


def listing(user_id: int, content: dict) -> str:
    names = {r["id"]: r["name"] for r in _reports(user_id, content)}
    out = []
    for a in storage.list_allegations([_cause(content)]):
        if _role(user_id, a) is None:
            continue
        item = {"allegation_id": a["id"], "title": a["title"], "description": a["description"],
                "may_add_to_it": _role(user_id, a) in ("owner", "editor"),
                "changes_made_at_once": _role(user_id, a) in ("owner", "editor") and _untouched(a)}
        for kind in ("inculpatory", "exculpatory"):
            item[kind] = [{"evidence_id": e["id"], "text": e["text"], "report": names.get(e["report_id"])}
                          for e in a[kind]]
        item["to_prove"] = [{"to_prove_id": t["id"], "title": t["title"], "summary": t["summary"], "evidence_ids": t["evidence_ids"]}
                            for t in a["to_prove"]]
        out.append(item)
    return json.dumps({"allegations": out, "reports_that_can_be_linked": [
        {"report_id": i, "name": n} for i, n in names.items()]}, ensure_ascii=False)


def _add_items(user_id: int, content: dict, data: dict, args: dict) -> int:
    """Puts the new evidence and points to prove of `args` into `data`; how many were added."""
    reports = {r["id"] for r in _reports(user_id, content)}
    refs, added, count = {}, 0, 0
    for kind in ("inculpatory", "exculpatory"):
        for given in (args.get(kind) or [])[:MAX_ITEMS]:
            text, report = str(given.get("text", "")).strip()[:10_000], str(given.get("report_id") or "")
            if report and report not in reports:
                raise Refused(f"There is no report {report} of this cause to link.")
            if not (text or report):
                continue
            same = next((e for e in data[kind] if e["text"] == text and e["report_id"] == report), None)
            item = same or {"id": uuid.uuid4().hex[:12], "text": text, "report_id": report, "by_ai": True}
            if not same:
                data[kind].append(item)
                added += 1
            if given.get("ref"):
                refs[str(given["ref"])] = item["id"]
    known = {e["id"] for kind in ("inculpatory", "exculpatory") for e in data[kind]}
    for given in (args.get("to_prove") or [])[:MAX_ITEMS]:
        title = str(given.get("title", "")).strip()[:500]
        if not title or any(t["title"] == title for t in data["to_prove"]):
            continue
        evidence = [refs.get(str(e), str(e)) for e in given.get("evidence") or []]
        data["to_prove"].append({"id": uuid.uuid4().hex[:12], "title": title,
                                 "summary": str(given.get("summary", "")).strip()[:10_000],
                                 "evidence_ids": list(dict.fromkeys(e for e in evidence if e in known)), "by_ai": True})
        count += 1
    return added + count


def _changed(job_id: str, user_id: int, allegation_id: str, event: str) -> None:
    try:
        storage.log_activity("save", "allegation", allegation_id, user_id, "Changed by AI")
    except Exception:  # it is saved
        ai_jobs.log.warning("Could not log an allegation changed by AI", exc_info=True)
    ai_jobs.change(job_id, lambda c: c.update(allegations_changed=True))
    ai_jobs.note_event(job_id, event)


def add(job_id: str, user_id: int, content: dict, args: dict) -> str:
    title = str(args.get("title", "")).strip()[:500]
    if not title:
        raise Refused("Give the allegation's title.")
    if not content.get("target") or storage.get_role(user_id, "cause", _cause(content)) not in ("owner", "editor", "creator"):
        raise Refused("The user may not add allegations to this cause.")
    with lock:
        if any(a["title"].strip().casefold() == title.casefold() for a in storage.list_allegations([_cause(content)])):
            raise Refused("The cause already has an allegation with that title; add to it instead.")
        if content.get("new_allegations", 0) >= MAX_NEW:
            raise Refused("No more allegations may be added for this question.")
        now = datetime.now(timezone.utc).isoformat()
        data = {"cause_id": _cause(content), "title": title, "description": str(args.get("description", "")).strip()[:10_000],
                "inculpatory": [], "exculpatory": [], "to_prove": [], "case_ids": [], "created_at": now,
                "updated_at": now, "by_ai": True}
        _add_items(user_id, content, data, args)
        # a full analysis adds what it found itself, so it has to show why; elsewhere the user may dictate one
        if content.get("full") and not data["inculpatory"]:
            raise Refused("Give the evidence supporting the allegation (inculpatory); without any, don't add it.")
        allegation_id = uuid.uuid4().hex[:12]
        storage.save_allegation(allegation_id, data, actor_id=user_id)
        storage.grant_owner("allegation", allegation_id, user_id)
    ai_jobs.change(job_id, lambda c: c.update(new_allegations=c.get("new_allegations", 0) + 1))
    _changed(job_id, user_id, allegation_id, f"Added the allegation: {title[:200]}")
    return f"Added, with allegation_id {allegation_id}."


def add_to(job_id: str, user_id: int, content: dict, args: dict) -> str:
    with lock:
        data = storage.get_allegation(str(args.get("allegation_id", "")))
        if data is None or data["cause_id"] != _cause(content):
            raise Refused("No such allegation in this cause; see list_allegations.")
        if _role(user_id, data) not in ("owner", "editor"):
            raise Refused("The user may not change that allegation.")
        added = _add_items(user_id, content, data, args)
        if added:
            data["updated_at"] = datetime.now(timezone.utc).isoformat()
            storage.save_allegation(data["id"], data, actor_id=user_id)
    if not added:
        return "All of that was already there."
    _changed(job_id, user_id, data["id"], f"Added {added} item{'s' if added > 1 else ''} to the allegation: {data['title'][:200]}")
    return f"Added {added}."


# -- rewriting what is there: proposed by Claude, done only when the user chooses ---------------------------------------

_LIMITS = {"title": 500, "description": 10_000, "text": 10_000, "summary": 10_000}


def propose(job_id: str, user_id: int, content: dict, args: dict) -> str:
    with lock:  # an allegation changed at once is read, checked and saved as one step
        return _propose(job_id, user_id, content, args)


def _propose(job_id: str, user_id: int, content: dict, args: dict) -> str:
    data = storage.get_allegation(str(args.get("allegation_id", "")))
    if data is None or data["cause_id"] != _cause(content) or _role(user_id, data) is None:
        raise Refused("No such allegation in this cause; see list_allegations.")
    reports = {r["id"]: r["name"] for r in _reports(user_id, content)}
    changes = []
    at_once = _role(user_id, data) in ("owner", "editor") and _untouched(data)

    def remove(where, item, label):
        if not at_once:
            raise Refused("Nothing can be removed from this allegation: a person made or has edited it, or the user "
                          "may not change it. Say so in your answer.")
        changes.append({"where": where, "item": item, "field": "remove", "old": "", "new": "", "label": label})

    def change(where, item, field, old, new, label, shown=None):
        new = str(new).strip()[:_LIMITS.get(field, 100)]
        if new and new != old:
            changes.append({"where": where, "item": item, "field": field, "old": old, "new": new, "label": label,
                            **(shown or {})})

    for field in ("title", "description"):
        if args.get(field) is not None:
            change("allegation", None, field, data[field], args[field], field.capitalize())
    evidence = {e["id"]: (kind, e) for kind in ("inculpatory", "exculpatory") for e in data[kind]}
    for given in (args.get("evidence") or [])[:MAX_ITEMS]:
        if given.get("evidence_id") not in evidence:
            raise Refused(f"No evidence {given.get('evidence_id')!r} in that allegation.")
        kind, item = evidence[given["evidence_id"]]
        if given.get("remove") is True:
            remove(kind, item["id"], f"Removed evidence ({kind})")
            continue
        if given.get("text") is not None:
            change(kind, item["id"], "text", item["text"], given["text"], f"Evidence ({kind})")
        report = str(given.get("report_id") or "")
        if report == "none":
            if item["report_id"]:  # a link with no words of its own is the whole item
                if not item["text"]:
                    remove(kind, item["id"], f"Removed a report link ({kind})")
                elif not at_once:
                    remove(kind, item["id"], "")  # refuses
                else:
                    changes.append({"where": kind, "item": item["id"], "field": "report_id", "old": item["report_id"],
                                    "new": "", "label": f"Report unlinked: {item['text'][:80]}"})
        elif report:
            if report not in reports:
                raise Refused(f"There is no report {report} of this cause to link.")
            change(kind, item["id"], "report_id", item["report_id"], report, f"Report linked to: {item['text'][:80]}",
                   {"old_shown": reports.get(item["report_id"], ""), "new_shown": reports[report]})
    points = {t["id"]: t for t in data["to_prove"]}
    for given in (args.get("to_prove") or [])[:MAX_ITEMS]:
        item = points.get(given.get("to_prove_id"))
        if item is None:
            raise Refused(f"No point to prove {given.get('to_prove_id')!r} in that allegation.")
        if given.get("remove") is True:
            remove("to_prove", item["id"], f"Removed the point to prove: {item['title'][:60]}")
            continue
        for field, label in (("title", "To prove"), ("summary", f"To prove, {item['title'][:60]}")):
            if given.get(field) is not None:
                change("to_prove", item["id"], field, item[field], given[field], label)
    if not changes:
        return "Nothing there would change."
    if at_once:
        _apply(data, changes)
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        storage.save_allegation(data["id"], data, actor_id=user_id)
        labels = "; ".join(c["label"] for c in changes)
        _changed(job_id, user_id, data["id"], f"Changed the allegation {data['title'][:120]}: {labels}"[:500])
        return "Done: the allegation is changed. Say what you changed in your answer."
    proposal = {"allegation_id": data["id"], "title": data["title"], "changes": changes, "state": "pending"}
    ai_jobs.change(job_id, lambda c: c.setdefault("proposals", []).append(proposal))
    ai_jobs.note_event(job_id, f"Proposed changes to the allegation: {data['title'][:200]}. They wait for your choice.")
    return ("Proposed. Nothing has changed yet: the user chooses whether to overwrite, make a new allegation, or leave "
            "it. Say so in your answer.")


def _apply(data: dict, changes: list) -> None:
    for c in changes:
        if c["field"] == "remove":
            data[c["where"]] = [i for i in data[c["where"]] if i["id"] != c["item"]]
            for point in data["to_prove"]:
                point["evidence_ids"] = [e for e in point["evidence_ids"] if e != c["item"]]
            continue
        if c["where"] == "allegation":
            data[c["field"]], data["ai_edited"] = c["new"], True
            continue
        item = next((i for i in data[c["where"]] if i["id"] == c["item"]), None)
        if item is not None:
            item[c["field"]], item["ai_edited"] = c["new"], True


def _unchanged(data: dict, changes: list) -> bool:
    """Is what the proposal would replace still as it was when proposed?"""
    for c in changes:
        holder = data if c["where"] == "allegation" else next((i for i in data[c["where"]] if i["id"] == c["item"]), None)
        if holder is None or holder[c["field"]] != c["old"]:
            return False
    return True


def decide(user_id: int, proposal: dict, choice: str) -> str:
    """Does what the user chose for a proposal: "overwrite", "new" or "leave". Gives the proposal's new state."""
    if choice == "leave":
        return "left"
    with lock:
        data = storage.get_allegation(proposal["allegation_id"])
        if data is None or _role(user_id, data) is None:
            raise Refused("That allegation is gone, or you can no longer open it.")
        linked = [c["new"] for c in proposal["changes"] if c["field"] == "report_id"]
        if any(not storage.get_role(user_id, "report", r) for r in linked):
            raise Refused("You can no longer open a report this would link.")
        if not _unchanged(data, proposal["changes"]):
            raise Refused("The allegation has been changed since this was proposed. Ask again.")
        now = datetime.now(timezone.utc).isoformat()
        if choice == "overwrite":
            if _role(user_id, data) not in ("owner", "editor"):
                raise Refused("You may not change that allegation. You can have a new one made instead.")
            _apply(data, proposal["changes"])
            data["updated_at"] = now
            storage.save_allegation(data["id"], data, actor_id=user_id)
            allegation_id, state = data["id"], "overwritten"
        else:
            if storage.get_role(user_id, "cause", data["cause_id"]) not in ("owner", "editor", "creator"):
                raise Refused("You may not add allegations to this cause.")
            _apply(data, proposal["changes"])
            if data["title"] == proposal["title"]:
                data["title"] += " (revised)"
            # a copy: every item gets an id of its own, and the points to prove are re-pointed at the copies
            ids = {}
            for kind in ("inculpatory", "exculpatory", "to_prove"):
                for item in data[kind]:
                    ids[item["id"]] = item["id"] = uuid.uuid4().hex[:12]
            for point in data["to_prove"]:
                point["evidence_ids"] = [ids[e] for e in point["evidence_ids"] if e in ids]
            data.update(created_at=now, updated_at=now)
            allegation_id, state = uuid.uuid4().hex[:12], "saved as new"
            storage.save_allegation(allegation_id, data, actor_id=user_id)
            storage.grant_owner("allegation", allegation_id, user_id)
    try:
        storage.log_activity("save", "allegation", allegation_id, user_id, "Changed by AI, as the user chose")
    except Exception:
        ai_jobs.log.warning("Could not log an allegation changed by AI", exc_info=True)
    return state
