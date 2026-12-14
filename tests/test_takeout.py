"""Synthetic-archive tests for takeout.py. Run: python3 -m unittest discover"""
import hashlib
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import takeout  # noqa: E402

GP = "Takeout/Google Photos/"


def make_archive(path, entries):
    """entries: list of (member_path, bytes)."""
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mtime = 1700000000
            tf.addfile(info, io.BytesIO(data))


def snapshot(root):
    """Map relpath -> ('link', target) | ('file', sha256) for a tree."""
    result = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames + filenames):
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if os.path.islink(full):
                result[rel] = ("link", os.readlink(full))
            elif os.path.isfile(full):
                with open(full, "rb") as fh:
                    result[rel] = ("file",
                                   hashlib.sha256(fh.read()).hexdigest())
    return result


class TakeoutTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="takeout-test-")
        self.library = os.path.join(self.tmp, "library")
        self.manifest = os.path.join(self.tmp, "manifest.db")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def archive(self, name, entries):
        path = os.path.join(self.tmp, name)
        make_archive(path, entries)
        return path

    def scan_apply(self, archives, manifest=None):
        manifest = manifest or self.manifest
        db = takeout.open_db(manifest)
        for a in archives:
            takeout.scan_archive(db, a)
        db.close()
        return takeout.apply(self.library, manifest, archives, False)

    def index(self):
        return dict(takeout.read_index(self.library))

    def test_duplicate_across_albums_one_object(self):
        photo = b"JPEGDATA-1" * 100
        a = self.archive("part1.tgz", [
            (GP + "Photos from 2022/IMG_1.jpg", photo),
            (GP + "Album A/IMG_1.jpg", photo),
            (GP + "Album B/IMG_1.jpg", photo),
        ])
        self.assertEqual(self.scan_apply([a]), 0)
        objects = takeout.scan_objects(self.library)
        self.assertEqual(len(objects), 1)
        idx = self.index()
        self.assertEqual(len(idx), 3)
        for path in idx:
            full = os.path.join(self.library, path)
            self.assertTrue(os.path.islink(full), path)
            with open(full, "rb") as fh:
                self.assertEqual(fh.read(), photo)
        self.assertEqual(takeout.verify(self.library, True), 0)

    def test_same_path_different_content_numbered(self):
        # The Sophie_s Pics case: same album path, two different photos,
        # split across archives. Neither may overwrite the other.
        one, two = b"first-photo" * 50, b"second-photo!" * 60
        a = self.archive("part1.tgz", [(GP + "Sophie/IM000860.JPG", one)])
        b = self.archive("part2.tgz", [(GP + "Sophie/IM000860.JPG", two)])
        self.assertEqual(self.scan_apply([a, b]), 0)
        idx = self.index()
        self.assertEqual(len(idx), 2)
        plain = os.path.join(self.library,
                             "Google Photos/Sophie/IM000860.JPG")
        numbered = os.path.join(self.library,
                                "Google Photos/Sophie/IM000860(1).JPG")
        with open(plain, "rb") as fh:
            self.assertEqual(fh.read(), one)
        with open(numbered, "rb") as fh:
            self.assertEqual(fh.read(), two)
        self.assertEqual(len(takeout.scan_objects(self.library)), 2)

    def test_case_variant_collision(self):
        one, two = b"upper" * 40, b"lower!" * 40
        a = self.archive("part1.tgz", [
            (GP + "Album/IMAG0093.JPG", one),
            (GP + "Album/IMAG0093.jpg", two),
        ])
        self.assertEqual(self.scan_apply([a]), 0)
        idx = self.index()
        self.assertEqual(len(idx), 2)
        contents = set()
        for path in idx:
            with open(os.path.join(self.library, path), "rb") as fh:
                contents.add(fh.read())
        self.assertEqual(contents, {one, two})

    def test_sidecar_numbering_pairs_with_media(self):
        entries = []
        for tag in (b"one", b"two"):
            entries.append((GP + "Album/IM000860.JPG", tag * 100))
            entries.append(
                (GP + "Album/IM000860.JPG.supplemental-metadata.json",
                 b'{"title": "' + tag + b'"}'))
        # Same-archive duplicates would not occur in a real export, but
        # split across archives to mirror reality.
        a = self.archive("part1.tgz", entries[:2])
        b = self.archive("part2.tgz", entries[2:])
        self.assertEqual(self.scan_apply([a, b]), 0)
        idx = self.index()
        self.assertIn("Google Photos/Album/IM000860(1).JPG", idx)
        self.assertIn(
            "Google Photos/Album/IM000860(1).JPG.supplemental-metadata.json",
            idx)

    def test_google_numbered_name_not_reused(self):
        # Google already used (1); our numbering must skip to (2).
        a = self.archive("part1.tgz", [
            (GP + "Album/IMG.jpg", b"aaa" * 30),
            (GP + "Album/IMG(1).jpg", b"bbb" * 30),
        ])
        b = self.archive("part2.tgz", [(GP + "Album/IMG.jpg", b"ccc" * 30)])
        self.assertEqual(self.scan_apply([a, b]), 0)
        idx = self.index()
        self.assertIn("Google Photos/Album/IMG(2).jpg", idx)
        with open(os.path.join(self.library,
                               "Google Photos/Album/IMG(2).jpg"), "rb") as fh:
            self.assertEqual(fh.read(), b"ccc" * 30)

    def test_collision_before_google_numbered_name(self):
        # Collision is planned before Google's own IMG(1).jpg occurrence
        # is seen; the numbered candidate must skip IMG(1).jpg (owned
        # outright) instead of claiming it and forcing a cascade.
        a = self.archive("part1.tgz", [(GP + "Album/IMG.jpg", b"aaa" * 30)])
        b = self.archive("part2.tgz", [(GP + "Album/IMG.jpg", b"bbb" * 30)])
        c = self.archive("part3.tgz",
                         [(GP + "Album/IMG(1).jpg", b"ccc" * 30)])
        self.assertEqual(self.scan_apply([a, b, c]), 0)
        idx = self.index()
        self.assertEqual(len(idx), 3)
        with open(os.path.join(self.library,
                               "Google Photos/Album/IMG(1).jpg"), "rb") as fh:
            self.assertEqual(fh.read(), b"ccc" * 30)
        with open(os.path.join(self.library,
                               "Google Photos/Album/IMG(2).jpg"), "rb") as fh:
            self.assertEqual(fh.read(), b"bbb" * 30)

    def test_idempotent_rerun(self):
        photo = b"photo" * 200
        a = self.archive("part1.tgz", [
            (GP + "Photos from 2022/IMG_1.jpg", photo),
            (GP + "Album/IMG_1.jpg", photo),
            (GP + "Album/IMG_2.jpg", b"other" * 200),
        ])
        self.assertEqual(self.scan_apply([a]), 0)
        before = snapshot(self.library)
        self.assertEqual(
            takeout.apply(self.library, self.manifest, [a], False), 0)
        self.assertEqual(snapshot(self.library), before)

    def test_delta_update_no_renumbering(self):
        one, two = b"first" * 100, b"second" * 100
        a = self.archive("export1.tgz", [
            (GP + "Album/IM000860.JPG", one),
            (GP + "Photos from 2022/IM000860.JPG", one),
        ])
        b = self.archive("export1b.tgz",
                         [(GP + "Album/IM000860.JPG", two)])
        self.assertEqual(self.scan_apply([a, b]), 0)
        before = self.index()
        self.assertIn("Google Photos/Album/IM000860(1).JPG", before)

        # Second export: everything again, plus one new photo and the
        # first photo added to a new album.
        new_photo = b"brand-new" * 100
        c = self.archive("export2.tgz", [
            (GP + "Album/IM000860.JPG", one),
            (GP + "Photos from 2022/IM000860.JPG", one),
            (GP + "New Album/IM000860.JPG", one),
            (GP + "Photos from 2026/IMG_NEW.jpg", new_photo),
        ])
        d = self.archive("export2b.tgz",
                         [(GP + "Album/IM000860.JPG", two)])
        manifest2 = os.path.join(self.tmp, "manifest2.db")
        self.assertEqual(self.scan_apply([c, d], manifest2), 0)
        after = self.index()
        # No renumbering: every previous assignment unchanged.
        for path, sha in before.items():
            self.assertEqual(after[path], sha, path)
        # Exactly two new links, one new object.
        self.assertEqual(len(after), len(before) + 2)
        self.assertEqual(len(takeout.scan_objects(self.library)), 3)
        self.assertEqual(takeout.verify(self.library, True), 0)

    def test_dry_run_writes_nothing(self):
        a = self.archive("part1.tgz",
                         [(GP + "Album/IMG.jpg", b"x" * 500)])
        db = takeout.open_db(self.manifest)
        takeout.scan_archive(db, a)
        db.close()
        self.assertEqual(
            takeout.apply(self.library, self.manifest, [], True), 0)
        self.assertFalse(os.path.exists(self.library))

    def test_verify_catches_broken_link(self):
        a = self.archive("part1.tgz",
                         [(GP + "Album/IMG.jpg", b"x" * 500)])
        self.assertEqual(self.scan_apply([a]), 0)
        link = os.path.join(self.library, "Google Photos/Album/IMG.jpg")
        os.unlink(link)
        os.symlink("../../objects/00/deadbeef.jpg", link)
        self.assertEqual(takeout.verify(self.library, False), 1)

    def test_refuse_overwrite_real_file(self):
        a = self.archive("part1.tgz",
                         [(GP + "Album/IMG.jpg", b"x" * 500)])
        dest_dir = os.path.join(self.library, "Google Photos/Album")
        os.makedirs(dest_dir)
        with open(os.path.join(dest_dir, "IMG.jpg"), "wb") as fh:
            fh.write(b"pre-existing, do not touch")
        db = takeout.open_db(self.manifest)
        takeout.scan_archive(db, a)
        db.close()
        with self.assertRaises(takeout.PlanError):
            takeout.apply(self.library, self.manifest, [a], False)
        with open(os.path.join(dest_dir, "IMG.jpg"), "rb") as fh:
            self.assertEqual(fh.read(), b"pre-existing, do not touch")

    def test_resume_after_interruption(self):
        # Simulate a crash after objects+some links but before index:
        # delete index.tsv and one link, re-apply, expect full recovery
        # with identical assignments.
        one, two = b"first" * 80, b"second" * 80
        a = self.archive("part1.tgz", [(GP + "Album/IMG.jpg", one)])
        b = self.archive("part2.tgz", [(GP + "Album/IMG.jpg", two)])
        self.assertEqual(self.scan_apply([a, b]), 0)
        before = snapshot(self.library)
        os.unlink(os.path.join(self.library, "index.tsv"))
        os.unlink(os.path.join(self.library,
                               "Google Photos/Album/IMG(1).jpg"))
        self.assertEqual(
            takeout.apply(self.library, self.manifest, [a, b], False), 0)
        self.assertEqual(snapshot(self.library), before)


if __name__ == "__main__":
    unittest.main()
