# NiyomSilp Layer Studio — Phase A core

This package is an isolated, experimental document model. It does not import,
patch, or replace the V1/V2 application runtime.

## Current scope

- Document metadata for pixel dimensions, physical units, PPI, color space and ICC.
- Layer records with visibility, lock, opacity, blend mode, parent, transform and metadata.
- Protected locked Original layer.
- Add/remove/duplicate/rename/reorder/visibility/lock operations.
- Self-contained `.nsdesign` ZIP package with asset SHA-256 verification.
- Atomic save via same-directory temporary file and `os.replace`.
- Archive path, duplicate-entry, encrypted-entry and size-limit checks.

Text/shape/effect layers are metadata records in Phase A. Text shaping, canvas
rendering, masks, blend-mode compositing, UI, OCR and AI inference are not yet
implemented and must not be presented as finished.

## Run tests

From the repository root:

```powershell
python -m unittest discover -s tests -p "test_layer_studio*.py" -v
```
