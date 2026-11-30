import base64
import io
import math
import tenacity
import os
from typing import List, Dict, Optional, Tuple
from ambient.config import settings, get_provider_quality_settings
from ambient.tools.video_backend import resolve_video_tools
from ambient.utils.s3 import get_s3_client
from ambient.llm import video_to_data_url
import asyncio
from pydantic import BaseModel, Field
from ambient.config import model_modalities, get_model_modalities


s3_client = get_s3_client()
ENABLE_RETURN_CITATION_IMAGES = False

# Frame rate to assume when the source's can't be probed (a remote source).
_DEFAULT_SOURCE_FPS = 8


class GrabFramesTool(BaseModel):
    video_id: str = Field(description="The id of the video to search the clip from.")
    video_path: Optional[str] = Field(default=None, description="Absolute path to a local video file to grab frames from instead of the session's initial video (e.g. one you downloaded via the bash tool into the workspace). Leave empty to use the initial video.")
    start_time: float = Field(description="The start time of the clip in seconds.")
    end_time: float = Field(
        description="The end time of the clip to search in seconds. The end time should be within 5 mins from the start_time."
    )


def frame_rate_for(start: float, end: float, source_fps: Optional[float],
                   max_frames: int) -> int:
    """Sampling rate for a close look at [start, end]: as dense as `max_frames`
    allows over the window (end included), never above the source's own rate and
    never below the 2 fps the clip tools already give."""
    dur = max(end - start, 0.1)
    cap = int(source_fps) if source_fps and source_fps >= 1 else _DEFAULT_SOURCE_FPS
    fit = math.floor((max_frames - 1) / dur) if max_frames > 1 else 1
    return max(2, min(cap, fit))


def _source_fps(video_tools, video_path: Optional[str]) -> Optional[float]:
    from ambient.fast_mode import probe_source_video

    path = video_path
    if not path:
        local = getattr(video_tools, "_local_source", None)
        try:
            path = local() if callable(local) else None
        except Exception:  # noqa: BLE001 - fall back to the default rate
            path = None
    info = probe_source_video(path)
    return (info or {}).get("fps")


def _frame_bytes(frame) -> Optional[bytes]:
    url = frame.frame_url or ""
    if url.startswith("data:"):
        return base64.b64decode(url.split(",", 1)[1])
    if frame.frame_file_path and os.path.exists(frame.frame_file_path):
        with open(frame.frame_file_path, "rb") as fh:
            return fh.read()
    if url.startswith(("http://", "https://")):
        # e2b uploads its frames and returns presigned URLs. Fetch them so they get
        # the same time label and brightening as local frames (then sent inline).
        import urllib.request

        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                return resp.read()
        except Exception as exc:  # noqa: BLE001 - fall back to the URL, unlabelled
            print(f"[grab_frames] could not fetch frame {url[:80]}: {exc}")
    return None


def prepare_frame(data: bytes, timestamp: float, dark_luma: float) -> Tuple[bytes, float, bool]:
    """Print the frame's time on it, and brighten it when it is too dark to read.
    Returns (jpeg bytes, mean luma of the original, brightened?)."""
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageStat

    img = Image.open(io.BytesIO(data)).convert("RGB")
    luma = ImageStat.Stat(img.convert("L")).mean[0]
    brightened = luma < dark_luma
    if brightened:
        # Stretch the histogram, then lift the shadows: detail hidden in a dark frame
        # (a hand in front of an unlit display) becomes visible.
        img = ImageOps.autocontrast(img, cutoff=1)
        img = img.point(lambda v: int(255 * (v / 255) ** 0.55))
    label = f"{timestamp:.2f} s" + ("  brightened" if brightened else "")
    draw = ImageDraw.Draw(img)
    size = max(12, img.height // 22)
    try:
        font = ImageFont.load_default(size=size)
    except TypeError:   # Pillow < 10.1
        font = ImageFont.load_default()
    x0, y0, x1, y1 = draw.textbbox((6, 4), label, font=font)
    draw.rectangle((x0 - 4, y0 - 3, x1 + 4, y1 + 3), fill=(0, 0, 0))
    draw.text((6, 4), label, fill=(255, 255, 0), font=font)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue(), luma, brightened


@tenacity.retry(
    stop=tenacity.stop_after_attempt(3),
    wait=tenacity.wait_exponential(multiplier=1, min=4, max=10),
    reraise=True,
)
async def grab_frames(
    video_id: str,
    start_time: float,
    end_time: float,
    video_path: Optional[str] = None,
) -> tuple[str, List[Dict]]:
    provider_quality_settings = get_provider_quality_settings(settings.llm_model)
    video_tools = resolve_video_tools(
        video_id, video_path, max_frame_dimention=provider_quality_settings.max_dimentions
    )
    user_message_contents = []

    print(f"[Tool call] grab_frames: video_id: {video_id} , start_time: {start_time} , end_time: {end_time}")

    start, end = float(start_time), float(end_time)
    max_frames = max(2, int(settings.grab_frames_max_frames))
    try:
        src_fps = await asyncio.to_thread(_source_fps, video_tools, video_path)
        fps = frame_rate_for(start, end, src_fps, max_frames)
        # The frame decoder stops before its end time; reach half a frame past `end`
        # so the last requested instant is included.
        frames = await asyncio.to_thread(video_tools.fetch_frames,
            fps, start, end + 0.5 / fps, max_frames
        )
    except Exception as e:
        print(f"[grab_frames] Error fetching frames: {e}")
        return f"Error fetching frames: {e} , please try again", []

    agent_modalities = get_model_modalities(settings.agent_model)
    times: List[float] = []
    dark: List[float] = []

    if agent_modalities and model_modalities.IMAGE in agent_modalities:
        for frame in frames:
            # Need at least one source for the image: the uploaded URL (e2b) or a
            # local file to inline as a data URL (inprocess).
            if not frame.frame_url and not frame.frame_file_path:
                continue
            ts = float(frame.timestamp)
            raw = _frame_bytes(frame)
            if raw is not None:
                try:
                    jpg, _luma, was_dark = prepare_frame(raw, ts, settings.grab_frames_dark_luma)
                    frame_url = "data:image/jpeg;base64," + base64.b64encode(jpg).decode()
                    if was_dark:
                        dark.append(ts)
                except Exception as e:  # noqa: BLE001 - send the frame untouched
                    print(f"[grab_frames] could not label frame at {ts}: {e}")
                    frame_url = frame.frame_url or video_to_data_url(frame.frame_file_path, "image/jpeg")
            else:
                frame_url = frame.frame_url
            times.append(ts)
            user_message_contents.append({"type": "image_url", "image_url": {"url": frame_url}})

    if times:
        steps = sorted({round(b - a, 3) for a, b in zip(times, times[1:])})
        spacing = ("a single frame" if not steps
                   else f"one every {steps[0]:g} s" if len(steps) == 1
                   else f"{steps[0]:g}-{steps[-1]:g} s apart")
        listing = ", ".join(f"{t:.2f}" for t in times)
        result_prompt = (
            f"{len(times)} frames between {start:g} and {end:g} seconds, {spacing}. "
            f"Each frame has its time printed in the top-left corner. Frame times (s): {listing}.")
        if dark:
            result_prompt += (
                f" {len(dark)} frame(s) were too dark to read and were sent brightened "
                f"(marked 'brightened'): {', '.join(f'{t:.2f}' for t in dark)}. A person or "
                "object that seems to vanish when the scene goes dark may still be there; "
                "judge those moments from the brightened frames.")
    else:
        result_prompt = f"No frames could be read between {start:g} and {end:g} seconds."
    result_prompt += (" If you are using the frames to predict coordinates, verify the prediction "
                      "with draw_bounding_box or draw_point before committing to it.")
    return result_prompt, user_message_contents


if __name__ == "__main__":
    import sys

    vid = sys.argv[1] if len(sys.argv) > 1 else "Seattle_bad_driver_accident"
    s, e = (float(sys.argv[2]), float(sys.argv[3])) if len(sys.argv) > 3 else (240.0, 244.0)
    text, contents = asyncio.run(grab_frames(vid, s, e))
    print(text, len(contents))
