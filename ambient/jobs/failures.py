"""What went wrong, in a form an agent can act on.

A failed call or session reaches the engine as an error kind (ItemError /
ModelCallError) and a message that already holds the facts: which provider
answered, its status and its own words, whether the relay was involved. This
turns that into one record:

  where       studio | engine | relay | provider | model: the part that failed
  kind        a short name for what happened (provider_timeout, relay_gone, ...)
  message     one sentence on what happened
  provider_said  the provider's own words, when it answered
  retry       whether trying the same thing again may work
  next        what to do about it

The facts of the attempt (turn, seconds, spend, who paid, sessions) are added
by the caller, which knows them.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

_HTTP = re.compile(r"HTTP (\d{3}) from ([\w.-]+)")
_ERROR_FROM = re.compile(r"error from ([\w.-]+): (.*)", re.S)
_CODE = re.compile(r'"code":\s*"?(\d{3})')


def _provider_words(text: str) -> Optional[str]:
    """The provider's own message out of the JSON it sent, else the raw text."""
    start = text.find("{")
    if start < 0:
        return text.strip()[:400] or None
    try:
        body = json.loads(text[start:])
    except ValueError:
        return text[start:start + 400]
    err = body.get("error", body) if isinstance(body, dict) else body
    if isinstance(err, dict):
        words = str(err.get("message") or "").strip()
        raw = (err.get("metadata") or {}).get("raw") if isinstance(err.get("metadata"), dict) else None
        if isinstance(raw, str) and raw:
            try:
                inner = json.loads(raw).get("error", {})
                if isinstance(inner, dict) and inner.get("message"):
                    words = f"{words}: {inner['message']}" if words else str(inner["message"])
            except ValueError:
                pass
        return words[:400] or None
    return str(err)[:400]


def _provider_status(text: str) -> Optional[int]:
    m = _HTTP.search(text)
    if m:
        return int(m.group(1))
    m = _CODE.search(text)
    return int(m.group(1)) if m else None


def describe(kind: str, message: str, *, provider: Optional[str] = None,
             relay: bool = False) -> dict[str, Any]:
    """The failure record for an error `kind` and `message`. `provider` is the
    host the model calls go to; `relay` whether they go through a user's relay."""
    text = message or ""
    host = provider
    m = _HTTP.search(text) or _ERROR_FROM.search(text)
    if m:
        host = m.group(2) if m.re is _HTTP else m.group(1)
    said = None
    status = None
    if _HTTP.search(text) or _ERROR_FROM.search(text):
        status = _provider_status(text)
        tail = text[text.find(host) + len(host):] if host and host in text else text
        said = _provider_words(tail)
    where_provider = f"the provider ({host})" if host else "the provider"
    out: dict[str, Any] = {"where": "engine", "kind": kind or "error", "retry": False}

    def put(where: str, k: str, what: str, retry: bool, nxt: str) -> dict[str, Any]:
        out.update(where=where, kind=k, message=what, retry=retry, next=nxt)
        if said:
            out["provider_said"] = said
        if status:
            out["provider_status"] = status
        return out

    if kind == "needs_relay" or "relay went away" in text or "no relay is connected" in text:
        return put("relay", "relay_gone", "Your relay disconnected, so the call was not made.", True,
                   "Start the Ambient MCP program again; it reconnects by itself. Then try again.")
    if kind == "relay_refused" or "relay refused" in text:
        cap = "spend cap" in text
        return put("relay", "relay_refused", f"Your relay refused the call: {text.split(':', 1)[-1].strip()[:300]}",
                   False, "Raise --spend-cap or allow the model with --models, then try again."
                   if cap else "Allow this model in the relay's settings (--models), or use one it allows.")
    if "the relay did not answer within" in text:
        return put("relay", "relay_timeout",
                   f"Your relay did not answer in time: it was still waiting on {where_provider}.", True,
                   "The provider is slow for this request. Try again, or use a faster model or provider.")
    if "relay could not reach its provider" in text:
        return put("relay", "provider_unreachable", f"Your relay could not reach {where_provider}.", True,
                   "Check the relay's network and provider address, then try again.")
    if status is not None:
        if status in (408, 504) or (said and "timeout" in said.lower()):
            return put("provider", "provider_timeout", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "gave up before the model finished answering.", True,
                       "This provider is slow for this model and request. Try again later, or use a faster "
                       "model or provider.")
        if status == 429:
            return put("provider", "rate_limited", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "is limiting requests.", True, "Wait a minute, then try again.")
        if status in (401, 403):
            return put("provider", "key_rejected", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "rejected the key" + (" your relay uses." if relay else "."), False,
                       "Check the key (npx @ambientintelligence/mcp login makes a new one)." if relay
                       else "Ask the operator to check the server's model key.")
        if status == 402:
            return put("provider", "no_credit", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "says the account has no credit left.", False, "Add credit with the provider.")
        if status == 413:
            return put("provider", "request_too_large", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "refused the request as too large.", False,
                       "This model on this provider takes less media than the engine sent. Use another "
                       "model or provider.")
        if 400 <= status < 500:
            return put("provider", "provider_rejected", f"{where_provider[0].upper()}{where_provider[1:]} "
                       "refused the request.", False,
                       "The request does not suit this model on this provider. Use another model or provider.")
        return put("provider", "provider_error", f"{where_provider[0].upper()}{where_provider[1:]} "
                   f"failed (HTTP {status}).", True, "Try again in a minute.")
    if kind == "timeout":
        return put("engine", "session_timeout", "The step did not finish within its time limit.", False,
                   "Raise the step's timeout, lower max_turns, or use a faster model.")
    if kind == "no_answer":
        return put("model", "no_answer", "The model ended without giving an answer.", True,
                   "Read the trace (read_job_call or the probe's calls) for how it ended.")
    if kind in ("invalid_json", "bad_answer", "schema"):
        return put("model", "bad_answer", "The model's answer did not match the schema.", True,
                   "Make the prompt or schema clearer, or set repair: true on a model step.")
    if kind in ("spend_cap", "engine_paused"):
        return put("engine", kind, text[:300] or "The engine is not taking paid calls now.", False,
                   "Ask the operator, or use your own relay.")
    if kind == "missing":
        return put("engine", "not_found", text[:300], False, "Check the video id.")
    if kind == "rejected":
        return put("engine", "rejected", text[:300], False, "Fix the request, then try again.")
    if kind == "stopped":
        return put("engine", "stopped", "Stopped on request.", False, "")
    return put("engine", kind or "engine_error", text[:300] or "The engine failed.", True,
               "Try again; if it fails the same way, read the session for details.")
