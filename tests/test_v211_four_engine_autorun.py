"""V2.1.1 four-model automatic integration; test doubles never certify AI."""
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageCms

from signprint_ai import niyomsil_core_adapter as adapter_module
from signprint_ai.niyomsil_core_adapter import NiyomSilpCoreAdapter, _four_engine_face_guard

from signprint_ai import v211_four_engine_bridge as bridge
from tools import v211_four_engine_run


import pytest


@pytest.fixture(autouse=True)
def _stub_runtime_device_binding(monkeypatch):
    def prepare(_manifest_path, work_dir):
        bound = Path(work_dir) / "manifest.runtime-bound.json"
        bound.write_text("{}", encoding="utf-8")
        return bound, {
            "binding_configured": True,
            "runtime_device_use_verified": False,
            "ncnn_vulkan": {"device_index": 0, "device_name": "NVIDIA GeForce GTX 1660 Ti"},
            "anime4k": {"backend": "cuda", "device_index": 0,
                        "device_name": "NVIDIA GeForce GTX 1660 Ti"},
        }
    monkeypatch.setattr(bridge, "_prepare_runtime_bound_manifest", prepare)


def _source_and_v2(tmp_path):
    source, baseline = tmp_path / "source.png", tmp_path / "approved-V2.png"
    Image.new("RGB", (8, 8), (30, 100, 50)).save(source, dpi=(300, 300))
    Image.new("RGB", (16, 16), (30, 100, 50)).save(baseline, dpi=(300, 300))
    return source, baseline


def test_explicit_face_guard_margin_clamps_at_canvas_edges():
    from signprint_ai.niyomsil_core_adapter import _expand_normalized_face_regions

    assert _expand_normalized_face_regions(((0.0, 0.0, 0.2, 0.2),)) == (
        (0.0, 0.0, 0.27, 0.27),
    )


def test_installed_four_ai_is_auto_executed_and_exports_separate_result(tmp_path, monkeypatch):
    original, v2 = _source_and_v2(tmp_path)
    before = v2.read_bytes()
    root = tmp_path / "local-app-data"
    manifest = root / "NiyomSilp" / "V211-FourAI-QA" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("test-stub-manifest; no real models", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    monkeypatch.delenv("NIYOMSIL_V211_FOUR_AI", raising=False)
    monkeypatch.delenv("NIYOMSIL_V211_FOUR_AI_MANIFEST", raising=False)
    monkeypatch.delenv("NIYOMSIL_V211_FOUR_AI_EVIDENCE_DIR", raising=False)
    calls = []

    def fake_runner(src, output_dir, config, size, *, real_engines, v2_reference, **kwargs):
        with Image.open(src) as seed, Image.open(v2_reference) as reference:
            calls.append((seed.size, config, size, real_engines, reference.size))
            fusion = Path(output_dir) / "four_engine_fused_preview.png"
            reference.save(fusion, dpi=(300, 300))
        return {
            "ready_for_fusion_research": True,
            "completed_engine_count": 4,
            "runtime_device_use_verified": True,
            "per_engine_runtime_device_use_verified": {name: True for name in ("real_esrgan", "waifu2x", "real_cugan", "anime4k")},
            "failures": {},
            "four_engine_fusion": {
                "fusion_implemented": True,
                "all_four_engine_pixels_contributed": True,
                "engine_pixel_effect_verified": {n: True for n in ("real_esrgan", "waifu2x", "real_cugan", "anime4k")},
                "engine_pixel_effect_pixels": {n: 1 for n in ("real_esrgan", "waifu2x", "real_cugan", "anime4k")},
                "output": str(fusion),
                "mean_abs_detail_delta": 1.5,
                "engine_detail_contribution_mean_abs": {
                    n: .1 for n in ("real_esrgan", "waifu2x", "real_cugan", "anime4k")
                },
                "protected_faces_preserved": True,
            },
        }

    monkeypatch.setattr(v211_four_engine_run, "run", fake_runner)
    report = bridge.maybe_run_four_engine_assist(original, v2)
    assert report["status"] == "four_engine_fusion_preview_ready"
    assert report["fusion_implemented"] is True
    assert report["quality_certified"] is False
    assert report["completed_engine_count"] == 4
    fused = Path(report["four_engine_fusion_output"])
    assert fused.is_file()
    assert fused != v2
    assert fused.parent == v2.parent
    assert ".V211-4AI-QA-" in fused.name
    assert v2.read_bytes() == before
    assert len(calls) == 1
    assert calls[0][0] == (8, 8)
    assert calls[0][1] != manifest
    assert calls[0][1].name == "manifest.runtime-bound.json"
    assert calls[0][2:] == ((16, 16), True, (16, 16))
    assert Image.open(fused).size == (16, 16)


def test_no_installed_four_ai_leaves_v2_untouched(tmp_path, monkeypatch):
    src, v2 = _source_and_v2(tmp_path)
    before = v2.read_bytes()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty"))
    monkeypatch.delenv("NIYOMSIL_V211_FOUR_AI", raising=False)
    monkeypatch.delenv("NIYOMSIL_V211_FOUR_AI_MANIFEST", raising=False)
    result = bridge.maybe_run_four_engine_assist(src, v2)
    assert result["status"] == "models_not_installed"
    assert v2.read_bytes() == before


def test_auto_face_preserved_when_no_bounding_boxes_skips_noop_native_runs(tmp_path, monkeypatch):
    src, v2 = _source_and_v2(tmp_path)
    before = v2.read_bytes()
    # A deliberately missing manifest proves the face-safety short-circuit
    # happens before manifest parsing, GPU binding, or native process launch.
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI_MANIFEST", str(tmp_path / "missing-manifest.json"))
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI", "1")

    def native_run_must_not_start(*args, **kwargs):
        raise AssertionError("native engines cannot affect a V2-only face-preservation result")

    monkeypatch.setattr(v211_four_engine_run, "run", native_run_must_not_start)
    report = bridge.maybe_run_four_engine_assist(
        src, v2, preserve_all_v2_faces=True,
    )
    assert report == {
        "status": "face_protection_v2_only",
        "reason": "unmapped_face_regions",
        "v2_output_preserved": True,
        "quality_certified": False,
    }
    assert v2.read_bytes() == before
    assert not list(tmp_path.glob("*.V211-4AI-QA-*.png"))


def test_custom_four_x_target_runs_native_two_x_on_half_target_seed(tmp_path, monkeypatch):
    src, v2 = _source_and_v2(tmp_path)
    Image.new("RGB", (32, 32), (35, 80, 120)).save(v2)
    before = v2.read_bytes()
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI_MANIFEST", str(tmp_path / "stub.json"))
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI", "1")
    observed = {}

    def fake_run(seed, output_dir, config, size, *, real_engines, v2_reference, **kwargs):
        with Image.open(seed) as image:
            observed["seed_size"] = image.size
        with Image.open(v2_reference) as reference:
            observed["reference_size"] = reference.size
            fusion = Path(output_dir) / "four_engine_fused_preview.png"
            reference.save(fusion)
        return {
            "ready_for_fusion_research": True,
            "completed_engine_count": 4,
            "runtime_device_use_verified": True,
            "per_engine_runtime_device_use_verified": {name: True for name in ("real_esrgan", "waifu2x", "real_cugan", "anime4k")},
            "failures": {},
            "four_engine_fusion": {"fusion_implemented": True, "all_four_engine_pixels_contributed": True, "output": str(fusion)},
        }

    monkeypatch.setattr(v211_four_engine_run, "run", fake_run)
    result = bridge.maybe_run_four_engine_assist(src, v2)
    assert result["status"] == "four_engine_fusion_preview_ready"
    assert observed == {"seed_size": (16, 16), "reference_size": (32, 32)}
    assert result["four_engine_fusion_details"]["native_engine_scale"] == 2
    assert v2.read_bytes() == before



@pytest.mark.parametrize(
    "selected,detected,expected_protected,expected_preserve_all",
    [
        (
            ((0.25, 0.25, 0.75, 0.75),),
            None,
            ((0.2875, 0.075, 0.7125, 0.925),),
            False,
        ),
        (
            None,
            ((0.25, 0.25, 0.75, 0.75),),
            ((0.075, 0.075, 0.925, 0.925),),
            False,
        ),
        (None, (), (), True),
    ],
)
def test_core_adapter_maps_face_regions_to_final_fit_canvas(
    tmp_path, monkeypatch, selected, detected, expected_protected, expected_preserve_all
):
    source = tmp_path / "source.png"
    destination = tmp_path / "accepted-V2.png"
    source_icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    Image.new("RGB", (8, 8), (35, 80, 120)).save(
        source, dpi=(300, 300), icc_profile=source_icc
    )
    if selected is None:
        from signprint_ai.face_module import detection as detection_module

        class FakeDetector:
            def detect(self, path):
                assert Path(path) == destination
                return detected

        monkeypatch.setattr(detection_module, "FaceDetector", FakeDetector)

    class FakeEngine:
        def enhance(self, src, out, *, scale, progress_callback=None, cancel_check=None):
            assert scale == 2
            with Image.open(src) as image:
                image.resize((16, 16), Image.Resampling.LANCZOS).save(out, dpi=(300, 300))

    class FakeFaceModule:
        def apply(self, image, **kwargs):
            assert kwargs["regions"] == selected
            return image, SimpleNamespace(as_dict=lambda: {
                "enabled": True, "applied": True, "face_count": 1,
                "mode": "protect", "strength": 35,
                "skipped_reason": None, "face_audit": [],
            })

    adapter = NiyomSilpCoreAdapter.__new__(NiyomSilpCoreAdapter)
    adapter.engine_manager = SimpleNamespace(
        engine=None,
        device_manager=SimpleNamespace(
            get_default_device=lambda: SimpleNamespace(name="CPU")
        ),
    )
    adapter.face_module = FakeFaceModule()
    adapter.create_job_engine = lambda settings: FakeEngine()

    monkeypatch.setattr(adapter_module, "image_size", lambda path: (8, 8))
    monkeypatch.setattr(adapter_module, "needs_streaming", lambda *args: False)
    monkeypatch.setattr(adapter_module, "print_pixels", lambda *args: (16, 8))
    monkeypatch.setattr(adapter_module, "validate_export", lambda *args: None)
    monkeypatch.setattr(adapter_module, "refine_sign_edges", lambda image, **kwargs: image)
    from signprint_ai import v211_blur_gate, v211_face_contract
    monkeypatch.setattr(
        v211_blur_gate, "select_photo_restoration",
        lambda settings, source_path, **kwargs: (settings, None),
    )
    monkeypatch.setattr(
        v211_face_contract, "enforce_requested_face_restoration",
        lambda *args, **kwargs: None,
    )

    qa = tmp_path / "accepted-V2.V211-4AI-QA-test.png"
    Image.new("RGB", (16, 8), (200, 30, 40)).save(qa)
    observed = {}

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).is_file(), "bridge must run only after V2 is durable"
        with Image.open(v2_output) as saved:
            assert saved.size == (16, 8)
            assert saved.getpixel((8, 4)) == (35, 80, 120)
            assert saved.info.get("icc_profile") == source_icc
        observed["source"] = Path(src)
        observed["v2_output"] = Path(v2_output)
        observed["kwargs"] = kwargs
        return {
            "status": "four_engine_fusion_preview_ready",
            "four_engine_fusion_output": str(qa),
            "fusion_implemented": True,
            "quality_certified": False,
            "v2_output_preserved": True,
        }

    from signprint_ai import v211_four_engine_bridge
    monkeypatch.setattr(v211_four_engine_bridge, "maybe_run_four_engine_assist", fake_bridge)

    settings = SimpleNamespace(
        print_width=1.0, print_height=0.5, print_unit="cm", dpi=300,
        ai_scale=2, color_mode="RGB", resize_mode="fit",
        device="AUTO", face_protection=True, face_mode="protect",
        face_strength=35, face_regions=selected, graphic_ai=False,
        text_graphic_boost=0, icc_profile_path=None,
        v211_photo_model="real_esrgan",
    )
    result = adapter.process(source, destination, settings, use_ai=True)

    assert destination.is_file()
    assert result["four_engine_research"]["four_engine_fusion_output"] == str(qa)
    assert observed["source"] == source
    assert observed["v2_output"] == destination
    assert observed["kwargs"]["use_ai"] is True
    assert observed["kwargs"]["cancel"] is None
    assert observed["kwargs"]["protected_regions"] == expected_protected
    assert observed["kwargs"]["preserve_all_v2_faces"] is expected_preserve_all
    assert observed["kwargs"]["resize_mode"] == "fit"
    assert qa.is_file()
    with Image.open(destination) as saved, Image.open(qa) as preview:
        assert saved.size == (16, 8)
        assert saved.getpixel((8, 4)) == (35, 80, 120)
        assert saved.info.get("icc_profile") == source_icc
        assert preview.size == (16, 8)
        assert preview.getpixel((0, 0)) == (200, 30, 40)

@pytest.mark.parametrize(
    ("face_protection", "expected_preserve_all"),
    [(False, False), (True, True)],
)
def test_disk_tiled_v2_job_runs_four_engine_bridge_when_within_auxiliary_budget(
    tmp_path, monkeypatch, face_protection, expected_preserve_all
):
    source, destination = _source_and_v2(tmp_path)
    adapter = NiyomSilpCoreAdapter.__new__(NiyomSilpCoreAdapter)
    observed = {}

    monkeypatch.setattr(adapter_module, "image_size", lambda _path: (1200, 1200))
    monkeypatch.setattr(adapter_module, "needs_streaming", lambda *args: True)
    monkeypatch.setattr(adapter_module, "validate_export", lambda *args: None)

    def fake_large(_adapter, _src, dst, _settings, source_size, target_size,
                   _scale, progress, _cancel, _use_ai, **kwargs):
        observed["large_path"] = (source_size, target_size, progress is not None)
        Path(dst).write_bytes(b"durable V2 raster")
        return {"output": str(dst), "face_protection": {"applied": False}}

    def fake_photo_preflight(settings, source_path, **kwargs):
        return settings, None

    monkeypatch.setattr(adapter_module, "process_large", fake_large)
    from signprint_ai import v211_blur_gate
    monkeypatch.setattr(
        v211_blur_gate, "select_photo_restoration", fake_photo_preflight
    )

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).read_bytes() == b"durable V2 raster"
        observed["bridge"] = (Path(src), Path(v2_output), kwargs)
        return {
            "status": "four_engine_fusion_preview_ready",
            "v2_output_preserved": True,
            "quality_certified": False,
        }

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", fake_bridge)
    settings = SimpleNamespace(
        print_width=None, print_height=None, ai_scale=2,
        v211_source_guided_ink=False, face_protection=face_protection,
        face_regions=(), resize_mode="fit",
    )
    result = adapter.process(source, destination, settings, use_ai=True)

    assert observed["large_path"][:2] == ((1200, 1200), (2400, 2400))
    assert observed["bridge"][0] == source
    assert observed["bridge"][1] == destination
    assert observed["bridge"][2]["preserve_all_v2_faces"] is expected_preserve_all
    assert observed["bridge"][2]["resize_mode"] == "fit"
    assert result["four_engine_research"]["status"] == "four_engine_fusion_preview_ready"
    assert destination.read_bytes() == b"durable V2 raster"


def test_disk_tiled_v2_job_over_18mp_routes_into_disk_backed_four_engine_bridge(
    tmp_path, monkeypatch
):
    source, destination = _source_and_v2(tmp_path)
    adapter = NiyomSilpCoreAdapter.__new__(NiyomSilpCoreAdapter)
    monkeypatch.setattr(adapter_module, "image_size", lambda _path: (6000, 4000))
    monkeypatch.setattr(adapter_module, "needs_streaming", lambda *args: True)
    monkeypatch.setattr(adapter_module, "validate_export", lambda *args: None)

    def fake_large(_adapter, _src, dst, _settings, _source_size, _target_size,
                   _scale, _progress, _cancel, _use_ai, **kwargs):
        observed["source_size"] = _source_size
        Path(dst).write_bytes(b"durable large V2 raster")
        return {"output": str(dst), "face_protection": {"applied": False}}

    monkeypatch.setattr(adapter_module, "process_large", fake_large)
    from signprint_ai import v211_blur_gate
    monkeypatch.setattr(
        v211_blur_gate, "select_photo_restoration",
        lambda settings, source_path, **kwargs: (settings, None),
    )
    observed = {}

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).read_bytes() == b"durable large V2 raster"
        observed["source"] = Path(src)
        observed["v2"] = Path(v2_output)
        observed["kwargs"] = kwargs
        return {
            "status": "four_engine_fusion_preview_ready",
            "v2_output_preserved": True,
            "quality_certified": False,
        }

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", fake_bridge)
    settings = SimpleNamespace(
        print_width=None, print_height=None, ai_scale=2,
        v211_source_guided_ink=False, face_protection=False,
        face_regions=(), resize_mode="stretch",
    )
    result = adapter.process(source, destination, settings, use_ai=True)

    assert observed["source"] == source
    assert observed["source_size"] == (6000, 4000)
    assert observed["source_size"][0] * observed["source_size"][1] > 18_000_000
    assert observed["v2"] == destination
    assert observed["kwargs"]["resize_mode"] == "stretch"
    assert result["four_engine_research"]["status"] == "four_engine_fusion_preview_ready"
    assert result["four_engine_research"]["quality_certified"] is False
    assert destination.read_bytes() == b"durable large V2 raster"


def _large_image_adapter_with_stubbed_v2(monkeypatch, destination):
    adapter = NiyomSilpCoreAdapter.__new__(NiyomSilpCoreAdapter)
    monkeypatch.setattr(adapter_module, "image_size", lambda _path: (1200, 1200))
    monkeypatch.setattr(adapter_module, "needs_streaming", lambda *args: True)
    monkeypatch.setattr(adapter_module, "validate_export", lambda *args: None)

    def fake_large(_adapter, _src, dst, _settings, _source_size, _target_size,
                   _scale, _progress, _cancel, _use_ai, **kwargs):
        Path(dst).write_bytes(b"durable large V2 raster")
        return {"output": str(dst), "face_protection": {"applied": False}}

    monkeypatch.setattr(adapter_module, "process_large", fake_large)
    from signprint_ai import v211_blur_gate
    monkeypatch.setattr(
        v211_blur_gate, "select_photo_restoration",
        lambda settings, source_path, **kwargs: (settings, None),
    )
    return adapter


def test_large_image_bridge_maps_explicit_styled_effect_regions(tmp_path, monkeypatch):
    source, destination = _source_and_v2(tmp_path)
    adapter = _large_image_adapter_with_stubbed_v2(monkeypatch, destination)
    observed = {}

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).read_bytes() == b"durable large V2 raster"
        observed.update(kwargs)
        return {
            "status": "four_engine_fusion_preview_ready",
            "v2_output_preserved": True,
            "quality_certified": False,
        }

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", fake_bridge)
    roi = (0.25, 0.20, 0.75, 0.80)
    settings = SimpleNamespace(
        print_width=None, print_height=None, ai_scale=2,
        v211_source_guided_ink=False, face_protection=False,
        face_regions=(), resize_mode="fit",
        v211_protected_effect_regions=(roi,),
    )

    result = adapter.process(source, destination, settings, use_ai=True)

    assert observed["protected_effect_regions"] == (roi,)
    assert observed["protected_regions"] == ()
    assert observed["resize_mode"] == "fit"
    assert result["four_engine_research"]["status"] == "four_engine_fusion_preview_ready"
    assert destination.read_bytes() == b"durable large V2 raster"


def test_large_image_bridge_fails_closed_when_styled_effect_roi_is_invalid(
    tmp_path, monkeypatch
):
    source, destination = _source_and_v2(tmp_path)
    adapter = _large_image_adapter_with_stubbed_v2(monkeypatch, destination)

    def native_bridge_must_not_start(*args, **kwargs):
        raise AssertionError("invalid styled-effect ROI must stop before native engines")

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", native_bridge_must_not_start)
    settings = SimpleNamespace(
        print_width=None, print_height=None, ai_scale=2,
        v211_source_guided_ink=False, face_protection=False,
        face_regions=(), resize_mode="stretch",
        v211_protected_effect_regions=((0.80, 0.80, 0.20, 0.20),),
    )

    result = adapter.process(source, destination, settings, use_ai=True)

    assert result["four_engine_research"] == {
        "status": "styled_effect_protection_v2_only",
        "reason": "effect_region_mapping_failed",
        "v2_output_preserved": True,
        "quality_certified": False,
    }
    assert destination.read_bytes() == b"durable large V2 raster"


def test_small_job_preserves_full_gfpgan_result_when_face_rois_are_unavailable(
    tmp_path, monkeypatch
):
    source = tmp_path / "portrait-source.png"
    destination = tmp_path / "accepted-V2.png"
    Image.new("RGB", (8, 8), (35, 80, 120)).save(source, dpi=(300, 300))

    class FakeEngine:
        def enhance(self, src, out, *, scale, progress_callback=None, cancel_check=None):
            assert scale == 2
            with Image.open(src) as image:
                image.resize((16, 16), Image.Resampling.LANCZOS).save(out, dpi=(300, 300))

    class FakeFaceModule:
        def apply(self, image, **kwargs):
            assert kwargs["regions"] == ()
            return image, SimpleNamespace(as_dict=lambda: {
                "enabled": True, "applied": True, "face_count": 1,
                "mode": "protect", "strength": 35,
                "skipped_reason": None, "face_audit": [],
            })

    adapter = NiyomSilpCoreAdapter.__new__(NiyomSilpCoreAdapter)
    adapter.engine_manager = SimpleNamespace(
        engine=None,
        device_manager=SimpleNamespace(
            get_default_device=lambda: SimpleNamespace(name="CPU")
        ),
    )
    adapter.face_module = FakeFaceModule()
    adapter.create_job_engine = lambda settings: FakeEngine()

    monkeypatch.setattr(adapter_module, "image_size", lambda _path: (8, 8))
    monkeypatch.setattr(adapter_module, "needs_streaming", lambda *args: False)
    monkeypatch.setattr(adapter_module, "print_pixels", lambda *args: (16, 16))
    monkeypatch.setattr(adapter_module, "validate_export", lambda *args: None)
    monkeypatch.setattr(adapter_module, "refine_sign_edges", lambda image, **kwargs: image)
    from signprint_ai import v211_blur_gate, v211_face_contract
    monkeypatch.setattr(
        v211_blur_gate, "select_photo_restoration",
        lambda settings, source_path, **kwargs: (settings, None),
    )
    monkeypatch.setattr(
        v211_face_contract, "enforce_requested_face_restoration",
        lambda *args, **kwargs: None,
    )

    observed = {}

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).is_file(), "bridge must run only after V2 is durable"
        observed.update(kwargs)
        return {
            "status": "face_protection_v2_only",
            "v2_output_preserved": True,
            "quality_certified": False,
        }

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", fake_bridge)
    settings = SimpleNamespace(
        print_width=1.0, print_height=1.0, print_unit="cm", dpi=300,
        ai_scale=2, color_mode="RGB", resize_mode="stretch",
        device="AUTO", face_protection=True, face_mode="protect",
        face_strength=35, face_regions=(), graphic_ai=False,
        text_graphic_boost=0, icc_profile_path=None,
        v211_photo_model="real_esrgan",
    )

    result = adapter.process(source, destination, settings, use_ai=True)

    assert destination.is_file()
    assert observed["protected_regions"] == ()
    assert observed["preserve_all_v2_faces"] is True
    assert result["four_engine_research"]["status"] == "face_protection_v2_only"



def test_large_job_passes_preserve_all_v2_faces_flag_when_rois_are_unavailable(
    tmp_path, monkeypatch
):
    source, destination = _source_and_v2(tmp_path)
    adapter = _large_image_adapter_with_stubbed_v2(monkeypatch, destination)

    def fake_large(_adapter, _src, dst, _settings, _source_size, _target_size,
                   _scale, _progress, _cancel, _use_ai, **kwargs):
        Path(dst).write_bytes(b"durable large GFPGAN V2 raster")
        return {
            "output": str(dst),
            "face_protection": {
                "enabled": True,
                "applied": True,
                "face_count": 1,
                "face_audit": [],
            },
        }

    monkeypatch.setattr(adapter_module, "process_large", fake_large)
    observed = {}

    def fake_bridge(src, v2_output, **kwargs):
        assert Path(v2_output).read_bytes() == b"durable large GFPGAN V2 raster"
        observed.update(kwargs)
        return {
            "status": "face_protection_v2_only",
            "v2_output_preserved": True,
            "quality_certified": False,
        }

    monkeypatch.setattr(bridge, "maybe_run_four_engine_assist", fake_bridge)
    settings = SimpleNamespace(
        print_width=None, print_height=None, ai_scale=2,
        v211_source_guided_ink=False, face_protection=True,
        face_regions=(), resize_mode="stretch",
    )

    result = adapter.process(source, destination, settings, use_ai=True)

    assert observed["protected_regions"] == ()
    assert observed["preserve_all_v2_faces"] is True
    assert result["four_engine_research"]["status"] == "face_protection_v2_only"
    assert result["four_engine_research"]["v2_output_preserved"] is True
    assert destination.read_bytes() == b"durable large GFPGAN V2 raster"

def test_large_job_missing_manifest_keeps_v2_output_and_skips_four_ai(
    tmp_path, monkeypatch
):
    source, destination = _source_and_v2(tmp_path)
    adapter = _large_image_adapter_with_stubbed_v2(monkeypatch, destination)
    before_source = source.read_bytes()

    def fake_large(_adapter, _src, dst, _settings, _source_size, _target_size,
                   _scale, _progress, _cancel, _use_ai, **kwargs):
        # A valid synthetic accepted-V2 raster stands in for the already
        # completed disk-backed V2/GFPGAN export. No customer pixels are used.
        Image.new("RGB", (16, 16), (55, 70, 85)).save(dst, dpi=(300, 300))
        return {
            "output": str(dst),
            "face_protection": {
                "enabled": True,
                "applied": True,
                "face_count": 1,
                "face_audit": [],
            },
        }

    monkeypatch.setattr(adapter_module, "process_large", fake_large)
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI", "1")
    missing_manifest = tmp_path / "must-not-be-read.json"
    monkeypatch.setenv("NIYOMSIL_V211_FOUR_AI_MANIFEST", str(missing_manifest))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-profile"))

    settings = SimpleNamespace(
        print_width=None,
        print_height=None,
        ai_scale=2,
        v211_source_guided_ink=False,
        face_protection=True,
        face_regions=(),
        resize_mode="stretch",
        v211_protected_effect_regions=(),
    )

    result = adapter.process(source, destination, settings, use_ai=True)

    assert result["four_engine_research"] == {
        "status": "face_protection_v2_only",
        "reason": "unmapped_face_regions",
        "v2_output_preserved": True,
        "quality_certified": False,
    }
    assert destination.is_file()
    with Image.open(destination) as accepted:
        assert accepted.size == (16, 16)
        assert accepted.getpixel((0, 0)) == (55, 70, 85)
        assert accepted.info["dpi"][0] == pytest.approx(300, abs=0.1)
    assert source.read_bytes() == before_source
    assert not missing_manifest.exists()
    assert not list(tmp_path.glob("*.V211-4AI-QA-*.png"))

@pytest.mark.parametrize(
    "selected_regions,source_size,target_size",
    [
        ((), (8, 8), (16, 16)),
        (((-0.1, 0.1, 0.5, 0.5),), (8, 8), (16, 16)),
        (((0.7, 0.2, 0.3, 0.8),), (8, 8), (16, 16)),
        (((0.1, 0.1, float("nan"), 0.8),), (8, 8), (16, 16)),
        (((0.1, 0.1, 0.8),), (8, 8), (16, 16)),
        (((0.1, 0.1, 0.8, 0.8),), (0, 0), (16, 16)),
    ],
)
def test_invalid_explicit_gfpgan_rois_preserve_the_complete_v2_raster(
    tmp_path, selected_regions, source_size, target_size
):
    mapped, preserve_all = _four_engine_face_guard(
        tmp_path / "already-saved-v2.png",
        {"applied": True, "face_count": 1},
        selected_regions,
        source_size,
        target_size,
        "fit",
    )

    assert mapped == ()
    assert preserve_all is True

