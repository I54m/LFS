import mimetypes
import os

# Only for types the vendored table is missing or gets wrong
OVERRIDES = {
    ".tar.gz": "application/x-tar",
    ".gz": "application/x-gzip",
    ".md": "text/markdown",
    ".yml": "text/yaml",
    ".yaml": "text/yaml",
    ".obj": "model/obj",
    ".stl": "model/stl",
    ".glb": "model/gltf-binary",
}

_table = mimetypes.MimeTypes()
_table.read(os.path.join(os.path.dirname(__file__), "data", "mime.types"))


def guess_mime_type(filename: str) -> str:
    lowered = filename.lower()
    for extension in sorted(OVERRIDES, key=len, reverse=True):
        if lowered.endswith(extension):
            return OVERRIDES[extension]
    mime_type, _encoding = _table.guess_type(lowered)
    return mime_type or "application/octet-stream"