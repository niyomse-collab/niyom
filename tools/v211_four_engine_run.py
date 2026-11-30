"""Run the four configured AI engines on one image in the V2.1.1 research branch.

Default configuration requires installed real engine executables and checkpoints.
No downloaded or simulated model is silently substituted.
"""
from __future__ import annotations

import argparse
import json
import hashlib
import inspect
import os
import tempfile
import warnings
import zlib
from pathlib import Path

from PIL import Image
from typing import Callable

from tools.v211_four_engine_coordinator import run_candidates
from tools.v211_four_engine_subprocess import ENGINES, EngineCommand, make_processors
from tools.v211_gpu_process_telemetry import NvmlProcessProbe
from tools.v211_real_engine_manifest import load_real_engine_manifest
from tools.v211_three_engine_priority_preview import PRIMARY_ENGINES, select_three_engine_preview
from tools.v211_four_engine_fusion import (
    MAX_STREAMED_PIXELS,
    MAX_STREAMED_ROW_BYTES,
    _open_fusion_image,
    fuse_four_engine_details,
)
from tools.v211_four_engine_tiled_inference import run_tiled_candidates


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


MAX_FOUR_ENGINE_PIXELS = 18_000_000

# Research-only injected commands may target 2x or 4x. The pinned official
# four-engine manifest is fixed at native 2x for every CLI (NCNN -s 2 and
# Anime4KCPP -f 2). The application bridge maps requested print scales onto a
# half-target seed before invoking this native 2x pass.
SUPPORTED_FUSION_SCALES = (2, 4)
OFFICIAL_NATIVE_SCALE = 2


def _header_pixel_count(path: Path) -> int:
    """Preflight dimensions and raster mode without decoding customer pixels."""
    path = Path(path)
    if path.suffix.lower() == ".png":
        # Large PNGs use a header-only metadata shell. Pillow raises its
        # process-wide DecompressionBombError before libvips can open a
        # legitimate >178 MP raster, even when only mode is requested.
        width, height = _header_image_size(path)
        with _open_fusion_image(path) as image:
            if image.mode not in ("RGB", "RGBA"):
                raise ValueError("four-engine source must be RGB or RGBA")
        return width * height
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                if image.mode not in ("RGB", "RGBA"):
                    raise ValueError("four-engine source must be RGB or RGBA")
                return image.width * image.height
    except Image.DecompressionBombError:
        # The file is certainly beyond this research path's 18 MP ceiling.
        return MAX_FOUR_ENGINE_PIXELS + 1


def _validate_reference_contract(source: Path, reference: Path) -> None:
    """Reject source/V2 mode or ICC mismatches without decoding large PNGs."""
    with _open_fusion_image(source) as source_image, _open_fusion_image(reference) as v2_image:
        if source_image.mode not in ("RGB", "RGBA"):
            raise ValueError("four-engine source must be RGB or RGBA")
        if v2_image.mode not in ("RGB", "RGBA"):
            raise ValueError("V2 reference must be RGB or RGBA")
        if source_image.mode != v2_image.mode:
            raise ValueError("V2 reference mode differs from native source")
        if source_image.info.get("icc_profile") != v2_image.info.get("icc_profile"):
            raise ValueError("V2 reference ICC differs from native source")


def _header_image_size(path: Path) -> tuple[int, int]:
    """Read raster geometry without decoding pixels or trusting a caller size."""
    path = Path(path)
    if path.suffix.lower() == ".png":
        with path.open("rb") as stream:
            header = stream.read(33)
        if (len(header) != 33 or header[:8] != b"\x89PNG\r\n\x1a\n"
                or int.from_bytes(header[8:12], "big") != 13
                or header[12:16] != b"IHDR"):
            raise ValueError("V2 reference PNG header is invalid")
        if (zlib.crc32(header[12:29]) & 0xFFFFFFFF) != int.from_bytes(header[29:33], "big"):
            raise ValueError("V2 reference PNG IHDR checksum is invalid")
        width = int.from_bytes(header[16:20], "big")
        height = int.from_bytes(header[20:24], "big")
        if width < 1 or height < 1:
            raise ValueError("V2 reference PNG dimensions are invalid")
        return width, height
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                return image.size
    except Image.DecompressionBombError:
        return (MAX_FOUR_ENGINE_PIXELS + 1, 1)


_NCNN_ENGINES = ("real_esrgan", "waifu2x", "real_cugan")
_SAFE_ERROR_CLASSES = {
    "vulkan_initialization_failed",
    "windows_access_violation",
    "timeout",
    "missing_output",
    "output_validation_failed",
    "vram_budget_exceeded",
    "vram_telemetry_unavailable",
    "engine_failed",
}


def _safe_execution_record(record: dict | None) -> dict | None:
    """Keep only non-sensitive process facts in the local QA report."""
    if not isinstance(record, dict):
        return None
    allowed = (
        "status", "process_started", "pid", "exit_code",
        "process_elapsed_ms", "elapsed_ms_total", "failure_type",
        "tile_count", "tile_process_count", "tile_process_elapsed_ms_total",
        "tile_seam_count", "tile_seam_max_channel_delta",
        "max_input_tile_width", "max_input_tile_height", "max_input_tile_pixels",
        "max_output_tile_width", "max_output_tile_height", "max_output_tile_pixels",
        "tile_process_scope",
        "pre_launch_vram", "pre_launch_vram_checks", "pre_launch_vram_min_free_mib",
        "runtime_device_use_verified", "runtime_device_process_count",
        "runtime_device_verified_process_count", "runtime_device_all_processes_verified",
        "runtime_device_sample_count", "runtime_device_probe_status",
        "runtime_device_probe_error_type", "runtime_device_probe_conflict",
        "runtime_device_evidence_source",
        "runtime_device_nvml_memory_verified_process_count",
        "runtime_device_wddm_pdh_verified_process_count",
        "runtime_device_wddm_only_verified_process_count",
        "runtime_gpu_engine_min_sample_count",
        "runtime_gpu_engine_min_active_sample_count",
        "runtime_gpu_engine_max_utilization_percent",
        "runtime_gpu_engine_adapter_luid_match",
        "runtime_gpu_engine_adapter_luid",
        "runtime_adapter_name",
        "runtime_adapter_index", "runtime_adapter_backend_apis",
        "runtime_vram_guard_enabled", "runtime_vram_guard_status",
        "runtime_vram_sample_count", "runtime_vram_peak_used_mib",
        "runtime_vram_min_free_mib", "runtime_vram_max_allowed_device_used_mib",
        "runtime_vram_max_device_used_mib",
        "runtime_vram_reserve_mib", "runtime_vram_budget_mib",
    )
    return {key: record[key] for key in allowed if key in record}


def _safe_error_summary(value: object) -> dict:
    """Retain only allowlisted error metadata; never trust a redaction marker."""
    if (
        isinstance(value, dict)
        and value.get("details_redacted") is True
        and isinstance(value.get("error_type"), str)
        and isinstance(value.get("error_class"), str)
    ):
        supplied_type = value["error_type"]
        error_type = (
            supplied_type
            if supplied_type.isascii()
            and supplied_type.isidentifier()
            and len(supplied_type) <= 64
            else "EngineError"
        )
        supplied_class = value["error_class"]
        error_class = (
            supplied_class
            if supplied_class in _SAFE_ERROR_CLASSES
            else "engine_failed"
        )
        # Preserve only a second allowlisted diagnostic signal when present.
        # Deliberately reconstruct the record instead of copying caller data:
        # extra keys may contain stderr, argv, or private paths.
        result = {
            "error_type": error_type,
            "error_class": error_class,
            "details_redacted": True,
        }
        secondary = value.get("secondary_error_class")
        if (
            isinstance(secondary, str)
            and secondary in _SAFE_ERROR_CLASSES
            and secondary != error_class
        ):
            result["secondary_error_class"] = secondary
        return result
    raw = str(value)
    prefix = raw.split(":", 1)[0].strip()
    error_type = (
        prefix
        if prefix.isascii() and prefix.isidentifier() and len(prefix) <= 64
        else "EngineError"
    )
    lowered = raw.casefold()
    # Keep explicit loader failures distinct from native process exit statuses.
    # 0xC0000005 is the Windows STATUS_ACCESS_VIOLATION code; its presence is
    # evidence about the process exit, not proof that the NVIDIA driver caused it.
    vulkan_initialization = any(token in lowered for token in (
        "vkcreateinstance failed",
        "vulkan unavailable",
        "no vulkan device",
        "vulkan device not found",
    ))
    windows_access_violation = any(token in lowered for token in (
        "0xc0000005",
        "-1073741819",
        "3221225477",
        "access violation",
    ))
    if vulkan_initialization:
        error_class = "vulkan_initialization_failed"
    elif windows_access_violation:
        error_class = "windows_access_violation"
    elif "runtime vram reserve breached" in lowered:
        error_class = "vram_budget_exceeded"
    elif "runtime vram telemetry unavailable" in lowered:
        error_class = "vram_telemetry_unavailable"
    elif "timed out" in lowered or "timeout" in lowered:
        error_class = "timeout"
    elif "no usable output" in lowered or "produced no output" in lowered:
        error_class = "missing_output"
    elif "icc" in lowered or "alpha" in lowered or "dimension" in lowered:
        error_class = "output_validation_failed"
    else:
        error_class = "engine_failed"
    result = {
        "error_type": error_type,
        "error_class": error_class,
        "details_redacted": True,
    }
    # A native process can report a Vulkan loader failure and then terminate
    # with STATUS_ACCESS_VIOLATION. Retain both allowlisted signals without
    # exposing stderr, command arguments, or local paths.
    if vulkan_initialization and windows_access_violation:
        result["secondary_error_class"] = "windows_access_violation"
    return result


def _privacy_safe_report(report: dict) -> dict:
    """Create a shareable report without local paths or native stderr."""
    safe = dict(report)
    candidate_paths = safe.pop("candidates", {})
    if isinstance(candidate_paths, dict):
        safe["candidate_files"] = {
            str(name): Path(path).name
            for name, path in candidate_paths.items()
        }
    failures = safe.get("failures")
    if isinstance(failures, dict):
        safe["failures"] = {
            str(name): _safe_error_summary(value)
            for name, value in failures.items()
        }
    for key in ("priority_preview_error", "fusion_error"):
        if key in safe:
            safe[key] = _safe_error_summary(safe[key])
    for key in ("three_engine_priority_preview", "four_engine_fusion"):
        detail = safe.get(key)
        if isinstance(detail, dict) and "output" in detail:
            detail = dict(detail)
            output = detail.pop("output")
            detail["output_filename"] = Path(str(output)).name
            detail["output_location"] = "local_only"
            safe[key] = detail
    return safe


def _option_value(argv: tuple[str, ...], flags: tuple[str, ...]) -> str | None:
    for index, token in enumerate(argv[:-1]):
        if token in flags:
            return argv[index + 1]
    return None


def _configured_device_selection(engine: str, command: EngineCommand) -> dict:
    """Record only backend/index flags passed to the CLI, never adapter usage."""
    argv = tuple(str(item) for item in command.argv[1:])
    if engine in _NCNN_ENGINES:
        raw_index = _option_value(argv, ("-g", "--gpu"))
        try:
            index = int(raw_index) if raw_index is not None else None
        except (TypeError, ValueError):
            index = None
        return {
            "backend": "ncnn_vulkan",
            "device_index": index,
            "explicitly_configured": raw_index is not None and index is not None,
            "actual_adapter_verified": False,
        }
    raw_backend = _option_value(argv, ("-p", "--processor"))
    raw_index = _option_value(argv, ("-d", "--device"))
    try:
        index = int(raw_index) if raw_index is not None else None
    except (TypeError, ValueError):
        index = None
    return {
        "backend": raw_backend or "auto",
        "device_index": index,
        "explicitly_configured": raw_backend in ("cuda", "opencl") and index is not None,
        "actual_adapter_verified": False,
    }


def _restore_candidate_rgba_from_v2(candidate_path: Path, v2_reference: Path) -> None:
    """Bind a small-job RGBA candidate to the exact accepted V2 alpha/metadata.

    Native CLI wrappers restore alpha from their input seed. For small jobs the
    seed is downsampled from V2 alpha, so resizing that alpha back to target
    dimensions is not pixel-identical to the accepted V2 alpha. Fusion requires
    exact V2 alpha; restore it here before candidate hashing/fusion. Large jobs
    already copy alpha from V2 tile-by-tile in the disk-backed inference path.
    """
    candidate_path = Path(candidate_path)
    v2_reference = Path(v2_reference)
    if candidate_path.resolve() == v2_reference.resolve():
        raise ValueError("candidate may not overwrite the accepted V2 reference")
    if candidate_path.suffix.lower() != ".png":
        raise ValueError("RGBA candidate alpha restoration requires PNG")
    with Image.open(candidate_path) as candidate, Image.open(v2_reference) as reference:
        if candidate.mode != "RGBA" or reference.mode != "RGBA":
            raise ValueError("small RGBA candidate and V2 reference must both be RGBA")
        if candidate.size != reference.size:
            raise ValueError("candidate dimensions differ from accepted V2 reference")
        if candidate.info.get("icc_profile") != reference.info.get("icc_profile"):
            raise ValueError("candidate ICC differs from accepted V2 reference")
        candidate.load()
        reference.load()
        restored = candidate.convert("RGBA")
        restored.putalpha(reference.getchannel("A").copy())
        metadata = {
            key: reference.info[key]
            for key in ("icc_profile", "dpi")
            if key in reference.info
        }
    fd, temporary_name = tempfile.mkstemp(
        prefix=".v211_v2_alpha_", suffix=".png", dir=candidate_path.parent
    )
    os.close(fd)
    temporary = Path(temporary_name)
    try:
        restored.save(temporary, format="PNG", **metadata)
        os.replace(temporary, candidate_path)
    finally:
        temporary.unlink(missing_ok=True)
        restored.close()


def run(source: Path, output_dir: Path, config: Path, size: tuple[int, int], *, real_engines: bool = True, v2_reference: Path | None = None, protected_regions: tuple = (), protected_effect_regions: tuple = (), preserve_all_v2_faces: bool = False, preserve_all_v2_effects: bool = False, cancel: Callable[[], bool] | None = None, progress_callback: Callable[[int, str], None] | None = None, pre_launch_check: Callable[[str], dict] | None = None) -> dict:
    source = Path(source)
    output_dir = Path(output_dir)
    # Never traverse a redirected path component: checking only output_dir
    # misses a symlink/junction in one of its parents (for example,
    # D:\\QA-link\\run pointing into an unrelated folder). Cleanup below owns
    # only sidecars inside a dedicated, non-redirected QA directory.
    try:
        for component in (output_dir, *output_dir.parents):
            is_junction = getattr(component, "is_junction", None)
            if component.is_symlink() or (
                callable(is_junction) and is_junction()
            ):
                raise RuntimeError(
                    "four-engine output path may not contain a symlink or junction"
                )
    except OSError as exc:
        raise RuntimeError(
            "four-engine output path could not be safely inspected"
        ) from exc
    if output_dir.exists() and not output_dir.is_dir():
        raise RuntimeError("four-engine output path is not a directory")
    # These candidate/preview/report paths are owned by this runner. Callers
    # may reuse an output directory; remove every stale raster before manifest,
    # GPU or native preflight so a blocked run cannot leave prior customer pixels
    # looking like output from the current invocation.
    if output_dir.is_dir():
        for name in (
            "real_esrgan.png",
            "waifu2x.png",
            "real_cugan.png",
            "anime4k.png",
            "three_engine_priority_preview.png",
            "four_engine_fused_preview.png",
            "four_engine_report.json",
        ):
            stale = output_dir / name
            if stale.is_file() or stale.is_symlink():
                stale.unlink()
            elif stale.exists():
                raise RuntimeError(
                    "reserved four-engine output path is not a file: " + name
                )
    if (not isinstance(size, (tuple, list)) or len(size) != 2
            or any(not isinstance(value, int) or value < 1 for value in size)):
        raise ValueError("four-engine target dimensions must be positive integers")
    source_pixels = _header_pixel_count(source)
    target_pixels = size[0] * size[1]
    large_job = max(source_pixels, target_pixels) > MAX_FOUR_ENGINE_PIXELS
    if source_pixels > MAX_STREAMED_PIXELS or target_pixels > MAX_STREAMED_PIXELS:
        raise RuntimeError("four-engine source or target exceeds the safe disk-streaming pixel limit")
    if large_job and v2_reference is None:
        raise RuntimeError(
            "large four-engine inference above 18 MP requires an accepted V2 reference; "
            "continue with the approved V2 large-image pipeline"
        )
    if large_job:
        if source.suffix.lower() != ".png":
            raise RuntimeError("large four-engine tiled inference currently requires a PNG source")
        if Path(v2_reference).suffix.lower() != ".png":
            raise RuntimeError("large four-engine tiled inference currently requires a PNG V2 reference")
        with _open_fusion_image(source) as source_header:
            channels = 4 if source_header.mode == "RGBA" else 3
        if size[0] * channels > MAX_STREAMED_ROW_BYTES:
            raise RuntimeError("four-engine target row exceeds the safe streaming buffer limit")
    # The official release manifests pin all native executables to 2x.
    # Enforce that contract even for diagnostic runs without a V2 reference,
    # before loading the manifest or spending time on native inference.
    if v2_reference is None and real_engines:
        official_source_size = _header_image_size(source)
        if tuple(size) != (
            official_source_size[0] * OFFICIAL_NATIVE_SCALE,
            official_source_size[1] * OFFICIAL_NATIVE_SCALE,
        ):
            raise ValueError(
                "official four-engine manifest is pinned to native 2x; "
                "use the application bridge half-target seed for 4x/8x print outputs"
            )
    if v2_reference is not None:
        reference_size = _header_image_size(Path(v2_reference))
        if reference_size[0] * reference_size[1] > MAX_STREAMED_PIXELS:
            raise RuntimeError(
                "Four-engine V2 reference exceeds the safe disk-streaming pixel limit; "
                "the approved V2 large-image output remains untouched."
            )
        if tuple(reference_size) != tuple(size):
            raise ValueError(
                "V2 reference dimensions differ from the requested four-engine target"
            )
        source_size = _header_image_size(source)
        native_scale = next(
            (
                scale for scale in SUPPORTED_FUSION_SCALES
                if tuple(size) == (source_size[0] * scale, source_size[1] * scale)
            ),
            None,
        )
        if native_scale is None:
            raise ValueError(
                "four-engine research commands require exact 2x or 4x source geometry"
            )
        if real_engines and native_scale != OFFICIAL_NATIVE_SCALE:
            raise ValueError(
                "official four-engine manifest is pinned to native 2x; "
                "use the application bridge half-target seed for 4x/8x print outputs"
            )
        if large_job and tuple(size) != (source_size[0] * 2, source_size[1] * 2):
            raise ValueError(
                "large disk-backed native inference requires one exact 2x pass from the half-target seed; "
                "additional native passes remain disabled"
            )
        # Reject mismatched RGB/RGBA or ICC before manifest parsing and before
        # any native executable can consume GPU/CPU time on unusable candidates.
        _validate_reference_contract(source, Path(v2_reference))
    if real_engines:
        commands = load_real_engine_manifest(config)
    else:
        raw = json.loads(config.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != set(ENGINES):
            raise ValueError("config must contain exactly the four engines")
        commands = {}
        for name in ENGINES:
            argv = raw[name]
            if not isinstance(argv, list) or not argv or not all(isinstance(v, str) for v in argv):
                raise ValueError("invalid argv for " + name)
            commands[name] = EngineCommand(tuple(argv))
    execution_records: dict[str, dict] = {}
    runtime_probe = NvmlProcessProbe(target_name="gtx 1660 ti")
    processor_kwargs = {
        "cancel_check": cancel,
        "pre_launch_check": pre_launch_check,
        "execution_records": execution_records,
    }
    try:
        processor_parameters = inspect.signature(make_processors).parameters
        accepts_processor_kwargs = any(
            item.kind == inspect.Parameter.VAR_KEYWORD
            for item in processor_parameters.values()
        )
        supports_runtime_probe = (
            "runtime_device_probe" in processor_parameters or accepts_processor_kwargs
        )
    except (TypeError, ValueError):
        supports_runtime_probe = False
    if supports_runtime_probe:
        processor_kwargs["runtime_device_probe"] = runtime_probe
    try:
        processor_parameters = inspect.signature(make_processors).parameters
        accepts_processor_kwargs = any(
            item.kind == inspect.Parameter.VAR_KEYWORD
            for item in processor_parameters.values()
        )
        supports_runtime_vram_guard = (
            "runtime_vram_guard" in processor_parameters or accepts_processor_kwargs
        )
    except (TypeError, ValueError):
        supports_runtime_vram_guard = False
    if real_engines and v2_reference is not None:
        if not supports_runtime_probe or not supports_runtime_vram_guard:
            runtime_probe.close()
            raise RuntimeError("runtime GPU and VRAM telemetry guard is unavailable")
        processor_kwargs["runtime_vram_guard"] = True
    elif supports_runtime_vram_guard:
        processor_kwargs["runtime_vram_guard"] = False
    try:
        # The probe may already own NVML/PDH resources before processor
        # construction. Keep construction inside the cleanup scope so a
        # malformed command/configuration cannot leak those OS resources.
        processors = make_processors(commands, **processor_kwargs)
        if large_job:
            result = run_tiled_candidates(
                source, Path(v2_reference), output_dir, size, processors,
                cancel_check=cancel,
                progress_callback=progress_callback,
                execution_records=execution_records,
            )
        else:
            result = run_candidates(
                source, output_dir, size, processors,
                cancel_check=cancel, progress_callback=progress_callback,
            )
    finally:
        runtime_probe.close()

    # The native wrapper restores seed alpha after each 2x inference. For a
    # small RGBA job that seed alpha was itself downsampled from V2, so its
    # round-trip cannot be assumed identical to the accepted V2 alpha. Rebind
    # every validated candidate to V2's exact target alpha before fusion.
    if not large_job and v2_reference is not None and result["candidates"]:
        with _open_fusion_image(source) as source_image:
            if source_image.mode == "RGBA":
                for candidate in result["candidates"]:
                    _restore_candidate_rgba_from_v2(
                        candidate.path, Path(v2_reference)
                    )

    per_engine_runtime_device_use_verified = {
        name: execution_records.get(name, {}).get("runtime_device_use_verified") is True
        for name in ENGINES
    }
    runtime_device_use_verified = all(
        per_engine_runtime_device_use_verified[name] is True for name in ENGINES
    )
    per_primary_runtime_device_use_verified = {
        name: per_engine_runtime_device_use_verified.get(name) is True
        for name in PRIMARY_ENGINES
    }
    primary_runtime_device_use_verified = all(
        per_primary_runtime_device_use_verified.values()
    )
    candidate_names = {item.engine for item in result["candidates"]}
    # Four-engine fusion requires live adapter proof for all four processes.
    # The optional three-engine priority preview has a narrower contract:
    # all three primary engines must be verified; Anime4K may be unavailable.
    # Never expose a successful-looking primary preview when even one of its
    # contributing processes cannot be tied to the selected GTX 1660 Ti.
    runtime_gate_blocked = bool(
        real_engines
        and v2_reference is not None
        and result["ready_for_fusion_research"]
        and not runtime_device_use_verified
    )
    priority_runtime_gate_blocked = bool(
        real_engines
        and v2_reference is not None
        and set(PRIMARY_ENGINES).issubset(candidate_names)
        and not primary_runtime_device_use_verified
    )
    report = {
        "research_only": True,
        "real_engine_manifest_preflight_passed": real_engines,
        "real_engine_inference_proven": False,  # Runtime adapter evidence is not visual-quality certification.
        "runtime_device_use_verified": runtime_device_use_verified,
        "per_engine_runtime_device_use_verified": per_engine_runtime_device_use_verified,
        "primary_runtime_device_use_verified": primary_runtime_device_use_verified,
        "per_primary_runtime_device_use_verified": per_primary_runtime_device_use_verified,
        "priority_preview_runtime_gate_blocked": priority_runtime_gate_blocked,
        "execution_evidence_scope": (
            "native process lifecycle and output validation; physical adapter use is "
            "evidenced by live NVML PID-to-adapter visibility plus either non-zero NVML "
            "process memory or, under WDDM, per-process Windows GPU Engine activity whose "
            "DXGI LUID matches the target adapter; visual quality remains unverified"
        ),
        "engine_execution": {
            name: {
                "process": _safe_execution_record(execution_records.get(name)),
                "device_configuration": _configured_device_selection(name, commands[name]),
                "runtime_device_use_verified": (
                    execution_records.get(name, {}).get("runtime_device_use_verified") is True
                ),
            }
            for name in ENGINES
        },
        "completed_engine_count": len(result["candidates"]),
        "completed_engine_names": [item.engine for item in result["candidates"]],
        "fusion_implemented": False,
        "ready_for_fusion_research": result["ready_for_fusion_research"] and not runtime_gate_blocked,
        "fusion_block_reason": "gpu_runtime_unverified" if runtime_gate_blocked else None,
        "native_tiled_inference": result.get("native_tiled_inference"),
        "quality_certified": False,
        "source_sha256": _sha256(source),
        "v2_reference_sha256": _sha256(v2_reference) if v2_reference is not None else None,
        "candidate_sha256": {item.engine: _sha256(item.path) for item in result["candidates"]},
        "candidates": {item.engine: str(item.path) for item in result["candidates"]},
        "failures": {
            name: _safe_error_summary(value)
            for name, value in result["failures"].items()
        },
    }
    if cancel and cancel():
        raise InterruptedError("Processing stopped by user")
    if v2_reference is not None:
        available = {item.engine: item.path for item in result["candidates"]}
        if large_job:
            # This legacy comparison helper decodes full images through Pillow.
            # The tiled path must not reintroduce an unbounded allocation.
            report["three_engine_priority_preview"] = {
                "status": "skipped_large_tiled_job",
                "reason": "full-image priority preview is not disk-backed",
            }
        elif priority_runtime_gate_blocked:
            report["priority_preview_status"] = "gpu_runtime_unverified"
        elif set(PRIMARY_ENGINES).issubset(available):
            try:
                if cancel and cancel():
                    raise InterruptedError("Processing stopped by user")
                # The shop preferred Real-ESRGAN, Waifu2x and Real-CUGAN in
                # actual Windows comparisons; Anime4K remains diagnostic only.
                selection = select_three_engine_preview(
                    source, v2_reference, available,
                    output_dir / "three_engine_priority_preview.png",
                )
                report["three_engine_priority_preview"] = selection
            except (OSError, ValueError, RuntimeError) as exc:
                report["priority_preview_error"] = _safe_error_summary(
                    type(exc).__name__ + ": " + str(exc)
                )
                (output_dir / "three_engine_priority_preview.png").unlink(missing_ok=True)
        else:
            report["priority_preview_error"] = "Three priority candidates required; Anime4K optional"
        if result["ready_for_fusion_research"] and not runtime_gate_blocked:
            try:
                fusion = fuse_four_engine_details(
                    source, v2_reference, available,
                    output_dir / "four_engine_fused_preview.png",
                    protected_regions=protected_regions,
                    protected_effect_regions=protected_effect_regions,
                    preserve_all_v2_faces=preserve_all_v2_faces,
                    preserve_all_v2_effects=preserve_all_v2_effects,
                    cancel_check=cancel,
                )
                fusion["output_sha256"] = _sha256(Path(fusion["output"]))
                report["four_engine_fusion"] = fusion
                report["fusion_implemented"] = bool(fusion["fusion_implemented"])
            except InterruptedError:
                raise
            except (OSError, ValueError, RuntimeError, MemoryError) as exc:
                report["fusion_error"] = _safe_error_summary(
                    type(exc).__name__ + ": " + str(exc)
                )
                (output_dir / "four_engine_fused_preview.png").unlink(missing_ok=True)
                # Keep four candidate images for private analysis, but do
                # not describe an incomplete fusion as a release-capable job.
                report["fusion_implemented"] = False
        # Only four actual candidates allow the full four-engine research gate.
        # A valid three-engine preview is distinct from production approval.
    if cancel and cancel():
        raise InterruptedError("Processing stopped by user")
    output_dir.mkdir(parents=True, exist_ok=True)
    safe_report = _privacy_safe_report(report)
    (output_dir / "four_engine_report.json").write_text(
        json.dumps(safe_report, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("config", type=Path)
    parser.add_argument("--research-commands", action="store_true",
                        help="Explicit research-only commands; default requires real engines")
    parser.add_argument("--v2-reference", type=Path,
                        help="Trusted V2 output at target dimensions")
    parser.add_argument("--width", type=int, required=True)
    parser.add_argument("--height", type=int, required=True)
    args = parser.parse_args()
    report = run(args.source, args.output_dir, args.config, (args.width, args.height),
                 real_engines=not args.research_commands, v2_reference=args.v2_reference)
    print(json.dumps(_privacy_safe_report(report), ensure_ascii=False, indent=2))
    if not report["ready_for_fusion_research"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
