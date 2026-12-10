"""Read article update dates from the archived page itself."""
import json
from datetime import date, datetime
from html.parser import HTMLParser

from .requirements import decode_document

ARTICLE_TYPES = {"Article", "TechArticle", "APIReference", "NewsArticle", "BlogPosting"}


class ArticleMetadata(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical = set()
        self.titles = set()
        self.dates = set()
        self.articles = []
        self.active = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if len(attributes) != len(attrs):
            return
        if tag == "link" and attributes.get("rel") == "canonical" and attributes.get("href"):
            self.canonical.add(_page(attributes["href"]))
        if tag == "meta" and attributes.get("content"):
            if attributes.get("property") == "article:modified_time":
                self.dates.add(attributes["content"])
            if attributes.get("property") == "og:title":
                self.titles.add(attributes["content"])
        if tag == "script" and attributes.get("type") == "application/ld+json" and "src" not in attributes:
            self.active = []

    def handle_data(self, data):
        if self.active is not None:
            self.active.append(data)

    def handle_endtag(self, tag):
        if tag != "script" or self.active is None:
            return
        content = "".join(self.active)
        self.active = None
        try:
            data = json.loads(content)
        except (ValueError, RecursionError):
            return
        for entry in data if isinstance(data, list) else [data]:
            if isinstance(entry, dict):
                self.articles.append(entry)
                if isinstance(entry.get("@graph"), list):
                    self.articles.extend(item for item in entry["@graph"] if isinstance(item, dict))


def _page(value):
    return value.strip().partition("#")[0].rstrip("/") if isinstance(value, str) else ""


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        return (datetime.fromisoformat(value).date() if "T" in value else date.fromisoformat(value)).isoformat()
    except ValueError:
        return None


def article_date(artifacts, capture):
    mime = capture["mime_type"]
    if mime.partition(";")[0].strip().lower() not in {"text/html", "application/xhtml+xml"}:
        return None
    html, _ = decode_document(artifacts.bytes(capture["raw"]), mime)
    metadata = ArticleMetadata()
    metadata.feed(html)
    metadata.close()
    # These exports already passed the extractor's document ID and URL checks.
    values = [doc.get("updated_time") for doc in artifacts.json(capture["section_index"]).get("embedded_documents", [])]
    values.extend(metadata.dates)
    for item in metadata.articles:
        kind = item.get("@type")
        kinds = kind if isinstance(kind, list) else [kind]
        if not any(isinstance(name, str) and name in ARTICLE_TYPES for name in kinds):
            continue
        url = _page(item.get("url"))
        title = item.get("headline")
        if url and (url == _page(capture["final_url"]) or
                    metadata.canonical == {url} and isinstance(title, str) and metadata.titles == {title}):
            values.append(item.get("dateModified"))
    dates = {day for value in values if (day := _date(value)) is not None}
    return next(iter(dates)) if len(dates) == 1 else None
