"""Browser lookups are explicit clicks. The NAS never fetches these URL templates."""
from urllib.parse import urlsplit

from .common import web_url


def valid_template(template):
    if not web_url(template) or template.count("{query}") != 1:
        return False
    parts = urlsplit(template)
    return "{query}" in parts.path or "{query}" in parts.query


def website(kind, label, description, *, template="", lookup="keyword", customizable=False):
    fields = [] if template and not customizable else [{"key": "url", "label": "Адрес поиска с {query}", "type": "url",
                                   "required": not template, "max_length": 1500}]
    return {"kind": kind, "label": label, "description": description, "fields": fields,
            "mode": "browser", "lookup": lookup, "template": template}
