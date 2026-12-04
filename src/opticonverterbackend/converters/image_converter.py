"""Image format conversions."""

from PIL import Image, ImageOps

from .common import MAX_IMAGE_PIXELS, ConversionFailure

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass


IMAGE_INPUTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".avif",
    ".gif",
    ".bmp",
    ".tif",
    ".tiff",
    ".heic",
    ".heif",
}
IMAGE_OUTPUTS = {".png", ".jpg", ".jpeg", ".webp", ".avif"}


def image_convert(source, output, target, quality, resize=None):
    try:
        with Image.open(source) as opened:
            if opened.width * opened.height > MAX_IMAGE_PIXELS:
                raise ConversionFailure("Images over 40 megapixels aren't supported.")
            image = ImageOps.exif_transpose(opened)
            try:
                if resize:
                    width, height, resize_mode = resize
                    resized = (
                        ImageOps.fit(image, (width, height))
                        if resize_mode == "crop"
                        else ImageOps.contain(image, (width, height))
                    )
                    if image is not opened:
                        image.close()
                    image = resized

                if target == ".pdf":
                    _save_as_pdf(image, output)
                    return

                image_format = {
                    ".jpg": "JPEG",
                    ".jpeg": "JPEG",
                    ".png": "PNG",
                    ".webp": "WEBP",
                    ".avif": "AVIF",
                }[target]
                converted = _convert_mode(image, image_format)
                try:
                    options = (
                        {"quality": quality} if image_format in {"JPEG", "WEBP", "AVIF"} else {}
                    )
                    converted.save(output, image_format, **options)
                finally:
                    if converted is not image:
                        converted.close()
            finally:
                if image is not opened:
                    image.close()
    except (OSError, ValueError, KeyError) as exc:
        if isinstance(exc, ConversionFailure):
            raise
        raise ConversionFailure(
            "The image format could not be decoded. HEIC files require pillow-heif support."
        ) from exc


def _save_as_pdf(image, output):
    if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
        rgba = image.convert("RGBA")
        try:
            background = Image.new("RGB", rgba.size, "white")
            try:
                background.paste(rgba, mask=rgba.getchannel("A"))
                background.save(output, "PDF", resolution=150)
            finally:
                background.close()
        finally:
            rgba.close()
        return

    converted = image if image.mode == "RGB" else image.convert("RGB")
    try:
        converted.save(output, "PDF", resolution=150)
    finally:
        if converted is not image:
            converted.close()


def _convert_mode(image, image_format):
    if image_format == "JPEG":
        if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
            rgba = image.convert("RGBA")
            try:
                background = Image.new("RGB", rgba.size, "white")
                try:
                    background.paste(rgba, mask=rgba.getchannel("A"))
                except Exception:
                    background.close()
                    raise
            finally:
                rgba.close()
            return background
        return image if image.mode == "RGB" else image.convert("RGB")
    if image_format == "PNG" and image.mode not in {"RGB", "RGBA", "L", "LA"}:
        return image.convert("RGBA")
    if image_format in {"WEBP", "AVIF"} and image.mode not in {"RGB", "RGBA"}:
        return image.convert("RGBA" if "A" in image.getbands() else "RGB")
    return image
