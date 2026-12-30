"""Render the shop's small description syntax without trusting embedded HTML."""

import re

from markupsafe import Markup, escape

_MARKUP = re.compile(r"\*\*(.+?)\*\*|''(.+?)''|!\[-([\w.-]{1,64})-\]|\n")


def markup(text):
    text = (text or "").replace("\r\n", "\n")
    output = []
    position = 0
    for match in _MARKUP.finditer(text):
        output.append(escape(text[position : match.start()]))
        bold, italic, image = match.groups()
        if bold:
            output.append(Markup("<b>{}</b>").format(bold))
        elif italic:
            output.append(Markup("<i>{}</i>").format(italic))
        elif image:
            output.append(
                Markup(
                    '<div class="float-left popover popover-right">'
                    '<img class="card mx-2" width="100" alt="" src="/picture/{0}">'
                    '<div class="popover-container"><img width="400" alt="" src="/picture/{0}"></div></div>'
                ).format(image)
            )
        else:
            output.append(Markup("<br>"))
        position = match.end()
    output.append(escape(text[position:]))
    return Markup("").join(output)
