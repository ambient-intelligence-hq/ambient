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
import logging

logger = logging.getLogger(__name__)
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

SELF_FOCUS_TOOL = {
    "type": "function",
    "function": {
        "name": "focus_clip",
        "description": "Focus a specific portion of the video. The end time should be within 5 mins from the start_time. You will receive a high fidelity clip of the video between the start and end time for detailed inspection. Carefully review the clip and decide next actions. ",
        "parameters": SelfFocusClipTool.model_json_schema(),
    },
}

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
            "description": "Self Read the frames from the video between the start and end time for closer inspection. The start and end time should be within 5 seconds from each other.",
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

UPLOAD_ARTIFACT_TOOL = {
    "type": "function",
    "function": {
        "name": "upload_artifact",
        "description": "Upload a file you produced (e.g. via the bash tool) to S3 and get back its s3:// path and a presigned download URL to share with the user. Use for deliverables the user should be able to download (reports, rendered clips, charts, extracted data).",
        "parameters": UploadArtifactTool.model_json_schema(),
    },
}


def tools_for(model: str) -> tuple[list[dict], dict]:
    """The tool schemas and the functions behind them for an agent on `model`.

    With self-analysis (the model takes images or video, and
    DISABLE_SELF_VIDEO_ANALYSIS_TOOL is not set) the agent views clips itself:
    focus_clip hands it the clip, and no tool calls a model of its own. Without
    it, search_clip and focus_clip ask the server's vision model (LLM_MODEL).
    Image models also get grab_frames and the drawing tools; text-only models
    get annotate_frames, which asks a grounding model."""
    if self_video_analysis_enabled(model):
        tools: list[dict] = [dict(SELF_FOCUS_TOOL)]
        registry: dict = {"focus_clip": self_focus_clip}
    else:
        tools = [dict(t) for t in DEFAULT_TOOLS]
        registry = {"search_clip": search_clip, "focus_clip": focus_clip}
    mods = get_model_modalities(model)
    # If the agent model does not support images, add the annotate_frames tool
    if mods and model_modalities.IMAGE not in mods:
        tools.extend(TEXT_MODALITY_ONLY_TOOLS)
        registry["annotate_frames"] = annotate_frames
    # If the agent model supports images, add the grab_frames tool
    if mods and model_modalities.IMAGE in mods:
        tools.extend(IMAGE_MODALITY_ONLY_TOOLS)
        registry.update(grab_frames=grab_frames, draw_bounding_box=draw_bounding_box,
                        draw_point=draw_point, read_image=read_image)
    # upload_artifact: publish a file the agent produced to S3 (works on either
    # backend). Modality-agnostic; only when S3 is configured.
    if settings.s3_bucket:
        tools.append(UPLOAD_ARTIFACT_TOOL)
        registry["upload_artifact"] = upload_artifact
    if settings.enable_bash_tool:
        tools.extend(BASH_TOOLS)
        registry["bash"] = bash
    return tools, registry


def calls_models_itself(model: str) -> bool:
    """Whether any tool an agent on `model` gets makes a model call of its own
    (on the server's key). False with self-analysis on an image or video model."""
    _tools, registry = tools_for(model)
    return any(name in registry for name in ("search_clip", "annotate_frames")) or \
        registry.get("focus_clip") is focus_clip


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
                "inspecting files in the working directory, or quick computations. Not "
                "for viewing the session video: cropping or upscaling its frames adds no "
                "detail beyond the source resolution; use focus_clip / grab_frames."
            ),
            "parameters": BashTool.model_json_schema(),
        },
    }
]

# The tool set for the engine's agent model (AGENT_MODEL). A session picks its
# own with tools_for(its model).
TOOLS, TOOL_REGISTRY = tools_for(settings.agent_model)
logger.info("Agent model %s gets tools: %s", settings.agent_model,
            ", ".join(t["function"]["name"] for t in TOOLS))
