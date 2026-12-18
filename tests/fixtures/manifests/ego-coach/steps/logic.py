"""Code steps for the ego coach manifest."""
from difflib import SequenceMatcher

PRAISE = ("great", "nice", "well done", "perfect")


def status(rows):
    """recover's answer wins where it ran. A row built on the model's own
    lines is dropped unless the reference coach also says not_followed."""
    out = []
    for r in rows:
        s = r.get("recover.status") or r["check.status"]
        why = r.get("recover.reason") or r["check.reason"]
        if (r.get("source.origin") == "model" and s == "not_followed"
                and r.get("source.reference_status") != "not_followed"):
            continue                                  # left out = dropped
        out.append({"row_id": r["row_id"], "status": s, "reason": why})
    return out


def decision(rows):
    """follow's answer where it ran, otherwise status."""
    return [{"row_id": r["row_id"],
             "status": r.get("follow.status") or r["status.status"],
             "reason": r.get("follow.reason") or r["status.reason"]}
            for r in rows]


def coach(rows):
    """Keep the rewrite unless it drifts too far, praises too much or adds a
    step; otherwise keep the source line."""
    out = []
    for r in rows:
        old, new = r["source.line"], r.get("reword.line") or ""
        ok = (bool(new)
              and SequenceMatcher(None, old.lower(), new.lower()).ratio() >= 0.4
              and sum(new.lower().count(p) for p in PRAISE) <= 1
              and not adds_step(new, r.get("source.plan") or []))
        out.append({"row_id": r["row_id"], "line": new if ok else old,
                    "status": r["decision.status"], "reason": r["decision.reason"]})
    return out


def adds_step(line, plan):
    """True if the line starts with an action verb that no plan step uses."""
    verbs = {step.split()[0].lower() for step in plan if step.split()}
    first = line.split()[0].lower().strip(",.") if line.split() else ""
    return bool(verbs) and first.isalpha() and first not in verbs and first in COMMON_VERBS


COMMON_VERBS = {"open", "close", "pour", "cut", "wash", "put", "take", "pick", "place", "stir", "turn"}
