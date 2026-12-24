import os

from django.test import SimpleTestCase

from filehost.orphans import find_orphans, refusal_reason


class OrphanLogicTests(SimpleTestCase):
    def test_find_orphans_matches_on_slug(self):
        candidates = [
            "/nas/API/TEXT/known001.txt",
            "/media/API/IMAGE/THUMBNAIL/known001.png.jpeg",
            "/nas/API/TEXT/orphan01.tar.gz",
        ]
        self.assertEqual(find_orphans(candidates, {"known001"}), ["/nas/API/TEXT/orphan01.tar.gz"])

    def test_find_orphans_handles_local_paths_on_this_os(self):
        tracked = os.path.join("media", "API", "TEXT", "known001.txt")
        orphan = os.path.join("media", "API", "TEXT", "orphan01.txt")
        self.assertEqual(find_orphans([tracked, orphan], {"known001"}), [orphan])

    def test_refusal_reason(self):
        cases = (
            # orphan_count, candidate_count, known_count, refused
            (0, 0, 0, False),      # nothing to delete
            (1, 1, 0, True),       # empty database
            (10, 10, 5, True),     # no file matches a known slug
            (1, 1, 5, True),       # the same, with a single file
            (9, 10, 5, False),     # small numbers are let through if something matches
            (11, 20, 5, True),     # many, and a large share
            (11, 1000, 989, False),  # many, but a small share
        )
        for orphan_count, candidate_count, known_count, refused in cases:
            with self.subTest(orphan_count=orphan_count, candidate_count=candidate_count, known_count=known_count):
                reason = refusal_reason(orphan_count, candidate_count, known_count)
                self.assertEqual(reason is not None, refused)