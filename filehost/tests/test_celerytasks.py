import os
import stat
import shutil
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from django.test import TestCase, override_settings, SimpleTestCase, tag
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from filehost import tasks
from filehost.models import UploadedFile


######################################################################################################################
# ------------------------------------------------------------------------------------------------------------------ #
#                                   Celery Async and Periodic Tasks Tests                                            #
# ------------------------------------------------------------------------------------------------------------------ #
######################################################################################################################
NAS_TEST_PATH = "/nas/archive/"  # trailing slash matters, see test_orphan_cleanup_archived_needs_trailing_slash


class NasConfigTests(SimpleTestCase):
    @tag("nas")
    def test_nas_sftp_port_is_an_int(self):
        """
        The port must be an int, paramiko.Transport((host, port)) fails with a string
        """
        self.assertIsInstance(tasks.NAS_SFTP_PORT, int)

    @tag("nas")
    def test_sftp_connection(self):
        """
        test that the sftp connection works as intended and is configured correctly
        """
        self.assertTrue(tasks.test_sftp(debug=False))

class CeleryTaskBehaviourTests(TestCase):
    """
    Characterization tests for expire_files, archive_files, localise_file(s), delete_archived_file,
    the orphan cleanups, maintain_oembed_cache, print_error_info and test_sftp.
    """

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                   Fixtures                                                   #
    # ------------------------------------------------------------------------------------------------------------ #

    def setUp(self):
        # Isolated media root for every test
        self.media_root = tempfile.mkdtemp(prefix="lfs_task_tests_")
        media_override = override_settings(MEDIA_ROOT=self.media_root)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)

        # Keep a handle on the real task BEFORE patching, the post_delete hook calls the patched one
        self.real_delete_archived_file = tasks.delete_archived_file

        # The post_save / post_delete hooks do `from .tasks import X` at call time, so patching the attribute
        # on the tasks module is enough to stop thumbnails being generated and celery being called
        self.create_thumbnail = self._patch(mock.patch.object(tasks, "create_thumbnail"))
        self.delete_archived_file = self._patch(mock.patch.object(tasks, "delete_archived_file"))

        # Fake paramiko: Transport(...) -> self.transport, SFTPClient.from_transport(...) -> self.sftp
        self.paramiko = self._patch(mock.patch.object(tasks, "paramiko"))
        self.transport = self.paramiko.Transport.return_value
        self.sftp = self.paramiko.SFTPClient.from_transport.return_value

        # Known NAS settings and a non-local environment (expire_files skips itself when DJANGO_ENV == "local")
        patcher = mock.patch.multiple(
            tasks,
            NAS_HOST="nas.test",
            NAS_SFTP_PORT=22,
            NAS_USERNAME="tester",
            NAS_PATH=NAS_TEST_PATH,
            PRIVATE_KEY_PATH="/fake/key",
            DJANGO_ENV="production",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # Silence (and capture) the prints/tracebacks from tasks.py. Remove these two lines to see them.
        self.tasks_print = self._patch(mock.patch.object(tasks, "print", create=True))
        self._patch(mock.patch.object(tasks, "traceback"))

    def _patch(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def printed(self):
        return [c.args[0] for c in self.tasks_print.call_args_list if c.args]

    def make_file(self, state=UploadedFile.State.LOCAL, expired=False, persistent=False,
                  upload_type=UploadedFile.UploadType.API, name="test.txt", content=b"hello"):
        """
        Create a real UploadedFile on disk in the temp media root. ARCHIVED files have their local copy removed
        to mimic what the archive tasks leave behind.
        """
        expiration = timezone.localdate() + (timedelta(days=-1) if expired else timedelta(days=30))
        uploaded_file = UploadedFile.objects.create(
            file=SimpleUploadedFile(name, content),
            expiration_date=expiration,
            upload_type=upload_type,
            persistent=persistent,
        )
        if state == UploadedFile.State.ARCHIVED:
            uploaded_file.file.delete(save=False)
            uploaded_file.state = UploadedFile.State.ARCHIVED
            uploaded_file.save()
        return uploaded_file

    def nas_path(self, uploaded_file):
        return os.path.join(tasks.NAS_PATH, uploaded_file.file_path)

    def local_path(self, uploaded_file):
        return os.path.join(self.media_root, uploaded_file.file_path)

    def fake_get(self, fail_for=None):
        """
        sftp.get side effect that writes a local file like the real thing, optionally failing for one remote path
        """
        def _get(remote_path, local_path, *args, **kwargs):
            if fail_for is not None and remote_path == fail_for:
                raise IOError("simulated NAS failure")
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            with open(local_path, "wb") as f:
                f.write(b"restored")
        return _get

    def fake_put(self, fail_for=None):
        def _put(local_path, remote_path, *args, **kwargs):
            if fail_for is not None and local_path == fail_for:
                raise IOError("simulated NAS failure")
        return _put

    # ------------------------------------------------------------------------------------------------------------ #
    #                                          print_error_info / test_sftp                                        #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_print_error_info_handles_missing_transport(self):
        tasks.print_error_info(ValueError("boom"), None)
        self.assertIn("transport: None", self.printed())

    def test_print_error_info_reports_transport_state(self):
        tasks.print_error_info(ValueError("boom"), self.transport)
        printed = self.printed()
        self.assertTrue(any(line.startswith("transport.is_alive:") for line in printed))
        self.assertTrue(any(line.startswith("transport.is_authenticated:") for line in printed))

    def test_sftp_helper_succeeds_and_closes_connection(self):
        self.assertTrue(tasks.test_sftp(debug=False))
        self.paramiko.Transport.assert_called_once_with(("nas.test", 22))
        self.sftp.listdir.assert_called_once()
        self.sftp.close.assert_called_once()
        self.transport.close.assert_called_once()

    def test_sftp_helper_returns_false_when_transport_cannot_be_created(self):
        self.paramiko.Transport.side_effect = OSError("no route to host")
        self.assertFalse(tasks.test_sftp(debug=False))
        self.assertIn("transport: None", self.printed())

    def test_connection_is_not_closed_when_connect_fails(self):
        """
        KNOWN BUG (leak): tasks only close the transport on the happy path, so a failed connect leaves it open
        """
        self.transport.connect.side_effect = Exception("auth failed")
        self.assertFalse(tasks.test_sftp(debug=False))
        self.transport.close.assert_not_called()

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                 expire_files                                                 #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_expire_files_skips_in_local_env(self):
        uploaded_file = self.make_file(expired=True)
        with mock.patch.object(tasks, "DJANGO_ENV", "local"):
            self.assertTrue(tasks.expire_files())
        self.paramiko.Transport.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_expire_files_archives_expired_local_file(self):
        uploaded_file = self.make_file(expired=True)
        local_path = uploaded_file.file.path
        nas_path = self.nas_path(uploaded_file)

        self.assertTrue(tasks.expire_files())

        self.sftp.put.assert_called_once_with(local_path, nas_path)
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)
        self.assertFalse(uploaded_file.file)
        self.assertFalse(os.path.exists(local_path))
        # set_archived(years=2) -> 2 * 364 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=2 * 364))

    def test_expire_files_ignores_unexpired_and_persistent_files(self):
        unexpired = self.make_file(expired=False)
        persistent = self.make_file(expired=True, persistent=True)

        self.assertTrue(tasks.expire_files())

        self.sftp.put.assert_not_called()
        for uploaded_file in (unexpired, persistent):
            uploaded_file.refresh_from_db()
            self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_expire_files_deletes_expired_archived_file_and_row(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED, expired=True)
        slug = uploaded_file.slug
        nas_path = self.nas_path(uploaded_file)

        self.assertTrue(tasks.expire_files())

        self.sftp.remove.assert_called_once_with(nas_path)
        self.assertFalse(UploadedFile.objects.filter(slug=slug).exists())
        # The post_delete hook ALSO enqueues a NAS delete for archived files, so the NAS file is removed twice
        self.delete_archived_file.delay.assert_called_once_with(slug)

    def test_expire_files_deletes_row_even_if_nas_file_is_missing(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED, expired=True)
        slug = uploaded_file.slug
        self.sftp.stat.side_effect = FileNotFoundError("gone")

        self.assertTrue(tasks.expire_files())

        self.sftp.remove.assert_not_called()
        self.assertFalse(UploadedFile.objects.filter(slug=slug).exists())

    def test_expire_files_failure_leaves_file_stuck_in_moving_state(self):
        """
        KNOWN BUG: state is not restored when the upload to the NAS fails
        """
        uploaded_file = self.make_file(expired=True)
        local_path = uploaded_file.file.path
        self.sftp.put.side_effect = self.fake_put(fail_for=local_path)

        self.assertFalse(tasks.expire_files())

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.MOVING)
        self.assertTrue(os.path.isfile(local_path))

    def test_expire_files_missing_local_file_leaves_file_stuck_in_moving_state(self):
        """
        KNOWN BUG: same as above, when the local file has vanished from disk
        """
        uploaded_file = self.make_file(expired=True)
        os.remove(uploaded_file.file.path)

        self.assertFalse(tasks.expire_files())

        self.sftp.put.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.MOVING)

    def test_expire_files_keeps_going_after_one_file_fails(self):
        bad = self.make_file(expired=True, name="bad.txt")
        good = self.make_file(expired=True, name="good.txt")
        self.sftp.put.side_effect = self.fake_put(fail_for=bad.file.path)

        self.assertFalse(tasks.expire_files())  # False because at least one file failed

        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.state, UploadedFile.State.MOVING)
        self.assertEqual(good.state, UploadedFile.State.ARCHIVED)

    def test_expire_files_returns_false_when_nas_is_unreachable(self):
        self.paramiko.Transport.side_effect = OSError("no route to host")
        uploaded_file = self.make_file(expired=True)

        self.assertFalse(tasks.expire_files())

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                 archive_files                                                #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_archive_files_archives_local_files_regardless_of_expiry(self):
        uploaded_file = self.make_file(expired=False)
        local_path = uploaded_file.file.path
        nas_path = self.nas_path(uploaded_file)

        self.assertTrue(tasks.archive_files([uploaded_file.slug]))

        self.sftp.put.assert_called_once_with(local_path, nas_path)
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)
        self.assertFalse(os.path.exists(local_path))
        # set_archived(years=1) -> 364 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=364))

    def test_archive_files_skips_files_that_are_not_local(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)

        self.assertTrue(tasks.archive_files([uploaded_file.slug]))

        self.sftp.put.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

    def test_archive_files_failure_leaves_file_stuck_in_moving_state(self):
        """
        KNOWN BUG: state is not restored when the upload to the NAS fails
        """
        uploaded_file = self.make_file()
        self.sftp.put.side_effect = IOError("simulated NAS failure")

        self.assertFalse(tasks.archive_files([uploaded_file.slug]))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.MOVING)

    def test_archive_files_unknown_slug_aborts_the_whole_batch(self):
        """
        KNOWN BUG: UploadedFile.objects.get() sits outside the per-file try/except
        """
        uploaded_file = self.make_file()

        self.assertFalse(tasks.archive_files(["nosuchsl", uploaded_file.slug]))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)
        self.sftp.put.assert_not_called()

    def test_archive_files_on_persistent_file_loses_the_local_copy(self):
        """
        KNOWN BUG (data loss): set_moving() and set_archived() RETURN a ValueError for persistent files instead of
        raising it, so archive_files carries on: the file is uploaded, the state stays LOCAL, and the local copy
        is deleted anyway.
        """
        uploaded_file = self.make_file(persistent=True)
        local_path = uploaded_file.file.path

        self.assertTrue(tasks.archive_files([uploaded_file.slug]))

        self.sftp.put.assert_called_once()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)  # never marked archived...
        self.assertFalse(uploaded_file.file)                             # ...but the file reference is gone
        self.assertFalse(os.path.exists(local_path))                     # ...and so is the local copy

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                localise_file(s)                                              #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_localise_file_restores_archived_file(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        archive_path = self.nas_path(uploaded_file)
        local_path = self.local_path(uploaded_file)
        self.sftp.get.side_effect = self.fake_get()

        self.assertTrue(tasks.localise_file(uploaded_file.slug))

        self.sftp.get.assert_called_once_with(archive_path, local_path)
        self.sftp.remove.assert_called_once_with(archive_path)
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)
        self.assertEqual(uploaded_file.file.name, uploaded_file.file_path)
        self.assertTrue(os.path.isfile(local_path))
        # set_expiration(months=6) -> 180 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=180))

    def test_localise_file_refuses_local_file(self):
        uploaded_file = self.make_file()

        self.assertFalse(tasks.localise_file(uploaded_file.slug))

        self.sftp.get.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_localise_file_unknown_slug_returns_false(self):
        self.assertFalse(tasks.localise_file("nosuchsl"))
        self.sftp.get.assert_not_called()

    def test_localise_file_failure_leaves_file_stuck_in_moving_state(self):
        """
        KNOWN BUG: state is not restored when the download fails
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.sftp.get.side_effect = IOError("simulated NAS failure")

        self.assertFalse(tasks.localise_file(uploaded_file.slug))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.MOVING)

    def test_localise_file_nas_cleanup_failure_after_commit_leaves_state_local(self):
        """
        If removing the NAS copy fails AFTER the row was saved as LOCAL, the task reports failure but the file is
        genuinely local. A state-restore fix must not roll this case back to ARCHIVED.
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.sftp.get.side_effect = self.fake_get()
        self.sftp.remove.side_effect = IOError("simulated NAS failure")

        self.assertFalse(tasks.localise_file(uploaded_file.slug))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)
        self.assertTrue(os.path.isfile(self.local_path(uploaded_file)))

    def test_localise_files_restores_archived_and_ignores_local(self):
        archived = self.make_file(state=UploadedFile.State.ARCHIVED, name="a.txt")
        local = self.make_file(name="b.txt")
        self.sftp.get.side_effect = self.fake_get()

        self.assertTrue(tasks.localise_files([archived.slug, local.slug]))

        self.sftp.get.assert_called_once()
        archived.refresh_from_db()
        local.refresh_from_db()
        self.assertEqual(archived.state, UploadedFile.State.LOCAL)
        self.assertEqual(local.state, UploadedFile.State.LOCAL)

    def test_localise_files_keeps_going_after_one_file_fails_and_leaves_it_moving(self):
        """
        The failing file is stuck in MOVING (KNOWN BUG), the other file is still processed
        """
        bad = self.make_file(state=UploadedFile.State.ARCHIVED, name="bad.txt")
        good = self.make_file(state=UploadedFile.State.ARCHIVED, name="good.txt")
        self.sftp.get.side_effect = self.fake_get(fail_for=self.nas_path(bad))

        self.assertFalse(tasks.localise_files([bad.slug, good.slug]))

        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.state, UploadedFile.State.MOVING)
        self.assertEqual(good.state, UploadedFile.State.LOCAL)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                   delete_archived_file and the post_delete hook                              #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_delete_archived_file_removes_nas_copy_and_row(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        slug = uploaded_file.slug
        nas_path = self.nas_path(uploaded_file)

        self.assertTrue(self.real_delete_archived_file(slug))

        self.sftp.remove.assert_called_once_with(nas_path)
        self.assertFalse(UploadedFile.objects.filter(slug=slug).exists())

    def test_delete_archived_file_refuses_local_file(self):
        uploaded_file = self.make_file()

        self.assertFalse(self.real_delete_archived_file(uploaded_file.slug))

        self.sftp.remove.assert_not_called()
        self.assertTrue(UploadedFile.objects.filter(slug=uploaded_file.slug).exists())

    def test_delete_archived_file_failure_leaves_file_stuck_in_moving_state(self):
        """
        KNOWN BUG: state is not restored when the NAS removal fails
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.sftp.remove.side_effect = IOError("simulated NAS failure")

        self.assertFalse(self.real_delete_archived_file(uploaded_file.slug))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.MOVING)

    def test_manual_delete_of_archived_file_enqueues_task_with_slug_only(self):
        """
        KNOWN BUG (part 1): the post_delete hook passes only the slug to the task...
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        slug = uploaded_file.slug

        uploaded_file.delete()

        self.delete_archived_file.delay.assert_called_once_with(slug)

    def test_delete_archived_file_task_cannot_find_row_after_manual_delete(self):
        """
        KNOWN BUG (part 2): ...but by the time the task runs the row is gone, so it fails and the NAS copy of a
        manually deleted file is never removed.
        """
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        slug = uploaded_file.slug
        uploaded_file.delete()

        self.assertFalse(self.real_delete_archived_file(slug))

        self.sftp.remove.assert_not_called()

    # ------------------------------------------------------------------------------------------------------------ #
    #                                             Orphan cleanup - local                                           #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_orphan_cleanup_local_removes_orphans_and_keeps_tracked_files(self):
        tracked = self.make_file()
        directory = os.path.dirname(tracked.file.path)
        orphan = os.path.join(directory, "orphan01.txt")
        thumb_dir = os.path.join(directory, "THUMBNAIL")
        os.makedirs(thumb_dir, exist_ok=True)
        tracked_thumb = os.path.join(thumb_dir, f"{tracked.slug}.jpeg")
        for path in (orphan, tracked_thumb):
            with open(path, "wb") as f:
                f.write(b"x")

        tasks.cleanup_orphaned_files_local()

        self.assertFalse(os.path.exists(orphan))
        self.assertTrue(os.path.exists(tracked.file.path))
        self.assertTrue(os.path.exists(tracked_thumb))  # thumbnails are matched by slug too

    def test_orphan_cleanup_local_also_deletes_files_outside_the_upload_type_directories(self):
        """
        KNOWN BUG: os.walk(MEDIA_ROOT, upload_type) passes upload_type as the `topdown` argument, so it walks the
        whole MEDIA_ROOT (three times) instead of MEDIA_ROOT/<upload_type>.
        """
        stray_dir = os.path.join(self.media_root, "not_an_upload_type")
        os.makedirs(stray_dir)
        stray = os.path.join(stray_dir, "stray001.txt")
        with open(stray, "wb") as f:
            f.write(b"x")

        tasks.cleanup_orphaned_files_local()

        self.assertFalse(os.path.exists(stray))

    # ------------------------------------------------------------------------------------------------------------ #
    #                                            Orphan cleanup - archived                                         #
    # ------------------------------------------------------------------------------------------------------------ #

    def nas_entry(self, filename, regular=True):
        mode = stat.S_IFREG | 0o644 if regular else stat.S_IFDIR | 0o755
        return SimpleNamespace(filename=filename, st_mode=mode)

    def set_nas_listing(self, listing):
        """
        listing: {"/nas/archive/API/TEXT": [entries]}; any other directory is empty
        """
        self.sftp.listdir_attr.side_effect = lambda path: listing.get(path, [])

    def test_orphan_cleanup_archived_removes_orphans_only(self):
        tracked = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.set_nas_listing({
            "/nas/archive/API/TEXT": [
                self.nas_entry(f"{tracked.slug}.txt"),
                self.nas_entry("orphan01.txt"),
                self.nas_entry("subdir", regular=False),
            ],
        })

        self.assertTrue(tasks.cleanup_orpahaned_files_archived())

        self.sftp.remove.assert_called_once_with("/nas/archive/API/TEXT/orphan01.txt")

    def test_orphan_cleanup_archived_has_no_safety_guard(self):
        """
        KNOWN GAP: with an empty database every file on the NAS looks orphaned and all of them are deleted
        """
        self.assertEqual(UploadedFile.objects.count(), 0)
        self.set_nas_listing({
            "/nas/archive/API/TEXT": [self.nas_entry(f"file000{i}.txt") for i in range(3)],
        })

        self.assertTrue(tasks.cleanup_orpahaned_files_archived())

        self.assertEqual(self.sftp.remove.call_count, 3)

    def test_orphan_cleanup_archived_aborts_if_a_nas_directory_is_missing(self):
        """
        KNOWN BUG: a missing <upload_type>/<file_type> directory on the NAS aborts the whole run
        """
        def listdir_attr(path):
            if path == "/nas/archive/MANUAL/FILE":  # first directory visited
                raise FileNotFoundError(path)
            if path == "/nas/archive/API/TEXT":
                return [self.nas_entry("orphan01.txt")]
            return []
        self.sftp.listdir_attr.side_effect = listdir_attr

        self.assertFalse(tasks.cleanup_orpahaned_files_archived())

        self.sftp.remove.assert_not_called()

    def test_orphan_cleanup_archived_needs_trailing_slash_on_nas_path(self):
        """
        Quirk: this task builds paths with NAS_PATH + ..., every other task uses os.path.join
        """
        self.sftp.listdir_attr.return_value = []
        with mock.patch.object(tasks, "NAS_PATH", "/nas/archive"):
            tasks.cleanup_orpahaned_files_archived()
        self.sftp.listdir_attr.assert_any_call("/nas/archiveMANUAL/FILE")

    def test_cleanup_orphaned_files_async_triggers_both_cleanups(self):
        with mock.patch.object(tasks, "cleanup_orphaned_files_local") as local, \
             mock.patch.object(tasks, "cleanup_orpahaned_files_archived") as archived:
            tasks.cleanup_orphaned_files_async()
        local.delay.assert_called_once_with()
        archived.delay.assert_called_once_with()

    # ------------------------------------------------------------------------------------------------------------ #
    #                                             maintain_oembed_cache                                            #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_maintain_oembed_cache_with_empty_cache_is_a_noop(self):
        with mock.patch.dict(tasks.OEMBED_CACHE, {}, clear=True):
            tasks.maintain_oembed_cache()
            self.assertEqual(len(tasks.OEMBED_CACHE), 0)

    def test_maintain_oembed_cache_crashes_when_it_prunes_an_entry(self):
        """
        KNOWN BUG: `cache_copy = OEMBED_CACHE` is not a copy, so deleting while iterating raises RuntimeError.
        The comparison also uses now + CACHE_AGE, so even a brand new entry counts as expired.
        NOTE: assumes cache values are (response, aware_datetime) tuples, as the task itself unpacks them.
        """
        fresh = ({"oembed": "response"}, timezone.now())
        with mock.patch.dict(tasks.OEMBED_CACHE, {"slug0001": fresh}, clear=True):
            with self.assertRaises(RuntimeError):
                tasks.maintain_oembed_cache()
