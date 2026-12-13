from io import BytesIO

from PIL import Image, ImageOps


def public_image(content):
    """Derive a public rendition, including for previously stored originals."""
    with Image.open(BytesIO(bytes(content)), formats=("JPEG", "PNG", "WEBP")) as source:
        if source.width * source.height > 25_000_000:
            raise ValueError("Photo resolution limit")
        fmt = source.format
        source.load()
        corrected = ImageOps.exif_transpose(source)
        alpha = "A" in corrected.getbands() or "transparency" in corrected.info
        clean = corrected.convert("RGBA" if alpha and fmt != "JPEG" else "RGB")
        clean.info.clear()
        out = BytesIO()
        clean.save(out, format=fmt, **({"quality": 92} if fmt in ("JPEG", "WEBP") else {}))
        return out.getvalue()
