from ambient.tools.search_clip import search_clip, SearchClipTool
from ambient.tools.focus_clip import focus_clip, FocusClipTool
from ambient.tools.annotate_frames import annotate_frames, AnnotateFramesTool
from ambient.tools.grab_frames import grab_frames, GrabFramesTool
from ambient.tools.draw_bounding_box import draw_bounding_box, DrawBoundingBoxTool
from ambient.tools.draw_point import draw_point, DrawPointTool
from ambient.tools.read_image import read_image, ReadImageTool
from ambient.tools.upload_artifact import upload_artifact, UploadArtifactTool
from ambient.config import get_model_modalities, settings, model_modalities, self_video_analysis_enabled
from ambient.tools.self_focus_clip import self_focus_clip, SelfFocusClipTool
from ambient.tools.bash_tool import bash, BashTool
from ambient.tools.transcribe import transcribe, TranscribeTool, asr_available
import logging

logger = logging.getLogger(__name__)
TOOL_REGISTRY = {}

# TOOL_REGISTRY["get_video_description"] = get_video_description
TOOL_REGISTRY["search_clip"] = search_clip
TOOL_REGISTRY["focus_clip"] = focus_clip

DEFAULT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_clip",
            "description": "Search a specific portion of the video for the query. The end time should be within 5 mins from the start_time. An video analysis will analyse the portion of the video and return if the clip is relevant to the query and a answer to the query.",
            "parameters": SearchClipTool.model_json_schema(),
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_clip",
            "description": "Focus a specific portion of the video. The end time should be within 5 mins from the start_time. An video analysis will analyse the portion of the video and return a detailed description of the clip.",
            "parameters": FocusClipTool.model_json_schema(),
        },
    },
]

# override the default tools when self video analysis is enabled (agent model is
# vision-capable and not explicitly disabled). Uses the global agent_model.
if self_video_analysis_enabled():
    DEFAULT_TOOLS = [{
        "type": "function",
        "function": {
            "name": "focus_clip",
            "description": "Focus a specific portion of the video. The end time should be within 5 mins from the start_time. You will receive a high fidelity clip of the video between the start and end time for detailed inspection. Carefully review the clip and decide next actions. ",
            "parameters": SelfFocusClipTool.model_json_schema(),
        },
    }]
    TOOL_REGISTRY = {}
    TOOL_REGISTRY["focus_clip"] = self_focus_clip

TEXT_MODALITY_ONLY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "annotate_frames",
            "description": "Get the bounding box coordinates for the given annotation description. The start and end time should be within 5 seconds from each other. You should use this only when your final response requires bounding box coordinates.",
            "parameters": AnnotateFramesTool.model_json_schema(),
        },
    }
]

IMAGE_MODALITY_ONLY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "grab_frames",
            "description": "Look closely at the video between the start and end time (at most 5 seconds apart). Returns frames sampled densely across the window (end included, several per second, more than focus_clip gives), each with its time printed on it and listed in the result. Frames too dark to read come back brightened and marked so. Use it to pin down exact moments, durations and counts.",
            "parameters": GrabFramesTool.model_json_schema(),
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_bounding_box",
            "description": "Draw one or more bounding boxes on the frame at the given timestamp. Pass a list of boxes, each with its own coordinates in the format [y_min, x_min, y_max, x_max] on a 0-1000 normalizedgrid and a label describing it. Use this tool to verify your bounding box predictions. You should call the grab_frames tool before this to inspect the exact frame and its dimention, before drawing the bounding box.",
            "parameters": DrawBoundingBoxTool.model_json_schema(),
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_point",
            "description": "Visualize one or more point / click coordinates on the frame at the given timestamp. Pass a list of points, each as [x, y] on a 0-1000 grid (x horizontal, y vertical) with a label. Returns the annotated frame plus each click point in pixel and normalized coordinates. Use this tool to verify predicted point/click locations before relying on them.",
            "parameters": DrawPointTool.model_json_schema(),
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_image",
            "description": "Read a standalone image FILE at an absolute path and inspect it directly (e.g. a screenshot, chart, or frame you saved via the bash tool). For frames of the session video use grab_frames instead. To look at several images, call read_image for all of them in the same turn (they run in parallel), not one per turn.",
            "parameters": ReadImageTool.model_json_schema(),
        },
    },
]

TOOLS = DEFAULT_TOOLS

agent_modalities = get_model_modalities(settings.agent_model)

# If the agent model does not support images, add the annotate_frames tool
if agent_modalities and model_modalities.IMAGE not in agent_modalities:
    logger.info(f"Agent model {settings.agent_model} does not support images, adding annotate_frames tool")
    TOOLS.extend(TEXT_MODALITY_ONLY_TOOLS)
    TOOL_REGISTRY["annotate_frames"] = annotate_frames

# If the agent model supports images, add the grab_frames tool
if agent_modalities and model_modalities.IMAGE in agent_modalities:
    logger.info(f"Agent model {settings.agent_model} supports images, adding grab_frames tool")
    TOOLS.extend(IMAGE_MODALITY_ONLY_TOOLS)
    TOOL_REGISTRY["grab_frames"] = grab_frames
    TOOL_REGISTRY["draw_bounding_box"] = draw_bounding_box
    TOOL_REGISTRY["draw_point"] = draw_point
    TOOL_REGISTRY["read_image"] = read_image

# upload_artifact: publish a file the agent produced to S3 (works on either
# backend). Modality-agnostic, so registered outside the image/text blocks —
# only when S3 is configured.
if settings.s3_bucket:
    TOOLS.append({
        "type": "function",
        "function": {
            "name": "upload_artifact",
            "description": "Upload a file you produced (e.g. via the bash tool) to S3 and get back its s3:// path and a presigned download URL to share with the user. Use for deliverables the user should be able to download (reports, rendered clips, charts, extracted data).",
            "parameters": UploadArtifactTool.model_json_schema(),
        },
    })
    TOOL_REGISTRY["upload_artifact"] = upload_artifact

# Opt-in bash tool (settings.enable_bash_tool). Backend-agnostic: runs in the
# per-session e2b box when active, else on the host. See ambient/tools/bash_tool.py.
BASH_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Run a non-interactive shell command via `/bin/sh -c` and get back its "
                "exit code, stdout, and stderr. Runs inside the session sandbox when one "
                "is active, otherwise on the host. Use for ffprobe/ffmpeg file work, "
                "inspecting files in the working directory, or quick computations. For a "
                "close look at the session video use grab_frames first. Crop with ffmpeg "
                "and open the crop with read_image only for a specific small detail: a crop "
                "of a source larger than the frames you were sent shows real extra detail, "
                "while enlarging a frame already at source resolution adds none."
            ),
            "parameters": BashTool.model_json_schema(),
        },
    }
]
if settings.enable_bash_tool:
    TOOLS.extend(BASH_TOOLS)
    TOOL_REGISTRY["bash"] = bash

# Speech-to-text (opt-out; needs the `asr` extra). Modality-agnostic: clips and
# frames carry no audio, so this is the agent's only way to know what is said.
TRANSCRIBE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "transcribe",
            "description": (
                "Transcribe what is said in a window of the video (speech-to-text). Returns "
                "timed lines on the video's clock, e.g. '[616.0-617.7] Wow, what a crowd', "
                "and says when a stretch is music, noise or silence. Clips and frames carry "
                "no sound, so use this whenever the answer depends on speech: what someone "
                "says or asks, dialogue, narration, or a reaction to something said. Windows "
                "up to 10 minutes; use a short window around the moment for the most reliable "
                "lines, and word_timestamps=true to pin down exactly when something is said."
            ),
            "parameters": TranscribeTool.model_json_schema(),
        },
    }
]
if settings.enable_transcribe_tool and asr_available():
    TOOLS.extend(TRANSCRIBE_TOOLS)
    TOOL_REGISTRY["transcribe"] = transcribe
