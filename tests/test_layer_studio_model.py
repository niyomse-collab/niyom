from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile, ZIP_DEFLATED

from niyomsilp_layer_studio import Document, DocumentError, Layer


class LayerModelTests(unittest.TestCase):
    def make_document(self):
        original = Layer("Original", "original", asset=b"original pixels", locked=True)
        text = Layer("Price", "text", metadata={"text": "ข้าวผัด 80/120 THB"})
        return Document(11811, 5906, layers=[original, text])

    def test_round_trip_preserves_metadata_and_assets(self):
        doc = self.make_document()
        doc.ppi_x = doc.ppi_y = 300
        doc.icc_profile = b"test-icc-profile"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sign.nsdesign"
            doc.save(path)
            loaded = Document.open(path)
        self.assertEqual(loaded.width_px, 11811)
        self.assertEqual(loaded.layers[0].asset, b"original pixels")
        self.assertEqual(loaded.layers[1].metadata["text"], "ข้าวผัด 80/120 THB")
        self.assertEqual(loaded.icc_profile, b"test-icc-profile")
        self.assertEqual(loaded.layers[0].locked, True)

    def test_original_cannot_be_unlocked_deleted_or_duplicated(self):
        doc = self.make_document()
        original = doc.layers[0]
        with self.assertRaises(DocumentError):
            doc.set_locked(original.layer_id, False)
        with self.assertRaises(DocumentError):
            doc.remove_layer(original.layer_id)
        with self.assertRaises(DocumentError):
            doc.duplicate_layer(original.layer_id)

    def test_layer_operations_do_not_mutate_other_payloads(self):
        doc = self.make_document()
        first = doc.layers[1]
        before = doc.layers[0].asset
        duplicate = doc.duplicate_layer(first.layer_id)
        doc.set_visibility(first.layer_id, False)
        doc.rename_layer(duplicate.layer_id, "Price revised")
        doc.reorder_layer(duplicate.layer_id, 1)
        self.assertEqual(doc.layers[0].asset, before)
        self.assertFalse(first.visible)
        self.assertEqual(duplicate.name, "Price revised")

    def test_locked_layer_cannot_be_reordered_or_removed(self):
        doc = self.make_document()
        text = doc.layers[1]
        text.locked = True
        with self.assertRaises(DocumentError):
            doc.remove_layer(text.layer_id)
        with self.assertRaises(DocumentError):
            doc.reorder_layer(text.layer_id, 0)

    def test_rejects_corrupt_asset_hash(self):
        doc = self.make_document()
        with TemporaryDirectory() as folder:
            path = Path(folder) / "sign.nsdesign"
            doc.save(path)
            with ZipFile(path, "a", compression=ZIP_DEFLATED) as archive:
                archive.writestr(f"assets/{doc.layers[0].layer_id}.bin", b"tampered")
            with self.assertRaises(DocumentError):
                Document.open(path)

    def test_rejects_unsafe_archive_paths(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "unsafe.nsdesign"
            with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr("../outside.txt", "no")
                archive.writestr("manifest.json", "{}")
            with self.assertRaises(DocumentError):
                Document.open(path)

    def test_duplicate_nested_metadata_is_independent(self):
        doc = self.make_document()
        source = doc.layers[1]
        source.metadata["style"] = {"fill": "black"}
        clone = doc.duplicate_layer(source.layer_id)
        clone.metadata["style"]["fill"] = "white"
        self.assertEqual(source.metadata["style"]["fill"], "black")

    def test_invalid_rename_does_not_mutate_layer(self):
        doc = self.make_document()
        layer = doc.layers[1]
        with self.assertRaises(DocumentError):
            doc.rename_layer(layer.layer_id, "   ")
        self.assertEqual(layer.name, "Price")

    def test_parent_cycles_are_rejected(self):
        first = Layer("Group A", "group")
        second = Layer("Group B", "group", parent_id=first.layer_id)
        first.parent_id = second.layer_id
        doc = Document(100, 100, layers=[first, second])
        with self.assertRaises(DocumentError):
            doc.validate()


if __name__ == "__main__":
    unittest.main()
