"""The APIs a model step can call.

A model step sends a prompt and frames to a model and gets an object back.
Most models take that as a chat completion (`api: chat`, the default). Some
take another request: a decision model takes the prompt and frames as `state`
plus named `questions`, and answers each question with a number.

Each API here says which path of the provider it calls, which extra step keys
it takes, which chat-only keys it has no use for, how the request body is
built and how the answer becomes the step's output. Adding an API is adding an
entry here; the manifest format, the runner and the relay stay as they are.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

CHAT = "chat"
DECISIONS = "decisions"

# Step keys that only mean something for a chat completion.
_CHAT_ONLY = ("max_tokens", "thinking", "temperature", "system", "repair", "group")


class ApiAnswerError(ValueError):
    """The provider's answer is not what this API returns."""


@dataclass(frozen=True)
class Api:
    name: str
    path: str                                   # under the provider's base URL
    what: str                                   # one line for the docs and for errors
    takes: tuple[str, ...] = ()                 # extra step keys (each names a JSON file of the manifest)
    refuses: tuple[str, ...] = ()               # step keys this API has no use for
    # (step id path, the step's extra files parsed, output schema) -> problems
    check: Optional[Callable[[str, dict[str, Any], dict[str, Any]], list[tuple[str, str]]]] = None
    # (model, prompt text, frames as [(seconds, url)], extra files, params) -> request body
    body: Optional[Callable[[str, str, list[tuple[Optional[float], str]], dict[str, Any], dict[str, Any]],
                            dict[str, Any]]] = None
    # (extra files, the provider's answer) -> the step's output; raises ApiAnswerError
    output: Optional[Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]]] = None


def frame_parts(frames: list[tuple[Optional[float], str]]) -> list[Any]:
    """Frames as a flat list: a line saying when each was taken, then the image."""
    parts: list[Any] = []
    for seconds, url in frames:
        if seconds is not None:
            parts.append(f"Frame at {seconds:g} s:")
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


# --- decisions ----------------------------------------------------------------

def _decisions_check(at: str, files: dict[str, Any], schema: dict[str, Any]) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    questions = files.get("questions")
    if not isinstance(questions, dict) or not questions:
        return [(f"{at}.questions", "the questions file is a JSON object: a name for each question, "
                                    "and the question as the provider takes it")]
    for name, q in questions.items():
        if not isinstance(q, dict):
            problems.append((f"{at}.questions", f"question {name!r} should be an object"))
    props = schema.get("properties")
    if not isinstance(props, dict):
        problems.append((f"{at}.output", "list the questions as properties: each one becomes a number "
                                         "in the step's output"))
        return problems
    missing = sorted(set(questions) - set(props))
    extra = sorted(set(props) - set(questions))
    if missing:
        problems.append((f"{at}.output", f"no output field for the question(s) {', '.join(missing)}"))
    if extra:
        problems.append((f"{at}.output", f"no question for the output field(s) {', '.join(extra)}"))
    for name in sorted(set(props) & set(questions)):
        kind = props[name].get("type") if isinstance(props[name], dict) else None
        allowed = kind if isinstance(kind, list) else [kind]
        if "number" not in allowed:
            problems.append((f"{at}.output", f"{name!r} should be a number: a decision is answered with one"))
    return problems


def _decisions_body(model: str, text: str, frames: list[tuple[Optional[float], str]],
                    files: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
    return {**params, "model": model, "state": [text, *frame_parts(frames)], "questions": files["questions"]}


def _decisions_output(files: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    answers = answer.get("answers")
    if not isinstance(answers, dict):
        raise ApiAnswerError("the answer has no `answers` object")
    out: dict[str, Any] = {}
    for name, question in files["questions"].items():
        got = answers.get(name)
        if isinstance(got, dict):
            # {"<type>": number}: the question's own type names the value ("noul": 0.93).
            kind = question.get("type") if isinstance(question, dict) else None
            numbers = [v for v in got.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
            got = got.get(kind) if kind in got else (numbers[0] if len(numbers) == 1 else None)
        if isinstance(got, bool) or not isinstance(got, (int, float)):
            raise ApiAnswerError(f"no number for the question {name!r}")
        out[name] = got
    return out


APIS: dict[str, Api] = {
    CHAT: Api(name=CHAT, path="/chat/completions",
              what="a chat completion: the prompt and frames as a message, the answer as JSON text"),
    DECISIONS: Api(name=DECISIONS, path="/decisions",
                   what="a decision call: the prompt and frames as `state`, the questions of a file, "
                        "and a number for each question",
                   takes=("questions",), refuses=_CHAT_ONLY,
                   check=_decisions_check, body=_decisions_body, output=_decisions_output),
}
# Models known to take another request than a chat completion. A model that is
# not here is taken to be a chat model unless its step says otherwise.
MODEL_APIS: dict[str, str] = {"google/gemini-decision-2": DECISIONS}


def api_of(model: Optional[str]) -> Optional[str]:
    """The API a model is known to take, or None when nothing is known about it."""
    if not model:
        return None
    if model in MODEL_APIS:
        return MODEL_APIS[model]
    slug = model.split("/")[-1]
    return next((api for mid, api in MODEL_APIS.items() if mid.split("/")[-1] == slug), None)


# Every step key some API takes beyond a chat step's own.
EXTRA_KEYS = tuple(sorted({key for api in APIS.values() for key in api.takes}))
# The provider paths a relay is asked to call.
PATHS = tuple(api.path for api in APIS.values())
