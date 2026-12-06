"""Check the index's provider config end to end before a big run.

    uv run python -m ambient.index.check [--video PATH]

Calls the caption LLM with two frames, embeds a text+frames document and two
queries, and prints the hosts, models, dimensions and a similarity sanity check.
Costs a fraction of a cent.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import tempfile
from urllib.parse import urlparse

from ambient.config import settings
from ambient.index import llm
from ambient.index.registry import build_embedder, embedding_provider
from ambient.index.types import MMDoc


def _host(url: str | None) -> str:
    return urlparse(url or "").netloc or "(unset)"


async def main(video: str | None) -> int:
    from ambient.tools.rangeproxy_video_tools import RangeProxyVideoFrameTools
    tmp = None
    if not video:
        tmp = tempfile.mkdtemp()
        video = os.path.join(tmp, "check.mp4")
        subprocess.run(["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "testsrc=size=320x240:rate=10:duration=4", "-pix_fmt", "yuv420p", video], check=True)
    frames = RangeProxyVideoFrameTools("check", 384, source_path=video).fetch_frames(1, 0, 4, 2)
    ok = True

    model, base, _ = llm.endpoint(settings.caption_model, settings.caption_base_url, settings.caption_api_key)
    print(f"caption LLM : {model} @ {_host(base)}")
    try:
        reply = await llm.chat(system="Describe images briefly.", content=[{"type": "text", "text": "What is shown?"},
                               *llm.frame_parts(frames)], model=model, max_tokens=200,
                               base_url=settings.caption_base_url, api_key=settings.caption_api_key)
        print(f"  ok: {reply.strip()[:120]!r}")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  FAILED: {exc}")

    emb = build_embedder(None, None, settings.embedding_dimension or None)
    base = settings.embedding_base_url or settings.embedding_service_base_url
    print(f"embedder    : {embedding_provider()} / {settings.embedding_model} @ {_host(base)} "
          f"(modalities: {', '.join(sorted(emb.info.modalities))})")
    try:
        docs = await emb.embed_documents([MMDoc(text="a colour test pattern with bars", frames=frames),
                                          MMDoc(text="a cat sleeping on a sofa")])
        q = await emb.embed_queries(["colour bars test pattern"])
        dot = lambda a, b: sum(x * y for x, y in zip(a, b))  # noqa: E731
        print(f"  ok: dims={len(docs[0])}, sim(query, pattern+frames)={dot(q[0], docs[0]):.3f}, "
              f"sim(query, cat)={dot(q[0], docs[1]):.3f} (first should be higher)")
        if dot(q[0], docs[0]) <= dot(q[0], docs[1]):
            print("  WARNING: similarity ordering looks wrong")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"  FAILED: {exc}")
    print(f"segmenter   : {settings.segmenter} (vlm model: {settings.segmenter_model or settings.llm_model})")
    print(f"agent       : {settings.agent_model} @ {_host(settings.agent_base_url or settings.llm_base_url)}")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", help="a local video to sample frames from (default: a generated test pattern)")
    sys.exit(asyncio.run(main(ap.parse_args().video)))
