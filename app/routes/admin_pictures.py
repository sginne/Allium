import base64
import re

from flask import Blueprint, abort, redirect, request, url_for

from app import db
from app.models import Picture
from app.security import admin_required

from . import page
from .picture import decode, normalize

admin_picture_blueprint = Blueprint("admin_pictures", __name__)


@admin_picture_blueprint.route("/admin_add_picture", methods=["GET", "POST"])
@admin_required
def add_picture():
    if request.method == "GET":
        return page("admin-add-picture", active="add-picture")
    name = request.form.get("name", "").strip()
    if not re.fullmatch(r"[\w.-]{1,64}", name) or name in {"0", ".", ".."}:
        abort(400, "Choose a picture name using letters, numbers, dots, underscores or dashes.")
    upload = request.files.get("imageFile")
    try:
        data = upload.read() if upload else decode(request.form.get("picture", ""))
        jpeg = normalize(data)
    except ValueError:
        abort(400, "Upload a valid image under 4 MiB and 16 megapixels.")
    db.session.connection().exec_driver_sql("BEGIN IMMEDIATE")
    if db.session.scalar(db.select(Picture.id).filter_by(name=name)):
        abort(409, "Picture name already exists.")
    encoded = "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")
    db.session.add(Picture(name=name, picture=encoded))
    db.session.commit()
    return redirect(url_for("admin_pictures.modify_picture"), code=303)


@admin_picture_blueprint.get("/admin_modify_picture")
@admin_required
def modify_picture():
    pictures = db.session.execute(db.select(Picture.id, Picture.name).order_by(Picture.id)).all()
    return page("admin-modify-picture", active="modify-picture", pictures=pictures)


@admin_picture_blueprint.post("/admin_modify_picture/delete/<int:picture_id>")
@admin_required
def delete_picture(picture_id):
    db.session.delete(db.get_or_404(Picture, picture_id))
    db.session.commit()
    return redirect(url_for("admin_pictures.modify_picture"), code=303)
