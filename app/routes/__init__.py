from flask import current_app, render_template


def page(name, **context):
    return render_template(current_app.config["TEMPLATE_NAME"] + "/" + name + ".html", **context)


def register(app):
    from .admin import admin_blueprint
    from .admin_item import admin_item_blueprint
    from .admin_pictures import admin_picture_blueprint
    from .base import base_blueprint
    from .item import item_blueprint
    from .order import order_blueprint
    from .picture import picture_blueprint

    for blueprint in (
        base_blueprint,
        item_blueprint,
        order_blueprint,
        picture_blueprint,
        admin_blueprint,
        admin_item_blueprint,
        admin_picture_blueprint,
    ):
        app.register_blueprint(blueprint)
