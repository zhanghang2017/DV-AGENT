"""Regression tests for Phase 6 (P2-01): browser_evaluate arg normalization & image_crop 1px boundary tolerance."""

from __future__ import annotations

import base64
import io
import json
import unittest
from types import SimpleNamespace

from PIL import Image

from dv_agent.errors import AppError
from dv_agent.media import RunMediaBuffer
from dv_agent.runtime import AgentExecutor
from test_uncertain_actions import _make_runtime


def _sample_png_b64(width: int = 100, height: int = 80) -> str:
    img = Image.new("RGB", (width, height), color=(40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class ParamNormalizationAndCropTests(unittest.IsolatedAsyncioTestCase):
    async def test_browser_evaluate_unwraps_single_arguments_wrapper_and_rejects_conflict(self) -> None:
        runtime, session, _run, chat = _make_runtime()
        seen_args: list[dict] = []

        async def evaluate(args):
            seen_args.append(dict(args))
            return {"ok": True}

        session.context.tools.register(
            {
                "type": "function",
                "function": {
                    "name": "browser_evaluate",
                    "parameters": {
                        "type": "object",
                        "properties": {"function": {"type": "string"}, "tabId": {"type": "string"}},
                    },
                },
            },
            evaluate,
            classification="readonly",
        )

        round_no = 0

        async def complete(*_args):
            nonlocal round_no
            round_no += 1
            if round_no == 1:
                # Valid single outer `arguments` wrapper
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "norm-1",
                            "type": "function",
                            "function": {
                                "name": "browser_evaluate",
                                "arguments": json.dumps({"arguments": {"function": "() => 42"}}),
                            },
                        }
                    ],
                    "reasoning": "",
                }
            if round_no == 2:
                # Conflicting outer `arguments` + sibling `function` -> must reject!
                return {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "norm-2",
                            "type": "function",
                            "function": {
                                "name": "browser_evaluate",
                                "arguments": json.dumps({"arguments": {"function": "() => 1"}, "function": "() => 2"}),
                            },
                        }
                    ],
                    "reasoning": "",
                }
            return {"content": "done", "tool_calls": [], "reasoning": ""}

        runtime.model = SimpleNamespace(complete=complete)
        await AgentExecutor().execute(session.context)

        self.assertEqual(seen_args, [{"function": "() => 42"}])
        t1 = next(t for t in chat["traces"] if t.get("id") == "norm-1")
        self.assertTrue(t1.get("argsNormalized"))
        t2 = next(t for t in chat["traces"] if t.get("id") == "norm-2")
        self.assertEqual(t2.get("status"), "失败")

    def test_image_crop_allows_1px_boundary_clamp_with_adjusted_flag_and_rejects_large_overflow(self) -> None:
        media = RunMediaBuffer()
        media.image_store["img-1"] = {
            "id": "img-1",
            "b64": _sample_png_b64(100, 80),
            "mimeType": "image/png",
            "version": "img-1:r0",
            "width": 100,
            "height": 80,
            "purpose": "reference",
        }
        # 0.8px overflow on right/bottom -> clamped cleanly with adjusted=True
        res = media.crop_image("img-1", x=50, y=40, width=50.8, height=40.6, coordinate_space="pixel")
        self.assertTrue(res.get("adjusted"))
        self.assertEqual(res["actualRegion"], {"x": 50, "y": 40, "width": 50, "height": 40})
        self.assertEqual(res["width"], 50)
        self.assertEqual(res["height"], 40)

        # Exact in-bounds crop -> no adjusted flag
        res_exact = media.crop_image("img-1", x=10, y=10, width=20, height=20, coordinate_space="pixel")
        self.assertNotIn("adjusted", res_exact)

        # Clearly out of bounds (> 1px) -> still rejected
        with self.assertRaises(AppError) as err_ctx:
            media.crop_image("img-1", x=50, y=40, width=60, height=40, coordinate_space="pixel")
        self.assertEqual(err_ctx.exception.code, "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
