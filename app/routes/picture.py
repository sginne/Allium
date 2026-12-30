import base64
import binascii
import io
import warnings
from pathlib import Path

from flask import Blueprint, Response
from PIL import Image, ImageOps

from app import db
from app.models import Picture

picture_blueprint = Blueprint("picture", __name__)
PLACEHOLDER = Path(__file__).resolve().parents[2] / "images" / "0.jpg"


def decode(value):
    encoded = value.partition(",")[2] if value.startswith("data:") else value
    try:
        return base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid image encoding.") from None


def normalize(data):
    """Bound decoded size, strip metadata and serve a single safe raster format."""
    if not 0 < len(data) <= 4 * 1024 * 1024:
        raise ValueError("Invalid image size.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as source:
                if source.width * source.height > 16_000_000:
                    raise ValueError("Image too large.")
                image = ImageOps.exif_transpose(source)
                image.thumbnail((800, 600))
                output = io.BytesIO()
                image.convert("RGB").save(output, "JPEG", quality=90)
                return output.getvalue()
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning, SyntaxError):
        raise ValueError("Invalid image.") from None


@picture_blueprint.get("/picture", defaults={"pic_id": "0"})
@picture_blueprint.get("/picture/<pic_id>")
def picture(pic_id):
    data = None
    if pic_id != "0":
        value = db.session.scalar(
            db.select(Picture.picture).filter_by(name=pic_id).order_by(Picture.id)
        )
        if value:
            try:
                data = normalize(decode(value))
            except ValueError:
                pass
    return Response(data or PLACEHOLDER.read_bytes(), mimetype="image/jpeg")
