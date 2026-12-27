"""Search metadata for the public documentation."""

import re
from textwrap import shorten

from jinja2.filters import do_striptags
from markupsafe import escape


def on_page_content(html, *, page, **kwargs):
    """Use the introduction when the author hasn't supplied a search snippet."""
    if page.title == "Overview" and page.toc.items and page.toc.items[0].level == 1:
        page.meta.setdefault("title", escape(do_striptags(page.toc.items[0].title)))

    if not page.meta.get("description"):
        for paragraph in re.findall(r"<p>(.*?)</p>", html, re.DOTALL):
            text = do_striptags(paragraph)
            if len(text) >= 50 and "<img" not in paragraph:
                # Material interpolates descriptions into an unescaped HTML attribute.
                page.meta["description"] = escape(shorten(text, width=165, placeholder="…"))
                break
    return html
