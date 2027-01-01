from django.test import SimpleTestCase

from filehost.models import UploadedFile, get_mime_type


class MimeTableTests(SimpleTestCase):
    def test_table(self):
        file_type = UploadedFile.FileType
        cases = (
            ("photo.png", "image/png", file_type.IMAGE),
            ("photo.JPG", "image/jpeg", file_type.IMAGE),
            ("drawing.svg", "image/svg+xml", file_type.IMAGE),
            ("clip.mp4", "video/mp4", file_type.VIDEO),
            ("song.mp3", "audio/mpeg", file_type.AUDIO),
            ("notes.md", "text/markdown", file_type.TEXT),
            ("font.otf", "font/otf", file_type.FONT),
            ("part.obj", "model/obj", file_type.MODEL),
            ("backup.tar.gz", "application/x-tar", file_type.APPLICATION),
            ("dump.sql.gz", "application/x-gzip", file_type.APPLICATION),
            ("setup.exe", "application/x-msdownload", file_type.APPLICATION),
            ("test.54m", "application/octet-stream", file_type.FILE),
            ("README", "application/octet-stream", file_type.FILE),
        )
        for filename, mime_type, expected_type in cases:
            with self.subTest(filename=filename):
                self.assertEqual(get_mime_type(filename), (mime_type, expected_type))