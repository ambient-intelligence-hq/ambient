"""The Claude API backend: OpenAI-shaped requests in, Messages API out, and the
streamed reply back as OpenAI chunks the runner already assembles."""
import asyncio
import json
import unittest
from unittest import mock

from ambient.media_plan import classify_service, profile_for
from ambient.server import anthropic_client as ac
from ambient.server.llm_client import assemble_assistant_message

IMG = "data:image/jpeg;base64,QUJD"


class TranslateRequest(unittest.TestCase):
    def test_endpoint_is_frames_only(self):
        self.assertEqual(classify_service("https://api.anthropic.com"), "anthropic")
        self.assertFalse(profile_for("https://api.anthropic.com/v1").video_frame_control)

    def test_tool_round_trip_and_images(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "context"},
                                         {"type": "image_url", "image_url": {"url": IMG}}]},
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "focus_clip", "arguments": '{"start_time": 1}'}},
                {"id": "t2", "type": "function", "function": {"name": "grab_frames", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "clip"},
            {"role": "tool", "tool_call_id": "t2", "content": "frames"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": IMG}}]},
        ]
        system, out = ac.to_messages(msgs)
        self.assertEqual(system, [{"type": "text", "text": "sys"}])
        self.assertEqual([m["role"] for m in out], ["user", "assistant", "user"])
        self.assertEqual(out[0]["content"][1]["source"],
                         {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"})
        self.assertEqual([b["type"] for b in out[1]["content"]], ["tool_use", "tool_use"])
        self.assertEqual(out[1]["content"][0]["input"], {"start_time": 1})
        # Both results lead the next user turn, followed by the tool's frames.
        self.assertEqual([b["type"] for b in out[2]["content"]], ["tool_result", "tool_result", "image"])

    def test_cache_breakpoints_and_structured_output(self):
        msgs = [{"role": "system", "content": "sys"},
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": IMG}}]},
                {"role": "user", "content": "q"}]
        rf = {"type": "json_schema", "json_schema": {"name": "a", "strict": True,
                                                     "schema": {"type": "object"}}}
        req = ac.build_request(model="claude-opus-5-5", messages=msgs, tools=[], max_tokens=16000,
                               response_format=rf)
        self.assertEqual(req["system"][-1]["cache_control"], {"type": "ephemeral"})
        # Consecutive user turns merge; the breakpoint closes the whole opening turn.
        self.assertEqual(len(req["messages"]), 1)
        self.assertEqual(req["messages"][0]["content"][-1]["cache_control"], {"type": "ephemeral"})
        body = req["extra_body"]
        self.assertEqual(body["cache_control"], {"type": "ephemeral"})
        self.assertEqual(body["output_config"]["format"], {"type": "json_schema", "schema": {"type": "object"}})
        self.assertGreaterEqual(req["max_tokens"], 32000)
        self.assertNotIn("tools", req)

    def test_replays_stored_blocks_and_keeps_tools_on_tool_free_calls(self):
        signed = [{"type": "thinking", "thinking": "plan", "signature": "sig"},
                  {"type": "tool_use", "id": "t1", "name": "focus_clip", "input": {"start_time": 1}}]
        msgs = [{"role": "user", "content": "q"},
                {"role": "assistant", "content": "", "_anthropic_content": signed,
                 "tool_calls": [{"id": "t1", "type": "function",
                                 "function": {"name": "focus_clip", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "t1", "content": "clip"}]
        tools = [{"type": "function", "function": {"name": "focus_clip", "parameters": {"type": "object"}}}]
        first = ac.build_request(model="claude-opus-5-5", messages=msgs, tools=tools,
                                 max_tokens=1, response_format=None)
        self.assertEqual(first["messages"][1]["content"], signed)   # verbatim, signature included
        self.assertEqual(first["extra_body"]["thinking"]["block_binding"],
                         {"prefix_mismatch_behavior": "drop_block"})
        self.assertIn(ac._THINKING_BETA, first["extra_headers"]["anthropic-beta"])
        # The forced final answer passes the tools with tool_choice none: same set, unusable.
        final = ac.build_request(model="claude-opus-5-5", messages=msgs, tools=tools,
                                 max_tokens=1, response_format=None, tool_choice="none")
        self.assertEqual(final["tools"], first["tools"])
        self.assertEqual(final["extra_body"]["tool_choice"], {"type": "none"})
        self.assertNotIn("tool_choice", first["extra_body"])
        # A caller that passes no tools in a tool conversation still gets a valid
        # request: minimal definitions for the tools used, unusable.
        bare = ac.build_request(model="claude-opus-5-5", messages=msgs, tools=[],
                                max_tokens=1, response_format=None)
        self.assertEqual([t["name"] for t in bare["tools"]], ["focus_clip"])
        self.assertEqual(bare["extra_body"]["tool_choice"], {"type": "none"})
        # A conversation without tool calls (the video description) gets no tools.
        desc = ac.build_request(model="claude-opus-5-5", messages=[{"role": "user", "content": "q"}],
                                tools=[], max_tokens=1, response_format=None)
        self.assertNotIn("tools", desc)

    def test_cost(self):
        u = ac.openai_usage("claude-opus-5-5", {"input_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000,
                                                "cache_creation_input_tokens": 0, "output_tokens": 100_000})
        self.assertEqual(u["prompt_tokens"], 2_000_000)
        self.assertAlmostEqual(u["cost"], 4.0 + 0.2 + 2.0)


class _Ev:
    def __init__(self, d):
        self.d = d

    def to_dict(self):
        return self.d


class StreamBack(unittest.TestCase):
    def test_chunks_assemble_into_tool_call(self):
        events = [
            {"type": "message_start", "message": {
                "model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_read_input_tokens": 90},
                "input_transformations": [{"type": "thinking_dropped", "reason": "prefix_binding_mismatch",
                                           "path": "messages.3.content.0"}]}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hmm"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "SIG"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Looking."}},
            {"type": "content_block_start", "index": 2,
             "content_block": {"type": "tool_use", "id": "toolu_1", "name": "focus_clip"}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": '{"start_'}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": 'time": 3}'}},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 50}},
            {"type": "message_stop"},
        ]

        async def fake_stream():
            for e in events:
                yield _Ev(e)

        class FakeMessages:
            async def create(self, **kw):
                FakeMessages.kw = kw
                return fake_stream()

        class FakeClient:
            messages = FakeMessages()

            def with_options(self, **_):
                return self

        async def run():
            with mock.patch.object(ac, "_client", return_value=FakeClient()):
                return [c async for c in ac.stream_message(
                    model="claude-opus-5-5", messages=[{"role": "user", "content": "q"}],
                    tools=[{"type": "function", "function": {"name": "focus_clip", "parameters": {"type": "object"}}}],
                    max_tokens=16000, base_url="https://api.anthropic.com", api_key="k", timeout=60)]

        dropped_before = ac.THINKING_DROPPED
        chunks = asyncio.run(run())
        self.assertEqual(ac.THINKING_DROPPED, dropped_before + 1)
        self.assertEqual(FakeMessages.kw["tools"][0]["name"], "focus_clip")
        message, finish, tool_uses, reasoning, usage = assemble_assistant_message(chunks)
        # The reply's own blocks, in order, ready to be replayed next turn.
        self.assertEqual(message["_anthropic_content"], [
            {"type": "thinking", "thinking": "hmm", "signature": "SIG"},
            {"type": "text", "text": "Looking."},
            {"type": "tool_use", "id": "toolu_1", "name": "focus_clip", "input": {"start_time": 3}},
        ])
        from ambient.server.runner import _normalize_for_openai
        self.assertEqual(_normalize_for_openai([message])[0]["_anthropic_content"],
                         message["_anthropic_content"])
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(tool_uses, [{"type": "tool_use", "id": "toolu_1", "name": "focus_clip",
                                      "input": {"start_time": 3}}])
        self.assertEqual(reasoning, "hmm")
        self.assertEqual(usage["prompt_tokens"], 100)
        self.assertEqual(usage["completion_tokens"], 50)
        self.assertIn("cost", usage)


if __name__ == "__main__":
    unittest.main()


class MidStreamErrors(unittest.TestCase):
    """An error after the stream started becomes StreamDropped (the runner re-requests
    the turn); one before it starts is left to the SDK's own retries."""

    def _run(self, events, exc):
        async def fake_stream():
            for e in events:
                yield _Ev(e)
            raise exc

        closed = []

        class FakeMessages:
            async def create(self, **kw):
                return fake_stream()

        class FakeClient:
            messages = FakeMessages()

            def with_options(self, **_):
                return self

            async def close(self):
                closed.append(True)

        async def run():
            with mock.patch.object(ac, "_client", return_value=FakeClient()):
                return [c async for c in ac.stream_message(
                    model="claude-sonnet-5-5", messages=[{"role": "user", "content": "q"}], tools=[],
                    max_tokens=100, base_url="https://api.anthropic.com", api_key="k", timeout=60)]
        return run, closed

    def _overloaded(self):
        import anthropic
        import httpx
        resp = httpx.Response(200, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
        return anthropic.APIStatusError("overloaded", response=resp,
                                        body={"type": "error", "error": {"type": "overloaded_error"}})

    def test_overload_mid_stream_is_a_dropped_stream(self):
        import aiohttp
        run, closed = self._run([{"type": "message_start", "message": {"model": "m", "usage": {}}}],
                                self._overloaded())
        with self.assertRaises(ac.StreamDropped) as cm:
            asyncio.run(run())
        self.assertIsInstance(cm.exception, aiohttp.ClientPayloadError)   # what the runner retries
        self.assertEqual(closed, [True])                                   # client closed anyway

    def test_bad_request_is_not_retried(self):
        import anthropic
        import httpx
        resp = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))
        bad = anthropic.BadRequestError("bad", response=resp,
                                        body={"type": "error", "error": {"type": "invalid_request_error"}})
        run, _ = self._run([{"type": "message_start", "message": {"model": "m", "usage": {}}}], bad)
        with self.assertRaises(anthropic.BadRequestError):
            asyncio.run(run())


class ToolChoiceRouting(unittest.TestCase):
    def test_openai_path_sends_no_tools_when_none(self):
        from ambient.server import llm_client as lc
        sent = {}

        class Resp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            @property
            def content(self):
                async def gen():
                    yield b'data: [DONE]\n'
                return gen()

        class Sess:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def post(self, url, headers=None, json=None):
                sent.update(json)
                return Resp()

        async def go():
            with mock.patch.object(lc.aiohttp, "ClientSession", Sess):
                async for _ in lc.stream_chat_completion(
                        model="m", messages=[{"role": "user", "content": "q"}],
                        tools=[{"type": "function", "function": {"name": "f"}}],
                        base_url="https://openrouter.ai/api/v1", api_key="k", tool_choice="none"):
                    pass
        asyncio.run(go())
        self.assertNotIn("tools", sent)


class LlmCallModel(unittest.TestCase):
    """llm_call on the Claude API uses the model its caller asked for (e.g. the
    video description's DESCRIPTION_MODEL), not always LLM_MODEL."""

    def test_caller_model_is_used(self):
        from ambient import llm
        seen = {}

        async def fake(**kw):
            seen.update(kw)
            return {"choices": [{"message": {"content": "ok"}}], "usage": None}

        with mock.patch.object(ac, "create_message", fake), \
                mock.patch.object(llm.settings, "llm_model", "claude-opus-5-5"):
            from ambient import Frame
            frame = Frame(frame_url="data:image/jpeg;base64,AA==", frame_file_path="",
                          timestamp=1.0, video_id="v", id="f1")
            asyncio.run(llm.llm_call(prompt="p", query="q", model="claude-haiku-5-5",
                                     base_url="https://api.anthropic.com", api_key="k",
                                     video_frames=[frame]))
        self.assertEqual(seen["model"], "claude-haiku-5-5")
