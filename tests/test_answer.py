import json
import unittest
from unittest.mock import patch

import httpx

from backend.answer import InferenceError, completion, final_answer, prepare_prompt


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_budget_uses_rendered_prompt_and_preserves_small_evidence(self):
        async def count(http, question, evidence):
            return [1] * (2 + sum(len(item["source"]) for item in evidence))

        large = dict(path="a.py", start_line=1, end_line=1, source="long source")
        small = dict(path="b.py", start_line=1, end_line=1, source="x")
        with patch("backend.answer.tokenize", side_effect=count):
            tokens, allowed = await prepare_prompt(None, "question", [large, small], 3)
            self.assertEqual(tokens, [1, 1, 1])
            self.assertEqual(allowed, {"E1": small})
            with self.assertRaisesRegex(ValueError, "budget"):
                await prepare_prompt(None, "question", [small], 1)

    def test_final_citations_are_limited_to_supplied_evidence(self):
        allowed = {"E1": {"id": "a", "version": "v", "source": "private source"}}
        self.assertEqual(final_answer("Claim [E1] [E9]", allowed), ("", []))
        self.assertEqual(final_answer("INSUFFICIENT", allowed), ("", []))
        self.assertEqual(final_answer("Claim [E1] [E1]", allowed)[1],
                         [{"label": "E1", "id": "a", "version": "v"}])

    async def test_completion_requires_final_frame_and_matching_budget(self):
        def make_transport(frames):
            def handle(request):
                payload = json.loads(request.content)
                self.assertEqual(payload["prompt"], [1, 2])
                self.assertEqual(payload["n_predict"], 5)
                body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
                return httpx.Response(200, text=body)

            return httpx.MockTransport(handle)

        fragment = {"content": "Claim [E1]"}
        for final in ([], [{"stop": True, "tokens_evaluated": 3, "tokens_predicted": 2}]):
            async with httpx.AsyncClient(base_url="http://127.0.0.1",
                                         transport=make_transport([fragment, *final])) as client:
                with self.assertRaises(InferenceError):
                    await completion(client, [1, 2], 5, None)
        stop = {"stop": True, "tokens_evaluated": 2, "tokens_predicted": 2}
        async with httpx.AsyncClient(base_url="http://127.0.0.1",
                                     transport=make_transport([fragment, stop])) as client:
            deltas = []

            async def capture(text):
                deltas.append(text)

            answer, count, first = await completion(client, [1, 2], 5, capture)
            self.assertEqual((answer, count), ("Claim [E1]", 2))
            self.assertEqual(deltas, [answer])
            self.assertIsNotNone(first)

    async def test_cancelling_stream_closes_upstream_response(self):
        import asyncio

        closed = asyncio.Event()
        entered = asyncio.Event()

        class ResponseStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                entered.set()
                await asyncio.Event().wait()
                yield b""

            async def aclose(self):
                closed.set()

        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=ResponseStream()))
        async with httpx.AsyncClient(base_url="http://127.0.0.1", transport=transport) as client:
            task = asyncio.create_task(completion(client, [1], 5, None))
            await asyncio.wait_for(entered.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertTrue(closed.is_set())

    async def test_model_timeout_is_reported_to_caller(self):
        from backend.answer import ask

        config = {
            "inference": dict(base_url="http://127.0.0.1:8080", parallel=1,
                              request_timeout_seconds=1, context_tokens=100,
                              max_input_tokens=80, max_output_tokens=20),
            "retrieval": {"strategy": "bm25"},
            "project": {"data_dir": "."},
        }
        with (patch("backend.answer.collect_evidence", return_value=("v", {"a": "retrieval"})),
              patch("backend.answer.read_evidence", return_value={"id": "a"})):
            with patch("backend.answer.prepare_prompt", side_effect=httpx.ReadTimeout("slow")):
                with self.assertRaisesRegex(InferenceError, "timed out"):
                    await ask("test.sqlite", "question", config)
