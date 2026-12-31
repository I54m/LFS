import os
import posixpath
import stat
import shutil
import tempfile
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock
from django.test import TestCase, override_settings, SimpleTestCase, tag
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from django.conf import settings

from filehost import nas, tasks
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
        self.assertIsInstance(nas.NAS_SFTP_PORT, int)

    @tag("nas")
    def test_sftp_connection(self):
        """
        test that the sftp connection works as intended and is configured correctly
        """
        self.assertTrue(tasks.test_sftp())

class CeleryTaskBehaviourTests(TestCase):
    """
    Characterization tests for expire_files, archive_files, localise_file(s), delete_archived_file,
    the orphan cleanups and test_sftp.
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

        # Fake paramiko inside nas.py: Transport(...) -> self.transport, SFTPClient.from_transport(...) -> self.sftp
        self.paramiko = self._patch(mock.patch.object(nas, "paramiko"))
        self.transport = self.paramiko.Transport.return_value
        self.sftp = self.paramiko.SFTPClient.from_transport.return_value
        # nas_connection() uses the client as a context manager, so entering it must give back the same mock
        self.sftp.__enter__.return_value = self.sftp

        # Known NAS settings and a non-local environment (expire_files skips itself when DJANGO_ENV == "local")
        self._patch(mock.patch.multiple(
            nas,
            NAS_HOST="nas.test",
            NAS_SFTP_PORT=22,
            NAS_USERNAME="tester",
            PRIVATE_KEY_PATH="/fake/key",
        ))
        self._patch(mock.patch.multiple(
            tasks,
            NAS_PATH=NAS_TEST_PATH,
            DJANGO_ENV="production",
            ORPHAN_CLEANUP_DRY_RUN=False,
        ))

    def _patch(self, patcher):
        mocked = patcher.start()
        self.addCleanup(patcher.stop)
        return mocked

    def write_old_file(self, path):
        """Create a file that is old enough for the local orphan cleanup to consider it"""
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(b"x")
        old = timezone.now().timestamp() - tasks.ORPHAN_MIN_AGE_SECONDS - 60
        os.utime(path, (old, old))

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
        return posixpath.join(tasks.NAS_PATH, uploaded_file.file_path)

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
    #                                                  test_sftp                                                   #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_sftp_helper_succeeds_and_closes_connection(self):
        self.assertTrue(tasks.test_sftp())
        self.paramiko.Transport.assert_called_once_with(("nas.test", 22))
        self.sftp.listdir.assert_called_once()
        self.sftp.__exit__.assert_called_once()
        self.transport.close.assert_called_once()

    def test_sftp_helper_logs_and_returns_false_when_transport_cannot_be_created(self):
        self.paramiko.Transport.side_effect = OSError("no route to host")
        with self.assertLogs("filehost.tasks", level="ERROR"):
            self.assertFalse(tasks.test_sftp())

    def test_connection_is_closed_when_connect_fails(self):
        self.transport.connect.side_effect = Exception("auth failed")
        self.assertFalse(tasks.test_sftp())
        self.transport.close.assert_called_once()

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                 moving claim                                                 #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_moving_refuses_a_file_another_worker_has_claimed(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        stale_copy = UploadedFile.objects.get(slug=uploaded_file.slug)

        with tasks.moving(uploaded_file):
            with self.assertRaises(RuntimeError):
                with tasks.moving(stale_copy):
                    self.fail("the second claim should not get this far")

    # ------------------------------------------------------------------------------------------------------------ #
    #                                            skip in local decorator                                           #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_nas_tasks_do_nothing_in_local_env(self):
        calls = (
            (tasks.expire_files, ()),
            (tasks.archive_files, (["anyslug1"],)),
            (tasks.localise_files, (["anyslug1"],)),
            (tasks.localise_file, ("anyslug1",)),
            (self.real_delete_archived_file, ("anyslug1",)),
            (tasks.cleanup_orphaned_files_archived, ()),
        )
        with mock.patch.object(tasks, "DJANGO_ENV", "local"):
            for task, arguments in calls:
                with self.subTest(task=task.name):
                    self.assertTrue(task(*arguments))

        self.paramiko.Transport.assert_not_called()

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
        # set_archived() -> 724 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=settings.FILE_EXPIRY_DAYS_ARCHIVED))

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
        self.sftp.remove.side_effect = FileNotFoundError("gone")

        self.assertTrue(tasks.expire_files())

        self.sftp.remove.assert_called_once()
        self.assertFalse(UploadedFile.objects.filter(slug=slug).exists())

    def test_expire_files_failure_restores_file_state(self):
        uploaded_file = self.make_file(expired=True)
        local_path = uploaded_file.file.path
        self.sftp.put.side_effect = self.fake_put(fail_for=local_path)

        self.assertFalse(tasks.expire_files())

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)
        self.assertTrue(os.path.isfile(local_path))

    def test_expire_files_missing_local_file_restores_file_state(self):
        uploaded_file = self.make_file(expired=True)
        os.remove(uploaded_file.file.path)

        self.assertFalse(tasks.expire_files())

        self.sftp.put.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_expire_files_keeps_going_after_one_file_fails(self):
        bad = self.make_file(expired=True, name="bad.txt")
        good = self.make_file(expired=True, name="good.txt")
        self.sftp.put.side_effect = self.fake_put(fail_for=bad.file.path)

        self.assertFalse(tasks.expire_files())  # False because at least one file failed

        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.state, UploadedFile.State.LOCAL)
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
        # set_archived() -> 724 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=settings.FILE_EXPIRY_DAYS_ARCHIVED))

    def test_archive_files_skips_files_that_are_not_local(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)

        self.assertTrue(tasks.archive_files([uploaded_file.slug]))

        self.sftp.put.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

    def test_archive_files_failure_restores_file_state(self):
        uploaded_file = self.make_file()
        self.sftp.put.side_effect = IOError("simulated NAS failure")

        self.assertFalse(tasks.archive_files([uploaded_file.slug]))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_archive_files_unknown_slug_does_not_stop_the_batch(self):
        uploaded_file = self.make_file()

        self.assertFalse(tasks.archive_files(["nosuchsl", uploaded_file.slug]))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)
        self.sftp.put.assert_called_once()

    def test_archive_files_skips_a_persistent_file_and_carries_on(self):
        persistent_file = self.make_file(persistent=True)
        normal_file = self.make_file()
        local_path = persistent_file.file.path

        self.assertFalse(tasks.archive_files([persistent_file.slug, normal_file.slug]))

        self.sftp.put.assert_called_once()
        persistent_file.refresh_from_db()
        normal_file.refresh_from_db()
        self.assertEqual(persistent_file.state, UploadedFile.State.LOCAL)
        self.assertTrue(os.path.exists(local_path))
        self.assertEqual(normal_file.state, UploadedFile.State.ARCHIVED)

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
        # set_expiration() -> 180 days
        self.assertEqual(uploaded_file.expiration_date, timezone.localdate() + timedelta(days=settings.FILE_EXPIRY_DAYS_LOCAL))

    def test_localise_file_treats_local_file_as_already_done(self):
        uploaded_file = self.make_file()

        with self.assertLogs("filehost.tasks", level="WARNING"):
            self.assertTrue(tasks.localise_file(uploaded_file.slug))

        self.sftp.get.assert_not_called()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.LOCAL)

    def test_localise_file_unknown_slug_returns_false(self):
        self.assertFalse(tasks.localise_file("nosuchsl"))
        self.sftp.get.assert_not_called()

    def test_localise_file_failure_restores_file_state(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.sftp.get.side_effect = IOError("simulated NAS failure")

        self.assertFalse(tasks.localise_file(uploaded_file.slug))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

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

        self.paramiko.Transport.assert_called_once()
        self.sftp.get.assert_called_once()
        archived.refresh_from_db()
        local.refresh_from_db()
        self.assertEqual(archived.state, UploadedFile.State.LOCAL)
        self.assertEqual(local.state, UploadedFile.State.LOCAL)

    def test_localise_files_leaves_files_untouched_when_nas_is_unreachable(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.paramiko.Transport.side_effect = OSError("no route to host")

        self.assertFalse(tasks.localise_files([uploaded_file.slug]))

        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

    def test_localise_files_keeps_going_after_one_file_fails_and_restores_its_state(self):
        bad = self.make_file(state=UploadedFile.State.ARCHIVED, name="bad.txt")
        good = self.make_file(state=UploadedFile.State.ARCHIVED, name="good.txt")
        self.sftp.get.side_effect = self.fake_get(fail_for=self.nas_path(bad))

        self.assertFalse(tasks.localise_files([bad.slug, good.slug]))

        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.state, UploadedFile.State.ARCHIVED)
        self.assertEqual(good.state, UploadedFile.State.LOCAL)

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                batch runners                                                 #
    # ------------------------------------------------------------------------------------------------------------ #

    def test_run_batch_processes_every_file_over_one_connection(self):
        slugs = [self.make_file().slug, self.make_file().slug]
        process = mock.Mock()

        self.assertTrue(tasks._run_batch("test", slugs, process))

        self.assertEqual(process.call_count, 2)
        self.paramiko.Transport.assert_called_once()

    def test_run_batch_carries_on_after_a_failure_and_logs_the_slug(self):
        bad = self.make_file()
        good = self.make_file()
        process = mock.Mock(side_effect=[IOError("simulated failure"), None])

        with self.assertLogs("filehost.tasks", level="ERROR") as logs:
            self.assertFalse(tasks._run_batch("test", [bad.slug, good.slug], process))

        self.assertEqual(process.call_count, 2)
        self.assertIn(bad.slug, logs.output[0])

    def test_run_batch_processes_nothing_when_nas_is_unreachable(self):
        self.paramiko.Transport.side_effect = OSError("no route to host")
        process = mock.Mock()

        with self.assertLogs("filehost.tasks", level="ERROR"):
            self.assertFalse(tasks._run_batch("test", [self.make_file().slug], process))

        process.assert_not_called()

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

    def test_delete_archived_file_failure_keeps_the_file_archived(self):
        uploaded_file = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.sftp.remove.side_effect = IOError("simulated NAS failure")

        self.assertFalse(self.real_delete_archived_file(uploaded_file.slug))

        self.sftp.remove.assert_called_once()
        uploaded_file.refresh_from_db()
        self.assertEqual(uploaded_file.state, UploadedFile.State.ARCHIVED)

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
            self.write_old_file(path)

        tasks.cleanup_orphaned_files_local()

        self.assertFalse(os.path.exists(orphan))
        self.assertTrue(os.path.exists(tracked.file.path))
        self.assertTrue(os.path.exists(tracked_thumb))  # thumbnails are matched by slug too

    def test_orphan_cleanup_local_ignores_files_outside_the_upload_type_directories(self):
        stray = os.path.join(self.media_root, "not_an_upload_type", "stray001.txt")
        self.make_file()
        self.write_old_file(stray)

        tasks.cleanup_orphaned_files_local()

        self.assertTrue(os.path.exists(stray))

    def test_orphan_cleanup_local_skips_new_files(self):
        tracked = self.make_file()
        new_file = os.path.join(os.path.dirname(tracked.file.path), "orphan01.txt")
        with open(new_file, "wb") as handle:
            handle.write(b"x")

        tasks.cleanup_orphaned_files_local()

        self.assertTrue(os.path.exists(new_file))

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

        self.assertTrue(tasks.cleanup_orphaned_files_archived())

        self.sftp.remove.assert_called_once_with("/nas/archive/API/TEXT/orphan01.txt")

    def test_orphan_cleanup_archived_refuses_when_database_is_empty(self):
        self.set_nas_listing({
            "/nas/archive/API/TEXT": [self.nas_entry(f"file000{index}.txt") for index in range(3)],
        })

        self.assertFalse(tasks.cleanup_orphaned_files_archived())

        self.sftp.remove.assert_not_called()

    def test_orphan_cleanup_archived_refuses_when_most_files_look_orphaned(self):
        self.make_file(state=UploadedFile.State.ARCHIVED)
        self.set_nas_listing({
            "/nas/archive/API/TEXT": [self.nas_entry(f"file{index:04}.txt") for index in range(20)],
        })

        self.assertFalse(tasks.cleanup_orphaned_files_archived())

        self.sftp.remove.assert_not_called()

    def test_orphan_cleanup_archived_dry_run_deletes_nothing(self):
        tracked = self.make_file(state=UploadedFile.State.ARCHIVED)
        self.set_nas_listing({
            "/nas/archive/API/TEXT": [self.nas_entry(f"{tracked.slug}.txt"), self.nas_entry("orphan01.txt")],
        })

        with mock.patch.object(tasks, "ORPHAN_CLEANUP_DRY_RUN", True):
            self.assertTrue(tasks.cleanup_orphaned_files_archived())

        self.sftp.remove.assert_not_called()

    def test_orphan_cleanup_archived_skips_a_missing_nas_directory(self):
        tracked = self.make_file(state=UploadedFile.State.ARCHIVED)

        def listdir_attr(path):
            if path == "/nas/archive/MANUAL/FILE":  # first directory visited
                raise FileNotFoundError(path)
            if path == "/nas/archive/API/TEXT":
                return [self.nas_entry(f"{tracked.slug}.txt"), self.nas_entry("orphan01.txt")]
            return []
        self.sftp.listdir_attr.side_effect = listdir_attr

        self.assertTrue(tasks.cleanup_orphaned_files_archived())

        self.sftp.remove.assert_called_once_with("/nas/archive/API/TEXT/orphan01.txt")

    def test_orphan_cleanup_archived_works_without_trailing_slash_on_nas_path(self):
        self.sftp.listdir_attr.return_value = []
        with mock.patch.object(tasks, "NAS_PATH", "/nas/archive"):
            tasks.cleanup_orphaned_files_archived()
        self.sftp.listdir_attr.assert_any_call("/nas/archive/MANUAL/FILE")

    def test_cleanup_orphaned_files_async_triggers_both_cleanups(self):
        with mock.patch.object(tasks, "cleanup_orphaned_files_local") as local, \
             mock.patch.object(tasks, "cleanup_orphaned_files_archived") as archived:
            tasks.cleanup_orphaned_files_async()
        local.delay.assert_called_once_with()
        archived.delay.assert_called_once_with()