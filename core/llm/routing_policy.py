"""The paid-model policy, stated once. Scout and spawn_worker both use it.

Policy (the owner's): a paid external model is used only when the local
model lacks a capability the task needs, when the local model is stuck, or
when the user asked for it; then the cheapest model that can do it. The
harness never switches models by itself: these checks accept a choice or
return text saying why not, and the agent chooses again. Nothing waits for
the user.

Every fact comes from rows that already exist: grades (post_mortems), turn
terminations (session_state_log), stuck notices (ephemeral system rows),
the turn's user messages and the model catalog.
"""

from __future__ import annotations

import logging
import re

from config import settings
from core.llm import pricing

logger = logging.getLogger("pernix.llm.routing_policy")

REASONS = ("capability", "stuck", "user_request")
STUCK_TERMINATIONS = frozenset({"stuck_loop", "round_ceiling", "compaction_failed", "reasoning_cap"})
# Generic words count only as part of "<word> model": "I paid the invoice" or
# "the external drive" is not a request for a paid model. Superlatives are
# left out on purpose: "use the best model you have" means the local one.
_ASK_WORDS = re.compile(
    r"\b(paid|external|stronger|bigger|larger|better|smarter|cloud|hosted|remote)\s+(models?|llms?)\b", re.I
)
# Id tokens too common to name one model.
_GENERIC_TOKENS = frozenset(
    {
        "chat",
        "instruct",
        "preview",
        "latest",
        "mini",
        "nano",
        "flash",
        "turbo",
        "free",
        "beta",
        "base",
        "large",
        "small",
        "medium",
        "thinking",
        "model",
        "exacto",
        "online",
    }
)

POLICY = (
    "Policy: stay on the local model. Use a paid model only when the local model lacks a capability the "
    "subtask needs (model_reason=capability), is stuck (model_reason=stuck), or the user asked for it "
    "(model_reason=user_request); then pick the cheapest listed model that can do it."
)


# ---------------------------------------------------------------------------
# Facts
# ---------------------------------------------------------------------------


def _session_model(session_id: str) -> str:
    from db import models as db

    try:
        row = db.get_session(session_id) or {}
    except Exception:
        row = {}
    return row.get("model_override") or settings.llm_model


def _turn_rows(session_id: str) -> list[dict]:
    from db import models as db

    try:
        return db.turn_user_rows(session_id)
    except Exception:
        return []


def _stuck_workers(session_id: str, since_iso: str) -> list[tuple[str, str]]:
    """(worker id, model) of this turn's workers whose last turn ended stuck."""
    from db import models as db

    out = []
    try:
        children = db.child_sessions_since(session_id, since_iso)
    except Exception:
        return out
    for child in children:
        try:
            reasons = db.recent_termination_reasons(child["id"], limit=1)
        except Exception:
            continue
        if reasons and reasons[0] in STUCK_TERMINATIONS:
            out.append((child["id"], child.get("model_override") or settings.llm_model))
    return out


def stuck_evidence(session_id: str) -> str:
    """Why the local model counts as stuck in this session, or "" when it does not.

    1. the last two graded turns were retry/escalate caused by the agent;
    2. the session's last ended turn, or two of this turn's local-model
       workers, ended stuck_loop, round_ceiling, compaction_failed or
       reasoning_cap;
    3. this turn holds two or more stuck notices.
    """
    if not session_id:
        return ""
    from db import models as db

    found: list[str] = []
    try:
        pms = db.list_post_mortems(session_id=session_id, limit=2)
    except Exception:
        pms = []
    if len(pms) == 2 and all(
        p.get("verdict") in ("retry", "escalate") and p.get("failure_cause") == "agent" for p in pms
    ):
        found.append("the last two graded turns failed on the agent's own work")
    try:
        last = db.recent_termination_reasons(session_id, limit=1)
    except Exception:
        last = []
    if last and last[0] in STUCK_TERMINATIONS:
        found.append(f"the last turn ended {last[0]}")
    rows = _turn_rows(session_id)
    if rows:
        root = rows[0]
        local_stuck = [w for w in _stuck_workers(session_id, root.get("created_at") or "") if not pricing.is_paid(w[1])]
        if len(local_stuck) >= 2:
            found.append(f"{len(local_stuck)} local-model workers in this turn ended stuck")
        try:
            notices = db.turn_notice_count(session_id, int(root["id"]))
        except Exception:
            notices = 0
        if notices >= 2:
            found.append(f"{notices} stuck notices in this turn")
    return "; ".join(found)


def _name_tokens(model: str) -> set[str]:
    """Words in a model id a user would say: the vendor and the alphabetic
    name parts of 4+ letters ("anthropic", "claude", "sonnet")."""
    parts = [p for p in re.split(r"[/\-_.:\s]+", model.lower()) if p]
    tokens = {p for p in parts if p.isalpha() and len(p) >= 4 and p not in _GENERIC_TOKENS}
    if "/" in model:
        vendor = model.split("/", 1)[0].lower()
        if len(vendor) >= 3:
            tokens.add(vendor)
    return tokens


def _user_asked(model: str, session_id: str, user_text: str | None) -> bool:
    texts = [r.get("content") or "" for r in _turn_rows(session_id)] if session_id else []
    if user_text:
        texts.append(user_text)
    tail = model.rsplit("/", 1)[-1].lower()
    tokens = _name_tokens(model)
    for text in texts:
        low = text.lower()
        if model.lower() in low or (len(tail) >= 3 and tail in low) or _ASK_WORDS.search(text):
            return True
        words = set(re.findall(r"[a-z]+", low))
        if tokens & words:
            return True
    return False


def _tier2_failed(session_id: str) -> bool:
    rows = _turn_rows(session_id)
    if not rows:
        return False
    for _wid, model in _stuck_workers(session_id, rows[0].get("created_at") or ""):
        d = _desc(model)
        if d and d["paid"] and d["tier"] == 2:
            return True
    return False


def _desc(model: str) -> dict | None:
    for info in pricing.catalog_models():
        if info.id == model:
            return pricing.describe(info)
    return None


def _named(d: dict | None) -> str:
    if not d:
        return "none listed"
    if not d["paid"]:
        return f"{d['id']} (local, free)"
    return f"{d['id']} ({pricing.price_text(d['price'])})"


def _refuse(model: str, why: str, cheapest: dict | None) -> tuple[bool, str]:
    return (
        False,
        "Next step: call spawn_worker again with the same task and NO model argument; it runs on the "
        f"local model for free. Do not retry {model}.\n"
        f"Why: paid model {model} not accepted: {why}.\n{POLICY} Cheapest capable if one is later "
        f"justified: {_named(cheapest)}.",
    )


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


def check_worker_model(
    model: str,
    reason: str,
    parent_session_id: str,
    task_text: str = "",
    *,
    user_text: str | None = None,
) -> tuple[bool, str]:
    """Is `model` allowed for this subtask under the policy? (ok, text).

    A local model is always ok. A paid one needs a reason the facts back.
    The text explains a refusal, or names a cheaper capable model on an
    accepted choice. The harness never substitutes a model.
    """
    model = (model or "").strip()
    if not model or not pricing.is_paid(model):
        return True, ""
    reason = (reason or "").strip().lower()
    target = _desc(model)
    if target is None:
        # Not in the catalog: no capability or price facts to check against.
        target = {"id": model, "paid": True, "price": pricing.price_for(model), "tier": None, "tags": set(), "ctx": 0}
        target["blended"] = pricing.blended(target["price"])
    cheapest_paid = pricing.cheapest_capable_desc(min_tier=1)

    if reason == "capability":
        current = _desc(_session_model(parent_session_id)) if parent_session_id else None
        cur_tags = current["tags"] if current else set()
        cur_ctx = current["ctx"] if current else 0
        missing = {t for t in ("vision", "audio") if t in target["tags"] and t not in cur_tags}
        wider = bool(target["ctx"] and cur_ctx and target["ctx"] > cur_ctx)
        if not missing and not wider:
            return _refuse(
                model, "the current model already has every capability it adds (vision, audio, context)", cheapest_paid
            )
        cheapest = pricing.cheapest_capable_desc(missing, min_ctx=(cur_ctx + 1) if wider and not missing else 0)
        return True, _cheaper_note(target, cheapest)

    if reason == "stuck":
        evidence = stuck_evidence(parent_session_id)
        if not evidence:
            return _refuse(model, "nothing on record shows the local model stuck in this session", cheapest_paid)
        cheapest = pricing.cheapest_capable_desc(min_tier=2)
        if target["tier"] == 3 and cheapest and cheapest["tier"] == 2 and not _tier2_failed(parent_session_id):
            return _refuse(model, "a tier-3 model comes after a tier-2 worker has failed in this turn", cheapest)
        return True, _cheaper_note(target, cheapest)

    if reason == "user_request":
        if _user_asked(model, parent_session_id, user_text):
            return True, ""
        return _refuse(model, "the user's messages in this turn do not ask for it", cheapest_paid)

    why = "no model_reason given" if not reason else f"unknown model_reason {reason!r}"
    return _refuse(model, why + " (capability | stuck | user_request)", cheapest_paid)


def _cheaper_note(target: dict, cheapest: dict | None) -> str:
    if not cheapest or cheapest["id"] == target["id"]:
        return ""
    t, c = target.get("blended"), cheapest.get("blended")
    if t is None or c is None or t <= 1.5 * c:
        return ""
    return f"cheapest capable: {_named(cheapest)}"
