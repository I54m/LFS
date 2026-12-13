"""
One-off backfill for UploadedFile rows that were created before create_thumbnail started recording dimensions.

What it does
  * IMAGE rows with no image_width/image_height: reads the size from the local file, or, for ARCHIVED rows, from the
    copy on the NAS. Pillow only reads the file header to get the size, so the NAS files are NOT downloaded.
  * IMAGE rows with a jpeg thumbnail but no thumbnail_width/thumbnail_height: reads the size from the thumbnail file
    (thumbnails are never archived, they always live on the local disk).
  * Only writes the dimension columns, using queryset.update(), so nothing else on the row changes and none of the
    model's save() hooks (pre_save, post_save, thumbnail generation) run.
  * Never touches the state, the files, or the NAS contents. Safe to run more than once.

Usage (run as the celery user, so any file access matches how the app runs):
    python manage.py backfill_image_dimensions --dry-run            # measure everything, write nothing
    python manage.py backfill_image_dimensions --slug AbCd1234      # try a single row first
    python manage.py backfill_image_dimensions --skip-nas           # local files only (no NAS connection)
    python manage.py backfill_image_dimensions                      # do it
"""

import os
import posixpath
from collections import Counter

import paramiko
from django.core.management.base import BaseCommand
from django.db.models import Q
from PIL import Image

from filehost import tasks  # for the NAS_* settings, so this uses exactly the same connection details as the tasks
from filehost.models import UploadedFile


def measure(fp):
    """
    Width and height of an image, from a path or a file-like object. Uses img.width / img.height, the same as
    create_thumbnail, so backfilled values match the ones recorded for new uploads.
    """
    with Image.open(fp) as img:
        return img.width, img.height


class Command(BaseCommand):
    help = "Backfill image_width/image_height and thumbnail_width/thumbnail_height for rows that lack them."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Measure everything but do not write to the database.")
        parser.add_argument("--skip-nas", action="store_true", help="Do not connect to the NAS (ARCHIVED rows are skipped).")
        parser.add_argument("--slug", help="Only process this one UploadedFile slug.")
        parser.add_argument("--limit", type=int, help="Process at most this many rows in each pass.")

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                NAS connection                                                #
    # ------------------------------------------------------------------------------------------------------------ #

    def get_sftp(self):
        """Connect on first use, so a run with nothing archived to measure never opens a connection."""
        if self._sftp is None:
            self._transport = paramiko.Transport((tasks.NAS_HOST, tasks.NAS_SFTP_PORT))
            private_key = paramiko.RSAKey(filename=tasks.PRIVATE_KEY_PATH)
            self._transport.connect(username=tasks.NAS_USERNAME, pkey=private_key)
            self._sftp = paramiko.SFTPClient.from_transport(self._transport)
        return self._sftp

    def close_sftp(self):
        if self._sftp is not None:
            self._sftp.close()
        if self._transport is not None:
            self._transport.close()
        self._sftp = None
        self._transport = None

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                    passes                                                    #
    # ------------------------------------------------------------------------------------------------------------ #

    def measure_original(self, row, skip_nas):
        """
        Returns ((width, height), source) where source is "local" or "nas", or (None, reason) if it cannot be measured.
        """
        if row.file and os.path.isfile(row.file.path):
            return measure(row.file.path), "local"

        if row.state == UploadedFile.State.LOCAL:
            return None, "local file missing"

        # ARCHIVED, or MOVING with no local copy: the file should be on the NAS
        if skip_nas:
            return None, "skipped (--skip-nas)"
        remote_path = posixpath.join(tasks.NAS_PATH, row.file_path)
        with self.get_sftp().open(remote_path, "rb") as remote_file:
            return measure(remote_file), "nas"

    def backfill_originals(self, options, stats, problems):
        rows = UploadedFile.objects.filter(file_type=UploadedFile.FileType.IMAGE).filter(
            Q(image_width__isnull=True) | Q(image_height__isnull=True)
        ).order_by("pk")
        if options["slug"]:
            rows = rows.filter(slug=options["slug"])
        if options["limit"]:
            rows = rows[: options["limit"]]

        for row in rows.iterator():
            stats["originals checked"] += 1
            try:
                size, source = self.measure_original(row, options["skip_nas"])
            except Exception as e:  # unreadable image, NAS file missing, connection problem...
                stats["originals failed"] += 1
                problems.append(f"{row.slug} ({row.state}): {type(e).__name__}: {e}")
                continue

            if size is None:
                stats[f"originals skipped: {source}"] += 1
                problems.append(f"{row.slug} ({row.state}): {source}")
                continue

            if not options["dry_run"]:
                UploadedFile.objects.filter(pk=row.pk).filter(
                    Q(image_width__isnull=True) | Q(image_height__isnull=True)
                ).update(image_width=size[0], image_height=size[1])
            stats[f"originals measured from {source}"] += 1

    def backfill_thumbnails(self, options, stats, problems):
        rows = UploadedFile.objects.filter(
            file_type=UploadedFile.FileType.IMAGE, thumbnail_path__endswith=".jpeg"
        ).filter(
            Q(thumbnail_width__isnull=True) | Q(thumbnail_height__isnull=True)
        ).order_by("pk")
        if options["slug"]:
            rows = rows.filter(slug=options["slug"])
        if options["limit"]:
            rows = rows[: options["limit"]]

        for row in rows.iterator():
            stats["thumbnails checked"] += 1
            if not row.has_thumbnail:
                stats["thumbnails skipped: file missing"] += 1
                problems.append(f"{row.slug}: thumbnail file missing ({row.thumbnail_path})")
                continue
            try:
                size = measure(row.thumbnail.path)
            except Exception as e:
                stats["thumbnails failed"] += 1
                problems.append(f"{row.slug}: thumbnail {type(e).__name__}: {e}")
                continue

            if not options["dry_run"]:
                UploadedFile.objects.filter(pk=row.pk).filter(
                    Q(thumbnail_width__isnull=True) | Q(thumbnail_height__isnull=True)
                ).update(thumbnail_width=size[0], thumbnail_height=size[1])
            stats["thumbnails measured"] += 1

    # ------------------------------------------------------------------------------------------------------------ #
    #                                                    handle                                                    #
    # ------------------------------------------------------------------------------------------------------------ #

    def handle(self, *args, **options):
        self._sftp = None
        self._transport = None
        stats = Counter()
        problems = []

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("DRY RUN: measuring only, nothing will be written."))

        try:
            self.backfill_originals(options, stats, problems)
            self.backfill_thumbnails(options, stats, problems)
        finally:
            self.close_sftp()

        self.stdout.write("")
        for name in sorted(stats):
            self.stdout.write(f"  {name}: {stats[name]}")
        if problems:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING(f"{len(problems)} rows need a look (first 25):"))
            for line in problems[:25]:
                self.stdout.write(f"  {line}")
        self.stdout.write(self.style.SUCCESS("Done." if not options["dry_run"] else "Dry run done."))