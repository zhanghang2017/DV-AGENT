import base64
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw

from dv_agent.errors import AppError
from dv_agent.media import RunMediaBuffer
from dv_agent.parallel import run_parallel_tasks
from dv_agent.plan_control_tools import _normalize_todos_payload
from dv_agent.tool_registry import ToolRegistry
from dv_agent.visual_compare import compare_pngs
from dv_agent.workspace_tools import register_workspace_tools


def _png_b64(width: int = 200, height: int = 120, color=(20, 40, 80), rect=None) -> str:
    img = Image.new("RGB", (width, height), color)
    if rect is not None:
        ImageDraw.Draw(img).rectangle(rect, fill=(255, 190, 40))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class TestKernelCapabilities(unittest.IsolatedAsyncioTestCase):
    def test_image_crop_records_provenance_and_supports_normalized_coords(self):
        buf = RunMediaBuffer()
        src_b64 = _png_b64(200, 100, rect=(100, 50, 180, 90))
        buf.image_store["ref_main"] = {"b64": src_b64, "version": "ref_main:r1", "tool": "readImage"}

        res = buf.crop_image("ref_main", x=0.5, y=0.5, width=0.5, height=0.5, normalized=True, label="bottom-right", round_idx=2)
        crop_id = res["cropId"]
        self.assertEqual(res["width"], 100)
        self.assertEqual(res["height"], 50)
        self.assertEqual(res["provenance"]["sourceId"], "ref_main")
        self.assertEqual(res["provenance"]["sourceVersion"], "ref_main:r1")
        self.assertEqual(res["provenance"]["cropBox"]["x"], 100)
        self.assertEqual(res["provenance"]["cropBox"]["y"], 50)
        self.assertIn(crop_id, buf.image_store)

        # Out-of-bounds crop must raise INVALID_ARGUMENT rather than silently clamping to 1x1
        with self.assertRaises(AppError):
            buf.crop_image("ref_main", x=250, y=10, width=50, height=50)
        with self.assertRaises(AppError):
            buf.crop_image("ref_main", x=0.8, y=0.0, width=0.5, height=0.5, normalized=True)

        # Parent -> child snapshot export/import stays isolated
        snap = buf.export_image_refs([crop_id])
        child_buf = RunMediaBuffer()
        imported = child_buf.import_image_refs(snap)
        self.assertEqual(imported, [crop_id])
        self.assertIn(crop_id, child_buf.direct_images)
        child_buf.clear()
        self.assertIn(crop_id, buf.image_store)

    async def test_skill_image_read_loads_inside_skill_and_blocks_traversal(self):
        with TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "demo-skill"
            assets_dir = skill_dir / "assets"
            assets_dir.mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text("# Demo Skill\n", encoding="utf-8")
            (assets_dir / "sample.png").write_bytes(base64.b64decode(_png_b64(64, 48)))
            outside = Path(tmp) / "secret.png"
            outside.write_bytes(base64.b64decode(_png_b64(16, 16)))

            cfg = SimpleNamespace(settings={"skills": [{"id": "demo", "name": "demo", "enabled": True, "directory": str(skill_dir)}]})
            reg = ToolRegistry()
            sess = SimpleNamespace(context=None, media=RunMediaBuffer())
            run = {"runId": "r_img", "metrics": {"toolCalls": 1}}
            register_workspace_tools(reg, sess, run, AsyncMock(), cfg)

            read_img = reg.entries["skill_image_read"][1]
            ok = await read_img({"id": "demo", "file": "assets/sample.png"})
            self.assertEqual(ok["imageId"], "skill_img:demo:assets/sample.png")
            self.assertEqual(ok["content"][0]["mimeType"], "image/png")

            with self.assertRaises(AppError):
                await read_img({"id": "demo", "file": "../secret.png"})

    def test_structured_todos_enforce_dependencies_cycles_and_visual_evidence(self):
        traces = [{"id": "call_ok", "invocationStatus": "succeeded"}]
        run = {"runId": "r_todo", "todos": []}

        # Valid DAG creation
        todos = _normalize_todos_payload(
            [
                {"id": "s1", "title": "Build skeleton", "status": "in_progress", "inputRefs": ["ref_1"]},
                {"id": "s2", "title": "Verify region", "status": "pending", "dependsOn": ["s1"], "verification": "visual"},
            ],
            run,
            traces,
        )
        self.assertEqual(todos[1]["dependsOn"], ["s1"])
        self.assertEqual(todos[1]["verification"], "visual")
        run["todos"] = todos

        # Cannot mark s2 done before s1 is done
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "s2", "status": "done", "result": "ok", "resultRef": "cmp_1"}],
                run,
                traces,
            )

        # Mark s1 done, then s2 without visual evidence must fail
        run["todos"] = _normalize_todos_payload(
            [{"id": "s1", "status": "done", "result": "skeleton ready", "references": ["call_ok"]}],
            run,
            traces,
        )
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "s2", "status": "done", "result": "looks good"}],
                run,
                traces,
            )

        # With resultRef, visual step MUST match a real passed verification record (invented ID rejected)
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "s2", "status": "done", "result": "invented", "resultRef": "invented-id"}],
                run,
                traces,
            )

        run["zoneVerifications"] = {
            "zoneA": {"passed": True, "summary": "ok", "references": ["call_ok"], "zoneId": "zoneA", "compareTraceId": "cmp_1"}
        }
        done_todos = _normalize_todos_payload(
            [{"id": "s2", "status": "done", "result": "visual verified", "resultRef": "cmp_1"}],
            run,
            traces,
        )
        self.assertEqual(done_todos[1]["status"], "done")
        self.assertEqual(done_todos[1]["resultRef"], "cmp_1")

        # Cycle detection
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [
                    {"id": "a", "title": "A", "status": "pending", "dependsOn": ["b"]},
                    {"id": "b", "title": "B", "status": "pending", "dependsOn": ["a"]},
                ],
                {"runId": "r_cyc", "todos": []},
                traces,
            )

    def test_compare_pngs_outputs_geometry_and_color_diff(self):
        ref = base64.b64decode(_png_b64(200, 100, color=(15, 25, 45), rect=(20, 20, 120, 80)))
        cur = base64.b64decode(_png_b64(200, 100, color=(180, 190, 210), rect=(20, 20, 120, 80)))
        diff = compare_pngs(ref, cur)
        self.assertIn("geometryDiff", diff)
        self.assertIn("colorDiff", diff)
        self.assertTrue(diff["colorDiff"]["dominantColorMismatch"])
        self.assertGreater(diff["colorDiff"]["brightnessDelta"], 25.0)

    async def test_parallel_tasks_passes_skill_image_refs_and_enforces_result_schema(self):
        with TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "sk"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text("# Authorized Skill\nUse Bar.", encoding="utf-8")

            parent_media = RunMediaBuffer()
            parent_media.image_store["crop_1"] = {"b64": _png_b64(80, 60), "version": "crop_1:r1", "tool": "image_crop"}

            seen_prompts = []
            seen_media_keys = []

            class _FakeExecutor:
                async def execute(self, ctx):
                    seen_prompts.append(ctx.user_text)
                    seen_media_keys.append(list(ctx.runtime.media.direct_images.keys()))
                    ctx.run["executionOutcome"] = "completed"
                    if "bad-json" in ctx.user_text:
                        ctx.chat["messages"].append({"role": "assistant", "content": "not json at all"})
                    else:
                        ctx.chat["messages"].append({
                            "role": "assistant",
                            "content": '```json\n{"componentType": "DsfDataViewBar", "confidence": 0.96}\n```',
                        })

            class _FakeContext:
                def __init__(self, run, chat, model, key, tools, runtime, skill=None, user_text=""):
                    self.run = run
                    self.chat = chat
                    self.model = model
                    self.key = key
                    self.tools = tools
                    self.runtime = runtime
                    self.skill = skill
                    self.user_text = user_text

            parent_rt = SimpleNamespace(
                config=SimpleNamespace(settings={"skills": [{"id": "sk1", "name": "sk1", "enabled": True, "directory": str(skill_dir)}]}),
                model=None,
                checkpoint=AsyncMock(),
                media=parent_media,
                image_store=parent_media.image_store,
            )
            parent_ctx = SimpleNamespace(
                run={"runId": "r_parent", "tabId": "t1"},
                chat={"id": "c_parent", "messages": [], "traces": [], "context": {"limit": 128000}},
                model={"id": "m1", "model": "gpt-4o"},
                key="k",
                tools=ToolRegistry(),
                runtime=parent_rt,
            )
            schema = {
                "type": "object",
                "required": ["componentType", "confidence"],
                "properties": {
                    "componentType": {"type": "string"},
                    "confidence": {"type": "number"},
                },
                "additionalProperties": False,
            }
            out = await run_parallel_tasks(
                parent_ctx,
                {
                    "tasks": [
                        {
                            "id": "ok-task",
                            "prompt": "analyze region 1",
                            "skillRefs": ["sk1"],
                            "imageRefs": ["crop_1"],
                            "resultSchema": schema,
                        },
                        {
                            "id": "bad-task",
                            "prompt": "bad-json region 2",
                            "resultSchema": schema,
                        },
                    ]
                },
                executor_cls=_FakeExecutor,
                registry_cls=ToolRegistry,
                context_cls=_FakeContext,
            )
            by_id = {r["id"]: r for r in out["results"]}
            self.assertTrue(by_id["ok-task"]["ok"])
            self.assertEqual(by_id["ok-task"]["structured"]["componentType"], "DsfDataViewBar")
            self.assertFalse(by_id["bad-task"]["ok"])
            self.assertIn("STRUCTURED_OUTPUT_INVALID", by_id["bad-task"]["error"])
            self.assertTrue(any("Authorized Skill" in p for p in seen_prompts))
            self.assertIn(["crop_1"], seen_media_keys)

    async def test_p1_reference_classification_viewport_rejection_and_worker_skill_isolation(self):
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.uncertain_action_tools import register_uncertain_action_tools

        # 1. P1-1: Direct uploaded design image works even after skill_image_read; sample is never chosen as default
        media = RunMediaBuffer()
        design_b64 = _png_b64(160, 100, color=(10, 20, 40))
        sample_b64 = _png_b64(160, 100, color=(200, 10, 10))
        media.ingest_direct_attachments([
            {"meta": {"id": "att_design_1", "name": "design.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": design_b64}]}
        ])
        media.ingest_tool_result(
            "skill_image_read",
            "c_sample",
            {"meta": {"id": "skill_img:sk:bar.png", "name": "bar.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": sample_b64}]},
            round_idx=1,
        )

        shot_calls = []

        async def host(method, params):
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                shot_calls.append(params)
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "url": "http://localhost/preview",
                        "pageKey": "pk1",
                        "revision": 1,
                        "fullPage": False,
                        "captureScope": "viewport",
                        "content": [{"type": "image", "mimeType": "image/png", "data": design_b64}],
                    },
                }
            return {}

        run = {"runId": "r_p1", "tabId": "t1", "graphNode": "craft_node"}
        chat = {"id": "c_p1", "messages": [], "traces": [{"id": "cmp_vp", "runId": "r_p1", "name": "browser_visual_compare", "invocationStatus": "succeeded"}]}
        sess = SimpleNamespace(
            running=run,
            context=SimpleNamespace(chat=chat),
            media=media,
            image_store=media.image_store,
            visual_compares={},
            active_tool_call_id="cmp_vp",
            checkpoint=AsyncMock(),
        )
        reg = ToolRegistry()
        register_browser_tools(reg, sess, run, host, [])
        register_uncertain_action_tools(reg, sess, run, ask_user_handler=AsyncMock())
        compare_fn = reg.entries["browser_visual_compare"][1]
        verify_fn = reg.entries["verification_submit"][1]

        sample = await compare_fn({"referenceId": "skill_img:sk:bar.png"})
        self.assertEqual(sample["status"], "compared")
        self.assertNotIn("visualTargets", run)
        run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["page"]}

        # Default selection picks uploaded design image, NOT skill_sample, and requests fullPage=True
        res = await compare_fn({"zoneId": "__full_page__", "targetId": "page"})
        self.assertEqual(res["referenceId"], "att_design_1")
        self.assertTrue(shot_calls[-1]["args"].get("fullPage"))
        # P1-2: Host returned captureScope="viewport" -> full-page verification_submit must reject!
        self.assertEqual(res["captureScope"], "viewport")
        with self.assertRaises(AppError):
            await verify_fn({
                "passed": True,
                "summary": "try viewport as full page",
                "references": ["cmp_vp"],
                "zoneId": "__full_page__",
                "compareTraceId": "cmp_vp",
            })

        # 2. P1-5: Worker skill whitelist enforced even when parent config has multiple enabled skills
        with TemporaryDirectory() as tmp:
            sk_a = Path(tmp) / "a"
            sk_b = Path(tmp) / "b"
            sk_a.mkdir()
            sk_b.mkdir()
            (sk_a / "SKILL.md").write_text("# Skill A", encoding="utf-8")
            (sk_b / "SKILL.md").write_text("# Skill B", encoding="utf-8")
            cfg = SimpleNamespace(settings={"skills": [
                {"id": "skill-a", "name": "skill-a", "enabled": True, "directory": str(sk_a)},
                {"id": "skill-b", "name": "skill-b", "enabled": True, "directory": str(sk_b)},
            ]})
            w_reg = ToolRegistry()
            w_sess = SimpleNamespace(context=None, media=RunMediaBuffer(), allowed_skills={"skill-a"})
            register_workspace_tools(w_reg, w_sess, {"runId": "w1", "metrics": {}}, AsyncMock(), cfg)
            skill_read_fn = w_reg.entries["skill_read"][1]
            self.assertIn("Skill A", await skill_read_fn({"id": "skill-a"}))
            with self.assertRaises(AppError):
                await skill_read_fn({"id": "skill-b"})

        # 3. P2: JSON Schema numeric/array bounds are enforced
        from dv_agent.parallel import _validate_json_schema
        self.assertIsNotNone(_validate_json_schema(1.5, {"type": "number", "maximum": 1.0}))
        self.assertIsNotNone(_validate_json_schema([], {"type": "array", "minItems": 1}))
        self.assertIsNotNone(_validate_json_schema(["a", "a"], {"type": "array", "uniqueItems": True}))
        self.assertIsNone(_validate_json_schema([0.9], {"type": "array", "minItems": 1, "items": {"type": "number", "minimum": 0, "maximum": 1}}))

    async def test_p0_purpose_inheritance_mime_live_tab_state_and_todo_guards(self):
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.plan_control_tools import _normalize_todos_payload
        from dv_agent.uncertain_action_tools import register_uncertain_action_tools
        from dv_agent.visual_verification import reopen_stale_visual_todos

        # 1. Cropping a skill_sample MUST preserve purpose='sample' and cannot be used as visual reference
        media = RunMediaBuffer()
        buf_jpg = io.BytesIO()
        Image.new("RGB", (120, 80), (40, 60, 120)).save(buf_jpg, format="JPEG")
        jpg_b64 = base64.b64encode(buf_jpg.getvalue()).decode("ascii")
        sample_b64 = _png_b64(120, 80, color=(200, 30, 30))

        media.ingest_direct_attachments([
            {"meta": {"id": "att_jpg", "name": "design.jpg"}, "content": [{"type": "image", "mimeType": "image/jpeg", "data": jpg_b64}]}
        ])
        media.bind_image_purpose("att_jpg", "reference")
        media.ingest_tool_result(
            "skill_image_read",
            "c_sm",
            {"meta": {"id": "skill_img:sk:sample.png", "name": "sample.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": sample_b64}]},
            round_idx=1,
        )
        sample_crop = media.crop_image("skill_img:sk:sample.png", x=0, y=0, width=60, height=40)
        self.assertEqual(sample_crop["purpose"], "sample")
        self.assertEqual(sample_crop["imageKind"], "skill_sample")

        # Multi-level crop preserves rootSourceId and cropChain
        ref_crop1 = media.crop_image("att_jpg", x=0, y=0, width=100, height=60)
        ref_crop2 = media.crop_image(ref_crop1["cropId"], x=10, y=10, width=40, height=30)
        self.assertEqual(ref_crop2["purpose"], "reference")
        self.assertEqual(ref_crop2["provenance"]["rootSourceId"], "att_jpg")
        self.assertEqual(len(ref_crop2["provenance"]["cropChain"]), 2)

        # Export/import preserves original JPEG mimeType and purpose
        snap = media.export_image_refs(["att_jpg"])
        self.assertEqual(snap["att_jpg"]["mimeType"], "image/jpeg")
        self.assertEqual(snap["att_jpg"]["purpose"], "reference")
        child_media = RunMediaBuffer()
        child_media.import_image_refs(snap)
        self.assertTrue(child_media.direct_images["att_jpg"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        # 2. Live tab.state check during verification_submit + Zone A/B isolation + verification anti-tamper
        live_rev = 1

        async def host(method, params):
            if method == "tab.state":
                return {
                    "tabId": params.get("tabId") or "t1",
                    "exists": True,
                    "closed": False,
                    "accessible": True,
                    "url": "http://localhost/designer",
                    "pageKey": "http://localhost/designer",
                    "revision": live_rev,
                }
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                sel = (params.get("args") or {}).get("selector")
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "url": "http://localhost/designer",
                        "pageKey": "http://localhost/designer",
                        "revision": live_rev,
                        "fullPage": bool((params.get("args") or {}).get("fullPage")),
                        "captureScope": f"selector:{sel}" if sel else "full_page",
                        "content": [{"type": "image", "mimeType": "image/png", "data": sample_b64}],
                    },
                }
            return {}

        run = {"runId": "r_p0", "tabId": "t1", "graphNode": "craft_node"}
        chat = {
            "id": "c_p0",
            "messages": [],
            "traces": [
                {"id": "cmp_zone_a", "runId": "r_p0", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
            ],
        }
        sess = SimpleNamespace(
            running=run,
            context=SimpleNamespace(chat=chat),
            media=media,
            image_store=media.image_store,
            visual_compares={},
            active_tool_call_id="cmp_zone_a",
            host=host,
            checkpoint=AsyncMock(),
        )
        reg = ToolRegistry()
        register_browser_tools(reg, sess, run, host, [])
        register_uncertain_action_tools(reg, sess, run, ask_user_handler=AsyncMock())
        compare_fn = reg.entries["browser_visual_compare"][1]
        verify_fn = reg.entries["verification_submit"][1]

        sample = await compare_fn({"referenceId": sample_crop["cropId"]})
        self.assertEqual(sample["status"], "compared")
        run["todos"] = [{"id": "step-a", "title": "Zone A", "verification": "visual", "zoneId": "zone-a"}]

        # Compare zone-a bound to step-a
        cmp_a = await compare_fn({
            "referenceId": ref_crop1["cropId"],
            "zoneId": "zone-a",
            "targetKind": "region",
            "stepId": "step-a",
            "selector": "#zone-a",
        })
        self.assertEqual(cmp_a["runId"], "r_p0")
        self.assertEqual(cmp_a["targetKind"], "region")

        # Submit verification for zone-a succeeds when live tab revision matches
        await verify_fn({
            "passed": True,
            "summary": "zone-a verified",
            "references": ["cmp_zone_a"],
            "zoneId": "zone-a",
            "stepId": "step-a",
            "compareTraceId": "cmp_zone_a",
        })

        # Zone A evidence CANNOT complete Zone B todo (stepId & zoneId mismatch)
        run["todos"] = [
            {"id": "step-a", "title": "Zone A", "status": "pending", "result": "", "references": [], "zoneId": "zone-a", "verification": "visual"},
            {"id": "step-b", "title": "Zone B", "status": "pending", "result": "", "references": [], "zoneId": "zone-b", "verification": "visual"},
        ]
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "step-b", "title": "Zone B", "status": "done", "result": "fake", "references": ["cmp_zone_a"], "resultRef": "cmp_zone_a", "zoneId": "zone-b", "verification": "visual"}],
                run,
                chat["traces"],
                visual_compares=sess.visual_compares,
                image_store=media.image_store,
            )

        # Downgrading/removing verification='visual' must be rejected
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "step-a", "title": "Zone A", "status": "pending", "result": "", "references": [], "verification": "none"}],
                run,
                chat["traces"],
                visual_compares=sess.visual_compares,
                image_store=media.image_store,
            )

        # Valid completion of step-a succeeds
        run["todos"] = _normalize_todos_payload(
            [
                {"id": "step-a", "title": "Zone A", "status": "done", "result": "ok", "references": ["cmp_zone_a"], "resultRef": "cmp_zone_a", "zoneId": "zone-a", "verification": "visual"},
                {"id": "step-b", "title": "Zone B", "status": "pending", "result": "", "references": [], "zoneId": "zone-b", "verification": "visual"},
            ],
            run,
            chat["traces"],
            visual_compares=sess.visual_compares,
            image_store=media.image_store,
        )
        self.assertEqual(run["todos"][0]["status"], "done")

        # Simulate live page reload (revision 1 -> 2): verification_submit rejects AND marks step-a verificationStatus='stale' while keeping status='done' & result!
        live_rev = 2
        with self.assertRaises(AppError):
            await verify_fn({
                "passed": True,
                "summary": "stale after reload",
                "references": ["cmp_zone_a"],
                "zoneId": "zone-a",
                "stepId": "step-a",
                "compareTraceId": "cmp_zone_a",
            })
        self.assertEqual(run["todos"][0]["status"], "done")
        self.assertEqual(run["todos"][0]["verificationStatus"], "stale")
        self.assertEqual(run["todos"][0]["result"], "ok")  # Historical result preserved

    async def test_round3_visual_targets_host_unverified_and_decoupled_todo_lifecycle(self):
        from dv_agent.browser_state import browser_url_key
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.plan_control_tools import _normalize_todos_payload
        from dv_agent.uncertain_action_tools import register_uncertain_action_tools
        from dv_agent.visual_verification import mark_visual_evidence_stale, reopen_stale_visual_todos

        media = RunMediaBuffer()
        full_b64 = _png_b64(200, 120, color=(20, 40, 80))
        media.ingest_direct_attachments([
            {"meta": {"id": "design_full", "name": "full.png"}, "content": [{"type": "image", "mimeType": "image/png", "data": full_b64}]}
        ])
        crop_a = media.crop_image("design_full", x=0, y=0, width=100, height=60)
        crop_b = media.crop_image("design_full", x=100, y=0, width=100, height=60)

        page_url = "http://localhost:8080/designer?id=1"
        sha_key = browser_url_key(page_url)
        host_down = False

        async def host(method, params):
            if method == "tab.state":
                if host_down:
                    raise RuntimeError("IPC disconnected")
                return {
                    "tabId": "t1",
                    "profileId": "p1",
                    "exists": True,
                    "closed": False,
                    "accessible": True,
                    "url": page_url,
                    "pageKey": sha_key,
                    "pageRevision": 5,
                    "revision": 5,
                }
            if method == "browser.run" and params.get("name") == "browser_take_screenshot":
                sel = (params.get("args") or {}).get("selector")
                return {
                    "tabId": "t1",
                    "result": {
                        "tabId": "t1",
                        "url": page_url,
                        "pageKey": sha_key,
                        "pageRevision": 5,
                        "revision": 5,
                        "fullPage": bool((params.get("args") or {}).get("fullPage")),
                        "captureScope": f"selector:{sel}" if sel else "full_page",
                        "content": [{"type": "image", "mimeType": "image/png", "data": full_b64}],
                    },
                }
            return {}

        run = {"runId": "r_r3", "profileId": "p1", "tabId": "t1", "graphNode": "craft_node"}
        chat = {
            "id": "c_r3",
            "messages": [],
            "traces": [
                {"id": "cmp_canvas", "runId": "r_r3", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                {"id": "cmp_za", "runId": "r_r3", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
                {"id": "cmp_zb", "runId": "r_r3", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
            ],
        }
        sess = SimpleNamespace(
            running=run,
            context=SimpleNamespace(chat=chat),
            media=media,
            image_store=media.image_store,
            visual_compares={},
            active_tool_call_id="cmp_canvas",
            host=host,
            checkpoint=AsyncMock(),
        )
        reg = ToolRegistry()
        register_browser_tools(reg, sess, run, host, [])
        register_uncertain_action_tools(reg, sess, run, ask_user_handler=AsyncMock())
        compare_fn = reg.entries["browser_visual_compare"][1]
        verify_fn = reg.entries["verification_submit"][1]

        run["verificationPolicy"] = {"mode": "visual", "requiredTargetIds": ["tgt-canvas", "tgt-a", "tgt-b"]}
        run["todos"] = [
            {"id": "step-a", "title": "A", "status": "in_progress", "verification": "visual", "targetId": "tgt-a", "zoneId": "zone-a"},
            {"id": "step-b", "title": "B", "status": "in_progress", "verification": "visual", "targetId": "tgt-b", "zoneId": "zone-b"},
        ]
        # 1. Bind canvas target, then child region targets A & B
        await compare_fn({
            "referenceId": "design_full",
            "targetId": "tgt-canvas",
            "targetKind": "canvas",
            "selector": ".dv-canvas",
        })
        # Attempting to tamper selector on bound targetId must be rejected
        with self.assertRaises(AppError):
            await compare_fn({
                "referenceId": "design_full",
                "targetId": "tgt-canvas",
                "targetKind": "canvas",
                "selector": ".tiny-widget",
            })

        sess.active_tool_call_id = "cmp_za"
        await compare_fn({
            "referenceId": crop_a["cropId"],
            "zoneId": "zone-a",
            "targetId": "tgt-a",
            "parentTargetId": "tgt-canvas",
            "targetKind": "region",
            "selector": "#zone-a",
            "stepId": "step-a",
        })
        sess.active_tool_call_id = "cmp_zb"
        await compare_fn({
            "referenceId": crop_b["cropId"],
            "zoneId": "zone-b",
            "targetId": "tgt-b",
            "parentTargetId": "tgt-canvas",
            "targetKind": "region",
            "selector": "#zone-b",
            "stepId": "step-b",
        })

        # 2. Host unavailable returns unverified without wiping existing evidence
        host_down = True
        unverified_res = await verify_fn({
            "passed": True,
            "summary": "try when host down",
            "references": ["cmp_za"],
            "zoneId": "zone-a",
            "targetId": "tgt-a",
            "stepId": "step-a",
            "compareTraceId": "cmp_za",
        })
        self.assertEqual(unverified_res["status"], "unverified")
        self.assertFalse(unverified_res["ok"])
        self.assertIn("cmp_za", run["visualEvidence"])

        # 3. Host recovers -> verify both zone-a and zone-b
        host_down = False
        await verify_fn({
            "passed": True,
            "summary": "zone-a ok",
            "references": ["cmp_za"],
            "zoneId": "zone-a",
            "targetId": "tgt-a",
            "stepId": "step-a",
            "compareTraceId": "cmp_za",
        })
        await verify_fn({
            "passed": True,
            "summary": "zone-b ok",
            "references": ["cmp_zb"],
            "zoneId": "zone-b",
            "targetId": "tgt-b",
            "stepId": "step-b",
            "compareTraceId": "cmp_zb",
        })
        self.assertEqual(run["visualEvidence"]["cmp_za"]["status"], "verified")
        self.assertEqual(run["visualEvidence"]["cmp_zb"]["status"], "verified")

        # 4. Complete todos and test Zone A scoped invalidation: Zone B stays verified!
        run["todos"] = _normalize_todos_payload(
            [
                {"id": "step-a", "title": "Build A", "status": "done", "result": "built A", "references": ["cmp_za"], "zoneId": "zone-a", "targetId": "tgt-a", "evidenceId": "cmp_za", "verification": "visual"},
                {"id": "step-b", "title": "Build B", "status": "done", "result": "built B", "references": ["cmp_zb"], "zoneId": "zone-b", "targetId": "tgt-b", "evidenceId": "cmp_zb", "verification": "visual"},
                {"id": "step-final", "title": "Final", "status": "pending", "result": "", "references": [], "dependsOn": ["step-a"], "verification": "none"},
            ],
            run,
            chat["traces"],
            visual_compares=sess.visual_compares,
            image_store=media.image_store,
        )
        mark_visual_evidence_stale(run, tab_id="t1", zone_id="zone-a")
        reopen_stale_visual_todos(run, tab_id="t1", zone_id="zone-a", visual_compares=sess.visual_compares)
        self.assertEqual(run["visualEvidence"]["cmp_za"]["status"], "stale")
        self.assertEqual(run["visualEvidence"]["cmp_canvas"]["status"], "stale")
        self.assertEqual(run["visualEvidence"]["cmp_zb"]["status"], "verified")
        self.assertEqual(run["todos"][0]["status"], "done")
        self.assertEqual(run["todos"][0]["verificationStatus"], "stale")
        self.assertEqual(run["todos"][1]["verificationStatus"], "verified")

        # Downstream step depending on stale visual step-a cannot be marked done
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "step-final", "title": "Final", "status": "done", "result": "done", "references": []}],
                run,
                chat["traces"],
                visual_compares=sess.visual_compares,
                image_store=media.image_store,
            )

        # Deleting established visual step is rejected
        with self.assertRaises(AppError):
            _normalize_todos_payload(
                [{"id": "step-new", "title": "Bypass", "status": "done", "result": "bypass", "references": []}],
                run,
                chat["traces"],
                visual_compares=sess.visual_compares,
                image_store=media.image_store,
            )

    async def test_p1_parallel_full_jsonschema_self_correction_and_isolation(self):
        from dv_agent.parallel import _validate_json_schema, _validate_result_schema_definition, run_parallel_tasks

        # 1. Full JSON Schema features: oneOf, union types, local $ref
        complex_schema = {
            "$defs": {"ratio": {"type": "number", "minimum": 0, "maximum": 1}},
            "type": "object",
            "required": ["mode", "score"],
            "properties": {
                "mode": {"oneOf": [{"const": "auto"}, {"const": "manual"}]},
                "score": {"$ref": "#/$defs/ratio"},
                "note": {"type": ["string", "null"]},
            },
            "additionalProperties": False,
        }
        _validate_result_schema_definition(complex_schema)
        self.assertIsNone(_validate_json_schema({"mode": "auto", "score": 0.8, "note": None}, complex_schema))
        self.assertIsNotNone(_validate_json_schema({"mode": "invalid", "score": 0.8}, complex_schema))
        self.assertIsNotNone(_validate_json_schema({"mode": "auto", "score": 1.5}, complex_schema))

        # Remote $ref must be rejected pre-dispatch
        with self.assertRaises(AppError):
            _validate_result_schema_definition({"$ref": "https://evil.example/schema.json"})

        # 2. 1-shot self-correction on invalid structured output + sibling isolation when one worker crashes
        attempts = {"fixable": 0}

        class _RetryAndCrashExecutor:
            async def execute(self, ctx):
                ctx.run["executionOutcome"] = "completed"
                if "crash-worker" in ctx.user_text:
                    raise RuntimeError("boom inside worker")
                if "fixable-worker" in ctx.user_text:
                    attempts["fixable"] += 1
                    if attempts["fixable"] == 1:
                        ctx.chat["messages"].append({"role": "assistant", "content": '{"mode": "wrong", "score": 2.0}'})
                    else:
                        ctx.chat["messages"].append({"role": "assistant", "content": '{"mode": "auto", "score": 0.9, "note": null}'})
                else:
                    ctx.chat["messages"].append({"role": "assistant", "content": '{"mode": "manual", "score": 0.5}'})

        class _FakeContext:
            def __init__(self, run, chat, model, key, tools, runtime, skill=None, user_text=""):
                self.run = run
                self.chat = chat
                self.model = model
                self.key = key
                self.tools = tools
                self.runtime = runtime
                self.skill = skill
                self.user_text = user_text

        parent_media = RunMediaBuffer()
        parent_rt = SimpleNamespace(
            config=SimpleNamespace(settings={"skills": []}),
            model=None,
            checkpoint=AsyncMock(),
            media=parent_media,
            image_store=parent_media.image_store,
        )
        parent_ctx = SimpleNamespace(
            run={"runId": "r_iso", "tabId": "t1"},
            chat={"id": "c_iso", "messages": [], "traces": [], "context": {"limit": 128000}},
            model={"id": "m1", "model": "gpt-4o"},
            key="k",
            tools=ToolRegistry(),
            runtime=parent_rt,
        )
        # Pre-dispatch invalid imageRef raises cleanly
        with self.assertRaises(AppError):
            await run_parallel_tasks(
                parent_ctx,
                {"tasks": [{"id": "bad-img", "prompt": "x", "imageRefs": ["missing_img"]}]},
                executor_cls=_RetryAndCrashExecutor,
                registry_cls=ToolRegistry,
                context_cls=_FakeContext,
            )

        out = await run_parallel_tasks(
            parent_ctx,
            {
                "tasks": [
                    {"id": "fixable", "prompt": "fixable-worker", "resultSchema": complex_schema},
                    {"id": "crasher", "prompt": "crash-worker", "resultSchema": complex_schema},
                    {"id": "healthy", "prompt": "healthy-worker", "resultSchema": complex_schema},
                ]
            },
            executor_cls=_RetryAndCrashExecutor,
            registry_cls=ToolRegistry,
            context_cls=_FakeContext,
        )
        by_id = {r["id"]: r for r in out["results"]}
        self.assertTrue(by_id["fixable"]["ok"])
        self.assertEqual(attempts["fixable"], 2)
        self.assertEqual(by_id["fixable"]["structured"]["mode"], "auto")
        self.assertFalse(by_id["crasher"]["ok"])
        self.assertTrue(by_id["healthy"]["ok"])

    async def test_crop_reread_after_compaction_and_figma_origin_chain(self):
        from dv_agent.browser_tools import register_browser_tools
        from dv_agent.media import RunMediaBuffer
        from dv_agent.tool_registry import ToolRegistry

        media = RunMediaBuffer()
        png_b64 = _png_b64(400, 200, (40, 80, 160))
        # Simulate figma_download_image registering exported path + origin
        export_path = r"C:\Users\demo\Downloads\figma-file123-1-2.png"
        media.ingest_tool_result_details(
            "mcp_figma_download_image",
            "call_dl_1",
            {
                "path": export_path,
                "origin": {"source": "figma", "fileKey": "file123", "nodeId": "1:2", "scale": 0.5},
                "isReference": True,
            },
            round_idx=1,
        )

        host_calls = []

        async def fake_host(method, params, **_kw):
            host_calls.append((method, params))
            if method == "browser.run" and params.get("name") == "readImage":
                src = params["args"]["source"]
                if src.get("type") == "file" and src.get("path") == export_path:
                    return {
                        "tabId": "tab-1",
                        "result": {
                            "meta": {"id": "att-figma-1", "name": "figma.png", "path": export_path, "width": 400, "height": 200},
                            "content": [{"type": "image", "mimeType": "image/png", "data": png_b64}],
                        },
                    }
            raise AssertionError(f"Unexpected host call: {method} {params}")

        run = {"runId": "run-img-chain", "tabId": "tab-1", "profileId": "p1"}
        session = SimpleNamespace(media=media, image_store=media.image_store, context=SimpleNamespace(tab_context=[]), visual_compares={})
        registry = ToolRegistry()
        read_image_def = {
            "type": "function",
            "function": {
                "name": "readImage",
                "description": "read image",
                "parameters": {"type": "object", "properties": {"source": {"type": "object"}}, "required": ["source"]},
            },
        }
        register_browser_tools(registry, session, run, fake_host, [read_image_def])

        # 1. Read downloaded Figma PNG -> inherits purpose=reference & Figma origin
        read_res = await registry.call("readImage", {"source": {"type": "file", "path": export_path}})
        media.ingest_tool_result_details("readImage", "call_read_1", read_res, round_idx=2)
        self.assertEqual(media.image_store["att-figma-1"]["purpose"], "reference")
        self.assertEqual(media.image_store["att-figma-1"]["origin"]["scale"], 0.5)

        # 2. Crop using coordinateSpace='figma' (design 800x400 @ scale 0.5 -> image 400x200)
        crop_res = media.crop_image(
            "att-figma-1",
            x=100,
            y=40,
            width=200,
            height=100,
            coordinate_space="figma",
            label="left-panel",
            round_idx=3,
        )
        crop_id = crop_res["imageId"]
        self.assertEqual(crop_res["width"], 100)
        self.assertEqual(crop_res["height"], 50)
        self.assertEqual(crop_res["purpose"], "reference")
        self.assertEqual(crop_res["origin"]["fileKey"], "file123")
        media.ingest_tool_result_details("image_crop", "call_crop_1", crop_res, round_idx=3)

        # 3. Compact context -> transient_images evicted, but image_store retains crop_xxx
        media.prune_for_compaction()
        self.assertNotIn(crop_id, media.transient_images)
        self.assertIn(crop_id, media.image_store)

        # 4. Re-read crop_xxx via readImage(attachment) and readImage(imageRef) without hitting Host
        calls_before = len(host_calls)
        reread_att = await registry.call("readImage", {"source": {"type": "attachment", "id": crop_id}})
        reread_ref = await registry.call("readImage", {"source": {"type": "imageRef", "id": crop_id}})
        self.assertEqual(len(host_calls), calls_before)
        self.assertEqual(reread_att["imageId"], crop_id)
        self.assertEqual(reread_att["purpose"], "reference")
        self.assertEqual(reread_att["origin"]["nodeId"], "1:2")
        self.assertEqual(reread_ref["imageId"], crop_id)

        # Sub-pixel pixel crop must be rejected
        with self.assertRaises(AppError):
            media.crop_image("att-figma-1", x=0, y=0, width=0.5, height=10, coordinate_space="pixel")

    def test_param_error_isolation_and_single_tool_circuit_breaker(self):
        from dv_agent.execution import ExecutionLedger

        run = {"runId": "run-cb", "status": "running"}
        ledger = ExecutionLedger(run, {"executionLimits": {}})
        # 6 different invalid-arg calls on readImage should NOT disable the whole tool
        for i in range(6):
            flags = ledger.record_call_outcome("readImage", {"source": {"type": "attachment", "id": f"bad_{i}"}}, True, error_code="IMAGE_REF_NOT_FOUND")
            self.assertFalse(flags["tool_disabled"])
        self.assertNotIn("readImage", ledger.disabled_tools)

        # Repeating the exact same bad args 4 times blocks only that (tool, args) pair
        same_args = {"source": {"type": "attachment", "id": "same_bad"}}
        for _ in range(4):
            ledger.record_call_outcome("readImage", same_args, True, error_code="IMAGE_REF_NOT_FOUND")
        self.assertIsNotNone(ledger.check_call_circuit("readImage", same_args))
        self.assertIsNone(ledger.check_call_circuit("readImage", {"source": {"type": "attachment", "id": "good_id"}}))

        # 6 service/runtime failures DO disable that single tool
        for i in range(6):
            ledger.record_call_outcome("readImage", {"i": i}, True, error_code="TOOL_TIMEOUT")
        self.assertIn("readImage", ledger.disabled_tools)

    async def test_task_requirement_blocks_zero_mutation_and_craft_visual_verify_succeeds(self):
        from dv_agent.state_machine import (
            PlanExecuteStateMachine,
            activate_visual_verification_policy,
            ensure_task_requirement,
            fulfill_task_requirement,
        )
        from dv_agent.uncertain_action_tools import register_uncertain_action_tools
        from dv_agent.tool_registry import ToolRegistry
        from dv_agent.visual_state import get_visual_state
        from dv_agent.visual_verification import record_visual_evidence

        run = {
            "runId": "run-craft-vis",
            "mode": "craft",
            "graphNode": "craft_node",
            "tabId": "tab-1",
            "profileId": "p1",
        }
        ensure_task_requirement(run, req_id="req-mutation", kind="mutation", description="完成目标页面实际搭建", required=True)
        activate_visual_verification_policy(run, target_id="target:tab-1:__full_page__")

        chat = {
            "messages": [{"role": "assistant", "content": "已完成设计稿分析"}],
            "traces": [
                {"id": "call_eval_1", "runId": "run-craft-vis", "name": "browser_eval", "invocationStatus": "succeeded"},
                {"id": "call_cmp_1", "runId": "run-craft-vis", "name": "browser_visual_compare", "invocationStatus": "succeeded"},
            ],
        }
        ctx = SimpleNamespace(run=run, chat=chat, tools=SimpleNamespace(classifications={"browser_eval": "side_effect", "browser_visual_compare": "readonly"}), runtime=SimpleNamespace(checkpoint=AsyncMock()))
        sm = PlanExecuteStateMachine(ctx, AsyncMock())

        # With 0 mutations, completion gate MUST mark incomplete
        self.assertFalse(sm._apply_completion_decision(require_answer=True))
        self.assertEqual(run["executionOutcome"], "incomplete")
        self.assertIn("必需的任务结果要求", run["outcomeReason"])

        # Craft node allows verification_submit for both region and full_page visual evidence
        vs = get_visual_state(run, "tab-1", create=True, set_current=True)
        vs["active"] = True
        vs["pageKey"] = "pk-1"
        vs["pageRevision"] = 2
        vs["implRevision"] = 1
        ev = {
            "status": "compared",
            "compareTraceId": "call_cmp_1",
            "targetId": "target:tab-1:__full_page__",
            "runId": "run-craft-vis",
            "profileId": "p1",
            "tabId": "tab-1",
            "zoneId": "__full_page__",
            "targetKind": "full_page",
            "captureScope": "full_page",
            "referenceId": "ref-1",
            "referenceVersion": "ref-1:r0",
            "pageKey": "pk-1",
            "pageRevision": 2,
            "implRevision": 1,
            "zoneRevision": 0,
        }
        record_visual_evidence(run, ev, status="compared")

        async def live_host(method, params):
            if method == "tab.state":
                return {"tabId": "tab-1", "profileId": "p1", "pageKey": "pk-1", "pageRevision": 2, "exists": True, "accessible": True}
            return {}

        reg = ToolRegistry()
        reg.classifications["browser_eval"] = "side_effect"
        reg.classifications["browser_visual_compare"] = "readonly"
        session = SimpleNamespace(
            context=SimpleNamespace(chat=chat),
            visual_compares={"call_cmp_1": ev},
            image_store={"ref-1": {"b64": "x", "version": "ref-1:r0", "purpose": "reference"}},
            host=live_host,
            checkpoint=AsyncMock(),
        )
        register_uncertain_action_tools(reg, session, run, ask_user_handler=AsyncMock())

        # visibility_check is True because visual verification policy is active
        desc = reg.descriptor("verification_submit")
        self.assertTrue(desc.visibility_check(run))
        # Ordinary run without visual policy keeps verification_submit hidden in craft_node
        self.assertFalse(desc.visibility_check({"graphNode": "craft_node", "todos": []}))

        # Submit full-page verification inside craft_node
        ver_res = await reg.call("verification_submit", {
            "passed": True,
            "summary": "整页还原验收通过",
            "references": ["call_cmp_1"],
            "zoneId": "__full_page__",
            "compareTraceId": "call_cmp_1",
        })
        self.assertTrue(ver_res["ok"])
        fulfill_task_requirement(run, "mutation", evidence_ref="call_eval_1")
        self.assertTrue(sm._apply_completion_decision(require_answer=True))
        self.assertEqual(run["executionOutcome"], "completed")


if __name__ == "__main__":
    unittest.main()
