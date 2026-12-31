from xml.etree import ElementTree
from django.test import SimpleTestCase
from filehost.models import UploadedFile


class SvgPreviewTests(SimpleTestCase):
    def build_preview(self, filename, mime_type):
        # Never saved, so no database is needed
        return UploadedFile(slug="abc12345", file_path=f"API/FILE/{filename}", mime_type=mime_type).svg_preview

    def text_lines(self, svg):
        return [node.text for node in ElementTree.fromstring(svg).iter("{http://www.w3.org/2000/svg}tspan")]

    def test_shows_filename_and_extension(self):
        lines = self.text_lines(self.build_preview("abc12345.tar.gz", "application/x-tar"))
        self.assertEqual(lines[:2], ["abc12345.tar.gz", "tar.gz"])

    def test_splits_the_mime_type_over_three_lines(self):
        for length in (10, 32, 33, 64, 65, 73):
            with self.subTest(length=length):
                mime_type = ("abcdefghij" * 8)[:length]
                lines = self.text_lines(self.build_preview("abc12345.bin", mime_type))
                self.assertEqual(len(lines), 5)
                self.assertEqual("".join(lines[2:]).strip(), mime_type)

    def test_escapes_the_filename(self):
        filename = "abc12345.<img src=x onerror=alert(1)>"
        svg = self.build_preview(filename, "application/octet-stream")
        self.assertNotIn("<img", svg)
        self.assertEqual(self.text_lines(svg)[0], filename)