"""Request building for Tempora on GLM 5.3 Flash: frames tiled into time-stamped
contact sheets, exactly as the model saw them in training.

Ported from video-chunker's ``tinker_vc/tempora_smi_segment.py``, whose sheets
were checked byte for byte against the training sheets. The model is sensitive
to all of it: frame choice, tile size, the burned-in time and its font, JPEG
quality, the marker text and the instruction wording. Change none of it without
re-evaluating the model.

Added here: a time window inside a longer video (times count from the window's
first frame), and a frame shift for voting over several runs.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import statistics
from typing import Any, Optional, Sequence

FPS, MAX_FRAMES = 3.0, 540          # 3 fps, at most 540 frames
MAX_AREA = 112 * 32 * 32            # per-frame pixel budget
UNIT = 28                           # GLM 5.3 Flash: 14 px patches, 2x2 merge
MAX_IMAGES = 120                    # Fireworks per-request image ceiling
IMAGE_TOKENS = 54000                # image-token budget (64k context - text - answer - headroom)
GRIDS = [(1, 1), (2, 1), (2, 2), (3, 2), (3, 3)]   # (cols, rows), tried in order
JPEG_QUALITY = 90
FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "DejaVuSans-Bold.ttf")
# Windows of a long video. Up to about 124 s a clip keeps 3 fps at full tile size (448x252
# tiles are 144 tokens); a 180 s window drops to about 2.1 fps. Judged blind on 80 moments
# of 10 wake videos, 180 s windows labelled as well as 120 s ones (70 against 66 right) with
# fewer joins and about a third fewer requests.
WINDOW_S, OVERLAP_S = 180.0, 20.0

EVENTS = """Instruction:
- Segment only completed robot manipulation events, not every visible movement.
- Good boundaries happen when a held object changes, an object is placed or released, a tool starts/stops changing a surface, a container/door/lid opens or closes, or contents move between containers.
- Do not split approach, grasp adjustment, small repositioning, and retreat unless the world state changes.
- Do not merge separate pick/place/open/close/pour/wipe events when they complete different states.
- Most segments should be 2-10 seconds. Shorter segments are okay only for fast pick, place, open, close, or release events.
- Use the visible timestamps for start_sec and end_sec."""
RETURN = 'Return JSON: {"chunks":[{"start":sec,"end":sec,"label":...}]}'

# Reporting the return to rest. The trained wording folds "retreat" into the event before
# it, so a robot episode ends with seconds no segment covers. With the rule below and the
# task ending, the model reported the return in 19 of 20 SO-101 episodes with its other
# cuts unchanged, added one in 1 of 20 episodes that had none, and changed nothing on
# household video. The rule alone, or the task ending alone, does not do it, and the
# ending without "if it does" invents returns. Not the wording WGO was scored with.
# A video with no task gets a task line that is the ending alone: 15 of 20 episodes
# against 6 with the rule alone, and no returns invented.
_NO_SPLIT = "- Do not split approach, grasp adjustment, small repositioning, and retreat unless the world state changes."
EVENTS_WITH_RETURN = EVENTS.replace(
    _NO_SPLIT, "- Do not split approach, grasp adjustment and small repositioning unless the world state changes.\n"
               "- Segment the arm's return to its rest position as its own event.")
assert EVENTS_WITH_RETURN != EVENTS
TASK_RETURN_ENDING = ", then return the arm to its rest position if it does"
TASK_RETURN_ALONE = "Return the arm to its rest position if it does"


def instruction(task: Optional[str] = None, fields: Sequence[str] = (), *, report_return: bool = False) -> str:
    """The events prompt the model was trained with (WGO kinds R / RT). ``fields``
    are per-chunk extras it was trained to add on request: ("description",).
    ``report_return``: ask for the return to rest as its own segment (see above)."""
    lines = [EVENTS_WITH_RETURN if report_return else EVENTS]
    task = " ".join(str(task).split()) if task else ""
    if report_return:
        task = task.rstrip(". ") + TASK_RETURN_ENDING if task else TASK_RETURN_ALONE
    if task:
        lines.append(f"Task: {task}")
    lines.append("metadata_fields: " + json.dumps(list(fields)))
    lines.append(RETURN)
    return "\n".join(lines)


def frame_size(w: int, h: int) -> tuple[int, int]:
    s = min(1.0, (MAX_AREA / (w * h)) ** 0.5)
    return max(UNIT, int(w * s) // UNIT * UNIT), max(UNIT, int(h * s) // UNIT * UNIT)


def sheet_layout(n_wanted: int, src_w: int, src_h: int) -> tuple[int, int, int, int, int]:
    """-> (n_frames, cols, rows, tile_w, tile_h). Over budget, the frame count drops; tiles never shrink."""
    tw, th = frame_size(src_w, src_h)
    n = max(2, min(n_wanted, int(IMAGE_TOKENS // (tw * th / (UNIT * UNIT)))))
    n -= n % 2 if n > 2 else 0
    cols, rows = next(g for g in GRIDS if -(-n // (g[0] * g[1])) <= MAX_IMAGES)
    return n, cols, rows, tw, th


class NoFrames(RuntimeError):
    """The stretch of video asked for has no frames (a still stretch, or past the picture's end)."""


def probe(path: str) -> dict[str, Any]:
    """Presentation times of every video frame (seconds, from the container), plus size and rate."""
    import av
    with av.open(path) as c:
        st = c.streams.video[0]
        tb = st.time_base
        pts = sorted(p.pts for p in c.demux(st) if p.size and p.pts is not None)
        return {"pts": pts, "time_base": float(tb), "tb": (tb.numerator, tb.denominator),
                "rate": float(st.average_rate or 30),
                "w": st.codec_context.width, "h": st.codec_context.height}


def picture_seconds(info: dict[str, Any]) -> float:
    """How long the picture runs, first frame to the end of the last. A container can be
    longer (an audio track that outlasts the video)."""
    pts = info["pts"]
    return (pts[-1] - pts[0]) * info["time_base"] + 1.0 / max(1.0, info["rate"]) if pts else 0.0


def pick_frames(info: dict[str, Any], start: Optional[float] = None, end: Optional[float] = None,
                shift: int = 0) -> tuple[list[int], tuple[int, int, int, int, int], int]:
    """Which frames to show for [start, end) of the video: evenly spaced, 3 fps at most.
    -> (their pts, layout, pts of the window's first frame). ``shift`` moves every pick
    by that many source frames (for voting)."""
    import numpy as np
    pts, tb = info["pts"], info["time_base"]
    if not pts:
        raise RuntimeError("the video has no frames with timestamps")
    t0 = pts[0] * tb
    if start is None and end is None:
        mine = pts
    else:
        lo = t0 + (start or 0.0)
        hi = t0 + end if end is not None else float("inf")
        mine = [p for p in pts if lo <= p * tb < hi]
    if not mine:
        raise NoFrames(f"no frames between {start} and {end} s")
    total = len(mine)
    lay = sheet_layout(min(MAX_FRAMES, max(2, round(total / info["rate"] * FPS)), total), info["w"], info["h"])
    idx = (np.linspace(0, total - 1, lay[0]).round().astype(int) + int(shift)).clip(0, total - 1)
    return [mine[i] for i in sorted(set(idx.tolist()))], lay, mine[0]


def iter_frames(path: str, want: Sequence[int], first_pts: int, tb: tuple[int, int], size: tuple[int, int]):
    """Yields (seconds from the window's first frame, PIL image at tile ``size``) for the frames
    whose pts are in ``want``, in time order. Each frame is shrunk as it is decoded, so only one
    is ever held at source size (360 frames of 1080p would be over 2 GB). The resize is the one
    ``make_sheets`` does, which then finds the tile already at size and changes nothing."""
    for _pts, t, img in _iter_frames(path, want, first_pts, tb, size):
        yield t, img


def _iter_frames(path: str, want: Sequence[int], first_pts: int, tb: tuple[int, int], size: tuple[int, int]):
    """``iter_frames`` with each frame's pts: (pts, seconds, image)."""
    import av
    wanted, last = set(want), max(want)
    t0 = float(first_pts) * tb[0] / tb[1]          # the same arithmetic as a frame's own ``time``
    with av.open(path) as c:
        st = c.streams.video[0]
        try:
            c.seek(min(want), stream=st, backward=True, any_frame=False)
        except Exception:  # noqa: BLE001 - a stream that cannot seek is decoded from its start
            pass
        for f in c.decode(st):                     # frames come out in presentation order
            if f.pts is None:
                continue
            if f.pts in wanted:
                yield f.pts, round(float(f.pts) * tb[0] / tb[1] - t0, 1), f.to_image().convert("RGB").resize(size)
            if f.pts >= last:
                break


def decode(path: str, want: Sequence[int], first_pts: int, tb: tuple[int, int],
           size: tuple[int, int]) -> list[tuple[float, Any]]:
    return list(iter_frames(path, want, first_pts, tb, size))


def _font(px: int):
    from PIL import ImageFont
    return ImageFont.truetype(FONT, px)


def make_sheets(frames: Sequence[tuple[float, Any]], cols: int, rows: int, tw: int, th: int):
    """[(t, PIL image)] -> [(t_first, t_last, PIL sheet)]"""
    from PIL import Image, ImageDraw
    k = cols * rows
    font = _font(max(11, min(18, th // 9)))
    out = []
    for s in range(0, len(frames), k):
        chunk = frames[s:s + k]
        sheet = Image.new("RGB", (cols * tw, rows * th), (0, 0, 0))
        dr = ImageDraw.Draw(sheet)
        for j, (t, img) in enumerate(chunk):
            x, y = (j % cols) * tw, (j // cols) * th
            sheet.paste(img.convert("RGB").resize((tw, th)), (x, y))
            label = f"{t:.1f}s"
            l, tp, r, b = dr.textbbox((0, 0), label, font=font)
            pad = 3
            dr.rectangle([x, y, x + (r - l) + 2 * pad, y + (b - tp) + 2 * pad], fill=(0, 0, 0))
            dr.text((x + pad - l, y + pad - tp), label, fill=(255, 255, 255), font=font)
            if k > 1:   # thin separators so tiles don't blend
                dr.rectangle([x, y, x + tw - 1, y + th - 1], outline=(40, 40, 40))
        out.append((chunk[0][0], chunk[-1][0], sheet))
    return out


def jpeg(img) -> bytes:
    b = io.BytesIO()
    img.save(b, "JPEG", quality=JPEG_QUALITY)
    return b.getvalue()


def build_content(sheets: Sequence[tuple[float, float, bytes]], text: str) -> list[dict]:
    """Chat content: per sheet a time marker then the image, then the instruction. No system message."""
    content: list[dict] = []
    for t1, t2, data in sheets:
        content.append({"type": "text",
                        "text": f"<{t1:.1f} seconds>" if t1 == t2 else f"<{t1:.1f} to {t2:.1f} seconds>"})
        content.append({"type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(data).decode()}})
    content.append({"type": "text", "text": text})
    return content


def request_content(path: str, info: dict[str, Any], *, start: Optional[float] = None, end: Optional[float] = None,
                    shift: int = 0, task: Optional[str] = None, fields: Sequence[str] = (),
                    report_return: bool = False) -> tuple[list[dict], float]:
    """The whole user message for one clip or window (blocking: decodes and encodes), and
    where its clock starts: the seconds from the video's first frame to this window's first
    frame. The times the model reads and answers with count from there, which is later than
    the window's nominal start when no frame sits on it (variable frame rate)."""
    want, (_, cols, rows, tw, th), first = pick_frames(info, start, end, shift)
    # One sheet at a time: its tiles are dropped once it is a JPEG, so a request never
    # holds more than a sheet's worth of pixels.
    sheets: list[tuple[float, float, bytes]] = []
    tiles: list[tuple[float, Any]] = []

    def flush() -> None:
        sheets.extend((a, b, jpeg(img)) for a, b, img in make_sheets(tiles, cols, rows, tw, th))
        tiles.clear()

    for frame in iter_frames(path, want, first, info["tb"], (tw, th)):
        tiles.append(frame)
        if len(tiles) == cols * rows:
            flush()
    if tiles:
        flush()
    if not sheets:
        raise RuntimeError("no frames could be decoded")
    return (build_content(sheets, instruction(task, fields, report_return=report_return)),
            (first - info["pts"][0]) * info["time_base"])


def request_contents(path: str, info: dict[str, Any], *, start: Optional[float] = None,
                     end: Optional[float] = None, shifts: Sequence[int] = (0,), task: Optional[str] = None,
                     fields: Sequence[str] = (), report_return: bool = False) -> list[tuple[list[dict], float]]:
    """``request_content`` for several frame shifts of one window (the runs of a vote),
    decoding the video once: each shift's message is the one ``request_content`` would
    build. Decoding is most of the work, so three votes cost about one decode, not three."""
    picks = [pick_frames(info, start, end, shift) for shift in shifts]
    wanted = [set(w) for w, _, _ in picks]
    _, cols, rows, tw, th = picks[0][1]
    first = picks[0][2]                                  # the same window: the same first frame
    per_sheet = cols * rows
    sheets: list[list[tuple[float, float, bytes]]] = [[] for _ in shifts]
    tiles: list[list[tuple[float, Any]]] = [[] for _ in shifts]

    def flush(i: int) -> None:
        sheets[i].extend((a, b, jpeg(img)) for a, b, img in make_sheets(tiles[i], cols, rows, tw, th))
        tiles[i].clear()

    union = sorted(set().union(*wanted))
    for pts, t, img in _iter_frames(path, union, first, info["tb"], (tw, th)):
        for i, w in enumerate(wanted):
            if pts in w:
                tiles[i].append((t, img))
                if len(tiles[i]) == per_sheet:
                    flush(i)
    for i in range(len(shifts)):
        if tiles[i]:
            flush(i)
    if not all(sheets):
        raise RuntimeError("no frames could be decoded")
    text = instruction(task, fields, report_return=report_return)
    clock = (first - info["pts"][0]) * info["time_base"]
    return [(build_content(sh, text), clock) for sh in sheets]


def _usable(chunks: Any) -> list[dict]:
    out = []
    for c in chunks if isinstance(chunks, list) else []:
        try:
            s, e = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if e > s:
            out.append({**c, "start": s, "end": e})
    return out


def parse_chunks(text: str, *, cut_off: bool = False) -> Optional[list[dict]]:
    """The answer's chunks: a list (empty when the model found nothing to segment), or
    None when the answer is not the JSON asked for. ``cut_off``: the answer ran out of
    tokens, so take the chunks that were written out in full."""
    t = (text or "").strip().split("</think>")[-1]
    body = t[t.find("{"): t.rfind("}") + 1] if "{" in t else ""
    try:
        chunks = json.loads(body)["chunks"]
        return _usable(chunks) if isinstance(chunks, list) else None
    except Exception:  # noqa: BLE001
        pass
    if cut_off and '"chunks"' in t:
        whole = []
        for m in re.finditer(r"\{[^{}]*\}", t[t.index('"chunks"'):]):
            try:
                whole.append(json.loads(m.group(0)))
            except json.JSONDecodeError:
                continue
        return _usable(whole) or None
    return None


# ------------------------------------------------------------------ voting
_STOP = {"the", "a", "an", "of", "in", "on", "to", "from", "with", "and", "under", "into", "its", "it", "up", "down"}
VOTE_TOLERANCE_S = 0.7


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]+", (s or "").lower()) if w not in _STOP}


def _similar(a: str, b: str) -> float:
    A, B = _tokens(a), _tokens(b)
    return 2 * len(A & B) / (len(A) + len(B)) if A and B else 0.0


def _best_overlap(chunks: Sequence[dict], s: float, e: float) -> Optional[dict]:
    over = [(min(e, c["end"]) - max(s, c["start"]), c) for c in chunks]
    over = [p for p in over if p[0] > 0]
    return max(over, key=lambda p: p[0])[1] if over else None


def vote(runs: Sequence[Sequence[dict]]) -> list[dict]:
    """One answer from several runs on the same clip. A cut is kept when at least two
    runs place one within ``VOTE_TOLERANCE_S`` (at their median time); each segment takes
    the chunk whose label is most like the other runs' labels for that span."""
    runs = [sorted(r, key=lambda c: c["start"]) for r in runs if r]
    if not runs:
        return []
    if len(runs) == 1:
        return list(runs[0])
    cuts = sorted((c["start"], i) for i, r in enumerate(runs) for c in r[1:])
    groups: list[list[tuple[float, int]]] = []
    for t, i in cuts:
        if groups and t - groups[-1][0][0] <= VOTE_TOLERANCE_S:
            groups[-1].append((t, i))
        else:
            groups.append([(t, i)])
    kept = [round(statistics.median(t for t, _ in g), 1) for g in groups if len({i for _, i in g}) >= 2]
    start, end = min(r[0]["start"] for r in runs), max(r[-1]["end"] for r in runs)
    edges = [start] + [c for c in kept if start + 0.2 < c < end - 0.2] + [end]
    out: list[dict] = []
    for s, e in zip(edges, edges[1:]):
        cands = [c for c in (_best_overlap(r, s, e) for r in runs) if c and c.get("label")]
        if not cands:
            continue
        pick = max(cands, key=lambda c: sum(_similar(c["label"], o["label"]) for o in cands))
        out.append({**pick, "start": s, "end": e})
    return out
