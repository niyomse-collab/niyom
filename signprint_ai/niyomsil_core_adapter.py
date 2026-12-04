from __future__ import annotations

import logging
import os
import math
import tempfile
from pathlib import Path
from typing import Callable, Optional

import numpy as np
from PIL import Image, ImageOps

from .independent_core import EngineManager, model_path
from .processing import EnhanceSettings, print_pixels, save_image
from .large_image import image_size, needs_streaming, parse_scale, process_large, validate_export
from .face_module import FaceProtectionModule
from .v2_graphic_edges import refine_sign_edges

ProgressFn = Optional[Callable[[int, str], None]]
CancelFn = Optional[Callable[[], bool]]

_LOG = logging.getLogger(__name__)


def _rgb_png_compatible_icc(profile: object, source_mode: str) -> bytes | None:
    """Return a structurally valid RGB ICC only for an RGB/RGBA PNG raster.

    A CMYK/Lab source profile cannot be attached to RGB sample values after
    Pillow's mode conversion. Keep the source profile only when its ICC header
    explicitly declares RGB; otherwise leave the RGB PNG untagged rather than
    writing a misleading colour-space declaration.
    """
    if source_mode not in ("RGB", "RGBA", "P"):
        return None
    if not isinstance(profile, (bytes, bytearray, memoryview)):
        return None
    data = bytes(profile)
    if len(data) < 128:
        return None
    declared_size = int.from_bytes(data[0:4], "big")
    if (
        declared_size != len(data)
        or data[16:20] != b"RGB "
        or data[36:40] != b"acsp"
    ):
        return None
    return data



def _validated_normalized_face_regions(regions) -> tuple[tuple[float, float, float, float], ...]:
    """Validate face masks before passing them to auxiliary fusion.

    Empty, malformed, non-finite, reversed or out-of-canvas regions are not
    safe masks. Returning an empty tuple makes callers preserve the complete
    accepted V2 raster instead of guessing.
    """
    try:
        normalized = []
        for region in regions:
            if not isinstance(region, (tuple, list)) or len(region) != 4:
                return ()
            coordinates = []
            for value in region:
                if isinstance(value, bool):
                    return ()
                number = float(value)
                if not math.isfinite(number):
                    return ()
                coordinates.append(number)
            x1, y1, x2, y2 = coordinates
            if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
                return ()
            normalized.append((x1, y1, x2, y2))
        return tuple(normalized)
    except Exception:
        return ()

def _expand_normalized_face_regions(regions) -> tuple[tuple[float, float, float, float], ...]:
    """Expand mapped face ROIs for GFPGAN paste-back and nearby identity cues.

    Explicit user selections and automatic detections must receive the same
    conservative margin before they are used to protect accepted V2 pixels.
    Invalid geometry returns an empty result so the caller preserves all of V2.
    """
    validated = _validated_normalized_face_regions(regions)
    if not validated:
        return ()
    expanded = []
    for x1, y1, x2, y2 in validated:
        margin_x = max((x2 - x1) * 0.35, 0.015)
        margin_y = max((y2 - y1) * 0.35, 0.02)
        expanded.append((
            round(max(0.0, x1 - margin_x), 6),
            round(max(0.0, y1 - margin_y), 6),
            round(min(1.0, x2 + margin_x), 6),
            round(min(1.0, y2 + margin_y), 6),
        ))
    return _validated_normalized_face_regions(expanded)


def _four_engine_face_guard(
    v2_output_path: str | Path,
    face_info: dict,
    selected_regions,
    source_size: tuple[int, int],
    target_size: tuple[int, int],
    resize_mode: str,
) -> tuple[tuple, bool]:
    """Return conservative V2 face masks for auxiliary fusion.

    Explicitly selected ROIs use the same transform as V2. When GFPGAN auto-
    detects faces (selected_regions is None), repeat the bundled RetinaFace
    detection on the exact saved V2 canvas and require an exact face-count match.
    Expand each matched box there, so EXIF rotation and fit/stretch padding are
    already reflected. If the detector, geometry, or count is uncertain,
    preserve the entire V2 raster
    instead of guessing where a restored face was pasted.
    """
    if not isinstance(face_info, dict):
        # Missing face state is ambiguous at this optional boundary.
        return (), True
    if "enabled" in face_info:
        enabled = face_info.get("enabled")
        if enabled is False:
            # The operator explicitly did not request the V2/GFPGAN face stage.
            return (), False
        if enabled is not True:
            # An explicit but invalid enabled flag is ambiguous.
            return (), True
    if not face_info.get("applied"):
        # Face Protect was requested but did not complete (no detection,
        # unavailable model, or a skipped pass). Do not let auxiliary engines
        # modify an unverified face area: retain the entire accepted V2 raster.
        return (), True

    try:
        from .face_module.detection import FaceDetector, map_regions
    except Exception:
        return (), True

    if selected_regions is not None:
        try:
            requested = tuple(selected_regions)
            if not requested:
                return (), True
            mapped = _validated_normalized_face_regions(
                map_regions(requested, source_size, target_size, resize_mode)
            )
            if not mapped or len(mapped) != len(requested):
                return (), True
            expanded = _expand_normalized_face_regions(mapped)
            if len(expanded) != len(mapped):
                return (), True
            return expanded, False
        except Exception:
            # Explicit UI/CLI geometry is untrusted at this optional boundary.
            # A bad ROI must not turn a completed V2 export into a failed job.
            return (), True

    expected_count = face_info.get("face_count")
    if (
        isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count < 1
    ):
        return (), True

    try:
        detected = tuple(FaceDetector().detect(v2_output_path))
        if len(detected) != expected_count:
            return (), True

        # FaceDetector returns normalized coordinates on the exact saved V2
        # canvas; no second source-to-print transform is needed here.
        mapped = _expand_normalized_face_regions(detected)
        if len(mapped) != expected_count:
            return (), True
        return mapped, False
    except Exception:
        # An uncertain secondary detection must never make the fusion mask
        # smaller than the face region that GFPGAN may already have changed.
        return (), True


class NiyomSilpCoreAdapter:
    """Compatibility adapter for the NiyomSilp independently orchestrated PyTorch/CUDA core.

    The AI processing parameters preserve the previously validated image output:
      - NiyomSilp DeviceManager
      - NiyomSilp EngineManager
      - NiyomSilp RealESRGANEngine
      - RealESRGAN_x4plus.pth
      - CUDA tile=256 / FP32 when NVIDIA CUDA is available
      - 8x = 4x pass + 2x pass
      - V2-only, slider-controlled graphic finishing before face restoration

    This class only adapts the engine to the V2 UI API and preserves the
    existing RGB/CMYK/ICC export stage.
    """

    def __init__(self):
        self.engine_manager = EngineManager()
        self.face_module = FaceProtectionModule()
        # app_v2 historically checks pipeline.ai.available; keep that API.
        self.ai = self

    @property
    def available(self) -> bool:
        try:
            return model_path().is_file()
        except Exception:
            return False

    def selected_model_available(self, model_name: str = "real_esrgan") -> bool:
        """Check the chosen model, not an unrelated mandatory ESRGAN weight.

        This lightweight preflight checks availability for the selected V2 engine;
        a checkpoint on disk does not by itself prove licensed inference.
        """
        if model_name == "real_esrgan":
            return self.available
        if model_name == "v2_swinir_pre":
            try:
                from .v211_swinir_preprocess import swinir_checkpoint_path
                return self.available and swinir_checkpoint_path().is_file()
            except (OSError, RuntimeError):
                return False
        if model_name in ("v2_nafnet_deblur", "v2_nafnet_photo_only"):
            # An arbitrary file called NAFNet-GoPro-width64.pth is NOT a
            # valid model. Verify the expected full SHA256 before enabling
            # optional photo deblur in the UI; do not allow a late crash.
            try:
                if not self.available:
                    return False
                from .v211_nafnet_deblur import (
                    nafnet_checkpoint_path, verify_nafnet_checkpoint
                )
                verify_nafnet_checkpoint(nafnet_checkpoint_path())
                return True
            except (OSError, RuntimeError, ValueError):
                return False
        if model_name == "v2_hat_assist":
            # HAT is an optional local-only assist. Require the accepted V2
            # model, the exact pinned checkpoint hash, and the packaged loader.
            # No HAT weights are downloaded or bundled by this preflight.
            try:
                if not self.available:
                    return False
                from .v211_hat_engine import checkpoint_path, validate_checkpoint
                validate_checkpoint(checkpoint_path())
                from spandrel import ImageModelDescriptor, ModelLoader
                return ImageModelDescriptor is not None and ModelLoader is not None
            except (ImportError, OSError, RuntimeError, ValueError):
                return False
        raise ValueError("V2.1.1: unknown photo model: " + str(model_name))

    def default_device(self):
        return self.engine_manager.device_manager.get_default_device()

    def create_job_engine(self, settings):
        selected_model = getattr(settings, "v211_photo_model", "real_esrgan")
        if selected_model == "v2_hat_assist":
            # Keep V2 as the primary image model. HAT contributes only bounded
            # high-frequency detail; GFPGAN and the automatic four-engine
            # bridge still run later in the existing V2 pipeline.
            from .v211_hat_engine import HATModelEngine
            from .v211_hat_assist import HATAssistEngine
            v2_engine = self.engine_manager.create_engine(settings.device)
            base = v2_engine
            if getattr(settings, "graphic_ai", False) and settings.text_graphic_boost > 0:
                from .v21_graphics_ai import GraphicDetailEngine
                base = GraphicDetailEngine(
                    base, settings.text_graphic_boost / 100.,
                    settings.face_regions if settings.face_protection else ()
                )
            try:
                assist = HATModelEngine(v2_engine.selected)
                return HATAssistEngine(
                    base, assist,
                    strength=float(getattr(settings, "v211_hat_assist_strength", 0.85)),
                    protected_regions=(settings.face_regions if settings.face_protection else ())
                )
            except Exception as exc:
                # HAT is optional. If its checkpoint/loader/device initialization
                # fails, continue with the exact V2 engine so face restoration and
                # the automatic four-native-engine bridge still execute.
                _LOG.warning(
                    "Optional HAT Assist initialization failed; continuing with V2 (%s)",
                    type(exc).__name__,
                )
                return HATAssistEngine(
                    base, None,
                    strength=float(getattr(settings, "v211_hat_assist_strength", 0.85)),
                    protected_regions=(settings.face_regions if settings.face_protection else ()),
                    failure_type=type(exc).__name__,
                )
        if selected_model in ("v2_nafnet_deblur", "v2_nafnet_photo_only"):
            # Motion deblurring occurs on the original source, BEFORE the
            # approved V2 Real-ESRGAN upscaler and untouched GFPGAN face pass.
            # This is opt-in and never runs a second time on an 8x intermediate.
            from .v211_nafnet_deblur import (
                NAFNetGoProDeblurrer, blend_photo_deblur, blend_photo_only
            )
            from .v211_swinir_preprocess import PreRestoreV2Engine
            v2 = self.engine_manager.create_engine(settings.device)
            denoiser = NAFNetGoProDeblurrer(v2.selected)
            photo_only = selected_model == "v2_nafnet_photo_only"
            if photo_only:
                # Whole-image photograph benchmark uses one real receptive
                # field for <=192 source pixels; production uses bounded tiles.
                # Never apply this full transfer to mixed graphic artwork.
                denoiser.upsampler.tile_size = 192
                denoiser.upsampler.tile_pad = 32
            return PreRestoreV2Engine(
                v2, denoiser,
                strength=float(getattr(settings,
                                       "v211_nafnet_photo_strength" if photo_only
                                       else "v211_nafnet_pre_strength",
                                       1.0 if photo_only else .85)),
                protected_regions=(settings.face_regions
                                   if settings.face_protection else ()),
                blend_callback=(blend_photo_only if photo_only
                                else blend_photo_deblur),
            )
        elif selected_model == "v2_swinir_pre":
            # A distinct, 1x neural denoiser prepares source photographs
            # BEFORE the exact accepted V2 upscaler. Selected faces/text
            # regions are protected; V2 GFPGAN still runs afterward.
            from .v211_swinir_preprocess import SwinIRColorDenoiser, PreRestoreV2Engine
            v2_engine = self.engine_manager.create_engine(settings.device)
            if (getattr(settings, "graphic_ai", False)
                    and settings.text_graphic_boost > 0):
                from .v21_graphics_ai import GraphicDetailEngine
                graphics = GraphicDetailEngine(
                    v2_engine, settings.text_graphic_boost / 100.,
                    settings.face_regions if settings.face_protection else ()
                )
            else:
                graphics = v2_engine
            denoiser = SwinIRColorDenoiser(v2_engine.selected)
            return PreRestoreV2Engine(
                graphics, denoiser,
                strength=float(getattr(settings, "v211_swinir_pre_strength", .70)),
                protected_regions=(settings.face_regions
                                   if settings.face_protection else ()),
            )
        elif selected_model == "real_esrgan":
            engine = self.engine_manager.create_engine(settings.device)
        else:
            raise ValueError("V2.1.1: unknown photo model: " + str(selected_model))
        if (getattr(settings, "graphic_ai", False)
                and settings.text_graphic_boost > 0):
            from .v21_graphics_ai import GraphicDetailEngine
            engine = GraphicDetailEngine(engine, settings.text_graphic_boost / 100.,
                settings.face_regions if settings.face_protection else ())
        return engine

    @staticmethod
    def _model_scale_for_dimensions(width: int, height: int, target_size: tuple[int, int]) -> int:
        required = max(target_size[0] / width, target_size[1] / height)
        return 2 if required <= 2 else (4 if required <= 4 else 8)

    @staticmethod
    def selected_model_scale(value) -> int:
        requested = parse_scale(value)
        return 1 if requested == 1 else (2 if requested <= 2 else (4 if requested <= 4 else 8))

    @staticmethod
    def _mapped_progress(progress: ProgressFn, lo: int, hi: int, label: str):
        def callback(value: int):
            if progress:
                mapped = lo + round((hi - lo) * max(0, min(100, value)) / 100)
                progress(mapped, label)
        return callback

    def process(
        self,
        input_path: str | Path,
        output_path: str | Path,
        settings: EnhanceSettings,
        progress: ProgressFn = None,
        cancel: CancelFn = None,
        use_ai: bool = True,
    ) -> dict:
        src = Path(input_path)
        dst = Path(output_path)

        if cancel and cancel():
            raise InterruptedError("Processing stopped by user")

        source_size = image_size(src)
        model_scale = self.selected_model_scale(settings.ai_scale)
        if settings.print_width is not None or settings.print_height is not None:
            if (settings.print_width is None or settings.print_height is None or
                    not all(math.isfinite(n) and n > 0 for n in
                            (settings.print_width, settings.print_height, settings.dpi))):
                raise ValueError("กรุณาใส่ความกว้าง ความสูง และ DPI เป็นค่าบวกที่มีขอบเขต")
            try:
                target_size = print_pixels(
                    settings.print_width,
                    settings.print_height,
                    settings.print_unit,
                    settings.dpi,
                )
            except OverflowError as exc:
                raise ValueError("ขนาดงานเกินช่วงตัวเลขที่ระบบไฟล์ภาพรองรับ") from exc
            if getattr(settings, "v21_v2_quality_baseline", False) and model_scale > 1:
                # Accepted V2 chose AI passes from physical output pixel size;
                # a 4x model + later interpolation caused V2.1 quality loss
                # when the requested print was 5x or larger.
                # Explicit 1x still means no AI for test/CLI users.
                model_scale = self._model_scale_for_dimensions(
                    source_size[0], source_size[1], target_size
                )
        else:
            requested_scale = parse_scale(settings.ai_scale)
            target_size = (
                source_size[0] * requested_scale,
                source_size[1] * requested_scale,
            )

        validate_export(dst, target_size, settings)

        # Operator visually rejected the old LR-guided red-ink experiment:
        # black/blue stains remain in SALE 30 and true glyph quality regresses.
        # Do not let an internal flag accidentally ship this bad candidate.
        if getattr(settings, "v211_source_guided_ink", False):
            raise RuntimeError(
                "V2.1.1 Source-Ink ไม่ผ่านการตรวจคุณภาพภาพจริง "
                "โปรดใช้ V2 เดิม หรือโหมดข้อความต้นฉบับที่ยืนยันแล้ว"
            )

        # PRINT-IMAGE-ONLY CONTRACT: The owner wants raster recovery, never
        # rewriting/overlaying letters or prices, in any script or font.
        # Fail closed even if a stale GUI/CLI supplies legacy text regions.
        if getattr(settings, "v211_verified_text_regions", ()):
            raise ValueError(
                "V2.1.1 image-only enhancement forbids text replacement or overlays"
            )

        # V2.1.1 research-only photo NAFNet must never touch already-sharp
        # photographs, RGBA logo cutouts, or unconfirmed face selections.
        # Decide before creating AI weights or disk-backed print rasters.
        from .v211_blur_gate import select_photo_restoration
        settings, photo_preflight = select_photo_restoration(
            settings, src, use_ai=use_ai, model_scale=model_scale
        )
        if photo_preflight and photo_preflight["actual_model"] == "real_esrgan":
            if progress:
                progress(1, "Photo AI ไม่เหมาะกับภาพนี้ — ใช้ V2 เดิมเพื่อรักษาคุณภาพ")

        if needs_streaming(source_size, target_size, model_scale if use_ai else 1):
            # Text redrawing was rejected at preflight for ALL image sizes.
            # Large-format image enhancement remains available unchanged.
            if getattr(settings, "v211_source_guided_ink", False):
                raise RuntimeError(
                    "V2.1.1 Source Ink เป็นโหมดวิจัยขนาดเล็กเท่านั้น "
                    "ยังไม่ผ่านการทดสอบงานไวนิลใหญ่ กรุณาปิดโหมดนี้และใช้ V2"
                )
            large_result = process_large(
                self, src, dst, settings, source_size, target_size,
                model_scale, progress, cancel, use_ai, complete_progress=False
            )
            if photo_preflight is not None:
                large_result["photo_preflight"] = photo_preflight

            # V2's disk-tile path completes and saves the accepted raster first.
            # The optional four-engine bridge now prepares its own seed/reference
            # and QA crop with libvips when either raster exceeds 18 MP; V2 remains
            # the master and the bridge still fails closed on unsupported limits.
            if use_ai and model_scale > 1:
                from .v211_four_engine_bridge import (
                    maybe_run_four_engine_assist, map_protected_effect_regions,
                )
                raw_face_info = large_result.get("face_protection") or {}
                if hasattr(raw_face_info, "as_dict"):
                    raw_face_info = raw_face_info.as_dict()
                face_info = dict(raw_face_info) if isinstance(raw_face_info, dict) else {}
                # The large-image adapter may return a legacy face dictionary
                # without its enabled flag. The UI setting is authoritative:
                # explicit opt-out allows normal auxiliary fusion; requested
                # but incomplete face protection preserves the accepted V2 raster.
                face_info.setdefault(
                    "enabled", bool(getattr(settings, "face_protection", False))
                )
                mapped_faces, preserve_all_v2_faces = _four_engine_face_guard(
                    dst, face_info, getattr(settings, "face_regions", None),
                    source_size, target_size, settings.resize_mode,
                )
                try:
                    mapped_effect_regions = map_protected_effect_regions(
                        getattr(settings, "v211_protected_effect_regions", ()),
                        source_size, target_size, settings.resize_mode,
                    )
                except (TypeError, ValueError, OverflowError):
                    # V2 is already durably saved. An invalid/unmappable effect
                    # ROI must not let the large-image bridge alter styled text.
                    large_result["four_engine_research"] = {
                        "status": "styled_effect_protection_v2_only",
                        "reason": "effect_region_mapping_failed",
                        "v2_output_preserved": True,
                        "quality_certified": False,
                    }
                else:
                    large_result["four_engine_research"] = maybe_run_four_engine_assist(
                        src, dst, use_ai=use_ai, cancel=cancel,
                        protected_regions=mapped_faces,
                        protected_effect_regions=mapped_effect_regions,
                        preserve_all_v2_faces=preserve_all_v2_faces,
                        progress=progress,
                        resize_mode=settings.resize_mode,
                    )
            else:
                large_result["four_engine_research"] = None

            if progress:
                progress(100, "เสร็จแล้ว")
            return large_result

        # Only small images reach Pillow. Large masters must use libvips for
        # RGB and alpha, without allocating a full RGBA canvas or triggering
        # Pillow's decompression-bomb guard on legitimate print files.
        with Image.open(src) as source_image:
            oriented = ImageOps.exif_transpose(source_image)
            # Pixel operations and native upscalers do not perform a colour
            # space transform. Keep the source ICC bytes attached to the V2
            # raster so the durable PNG and the later four-engine QA path do
            # not silently become untagged RGB.
            source_icc_profile = _rgb_png_compatible_icc(
                oriented.info.get("icc_profile"), oriented.mode
            )
            has_alpha = "A" in oriented.getbands() or "transparency" in oriented.info
            source_alpha = oriented.convert("RGBA").getchannel("A").copy() if has_alpha else None

        if progress:
            progress(2, "Prepare / Analyze")

        if not use_ai or model_scale <= 1:
            with Image.open(src) as im:
                output = ImageOps.exif_transpose(im).convert("RGB")
        else:
            engine = self.create_job_engine(settings)

            with tempfile.TemporaryDirectory(prefix="niyomsil_core_") as td:
                td = Path(td)
                final_ai = td / "core_final.png"
                src_for_ai = src
                if source_alpha is not None:
                    # Keep visible RGB and the entire source alpha pixel-identical.
                    # Only replace the hidden RGB near zero-alpha cutout pixels
                    # before AI, which otherwise interpolates dark matte halos.
                    from .v2_alpha_edges import bleed_transparent_rgb
                    with Image.open(src) as raw:
                        oriented = ImageOps.exif_transpose(raw).convert("RGBA")
                        rgba = np.asarray(oriented)
                        clean = bleed_transparent_rgb(
                            rgba[..., :3].copy(), rgba[..., 3].copy()
                        )
                    src_for_ai = td / "alpha_safe_source.png"
                    Image.fromarray(clean, "RGB").save(src_for_ai)

                if model_scale == 8:
                    stage4 = td / "core_4x.png"
                    if progress:
                        progress(10, "NiyomSilp Design Engine · pass 1/2 · 4x")
                    engine.enhance(
                        src_for_ai,
                        stage4,
                        scale=4,
                        progress_callback=self._mapped_progress(
                            progress, 12, 48, "NiyomSilp Design Engine · pass 1/2 · 4x"
                        ),
                        cancel_check=cancel,
                    )
                    if cancel and cancel():
                        raise InterruptedError("Processing stopped by user")
                    if progress:
                        progress(48, "NiyomSilp Design Engine · pass 2/2 · 2x")
                    # Pre-restoration is source-only. Do NOT denoise the
                    # already-upscaled 4x image during the second 8x pass.
                    followup_engine = (engine.next_pass_engine()
                                       if hasattr(engine, "next_pass_engine") else engine)
                    followup_engine.enhance(
                        stage4,
                        final_ai,
                        scale=2,
                        progress_callback=self._mapped_progress(
                            progress, 48, 82, "NiyomSilp Design Engine · pass 2/2 · 2x"
                        ),
                        cancel_check=cancel,
                    )
                else:
                    if model_scale not in (2, 4):
                        raise ValueError("NiyomSilp Design Engine รองรับ AI Scale 2x / 4x / 8x")
                    if progress:
                        progress(10, f"NiyomSilp Design Engine · {model_scale}x")
                    engine.enhance(
                        src_for_ai,
                        final_ai,
                        scale=model_scale,
                        progress_callback=self._mapped_progress(
                            progress, 12, 82, f"NiyomSilp Design Engine · {model_scale}x"
                        ),
                        cancel_check=cancel,
                    )

                with Image.open(final_ai) as im:
                    output = im.convert("RGB").copy()

        if source_alpha is not None:
            output.putalpha(source_alpha.resize(output.size, Image.Resampling.LANCZOS))

        if cancel and cancel():
            raise InterruptedError("Processing stopped by user")

        # Finish graphics before face restoration so successful/failed automatic
        # detection never disables text cleanup. Selected face ROIs are excluded.
        if use_ai and model_scale > 1:
            if progress:
                progress(83, "Refine Text / Graphic Edges")
            output = refine_sign_edges(
                output, settings=settings,
                protected_regions=(settings.face_regions if settings.face_protection else None),
            )

        # Retouch before free resizing: detector and facial geometry see the
        # original aspect ratio. Final resizing transforms the whole image once.
        face_info = {
            "enabled": bool(getattr(settings, "face_protection", False)),
            "applied": False,
            "face_count": 0,
            "mode": getattr(settings, "face_mode", "protect"),
            "strength": int(getattr(settings, "face_strength", 35)),
            "skipped_reason": None,
        }
        if use_ai and face_info["enabled"]:
            try:
                selected_device = (self.engine_manager.device_manager.get_default_device()
                                   if settings.device == "AUTO" else
                                   self.engine_manager.device_manager.get_device(settings.device))
                device_id = getattr(selected_device, "device_id", "cpu")

                def face_progress(value, message):
                    if progress:
                        progress(84 + round(10 * max(0, min(100, value)) / 100), message)

                from .face_module.detection import map_regions
                regions = settings.face_regions
                if regions is not None:
                    regions = map_regions(regions, source_size, output.size, settings.resize_mode)
                protected, face_result = self.face_module.apply(
                    output,
                    device_name=device_id,
                    mode=face_info["mode"],
                    strength=face_info["strength"],
                    regions=regions,
                    source_path=src,
                    source_regions=settings.face_regions,
                    resize_mode=settings.resize_mode,
                    progress=face_progress,
                    cancel=cancel,
                )
                output = protected
                if source_alpha is not None:
                    output = output.convert("RGBA")
                    output.putalpha(source_alpha.resize(output.size, Image.Resampling.LANCZOS))
                face_info = face_result.as_dict()
            except InterruptedError:
                raise
            except Exception as exc:
                # Face Protection is optional by design. If it fails, keep the
                # unmodified core result instead of failing or altering the job.
                face_info["skipped_reason"] = f"Face Protect ข้ามการทำงาน: {exc}"
                if progress:
                    progress(94, "Face Protect ข้าม — ใช้ผลจาก NiyomSilp Design Engine เดิม")

        from .v211_face_contract import enforce_requested_face_restoration
        enforce_requested_face_restoration(
            settings, face_info, use_ai=use_ai, model_scale=model_scale
        )

        if cancel and cancel():
            raise InterruptedError("Processing stopped by user")

        # Keep the existing fit behavior when locked; free sizing stretches the image.
        if output.size != target_size:
            if progress:
                progress(95, f"Final Resize · {target_size[0]:,} × {target_size[1]:,}")
            if settings.resize_mode == "stretch":
                output = output.resize(target_size, Image.Resampling.LANCZOS)
            else:
                contained = ImageOps.contain(
                    output,
                    target_size,
                    method=Image.Resampling.LANCZOS,
                )
                canvas = Image.new("RGBA" if source_alpha is not None else "RGB", target_size,
                                   (0, 0, 0, 0) if source_alpha is not None else "white")
                canvas.paste(
                    contained,
                    (
                        (target_size[0] - contained.width) // 2,
                        (target_size[1] - contained.height) // 2,
                    ),
                )
                output = canvas

        if cancel and cancel():
            raise InterruptedError("Processing stopped by user")

        # The accepted V2 raster is saved first. The optional four-engine
        # bridge runs only against that durable PNG and can create a separate
        # QA sidecar; it never changes the in-memory or on-disk V2 deliverable.
        four_engine_evidence = None
        if progress:
            progress(96, "Save Output")

        dst.parent.mkdir(parents=True, exist_ok=True)

        # RGB PNG stays pixel-identical to the final core result. CMYK/ICC and
        # alternate file formats are export-only operations after AI processing.
        if settings.color_mode.upper() == "RGB" and dst.suffix.lower() == ".png":
            png_options = {
                "dpi": (settings.dpi, settings.dpi),
                "compress_level": 3,
            }
            if source_icc_profile:
                png_options["icc_profile"] = source_icc_profile
            else:
                # Pillow Image.convert() copies the source info dictionary.
                # Remove a stale CMYK/Lab ICC inherited by RGB pixel samples.
                output.info.pop("icc_profile", None)
            output.save(dst, format="PNG", **png_options)
        else:
            # Pass transparency as an explicit channel. Treating an RGBA
            # ndarray as RGB silently dropped or misread alpha in TIFF export.
            # save_image preserves it for RGB TIFF and composites it over
            # white before CMYK ICC conversion, JPEG or PDF export.
            if "A" in output.getbands():
                export_pixels = np.asarray(output.convert("RGB"))
                export_alpha = np.asarray(output.getchannel("A"))
            else:
                export_pixels = np.asarray(output.convert("RGB"))
                export_alpha = None
            save_image(
                export_pixels,
                dst,
                alpha=export_alpha,
                dpi=settings.dpi,
                color_mode=settings.color_mode,
                icc_profile_path=settings.icc_profile_path,
            )

        # Four native engines are now launched only AFTER the accepted V2 file
        # is safely written. Their result is a distinct local QA sidecar, never
        # a replacement for V2. Unsupported scale/format and cancellation are
        # reported without undoing the completed V2 export.
        if use_ai and model_scale > 1:
            from .v211_four_engine_bridge import (
                maybe_run_four_engine_assist, map_protected_effect_regions,
            )
            # Map explicit or automatically detected GFPGAN faces to the
            # exact final V2 canvas. If the automatic detector cannot reproduce
            # the same face count, keep the entire V2 raster as the safe result.
            mapped_faces, preserve_all_v2_faces = _four_engine_face_guard(
                dst, face_info, getattr(settings, "face_regions", None),
                source_size, target_size, settings.resize_mode,
            )
            try:
                mapped_effect_regions = map_protected_effect_regions(
                    getattr(settings, "v211_protected_effect_regions", ()),
                    source_size, target_size, settings.resize_mode,
                )
            except (TypeError, ValueError, OverflowError):
                # V2 is already safely saved. Unknown styled-effect geometry
                # fails closed: do not launch native engines or publish a QA sidecar.
                four_engine_evidence = {
                    "status": "styled_effect_protection_v2_only",
                    "reason": "effect_region_mapping_failed",
                    "v2_output_preserved": True,
                    "quality_certified": False,
                }
            else:
                four_engine_evidence = maybe_run_four_engine_assist(
                    src, dst, use_ai=use_ai, cancel=cancel,
                    protected_regions=mapped_faces,
                    protected_effect_regions=mapped_effect_regions,
                    preserve_all_v2_faces=preserve_all_v2_faces,
                    progress=progress,
                    resize_mode=settings.resize_mode,
                )

        if progress:
            progress(100, "เสร็จแล้ว")

        device_name = "CPU"
        try:
            if self.engine_manager.engine is not None:
                device_name = self.engine_manager.engine.device_name()
            else:
                device_name = self.engine_manager.device_manager.get_default_device().name
        except Exception:
            pass

        hat_assist_status = None
        hat_assist_failure_type = None
        if (use_ai and model_scale > 1
                and getattr(settings, "v211_photo_model", "real_esrgan") == "v2_hat_assist"):
            hat_assist_status = (
                getattr(engine, "hat_assist_status", None)
                or getattr(engine, "_v211_hat_assist_status", "enabled")
            )
            hat_assist_failure_type = (
                getattr(engine, "hat_failure_type", None)
                or getattr(engine, "_v211_hat_failure_type", None)
            )

        return {
            "input": str(src),
            "output": str(dst),
            "original_size": source_size,
            "output_size": output.size,
            "ai_available": True,
            "ai_scale": model_scale,
            "requested_ai_scale": settings.ai_scale,
            "processing_mode": "memory",
            "dpi": settings.dpi,
            "device": device_name,
            "engine": "NiyomSilp Design Engine",
            "model": (
                "V2 RealESRGAN_x4plus + NAFNet photo-only deblur"
                if getattr(settings, "v211_photo_model", "real_esrgan") == "v2_nafnet_photo_only" and use_ai and model_scale > 1
                else "V2 RealESRGAN_x4plus + NAFNet GoPro deblur"
                if getattr(settings, "v211_photo_model", "real_esrgan") == "v2_nafnet_deblur" and use_ai and model_scale > 1
                else "V2 RealESRGAN_x4plus + SwinIR pre-denoise"
                if getattr(settings, "v211_photo_model", "real_esrgan") == "v2_swinir_pre" and use_ai and model_scale > 1
                else "V2 RealESRGAN_x4plus + HAT Assist"
                if getattr(settings, "v211_photo_model", "real_esrgan") == "v2_hat_assist" and use_ai and model_scale > 1 and hat_assist_status == "enabled"
                else "V2 RealESRGAN_x4plus (HAT fallback)"
                if getattr(settings, "v211_photo_model", "real_esrgan") == "v2_hat_assist" and use_ai and model_scale > 1
                else "RealESRGAN_x4plus"
            ),
            "graphic_ai_model": ("RealESRGAN_x4plus_anime_6B" if use_ai and model_scale > 1 and getattr(settings, "graphic_ai", False) and settings.text_graphic_boost > 0 else None),
            "runtime": "PyTorch",
            "face_protection": face_info,
            "photo_preflight": photo_preflight,
            "hat_assist_status": hat_assist_status,
            "hat_assist_failure_type": hat_assist_failure_type,
            "four_engine_research": four_engine_evidence,
            "verified_exact_text": None,  # image-only: no raster text rewriting
        }
