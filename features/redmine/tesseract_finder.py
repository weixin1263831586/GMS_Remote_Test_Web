"""Compatibility re-export for ``foundation.documents.tesseract_finder``."""

from foundation.documents.tesseract_finder import (
    bundled_tesseract_cmd as bundled_tesseract_cmd,
)
from foundation.documents.tesseract_finder import (
    bundled_tesseract_env as bundled_tesseract_env,
)
from foundation.documents.tesseract_finder import (
    configure_bundled_tesseract as configure_bundled_tesseract,
)
from foundation.documents.tesseract_finder import (
    configure_usable_tesseract as configure_usable_tesseract,
)
from foundation.documents.tesseract_finder import (
    usable_tesseract_cmd as usable_tesseract_cmd,
)


__all__ = [
    "bundled_tesseract_cmd",
    "bundled_tesseract_env",
    "configure_bundled_tesseract",
    "configure_usable_tesseract",
    "usable_tesseract_cmd",
]
