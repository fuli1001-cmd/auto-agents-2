from types import SimpleNamespace

import pytest

from auto_agents_2.research_article_dates import article_date


@pytest.mark.parametrize(("html", "embedded", "expected"), [
    ('<link rel="canonical" href="https://docs.example.com/page">'
     '<meta property="og:title" content="Service reference">'
     '<script type="application/ld+json">{"@type":"TechArticle","headline":"Service reference",'
     '"url":"https://docs.example.com/page","dateModified":"2026-10-28T13:02:25Z"}</script>', [], "2026-10-28"),
    ('<script type="application/ld+json">{"@type":"WebSite","url":"https://example.com/app/page",'
     '"dateModified":"2026-10-28"}</script>', [], None),
    ('<script type="application/ld+json">{"@type":"TechArticle","url":"https://example.com/app/other",'
     '"dateModified":"2026-10-28"}</script>', [], None),
    ('<meta property="article:modified_time" content="2026-10-28">'
     '<meta property="article:modified_time" content="2026-10-29">', [], None),
    ('<meta property="article:modified_time" content="2026-02-30">', [], None),
    ('<h1>Article</h1>', [{"updated_time": "2026-11-18T03:48:00Z"}], "2026-11-18"),
])
def test_article_date_comes_from_matching_page_metadata(html, embedded, expected):
    artifacts = SimpleNamespace(bytes=lambda _: html.encode(), json=lambda _: {"embedded_documents": embedded})
    capture = {"mime_type": "text/html", "final_url": "https://example.com/app/page", "raw": {}, "section_index": {}}
    assert article_date(artifacts, capture) == expected
