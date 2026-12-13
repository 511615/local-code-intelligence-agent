import json
import unittest
from unittest.mock import patch

import httpx

from backend.answer import (
    InferenceError, ask, completion, final_answer, names_another_symbol, prepare_prompt,
)


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_vllm_requires_stop_and_matching_token_usage(self):
        for reason, size in (("stop", 2), ("length", 2), ("stop", 3)):
            def handle(request):
                self.assertEqual(request.url.path, "/v1/completions")
                self.assertEqual(json.loads(request.content)["prompt"], [1, 2])
                frames = [{"choices": [{"text": "8 [E1]", "finish_reason": reason}]},
                          {"choices": [], "usage": {"prompt_tokens": size, "completion_tokens": 4}}]
                body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
                return httpx.Response(200, text=body + "data: [DONE]\n\n")

            async with httpx.AsyncClient(base_url="http://127.0.0.1",
                                         transport=httpx.MockTransport(handle)) as client:
                result = completion(client, [1, 2], 5, None, engine="vllm")
                if reason == "stop" and size == 2:
                    self.assertEqual((await result)[:2], ("8 [E1]", 4))
                else:
                    with self.assertRaises(InferenceError):
                        await result

    async def test_budget_uses_rendered_prompt_and_preserves_small_evidence(self):
        async def count(http, question, evidence):
            return [1] * (2 + sum(len(item["source"]) for item in evidence))

        large = dict(path="a.py", start_line=1, end_line=1, source="long source")
        small = dict(path="b.py", start_line=1, end_line=1, source="x")
        with patch("backend.answer.tokenize", side_effect=count):
            tokens, allowed, _ = await prepare_prompt(None, "question", [large, small], 3)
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

    async def test_history_context_is_dropped_when_increment_exceeds_budget(self):
        calls = []

        async def count(http, question, evidence, history=None):
            calls.append(history)
            return [1] * (2 + sum(len(item["source"]) for item in evidence) + (5 if history else 0))

        candidate = dict(path="a.py", start_line=1, end_line=1, source="x")
        with patch("backend.answer.tokenize", side_effect=count):
            tokens, allowed, status = await prepare_prompt(
                None, "question", [candidate], 10,
                history={"question": "old", "status": "answered", "references": []},
                history_budget=2,
            )
        self.assertEqual(tokens, [1, 1, 1])
        self.assertEqual(allowed, {"E1": candidate})
        self.assertEqual(status, "omitted")
        self.assertIn(None, calls)

    async def test_followup_merges_rankings_without_displacing_first_result(self):
        import tomllib
        from pathlib import Path

        with Path("configs/mvp.example.toml").open("rb") as stream:
            config = tomllib.load(stream)
        config["retrieval"]["top_k"] = 4
        history = {"question": "old", "references": [{"path": "a.py", "name": "Class.run"}]}
        ordinary = dict.fromkeys(("A", "B", "C", "D"), "retrieval")
        supplemental = dict.fromkeys(("B", "E", "C", "F"), "retrieval")
        trace = {}
        with (patch("backend.answer.collect_evidence", side_effect=[("v", ordinary), ("v", supplemental)]) as search,
              patch("backend.answer.read_evidence", side_effect=lambda _, evidence_id: {"id": evidence_id}),
              patch("backend.answer.answer_candidates", return_value={"prompt_evidence_ids": []}) as answer):
            await ask("db", "follow up", config, "v", trace=trace, history=history)
        self.assertEqual(search.call_args.args[1], "follow up a.Class.run")
        self.assertEqual(search.call_args.args[4], "v")
        self.assertEqual([row["id"] for row in answer.call_args.args[1]], ["A", "B", "E", "C"])
        self.assertEqual(trace["candidates"][2], {"id": "E", "source": "history_retrieval"})

    def test_explicit_topic_switch_requires_a_verified_new_symbol(self):
        previous = [{"path": "schema.py", "name": "Schema.loads"}]
        candidates = [*previous, {"path": "validate.py", "name": "Regexp"}]
        self.assertTrue(names_another_symbol("What does marshmallow.validate.Regexp do?", candidates, previous))
        self.assertFalse(names_another_symbol("What does it do?", candidates, previous))
        self.assertFalse(names_another_symbol("What does fields.Unknown do?", candidates, previous))
        self.assertFalse(names_another_symbol("Compare schema.Schema.loads and validate.Regexp.", candidates, previous))

    async def test_history_trim_preserves_order_and_total_budget(self):
        rows = [dict(id=name, path=f"{name}.py", start_line=1, end_line=1, source="x") for name in "abc"]

        async def count(http, question, evidence, history=None):
            cost = 0 if history is None else 2 + len(history["references"])
            return [1] * (2 + len(evidence) + cost)

        with patch("backend.answer.tokenize", side_effect=count):
            base, original, _ = await prepare_prompt(None, "question", rows, 8)
            tokens, allowed, status = await prepare_prompt(
                None, "question", rows, 8, history={"question": "old", "references": [1, 2, 3]},
                history_budget=3,
            )
        self.assertEqual(status, "trimmed")
        self.assertEqual(list(allowed.items()), list(original.items()))
        self.assertEqual(len(tokens) - len(base), 3)
        self.assertLessEqual(len(tokens), 8)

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
