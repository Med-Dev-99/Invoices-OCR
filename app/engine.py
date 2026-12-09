"""Reading documents: OCRia-nano-1 (or Tesseract) through LiteParse, in isolated worker processes."""
import io

from liteparse import LiteParse
from liteparse.types import ParseError, ParseTimeoutError
from PIL import Image

from . import config

PREVIEW_WIDTH = 1200
IMAGE_TYPES = {"PNG": ".png", "JPEG": ".jpg", "TIFF": ".tif", "BMP": ".bmp", "WEBP": ".webp"}


class UnsupportedFile(ValueError):
    pass


def check_file(data: bytes) -> str:
    """Return the extension to store the file under. Judged by content, never by name."""
    if data.startswith(b"%PDF-"):
        return ".pdf"
    try:
        with Image.open(io.BytesIO(data)) as image:
            kind, (width, height) = image.format, image.size
    except Exception as error:
        raise UnsupportedFile("Only PDF, PNG, JPEG, TIFF, BMP and WEBP files are supported.") from error
    if kind not in IMAGE_TYPES:
        raise UnsupportedFile("Only PDF, PNG, JPEG, TIFF, BMP and WEBP files are supported.")
    if width * height > config.MAX_IMAGE_PIXELS:
        raise UnsupportedFile("The image has too many pixels.")
    return IMAGE_TYPES[kind]


def to_preview(png: bytes) -> bytes:
    with Image.open(io.BytesIO(png)) as image:
        image = image.convert("RGB")
        image.thumbnail((PREVIEW_WIDTH, PREVIEW_WIDTH * 4))
        out = io.BytesIO()
        image.save(out, "JPEG", quality=82)
    return out.getvalue()


def friendly_error(error: Exception) -> tuple[str, bool]:
    """A message for people, and whether trying again could help."""
    if isinstance(error, ParseTimeoutError):
        return f"Reading took longer than {config.OCR_TIMEOUT_S:.0f} s and was stopped.", False
    if isinstance(error, ParseError):
        text = str(error)
        if "password" in text.lower():
            return "The PDF is password-protected. Remove the password and upload it again.", False
        if "process died" in text or "failed to initialize" in text:
            return "The document reader crashed on this file.", True
        if "invalid PDF" in text or "unsupported file format" in text:
            return "The file is damaged or is not a supported document.", False
        return f"The document could not be read: {text[:200]}", False
    return f"Unexpected error while reading: {type(error).__name__}", True


class Engine:
    def __init__(self) -> None:
        options = dict(
            ocr_backend=config.OCR_BACKEND,
            output_format="markdown",
            image_mode="off",
            extract_blocks=True,
            extract_screenshots=True,
            max_pages=config.MAX_PAGES,
            pool_size=config.OCR_WORKERS,
            parse_timeout=config.OCR_TIMEOUT_S,
            quiet=True,
        )
        if config.OCR_BACKEND == "tesseract":
            options["ocr_language"] = config.OCR_LANGUAGES
            if config.OCR_TESSDATA_PATH:
                options["tessdata_path"] = config.OCR_TESSDATA_PATH
        self.backend = config.OCR_BACKEND
        self._parser = LiteParse(**options)

    def parse(self, data: bytes):
        return self._parser.parse(data)

    def close(self) -> None:
        self._parser.close()
