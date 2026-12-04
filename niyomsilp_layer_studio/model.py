"""Non-destructive document/layer model for NiyomSilp Layer Studio Phase A.

This module is intentionally isolated from the existing V1/V2 runtime. It stores
layer payloads inside a self-contained .nsdesign ZIP package and never mutates
an imported source payload in place.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
import os
from copy import deepcopy
from pathlib import Path, PurePosixPath
import tempfile
from typing import Any
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile, BadZipFile

SCHEMA_VERSION = 1
FORMAT_ID = "niyomsilp-layer-studio"
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_ASSET_BYTES = 512 * 1024 * 1024
MAX_TOTAL_UNCOMPRESSED = 2 * 1024 * 1024 * 1024
ALLOWED_LAYER_TYPES = {
    "original", "raster", "text", "image", "shape", "background_repair",
    "mask", "adjustment", "effect", "group",
}


class DocumentError(ValueError):
    """Invalid document or layer operation."""


@dataclass
class Layer:
    name: str
    kind: str
    asset: bytes | None = None
    layer_id: str = field(default_factory=lambda: uuid4().hex)
    visible: bool = True
    locked: bool = False
    opacity: float = 1.0
    blend_mode: str = "normal"
    parent_id: str | None = None
    transform: dict[str, float] = field(
        default_factory=lambda: {"x": 0.0, "y": 0.0, "scale_x": 1.0,
                                 "scale_y": 1.0, "rotation": 0.0}
    )
    metadata: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if self.kind not in ALLOWED_LAYER_TYPES:
            raise DocumentError(f"Unsupported layer kind: {self.kind}")
        if not self.name.strip() or len(self.name) > 256:
            raise DocumentError("Layer name must contain 1..256 characters")
        if not 0.0 <= float(self.opacity) <= 1.0:
            raise DocumentError("Layer opacity must be between 0 and 1")
        if not self.layer_id or len(self.layer_id) > 128:
            raise DocumentError("Invalid layer id")
        if self.asset is not None and len(self.asset) > MAX_ASSET_BYTES:
            raise DocumentError("Layer asset exceeds size limit")
        if self.kind == "original" and not self.locked:
            raise DocumentError("Original layer must remain locked")
        if not isinstance(self.transform, dict) or not isinstance(self.metadata, dict):
            raise DocumentError("Layer transform and metadata must be objects")

    def to_manifest(self) -> dict[str, Any]:
        self.validate()
        item: dict[str, Any] = {
            "id": self.layer_id, "name": self.name, "kind": self.kind,
            "visible": bool(self.visible), "locked": bool(self.locked),
            "opacity": float(self.opacity), "blend_mode": self.blend_mode,
            "parent_id": self.parent_id, "transform": self.transform,
            "metadata": self.metadata,
        }
        if self.asset is not None:
            item["asset"] = f"assets/{self.layer_id}.bin"
            item["sha256"] = sha256(self.asset).hexdigest()
            item["asset_size"] = len(self.asset)
        return item


@dataclass
class Document:
    width_px: int
    height_px: int
    ppi_x: float = 300.0
    ppi_y: float = 300.0
    unit: str = "cm"
    color_space: str = "sRGB"
    icc_profile: bytes | None = None
    layers: list[Layer] = field(default_factory=list)
    document_id: str = field(default_factory=lambda: uuid4().hex)
    title: str = "Untitled"

    def validate(self) -> None:
        if not (1 <= int(self.width_px) <= 200_000 and
                1 <= int(self.height_px) <= 200_000):
            raise DocumentError("Canvas dimensions are outside supported bounds")
        if self.width_px * self.height_px > 2_000_000_000:
            raise DocumentError("Canvas pixel count exceeds Phase A safety limit")
        if self.unit not in {"px", "mm", "cm", "in"}:
            raise DocumentError("Unsupported physical unit")
        if self.ppi_x <= 0 or self.ppi_y <= 0:
            raise DocumentError("PPI must be positive")
        if self.icc_profile is not None and len(self.icc_profile) > MAX_ASSET_BYTES:
            raise DocumentError("ICC profile exceeds size limit")
        ids: set[str] = set()
        for layer in self.layers:
            layer.validate()
            if layer.layer_id in ids:
                raise DocumentError("Duplicate layer id")
            ids.add(layer.layer_id)
        by_id = {layer.layer_id: layer for layer in self.layers}
        for layer in self.layers:
            if layer.parent_id and layer.parent_id not in ids:
                raise DocumentError("Layer parent does not exist")
            visited: set[str] = set()
            parent = layer.parent_id
            while parent is not None:
                if parent == layer.layer_id or parent in visited:
                    raise DocumentError("Layer parent cycle detected")
                visited.add(parent)
                parent = by_id[parent].parent_id
        if sum(len(x.asset or b"") for x in self.layers) > MAX_TOTAL_UNCOMPRESSED:
            raise DocumentError("Layer assets exceed document size limit")

    def add_layer(self, layer: Layer, index: int | None = None) -> None:
        layer.validate()
        if any(x.layer_id == layer.layer_id for x in self.layers):
            raise DocumentError("Duplicate layer id")
        if layer.parent_id and not any(x.layer_id == layer.parent_id for x in self.layers):
            raise DocumentError("Layer parent does not exist")
        if index is None:
            self.layers.append(layer)
        else:
            if not 0 <= index <= len(self.layers):
                raise DocumentError("Layer insertion index out of range")
            self.layers.insert(index, layer)

    def remove_layer(self, layer_id: str) -> None:
        layer = self._get(layer_id)
        if layer.kind == "original":
            raise DocumentError("Original layer cannot be deleted")
        if any(x.parent_id == layer_id for x in self.layers):
            raise DocumentError("Remove or reparent child layers first")
        if layer.locked:
            raise DocumentError("Locked layer cannot be deleted")
        self.layers.remove(layer)

    def set_visibility(self, layer_id: str, visible: bool) -> None:
        self._get(layer_id).visible = bool(visible)

    def set_locked(self, layer_id: str, locked: bool) -> None:
        layer = self._get(layer_id)
        if layer.kind == "original" and not locked:
            raise DocumentError("Original layer must remain locked")
        layer.locked = bool(locked)

    def rename_layer(self, layer_id: str, name: str) -> None:
        layer = self._get(layer_id)
        if layer.locked:
            raise DocumentError("Locked layer cannot be renamed")
        previous = layer.name
        layer.name = name
        try:
            layer.validate()
        except Exception:
            layer.name = previous
            raise

    def reorder_layer(self, layer_id: str, new_index: int) -> None:
        layer = self._get(layer_id)
        if layer.locked:
            raise DocumentError("Locked layer cannot be reordered")
        if not 0 <= new_index < len(self.layers):
            raise DocumentError("Layer index out of range")
        old_index = self.layers.index(layer)
        self.layers.pop(old_index)
        self.layers.insert(new_index, layer)

    def duplicate_layer(self, layer_id: str) -> Layer:
        source = self._get(layer_id)
        if source.kind == "original":
            raise DocumentError("Original layer cannot be duplicated as an editable layer")
        clone = Layer(
            name=f"{source.name} copy", kind=source.kind,
            asset=bytes(source.asset) if source.asset is not None else None,
            visible=source.visible, locked=False, opacity=source.opacity,
            blend_mode=source.blend_mode, parent_id=source.parent_id,
            transform=deepcopy(source.transform), metadata=deepcopy(source.metadata),
        )
        self.add_layer(clone, self.layers.index(source) + 1)
        return clone

    def _get(self, layer_id: str) -> Layer:
        for layer in self.layers:
            if layer.layer_id == layer_id:
                return layer
        raise DocumentError(f"Unknown layer: {layer_id}")

    def save(self, destination: str | os.PathLike[str]) -> None:
        """Write a complete package then atomically replace the destination."""
        self.validate()
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        manifest: dict[str, Any] = {
            "format": FORMAT_ID, "schema_version": SCHEMA_VERSION,
            "document": {
                "id": self.document_id, "title": self.title,
                "width_px": self.width_px, "height_px": self.height_px,
                "ppi_x": self.ppi_x, "ppi_y": self.ppi_y, "unit": self.unit,
                "color_space": self.color_space,
            },
            "layers": [layer.to_manifest() for layer in self.layers],
        }
        if self.icc_profile is not None:
            manifest["icc"] = {"asset": "profiles/document.icc",
                               "sha256": sha256(self.icc_profile).hexdigest(),
                               "size": len(self.icc_profile)}
        raw_manifest = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8")
        if len(raw_manifest) > MAX_MANIFEST_BYTES:
            raise DocumentError("Manifest exceeds size limit")

        fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp",
                                         dir=str(target.parent))
        os.close(fd)
        try:
            with ZipFile(temp_name, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", raw_manifest)
                for layer in self.layers:
                    if layer.asset is not None:
                        archive.writestr(f"assets/{layer.layer_id}.bin", layer.asset)
                if self.icc_profile is not None:
                    archive.writestr("profiles/document.icc", self.icc_profile)
            with ZipFile(temp_name, "r") as check:
                _validate_archive_names(check)
                bad_member = check.testzip()
                if bad_member is not None:
                    raise DocumentError(f"Corrupt package member: {bad_member}")
            os.replace(temp_name, target)
        except Exception:
            try:
                os.unlink(temp_name)
            except FileNotFoundError:
                pass
            raise

    @classmethod
    def open(cls, source: str | os.PathLike[str]) -> "Document":
        try:
            with ZipFile(source, "r") as archive:
                _validate_archive_names(archive)
                infos = archive.infolist()
                if sum(x.file_size for x in infos) > MAX_TOTAL_UNCOMPRESSED:
                    raise DocumentError("Package exceeds uncompressed size limit")
                info = archive.getinfo("manifest.json")
                if info.file_size > MAX_MANIFEST_BYTES:
                    raise DocumentError("Manifest exceeds size limit")
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
                if manifest.get("format") != FORMAT_ID:
                    raise DocumentError("Not a NiyomSilp Layer Studio document")
                if manifest.get("schema_version") != SCHEMA_VERSION:
                    raise DocumentError("Unsupported document schema version")
                d = manifest["document"]
                layers: list[Layer] = []
                for item in manifest["layers"]:
                    asset = None
                    if "asset" in item:
                        name = item["asset"]
                        payload = archive.read(name)
                        if len(payload) != item.get("asset_size"):
                            raise DocumentError("Layer asset size mismatch")
                        if sha256(payload).hexdigest() != item.get("sha256"):
                            raise DocumentError("Layer asset hash mismatch")
                        asset = payload
                    layers.append(Layer(
                        layer_id=item["id"], name=item["name"], kind=item["kind"],
                        asset=asset, visible=item["visible"], locked=item["locked"],
                        opacity=item["opacity"], blend_mode=item["blend_mode"],
                        parent_id=item.get("parent_id"),
                        transform=item["transform"], metadata=item["metadata"],
                    ))
                icc = None
                if "icc" in manifest:
                    item = manifest["icc"]
                    icc = archive.read(item["asset"])
                    if len(icc) != item["size"] or sha256(icc).hexdigest() != item["sha256"]:
                        raise DocumentError("ICC profile integrity check failed")
                result = cls(
                    width_px=d["width_px"], height_px=d["height_px"],
                    ppi_x=d["ppi_x"], ppi_y=d["ppi_y"], unit=d["unit"],
                    color_space=d["color_space"], icc_profile=icc,
                    layers=layers, document_id=d["id"], title=d["title"],
                )
                result.validate()
                return result
        except (BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DocumentError(f"Invalid .nsdesign package: {exc}") from exc


def _validate_archive_names(archive: ZipFile) -> None:
    seen: set[str] = set()
    for info in archive.infolist():
        name = info.filename
        path = PurePosixPath(name)
        if name in seen:
            raise DocumentError("Duplicate package entry")
        seen.add(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or not name:
            raise DocumentError("Unsafe package entry path")
        if info.file_size > MAX_ASSET_BYTES and name != "manifest.json":
            raise DocumentError("Package entry exceeds size limit")
        if info.flag_bits & 0x1:
            raise DocumentError("Encrypted package entries are not supported")
