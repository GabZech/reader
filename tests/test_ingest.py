from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from lxml.html import fromstring

import app.ingest as app_ingest
from app.db import (
    add_item_to_list,
    add_source_to_list,
    connect,
    find_item_id,
    format_when,
    init_db,
    insert_source,
    is_item_in_list,
    item_in_window,
    items_for_list,
    mark_item_read,
    upsert_item,
)
from app.ingest import (
    _image_candidates,
    _recover_missing_images,
    capture_article,
    discover_feed,
    fetch_feed_xml,
    ingest_all_sources,
    ingest_url,
    ingest_xml,
    parse_feed,
    parse_youtube_durations,
    youtube_video_id,
)

FIXTURE = Path(__file__).parent / "fixtures" / "feed.xml"
CAPTURE_FIXTURES = Path(__file__).parent / "fixtures" / "capture"
YOUTUBE_FIXTURES = Path(__file__).parent / "fixtures" / "youtube"
SOURCE_ID = "fixture-rss"
CHANNEL_FEED_URL = (
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCsXVk37bltHxD1rDPwtNM8Q"
)
LONGFORM_FEED_URL = (
    "https://www.youtube.com/feeds/videos.xml?playlist_id=UULFsXVk37bltHxD1rDPwtNM8Q"
)


def _source(conn, window: str | None = "week") -> None:
    insert_source(
        conn,
        source_id=SOURCE_ID,
        kind="rss",
        title="RSS",
        feed_url="https://example.test/feed.xml",
        backfill=None,
    )
    add_source_to_list(conn, SOURCE_ID, "news", window)


def test_parse_feed_reads_items():
    entries = parse_feed(FIXTURE.read_text(encoding="utf-8"), SOURCE_ID)
    assert [entry["title"] for entry in entries] == [
        "First fixture item",
        "Second fixture item",
    ]
    assert "Hello from the fixture feed" in entries[0]["body_html"]


def test_parse_feed_prefers_full_content_over_short_description():
    # Substack puts only the subtitle in <description> and the whole post in
    # <content:encoded>; reading just the description leaves a one-line item.
    xml = """<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
    <channel><title>Substack</title>
      <item>
        <title>Cheaper AI</title>
        <link>https://example.substack.com/p/cheaper-ai</link>
        <guid>https://example.substack.com/p/cheaper-ai</guid>
        <pubDate>Wed, 05 Aug 2026 08:00:00 +0000</pubDate>
        <description>The price is falling 13x year over year</description>
        <content:encoded><![CDATA[<p>The price is falling 13x year over year</p>
        <p>The full article body.</p><h2>A section</h2><p>More detail.</p>]]></content:encoded>
      </item>
    </channel></rss>"""
    (entry,) = parse_feed(xml, SOURCE_ID)
    assert "The full article body." in entry["body_html"]
    assert "<h2>A section</h2>" in entry["body_html"]
    assert entry["word_count"] > 10


def test_ingest_xml_stores_news_items(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn)
    result = ingest_xml(conn, FIXTURE.read_text(encoding="utf-8"), SOURCE_ID)
    conn.commit()
    assert result["created"] == 2
    assert result["kept"] == 2
    assert result["feed_total"] == 2
    items = items_for_list(
        conn, "news", now=datetime(2026, 8, 20, 12, tzinfo=UTC)
    )
    assert [row["title"] for row in items] == [
        "First fixture item",
        "Second fixture item",
    ]
    again = ingest_xml(conn, FIXTURE.read_text(encoding="utf-8"), SOURCE_ID)
    assert again["created"] == 0


def test_ingest_xml_starts_with_the_newest_five_when_limited(tmp_path):
    items_xml = "\n".join(
        f"""
        <item>
          <title>Item {n}</title>
          <link>https://example.test/news/{n}</link>
          <guid>https://example.test/news/{n}</guid>
          <pubDate>Wed, {n:02d} Aug 2026 08:00:00 +0000</pubDate>
          <description>&lt;p&gt;Body {n}&lt;/p&gt;</description>
        </item>
        """
        for n in range(1, 8)
    )
    xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel>
      <title>Many</title>
      {items_xml}
    </channel></rss>"""
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn, window=None)
    result = ingest_xml(conn, xml, SOURCE_ID, limit=5)
    conn.commit()
    assert result["feed_total"] == 7
    assert result["kept"] == 5
    titles = [
        row["title"]
        for row in items_for_list(
            conn, "news", now=datetime(2026, 8, 20, 12, tzinfo=UTC)
        )
    ]
    assert titles == ["Item 7", "Item 6", "Item 5", "Item 4", "Item 3"]


def _dated_feed(days: range) -> str:
    items_xml = "\n".join(
        f"""
        <item>
          <title>Item {n}</title>
          <link>https://example.test/news/{n}</link>
          <guid>https://example.test/news/{n}</guid>
          <pubDate>Wed, {n:02d} Aug 2026 08:00:00 +0000</pubDate>
          <description>&lt;p&gt;Body {n}&lt;/p&gt;</description>
        </item>
        """
        for n in days
    )
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        f'<rss version="2.0"><channel><title>Dated</title>{items_xml}</channel></rss>'
    )


def _stored_titles(conn) -> set[str]:
    return {
        row["title"]
        for row in conn.execute(
            "SELECT title FROM items WHERE source_id = ?", (SOURCE_ID,)
        )
    }


def test_older_items_stay_when_newer_ones_arrive(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn)
    ingest_xml(conn, _dated_feed(range(1, 6)), SOURCE_ID, limit=3)
    conn.commit()
    assert _stored_titles(conn) == {"Item 5", "Item 4", "Item 3"}

    # The oldest kept item is one the reader has read and listed: a sync must
    # not trip over it, nor drop it.
    oldest = find_item_id(conn, SOURCE_ID, "https://example.test/news/3")
    mark_item_read(conn, oldest, "news")
    add_item_to_list(conn, oldest, "later")
    conn.commit()

    result = ingest_xml(conn, _dated_feed(range(1, 8)), SOURCE_ID, limit=3)
    conn.commit()
    assert result["created"] == 2
    assert _stored_titles(conn) == {f"Item {n}" for n in (3, 4, 5, 6, 7)}


def test_every_new_item_arrives_even_past_the_start_count(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn)
    ingest_xml(conn, _dated_feed(range(1, 3)), SOURCE_ID, limit=1)
    conn.commit()
    assert _stored_titles(conn) == {"Item 2"}

    result = ingest_xml(conn, _dated_feed(range(1, 7)), SOURCE_ID, limit=1)
    conn.commit()
    assert result["created"] == 4
    assert _stored_titles(conn) == {f"Item {n}" for n in range(2, 7)}


def test_ingest_all_sources_skips_a_source_that_fails_to_fetch(monkeypatch, tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn)
    insert_source(
        conn,
        source_id="broken-rss",
        kind="rss",
        title="Broken",
        feed_url="https://broken.test/feed.xml",
        backfill=None,
    )
    add_source_to_list(conn, "broken-rss", "news", "week")
    conn.commit()

    def flaky_fetch_url(url: str, timeout: float = 8.0):
        if url == "https://broken.test/feed.xml":
            raise RuntimeError("feed host is down")
        return url, FIXTURE.read_text(encoding="utf-8")

    monkeypatch.setattr("app.ingest.fetch_url", flaky_fetch_url)

    result = ingest_all_sources(conn)
    conn.commit()

    assert result["sources"] == 2
    assert result["failed"] == 1
    assert result["created"] == 2
    titles = [
        row["title"]
        for row in items_for_list(
            conn, "news", now=datetime(2026, 8, 20, 12, tzinfo=UTC)
        )
    ]
    assert titles == ["First fixture item", "Second fixture item"]


def test_item_in_window_day_and_week():
    now = datetime(2026, 8, 20, 12, tzinfo=UTC)
    assert item_in_window("day", "2026-08-20T08:00:00+00:00", now)
    assert not item_in_window("day", "2026-08-19T08:00:00+00:00", now)
    assert item_in_window("week", "2026-08-14T08:00:00+00:00", now)
    assert not item_in_window("week", "2026-08-12T08:00:00+00:00", now)
    assert item_in_window(None, "2026-01-01T00:00:00+00:00", now)


def test_format_when_today_and_date():
    now = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
    assert format_when("2026-08-20T08:00:00+00:00", now) == "Today"
    assert format_when("2026-08-19T08:00:00+00:00", now) == "Yesterday"
    assert format_when("2026-08-17T08:00:00+00:00", now) == "17/08/26"


def _capture_fixture(name: str) -> str:
    return (CAPTURE_FIXTURES / name).read_text(encoding="utf-8")


def test_capture_article_cleans_a_real_page_and_adds_it_to_read_later(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://www.explainx.ai/blog/hiten-shah-ai-skill-library-company-strategy-2026"
    item_id, title = capture_article(conn, url, html=_capture_fixture("blog.html"))
    conn.commit()
    assert "Hiten Shah" in title
    assert is_item_in_list(conn, item_id, "later")
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert item["url"] == url
    assert "skill library" in item["body_html"]
    assert item["word_count"] > 0


def test_capture_article_keeps_an_inline_body_image(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/with-an-image"
    html = """
    <html><head><title>An Article With A Picture</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <img src="https://example.test/diagram.png" alt="A diagram">
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == "An Article With A Picture"
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert 'src="https://example.test/diagram.png"' in item["body_html"]


def test_capture_article_keeps_inline_links_bold_and_italics(tmp_path):
    # trafilatura drops every link and all inline emphasis unless asked to
    # keep them, so a saved essay lost its citations and its stressed words.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/an-essay"
    html = """
    <html><head><title>An Essay With Citations</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting, citing
    <a href="https://example.test/study">a study</a> along the way and
    stressing that <strong>openness</strong> matters and <em>verifiability</em>
    matters even more than that.</p>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert '<a href="https://example.test/study" rel="noreferrer">a study</a>' in body
    assert "<strong>openness</strong>" in body
    assert "<em>verifiability</em>" in body


def test_capture_article_resolves_a_relative_link_against_the_page(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/posts/a-relative-link"
    html = """
    <html><head><title>An Article With A Relative Link</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting, pointing readers to
    <a href="/about/me">the about page</a> for more background.</p>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert 'href="https://example.test/about/me"' in item["body_html"]


def test_capture_article_does_not_store_a_javascript_link(tmp_path):
    # A captured page is untrusted: a link that runs script when tapped must
    # keep its text but lose its target.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/a-hostile-page"
    html = """
    <html><head><title>An Article With A Hostile Link</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting, including one
    <a href="javascript:alert(1)">tricky link</a> in the middle of it.</p>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert "tricky link" in body
    assert "javascript:" not in body


def test_capture_article_keeps_whole_paragraph_bold_in_an_interview(tmp_path):
    # trafilatura strips a <strong> that wraps an entire paragraph's text
    # (treating it as noise rather than emphasis), which loses the
    # question/answer distinction in an interview transcript where every
    # interviewer question is a fully-bold paragraph and every answer isn't.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/an-interview"
    html = """
    <html><head><title>An Interview About Technofascism</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <p><strong>How does artificial intelligence pave the way for
    technofascism in your view, and why does it matter so much right now?</strong></p>
    <p>Artificial intelligence concentrates power in ways we have not fully
    reckoned with yet, and that concentration is what makes it dangerous.</p>
    <p><strong>What role do the big platforms play in that concentration of
    power across the technology industry as a whole?</strong></p>
    <p>The big platforms control the infrastructure that everything else
    depends on, which gives them leverage far beyond their market share.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert "<strong>How does artificial intelligence" in body
    assert "<strong>What role do the big platforms" in body
    assert "<strong>Artificial intelligence concentrates power" not in body
    assert "<strong>The big platforms control" not in body


def test_capture_article_keeps_whole_paragraph_italics(tmp_path):
    # Same trafilatura behaviour as the bold case above, but for <em>/<i> -
    # an editor's note or aside rendered fully italic in the source.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/an-editors-note"
    html = """
    <html><head><title>An Article With An Editor's Note</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <p><em>Editor's note: this interview has been edited for length and
    clarity before publication, as is standard practice for transcripts.</em></p>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert "<em>Editor's note: this interview has been edited" in body


def test_capture_article_keeps_a_fully_bold_faq_list_item(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/an-faq"
    html = """
    <html><head><title>A Frequently Asked Questions Page</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <ul>
    <li><strong>What is the first frequently asked question about this
    topic that readers keep bringing up in their messages?</strong></li>
    <li>Plain answer text for the first FAQ item that explains things in
    enough detail to read as real content here on this page.</li>
    </ul>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    # trafilatura now keeps the bold itself and pretty-prints it onto its own line
    assert re.search(r"<li>\s*<strong>What is the first frequently asked question", body)
    assert "<strong>Plain answer text" not in body


def test_capture_article_keeps_a_fully_bold_pull_quote(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/a-pull-quote"
    html = """
    <html><head><title>An Article With A Pull Quote</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <blockquote><strong>This is a fully bold pull quote taken directly from
    later in the interview to highlight one especially striking point.</strong></blockquote>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert re.search(r"<blockquote>\s*<strong>This is a fully bold pull quote", body)


def test_capture_article_prefers_the_real_headline_for_an_x_article(tmp_path):
    # The client caught this: X's long-form Article format sets a real
    # headline in og:description (matching an on-page <h1>), which the
    # first version of this fix ignored in favor of synthesizing one from
    # body text - producing a much worse title than was actually available.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/seanlinehan/status/2091955290552078418"
    html = """
    <html><head>
    <title>Sean Linehan on X: &quot;https://t.co/aoqzeekmmv&quot; / X</title>
    <meta property="og:title" content="Sean Linehan (@seanlinehan) on X">
    <meta name="twitter:title" content="Sean Linehan (@seanlinehan) on X">
    <meta property="og:description" content="The Economics of the Intelligence Frontier">
    </head>
    <body><article>
    <h1>The Economics of the Intelligence Frontier</h1>
    <p>There is a lot of hand-wringing right now over whether frontier model
    companies are going to make it when open competitors commoditize their
    capabilities.</p>
    </article></body></html>
    """
    item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == "The Economics of the Intelligence Frontier"
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert item["title"] == title


def test_capture_article_prefers_the_real_headline_for_a_localized_x_article(tmp_path):
    # The client caught this: X localizes its "Name (@handle) on X"
    # boilerplate to the viewer's language ("en X" in Spanish), and the
    # English-only match left that boilerplate as the captured title.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/JayaGup10/status/2101799427145183571"
    html = """
    <html><head>
    <title>Jaya Gupta en X: &quot;https://t.co/WkxtRUiScu&quot; / X</title>
    <meta property="og:title" content="Jaya Gupta (@JayaGup10) en X">
    <meta name="twitter:title" content="Jaya Gupta (@JayaGup10) en X">
    <meta property="og:description" content="The Great Unbundling of Intelligence">
    </head>
    <body><article>
    <p>For most of the last decade, intelligence came bundled with the
    software that delivered it, and that bundle is now coming apart.</p>
    </article></body></html>
    """
    item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == "The Great Unbundling of Intelligence"
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert item["title"] == title


def test_capture_article_spots_x_boilerplate_by_the_handle_not_the_wording(tmp_path):
    # Some languages reorder X's boilerplate entirely (Japanese puts the
    # name mid-sentence), so it is recognised by the post author's own
    # handle from the URL rather than by any fixed wording around it.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/JayaGup10/status/2101799427145183571"
    html = """
    <html><head>
    <meta property="og:title" content="X上のJaya Gupta（@JayaGup10）さん">
    <meta property="og:description" content="The Great Unbundling of Intelligence">
    </head>
    <body><article>
    <p>For most of the last decade, intelligence came bundled with the
    software that delivered it, and that bundle is now coming apart.</p>
    </article></body></html>
    """
    _item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == "The Great Unbundling of Intelligence"


def test_capture_article_synthesizes_a_title_for_an_x_post_without_a_headline(tmp_path):
    # A plain tweet/thread with no og:description headline falls back to a
    # title synthesized from the post's own opening text.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/seanlinehan/status/2091955290552078418"
    html = """
    <html><head>
    <title>Sean Linehan on X: &quot;https://t.co/aoqzeekmmv&quot; / X</title>
    <meta property="og:title" content="Sean Linehan (@seanlinehan) on X">
    <meta name="twitter:title" content="Sean Linehan (@seanlinehan) on X">
    </head>
    <body><article>
    <p>There is a lot of hand-wringing right now over whether frontier model
    companies are going to make it when open competitors commoditize their
    capabilities. I think it is entirely plausible that frontier model
    companies wind up among the biggest companies on Earth while most of
    the tasks their models perform become commodities.</p>
    </article></body></html>
    """
    item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == (
        "There is a lot of hand-wringing right now over whether frontier "
        "model companies are going to make it when open competitors "
        "commoditize their capabilities."
    )
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert item["title"] == title


def test_capture_article_keeps_a_normal_x_title_alone_when_no_pattern_matches(tmp_path):
    # A guard against over-triggering: only the exact generic pattern
    # should be replaced, not any title that happens to contain "on X".
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/someuser/status/1"
    html = """
    <html><head>
    <title>A genuinely specific headline someone wrote</title>
    <meta property="og:title" content="A genuinely specific headline someone wrote">
    </head>
    <body><article>
    <p>Body text that should not matter here since the title is already
    a real one, not the generic X site boilerplate this fix targets.</p>
    </article></body></html>
    """
    _item_id, title = capture_article(conn, url, html=html)
    conn.commit()
    assert title == "A genuinely specific headline someone wrote"


def test_capture_article_embeds_a_table_image_trafilatura_still_drops(tmp_path):
    # Uses the real page that surfaced this bug rather than a hand-built
    # snippet: a minimal synthetic reproduction of the same table shape
    # turned out to sit right on the edge of trafilatura's internal scoring
    # and flipped pass/fail across separate runs depending on the process's
    # hash seed. The real page's actual structure fails this deterministically.
    #
    # The hoist rewrite alone does not recover this specific page's images -
    # deeper investigation found trafilatura drops this content regardless of
    # tag shape, not just tables - so embedding the image directly from its
    # original URL is the real safety net here, not the rewrite.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://vitalik.eth.limo/general/2023/11/27/techno_optimism.html"
    item_id, title = capture_article(
        conn, url, html=_capture_fixture("vitalik_techno_optimism.html")
    )
    conn.commit()
    assert title == "My techno-optimism"
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert 'class="recovered-image"' in body
    assert (
        'src="https://vitalik.eth.limo/images/techno_optimism/path1.png"' in body
    )
    # Regression: the recovered images must land near their real position in
    # the article, not all get dumped together at the very end. A first pass
    # at this positioned every single one at the end, because the anchor
    # text search required an exact whitespace match while the captured body
    # keeps the source's own line-wrapped newlines inside each paragraph.
    tail = body[-400:]
    assert tail.count("recovered-image") < 6
    # Regression: every real content image the source page references must
    # be accounted for, kept or flagged - not just the ones sitting inside a
    # table. The client caught a version that only checked table images and
    # silently lost the other 22 of this article's 28.
    image_names = [
        "0chan", "bensinger", "carbonvote", "civprogress", "dacc", "dacc_2",
        "defensetypes", "differential", "genfill", "helpfulnote2",
        "life_expectancy", "medbook", "meme", "mindpaths", "path1", "path2",
        "path3", "poll1", "poll2", "poll3", "pollution", "samback",
        "scamblock", "smog", "switzerland", "techtrajectory", "temperature",
        "viewpoints",
    ]
    for name in image_names:
        assert f"{name}.png" in body, f"{name}.png missing entirely, not even flagged"


def test_capture_article_keeps_images_on_a_page_split_into_many_text_blocks(tmp_path):
    # The client caught this on a Squarespace post: its text is split across
    # a dozen separate blocks, so the busiest single block held only 14 of
    # the page's 40 paragraphs, and the images sat in sibling blocks outside
    # it. Trafilatura dropped all five charts, and the safety net never saw
    # them either, since it only looked inside that one text block.
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://www.tobyord.com/writing/swarm-scaling"
    item_id, _title = capture_article(
        conn, url, html=_capture_fixture("tobyord_swarm_scaling.html")
    )
    conn.commit()
    body = conn.execute("SELECT body_html FROM items WHERE id = ?", (item_id,)).fetchone()[0]
    image_names = [
        "SEC-Bench+Pro+%28Multi-Agent%29.png", "SEC-Bench+%28log+scale%29",
        "Swarm+Scaling.png", "Inference+scaling+of+Stokes+model+vs+Astra.png",
        "o3-GPT5+SWE+diff.png",
    ]
    for name in image_names:
        assert name in body, f"{name} missing entirely, not even flagged"
    # Each lands next to its own paragraph, not all piled up at the end.
    assert body[-600:].count("recovered-image") < 2


def test_recover_missing_images_is_a_no_op_when_the_image_is_already_there():
    body = '<p>Intro.</p><img src="https://example.test/pic.png"><p>Outro.</p>'
    flagged = _recover_missing_images(body, [("https://example.test/pic.png", "Intro.", 1)])
    assert flagged == body


def test_recover_missing_images_inserts_right_after_its_anchor_paragraph():
    body = (
        "<p>An opening paragraph that ends right here, giving the flag a"
        " landmark to anchor against.</p><h2>Next section</h2>"
    )
    anchor = "landmark to anchor against."
    flagged = _recover_missing_images(body, [("https://example.test/pic.png", anchor, 1)])
    assert flagged == (
        "<p>An opening paragraph that ends right here, giving the flag a"
        " landmark to anchor against.</p>"
        '<img class="recovered-image" src="https://example.test/pic.png" alt="">'
        "<h2>Next section</h2>"
    )


def test_recover_missing_images_appends_at_the_end_when_its_anchor_is_also_gone():
    body = "<p>All that is left of the article.</p>"
    flagged = _recover_missing_images(
        body, [("https://example.test/pic.png", "text nowhere in body", 1)]
    )
    assert flagged == (
        "<p>All that is left of the article.</p>"
        '<img class="recovered-image" src="https://example.test/pic.png" alt="">'
    )


def test_recover_missing_images_groups_a_shared_row_into_one_flex_row():
    # The client caught this: three images that were originally a 3-column
    # table row got recovered as three separate stacked blocks instead of
    # staying side by side.
    body = "<p>Landmark paragraph ending right here.</p>"
    anchor = "Landmark paragraph ending right here."
    candidates = [
        ("https://example.test/a.png", anchor, 42),
        ("https://example.test/b.png", anchor, 42),
        ("https://example.test/c.png", anchor, 42),
    ]
    flagged = _recover_missing_images(body, candidates)
    assert flagged == (
        "<p>Landmark paragraph ending right here.</p>"
        '<div class="recovered-image-row">'
        '<img class="recovered-image" src="https://example.test/a.png" alt="">'
        '<img class="recovered-image" src="https://example.test/b.png" alt="">'
        '<img class="recovered-image" src="https://example.test/c.png" alt="">'
        "</div>"
    )


def test_image_candidates_covers_standalone_images_not_just_tables():
    # The client caught this: an earlier version only ever looked inside
    # tables for candidates, so a standalone <img> that trafilatura drops
    # for its own unrelated reasons was silently lost with no flag at all.
    html = """
    <html><body><div id="doc">
    <p>An opening paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure.</p>
    <img src="https://example.test/standalone.png">
    <p>A closing paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure as well.</p>
    </div></body></html>
    """
    tree = fromstring(html)
    candidates = _image_candidates(tree, "https://example.test/article")
    assert ("https://example.test/standalone.png", candidates[0][1], candidates[0][2]) in candidates


def test_image_candidates_ignores_a_lazy_load_placeholder():
    html = """
    <html><body><div id="doc">
    <p>An opening paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure.</p>
    <img src="data:image/svg+xml,%3Csvg%20viewBox='0 0 0 0'%3E%3C/svg%3E"
         data-src="https://example.test/real.png">
    <p>A closing paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure as well.</p>
    </div></body></html>
    """
    tree = fromstring(html)
    candidates = _image_candidates(tree, "https://example.test/article")
    urls = [url for url, _anchor, _row in candidates]
    assert urls == ["https://example.test/real.png"]


def test_image_candidates_gives_same_row_images_the_same_row_key():
    html = """
    <html><body><div id="doc">
    <p>An opening paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure.</p>
    <table><tr>
    <td><img src="https://example.test/left.png"></td>
    <td><img src="https://example.test/right.png"></td>
    </tr></table>
    <p>A closing paragraph with enough real words in it to anchor on later,
    thirty-some characters and then some more to be sure as well.</p>
    </div></body></html>
    """
    tree = fromstring(html)
    candidates = _image_candidates(tree, "https://example.test/article")
    row_keys = {row for _url, _anchor, row in candidates}
    assert len(row_keys) == 1


def test_capture_article_leaves_an_imageless_table_untouched(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://example.test/with-a-data-table"
    html = """
    <html><head><title>A Real Data Table</title></head>
    <body><article>
    <p>An opening paragraph with enough real words in it for trafilatura to
    treat this page as an actual article worth extracting in the first place.</p>
    <table>
    <tr><td>Pros</td><td>Cons</td></tr>
    <tr><td>Fast</td><td>Expensive</td></tr>
    </table>
    <p>A closing paragraph, again with enough real words in it for trafilatura
    to treat this page as an actual article worth extracting in the first place.</p>
    </article></body></html>
    """
    item_id, _title = capture_article(conn, url, html=html)
    conn.commit()
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    body = item["body_html"]
    assert "<table>" in body
    assert "Pros" in body
    assert "Expensive" in body


def test_capture_article_falls_back_to_a_server_fetch_when_given_no_html(
    monkeypatch, tmp_path
):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://dataproducts.substack.com/p/the-shift-left-manifesto-v2"
    monkeypatch.setattr(
        "app.ingest.fetch_url", lambda u, timeout=8.0: (u, _capture_fixture("substack.html"))
    )
    item_id, title = capture_article(conn, url)
    conn.commit()
    assert "Shift Left" in title
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert item["word_count"] > 0


def test_capture_article_still_saves_a_link_it_cannot_clean(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://www.nexojornal.com.br/colunistas/2026/09/02/paywalled"
    item_id, title = capture_article(conn, url, html=_capture_fixture("paywalled.html"))
    conn.commit()
    assert title and title != url
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    assert not item["body_html"]
    assert is_item_in_list(conn, item_id, "later")


def test_capture_article_does_not_crash_on_a_javascript_only_page(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://x.com/seanlinehan/status/2091955290552078418/"
    item_id, title = capture_article(conn, url, html=_capture_fixture("js_shell.html"))
    conn.commit()
    assert title
    assert is_item_in_list(conn, item_id, "later")


def test_capture_article_is_idempotent_per_url(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    url = "https://www.explainx.ai/blog/hiten-shah-ai-skill-library-company-strategy-2026"
    first_id, _ = capture_article(conn, url, html=_capture_fixture("blog.html"))
    second_id, _ = capture_article(conn, url, html=_capture_fixture("blog.html"))
    conn.commit()
    assert first_id == second_id
    count = conn.execute("SELECT COUNT(*) AS n FROM items WHERE url = ?", (url,)).fetchone()
    assert count["n"] == 1


def test_youtube_video_id_reads_watch_and_short_links():
    assert youtube_video_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert youtube_video_id("https://youtube.com/watch?v=dQw4w9WgXcQ&t=30s") == "dQw4w9WgXcQ"
    assert youtube_video_id("https://m.youtube.com/watch?v=dQw4w9WgXcQ") == "dQw4w9WgXcQ"
    assert youtube_video_id("https://youtu.be/dQw4w9WgXcQ?si=abc") == "dQw4w9WgXcQ"


def test_youtube_video_id_is_none_for_anything_else():
    assert youtube_video_id(None) is None
    assert youtube_video_id("") is None
    assert youtube_video_id("https://example.test/watch?v=dQw4w9WgXcQ") is None
    assert youtube_video_id("https://www.youtube.com/@testchannel") is None
    assert youtube_video_id("https://www.youtube.com/watch?v=") is None
    assert youtube_video_id("https://www.youtube.com/watch?v=bad id<script>") is None
    assert youtube_video_id("https://notyoutube.com/watch?v=dQw4w9WgXcQ") is None


# --- YouTube Shorts -------------------------------------------------------
# The two fixtures are real Kurzgesagt feeds: the channel feed (12 of its 15
# entries are Shorts, linked as /shorts/...) and the long-form-only playlist
# feed for the same channel (15 regular videos).


def _youtube_fixture(name: str) -> str:
    return (YOUTUBE_FIXTURES / name).read_text(encoding="utf-8")


def _youtube_source(conn, backfill: int | None = 5) -> str:
    insert_source(
        conn,
        source_id="yt-channel",
        kind="youtube",
        title="Kurzgesagt",
        feed_url=CHANNEL_FEED_URL,
        backfill=backfill,
    )
    return "yt-channel"


def _stored_urls(conn, source_id: str) -> list[str]:
    return [
        row["url"]
        for row in conn.execute(
            "SELECT url FROM items WHERE source_id = ? ORDER BY published_at DESC",
            (source_id,),
        )
    ]


VIDEOS_PAGE_URL = "https://www.youtube.com/channel/UCsXVk37bltHxD1rDPwtNM8Q/videos"


class _Served(list):
    """The feed URLs requested; `pages` holds the /videos page requests."""

    def __init__(self) -> None:
        super().__init__()
        self.pages: list[str] = []


def _serve_youtube(
    monkeypatch,
    *,
    longform: str | Exception | None,
    videos_page: str | Exception | None = None,
):
    """Stand in for YouTube: the channel feed always answers; the long-form
    feed and the channel's /videos page answer with the given text, or raise
    the given exception (the /videos page is unreachable when left as None)."""
    requested = _Served()

    def fake_fetch_url(url: str, timeout: float = 8.0):
        if url == VIDEOS_PAGE_URL:
            requested.pages.append(url)
            if videos_page is None:
                raise RuntimeError("videos page unreachable")
            if isinstance(videos_page, Exception):
                raise videos_page
            return url, videos_page
        requested.append(url)
        if url == CHANNEL_FEED_URL:
            return url, _youtube_fixture("channel_feed.xml")
        if url == LONGFORM_FEED_URL:
            if isinstance(longform, Exception):
                raise longform
            return url, longform
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr("app.ingest.fetch_url", fake_fetch_url)
    return requested


def test_parse_feed_drops_youtube_shorts():
    entries = parse_feed(_youtube_fixture("channel_feed.xml"), "yt-channel")
    urls = [entry["url"] for entry in entries]
    assert urls
    assert not any("/shorts/" in url for url in urls)
    assert sorted(urls) == [
        "https://www.youtube.com/watch?v=0NY2gAftzJE",
        "https://www.youtube.com/watch?v=Cyl3X88KEgg",
        "https://www.youtube.com/watch?v=QW_jlUn4gA8",
    ]


def test_ingest_xml_stores_no_shorts_when_taking_the_latest_five(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    result = ingest_xml(
        conn, _youtube_fixture("channel_feed.xml"), source_id, limit=5
    )
    conn.commit()
    assert result["feed_total"] == 3
    assert result["kept"] == 3
    assert not any("/shorts/" in url for url in _stored_urls(conn, source_id))


def _short_already_stored(conn, source_id: str) -> str:
    url = "https://www.youtube.com/shorts/b1EMX3wyqCY"
    upsert_item(
        conn,
        source_id=source_id,
        guid="yt:video:b1EMX3wyqCY",
        title="Your Brain on Magic Mushrooms",
        author=None,
        url=url,
        published_at="2026-09-28T14:00:34+00:00",
        body_html="",
        image_url=None,
        word_count=None,
    )
    return url


def test_a_short_stored_before_the_filter_is_removed_on_a_limited_sync(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn, backfill=5)
    short = _short_already_stored(conn, source_id)
    ingest_xml(conn, _youtube_fixture("channel_feed.xml"), source_id, limit=5)
    conn.commit()
    assert short not in _stored_urls(conn, source_id)


def test_a_short_stored_before_the_filter_is_removed_when_taking_everything(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn, backfill=None)
    short = _short_already_stored(conn, source_id)
    ingest_xml(conn, _youtube_fixture("channel_feed.xml"), source_id, limit=None)
    conn.commit()
    urls = _stored_urls(conn, source_id)
    assert short not in urls
    assert len(urls) == 3


def test_a_channel_feed_is_fetched_as_its_long_form_feed(monkeypatch):
    requested = _serve_youtube(
        monkeypatch, longform=_youtube_fixture("longform_feed.xml")
    )
    xml = fetch_feed_xml(CHANNEL_FEED_URL)
    assert requested == [LONGFORM_FEED_URL]
    assert len(parse_feed(xml, "yt-channel")) == 15


def test_latest_five_of_a_channel_are_five_regular_videos(monkeypatch, tmp_path):
    _serve_youtube(monkeypatch, longform=_youtube_fixture("longform_feed.xml"))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    result = ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    urls = _stored_urls(conn, source_id)
    assert result["kept"] == 5
    assert len(urls) == 5
    assert not any("/shorts/" in url for url in urls)


def test_a_channel_falls_back_to_its_own_feed_when_long_form_is_unreachable(
    monkeypatch, tmp_path
):
    requested = _serve_youtube(monkeypatch, longform=RuntimeError("no such feed"))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    assert requested == [LONGFORM_FEED_URL, CHANNEL_FEED_URL]
    urls = _stored_urls(conn, source_id)
    assert len(urls) == 3
    assert not any("/shorts/" in url for url in urls)


def test_a_channel_falls_back_to_its_own_feed_when_long_form_is_empty(
    monkeypatch, tmp_path
):
    empty = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty</title></feed>'
    )
    requested = _serve_youtube(monkeypatch, longform=empty)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    assert requested == [LONGFORM_FEED_URL, CHANNEL_FEED_URL]
    assert len(_stored_urls(conn, source_id)) == 3


def test_feeds_that_are_not_a_youtube_channel_are_fetched_as_given(monkeypatch):
    requested: list[str] = []

    def fake_fetch_url(url: str, timeout: float = 8.0):
        requested.append(url)
        return url, FIXTURE.read_text(encoding="utf-8")

    monkeypatch.setattr("app.ingest.fetch_url", fake_fetch_url)
    playlist = "https://www.youtube.com/feeds/videos.xml?playlist_id=PLabc123"
    for url in ("https://example.test/feed.xml", playlist):
        fetch_feed_xml(url)
    assert requested == ["https://example.test/feed.xml", playlist]


def test_adding_a_channel_counts_its_regular_videos_not_its_shorts(monkeypatch):
    requested = _serve_youtube(
        monkeypatch, longform=_youtube_fixture("longform_feed.xml")
    )
    found = discover_feed(CHANNEL_FEED_URL)
    assert found is not None
    assert found.feed_url == CHANNEL_FEED_URL
    assert found.item_count == 15
    assert LONGFORM_FEED_URL in requested


def test_adding_a_channel_counts_without_shorts_when_long_form_is_unreachable(
    monkeypatch,
):
    _serve_youtube(monkeypatch, longform=RuntimeError("no such feed"))
    found = discover_feed(CHANNEL_FEED_URL)
    assert found is not None
    assert found.item_count == 3


# The long-form feed is titled just "Videos"; the channel's name is only in its
# feed-level author. A sync must never rename a source to "Videos".
CHANNEL_NAME = "Kurzgesagt – In a Nutshell"


def _source_titles(conn, source_id: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT title, auto_title FROM sources WHERE id = ?", (source_id,)
    ).fetchone()
    return row["title"], row["auto_title"]


def test_parse_feed_names_a_long_form_feed_after_its_channel():
    entries = parse_feed(_youtube_fixture("longform_feed.xml"), "yt-channel")
    assert {entry["feed_title"] for entry in entries} == {CHANNEL_NAME}


def test_syncing_a_channel_keeps_the_channel_name(monkeypatch, tmp_path):
    _serve_youtube(monkeypatch, longform=_youtube_fixture("longform_feed.xml"))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    insert_source(
        conn,
        source_id="yt-channel",
        kind="youtube",
        title=CHANNEL_NAME,
        feed_url=CHANNEL_FEED_URL,
        backfill=5,
    )
    ingest_url(conn, CHANNEL_FEED_URL, "yt-channel", limit=5)
    conn.commit()
    assert _source_titles(conn, "yt-channel") == (CHANNEL_NAME, CHANNEL_NAME)


def test_a_channel_already_renamed_videos_gets_its_name_back(monkeypatch, tmp_path):
    _serve_youtube(monkeypatch, longform=_youtube_fixture("longform_feed.xml"))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    insert_source(
        conn,
        source_id="yt-channel",
        kind="youtube",
        title="Videos",
        feed_url=CHANNEL_FEED_URL,
        backfill=5,
    )
    ingest_url(conn, CHANNEL_FEED_URL, "yt-channel", limit=5)
    conn.commit()
    assert _source_titles(conn, "yt-channel") == (CHANNEL_NAME, CHANNEL_NAME)


def test_a_name_the_client_chose_survives_a_channel_sync(monkeypatch, tmp_path):
    _serve_youtube(monkeypatch, longform=_youtube_fixture("longform_feed.xml"))
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    insert_source(
        conn,
        source_id="yt-channel",
        kind="youtube",
        title="Science videos",
        feed_url=CHANNEL_FEED_URL,
        backfill=5,
        auto_title=CHANNEL_NAME,
    )
    ingest_url(conn, CHANNEL_FEED_URL, "yt-channel", limit=5)
    conn.commit()
    assert _source_titles(conn, "yt-channel") == ("Science videos", CHANNEL_NAME)


# --- YouTube video lengths ------------------------------------------------
# channel_videos.html is a real excerpt of a channel's /videos page: the first
# six videos, each with its length in a thumbnail badge.


def test_parse_youtube_durations_pairs_each_length_with_its_own_video():
    html = _youtube_fixture("channel_videos.html")
    durations = parse_youtube_durations(html)
    assert durations == {
        "QW_jlUn4gA8": 14 * 60 + 12,
        "0NY2gAftzJE": 15 * 60 + 14,
        "Cyl3X88KEgg": 14 * 60 + 8,
        "PqtggjVAi8M": 13 * 60 + 56,
        "8qQW4LTWgtc": 14 * 60 + 53,
        "TYhNHX372ek": 15 * 60 + 53,
    }
    assert len(durations) == 6


def _badge(video_id: str, text: str) -> str:
    return (
        f'{{"thumbnailBadgeViewModel":{{"text":"{text}",'
        f'"badgeStyle":"THUMBNAIL_OVERLAY_BADGE_STYLE_DEFAULT",'
        f'"animationActivationTargetId":"{video_id}"}}}}'
    )


def test_parse_youtube_durations_reads_hours_and_skips_non_times():
    html = "".join(
        [
            _badge("aaaaaaaaaaa", "1:02:03"),
            _badge("bbbbbbbbbbb", "0:45"),
            _badge("ccccccccccc", "LIVE"),
            _badge("ddddddddddd", "UPCOMING"),
        ]
    )
    assert parse_youtube_durations(html) == {
        "aaaaaaaaaaa": 3723,
        "bbbbbbbbbbb": 45,
    }


def test_parse_youtube_durations_is_empty_for_a_page_without_badges():
    assert parse_youtube_durations("") == {}
    assert parse_youtube_durations("<html><body>captcha</body></html>") == {}


def _durations(conn, source_id: str) -> dict[str, int | None]:
    return {
        row["url"].rsplit("=", 1)[-1]: row["duration_seconds"]
        for row in conn.execute(
            "SELECT url, duration_seconds FROM items WHERE source_id = ?",
            (source_id,),
        )
    }


def test_init_db_adds_the_duration_column_once_and_keeps_existing_items(tmp_path):
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    _short_already_stored(conn, source_id)
    conn.execute("ALTER TABLE items DROP COLUMN duration_seconds")
    init_db(conn)
    init_db(conn)
    row = conn.execute("SELECT duration_seconds, title FROM items").fetchone()
    assert row["duration_seconds"] is None
    assert row["title"] == "Your Brain on Magic Mushrooms"


def test_syncing_a_channel_stores_each_videos_length(monkeypatch, tmp_path):
    _serve_youtube(
        monkeypatch,
        longform=_youtube_fixture("longform_feed.xml"),
        videos_page=_youtube_fixture("channel_videos.html"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    assert _durations(conn, source_id) == {
        "QW_jlUn4gA8": 14 * 60 + 12,
        "0NY2gAftzJE": 15 * 60 + 14,
        "Cyl3X88KEgg": 14 * 60 + 8,
        "PqtggjVAi8M": 13 * 60 + 56,
        "8qQW4LTWgtc": 14 * 60 + 53,
    }


def test_the_videos_page_is_fetched_only_while_a_length_is_missing(
    monkeypatch, tmp_path
):
    served = _serve_youtube(
        monkeypatch,
        longform=_youtube_fixture("longform_feed.xml"),
        videos_page=_youtube_fixture("channel_videos.html"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    assert served.pages == [VIDEOS_PAGE_URL]


def test_a_channel_syncs_without_lengths_when_its_videos_page_is_unreachable(
    monkeypatch, tmp_path
):
    _serve_youtube(
        monkeypatch,
        longform=_youtube_fixture("longform_feed.xml"),
        videos_page=RuntimeError("blocked"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    result = ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    assert result["created"] == 5
    assert set(_durations(conn, source_id).values()) == {None}


def test_a_captcha_page_leaves_lengths_blank(monkeypatch, tmp_path):
    _serve_youtube(
        monkeypatch,
        longform=_youtube_fixture("longform_feed.xml"),
        videos_page="<html>Our systems have detected unusual traffic</html>",
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)
    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)
    conn.commit()
    assert set(_durations(conn, source_id).values()) == {None}


def test_a_feed_that_is_not_a_youtube_channel_never_asks_for_lengths(
    monkeypatch, tmp_path
):
    requested: list[str] = []

    def fake_fetch_url(url: str, timeout: float = 8.0):
        requested.append(url)
        return url, FIXTURE.read_text(encoding="utf-8")

    monkeypatch.setattr("app.ingest.fetch_url", fake_fetch_url)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    _source(conn)
    ingest_url(conn, "https://example.test/feed.xml", SOURCE_ID)
    assert requested == ["https://example.test/feed.xml"]


def test_sync_does_not_hold_the_write_lock_while_downloading(monkeypatch, tmp_path):
    # While the Home cog turns, every page you open needs to write to the same
    # file; a lock held across a download freezes the app, then fails the page.
    db_path = tmp_path / "reader.db"
    served = _serve_youtube(
        monkeypatch,
        longform=_youtube_fixture("longform_feed.xml"),
        videos_page=_youtube_fixture("channel_videos.html"),
    )
    serve = app_ingest.fetch_url
    blocked: list[str] = []

    def probing_fetch_url(url: str, timeout: float = 8.0):
        probe = sqlite3.connect(db_path, timeout=0)
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            blocked.append(url)
        finally:
            probe.close()
        if url == "https://example.test/feed.xml":
            return url, FIXTURE.read_text(encoding="utf-8")
        return serve(url, timeout)

    conn = connect(db_path)
    init_db(conn)
    _source(conn)
    _youtube_source(conn)
    conn.commit()
    monkeypatch.setattr("app.ingest.fetch_url", probing_fetch_url)

    result = ingest_all_sources(conn)

    assert result["failed"] == 0
    assert blocked == []
    assert served.pages == [VIDEOS_PAGE_URL]
    conn.commit()
    assert _durations(conn, "yt-channel")


# --- Full text for feed items that come without it -------------------------

VITALIK_FEED = Path(__file__).parent / "fixtures" / "vitalik_feed.xml"
VITALIK_FEED_URL = "https://vitalik.eth.limo/feed.xml"
VITALIK_ARTICLE = "https://vitalik.ca/general/2026/10/31/digital_minimalism.html"
VITALIK_OLDER = [
    "https://vitalik.ca/general/2026/09/27/the_cryptographic_world_computer.html",
    "https://vitalik.ca/general/2026/08/21/obfuscation_part_iii_local_mixing.html",
]


def _empty_description_feed(count: int) -> str:
    """A feed shaped like Vitalik's: a title, a link and a date, no text."""
    items = "".join(
        f"""<item><title>Post {n}</title>
<link>https://blog.test/post-{n}</link><guid>https://blog.test/post-{n}</guid>
<pubDate>{datetime(2026, 9, n, tzinfo=UTC):%a, %d %b %Y %H:%M:%S +0000}</pubDate>
<description></description></item>"""
        for n in range(1, count + 1)
    )
    return f'<rss version="2.0"><channel><title>Blog</title>{items}</channel></rss>'


def _serve_pages(monkeypatch, feed_url: str, feed: str, page=None):
    """Stand in for a blog: the feed answers with `feed`; any other address is
    an article page, answered by `page(url)` (a string, or an exception to
    raise). Returns the addresses asked for, pages only."""
    pages: list[str] = []

    def fake_fetch_url(url: str, timeout: float = 8.0):
        if url == feed_url:
            return url, feed
        pages.append(url)
        answer = page(url) if callable(page) else page
        if isinstance(answer, Exception):
            raise answer
        return url, answer

    monkeypatch.setattr("app.ingest.fetch_url", fake_fetch_url)
    return pages


def _blog_source(conn, feed_url: str, source_id: str = "blog") -> str:
    insert_source(
        conn,
        source_id=source_id,
        kind="rss",
        title="Blog",
        feed_url=feed_url,
        backfill=None,
    )
    return source_id


def _stored_words(conn, source_id: str) -> dict[str, int | None]:
    rows = conn.execute(
        "SELECT url, word_count FROM items WHERE source_id = ?", (source_id,)
    )
    return {row["url"]: row["word_count"] for row in rows}


def test_a_feed_with_empty_descriptions_gets_its_text_from_the_linked_page(
    monkeypatch, tmp_path
):
    # The reported bug: Vitalik's feed has a title, link and date per post and
    # nothing else, so the post was stored (and shown) blank.
    pages = _serve_pages(
        monkeypatch,
        VITALIK_FEED_URL,
        VITALIK_FEED.read_text(encoding="utf-8"),
        _capture_fixture("vitalik_techno_optimism.html"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, VITALIK_FEED_URL)

    ingest_url(conn, VITALIK_FEED_URL, source_id, limit=5)
    conn.commit()

    assert pages == [VITALIK_ARTICLE, *VITALIK_OLDER]
    item = conn.execute(
        "SELECT * FROM items WHERE url = ?", (VITALIK_ARTICLE,)
    ).fetchone()
    assert item["title"] == "Digital minimalism"
    assert item["word_count"] > 1000
    assert "techno-optimism" in item["body_html"].lower()


def test_text_fetched_from_a_page_survives_the_next_sync(monkeypatch, tmp_path):
    # The feed refresh rewrites every stored item; it must not put the feed's
    # empty body back over the page's text.
    feed = _empty_description_feed(2)
    pages = _serve_pages(
        monkeypatch, "https://blog.test/feed.xml", feed, _capture_fixture("blog.html")
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")
    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()
    first = _stored_words(conn, source_id)
    assert all(count > 100 for count in first.values())
    pages.clear()

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert _stored_words(conn, source_id) == first
    assert pages == []


def test_one_sync_fetches_every_page_that_is_missing_its_text_newest_first(
    monkeypatch, tmp_path
):
    feed = _empty_description_feed(7)
    pages = _serve_pages(
        monkeypatch, "https://blog.test/feed.xml", feed, _capture_fixture("blog.html")
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert pages == [f"https://blog.test/post-{n}" for n in range(7, 0, -1)]
    assert all(count > 100 for count in _stored_words(conn, source_id).values())


def test_an_unreachable_site_does_not_fail_the_sync_or_get_hammered(
    monkeypatch, tmp_path
):
    import httpx

    feed = _empty_description_feed(3)
    pages = _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        feed,
        httpx.ConnectTimeout("site is down"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    result = ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert result["created"] == 3
    # One timeout, not one per item.
    assert len(pages) == 1
    assert set(_stored_words(conn, source_id).values()) == {0}


def test_a_page_that_is_gone_is_skipped_and_the_others_still_fill_in(
    monkeypatch, tmp_path
):
    import httpx

    def page(url: str):
        if url.endswith("post-2"):
            request = httpx.Request("GET", url)
            return httpx.HTTPStatusError(
                "gone", request=request, response=httpx.Response(404, request=request)
            )
        return _capture_fixture("blog.html")

    feed = _empty_description_feed(3)
    _serve_pages(monkeypatch, "https://blog.test/feed.xml", feed, page)
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    words = _stored_words(conn, source_id)
    assert words["https://blog.test/post-2"] == 0
    assert words["https://blog.test/post-1"] > 100
    assert words["https://blog.test/post-3"] > 100


def test_a_page_with_no_text_leaves_the_item_as_it_was(monkeypatch, tmp_path):
    feed = _empty_description_feed(1)
    _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        feed,
        "<html><body></body></html>",
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert _stored_words(conn, source_id) == {"https://blog.test/post-1": 0}


def _teaser_feed(words: int) -> str:
    teaser = " ".join(["teaser"] * words)
    return (
        '<rss version="2.0"><channel><title>Blog</title><item><title>Post</title>'
        "<link>https://blog.test/post</link><guid>https://blog.test/post</guid>"
        "<pubDate>Wed, 02 Sep 2026 00:00:00 +0000</pubDate>"
        f"<description>&lt;p&gt;{teaser}&lt;/p&gt;</description></item></channel></rss>"
    )


def test_a_short_update_in_the_feed_is_kept_as_it_is_and_never_fetched(
    monkeypatch, tmp_path
):
    # Deliberately short posts must not be swapped for their page's clutter.
    feed = _teaser_feed(20)
    pages = _serve_pages(
        monkeypatch, "https://blog.test/feed.xml", feed, _capture_fixture("blog.html")
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert pages == []
    assert _stored_words(conn, source_id) == {"https://blog.test/post": 20}


def test_a_feed_with_a_full_body_is_not_fetched_for_its_pages(monkeypatch, tmp_path):
    feed = _teaser_feed(80).replace("teaser", "word")
    pages = _serve_pages(monkeypatch, "https://blog.test/feed.xml", feed, "unused")
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    assert pages == []


def test_a_youtube_channel_is_not_fetched_for_its_pages(monkeypatch, tmp_path):
    requested = _serve_youtube(
        monkeypatch, longform=_youtube_fixture("longform_feed.xml")
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _youtube_source(conn)

    ingest_url(conn, CHANNEL_FEED_URL, source_id, limit=5)

    # Only the feed itself (a long-form feed asked for first): no video pages.
    assert requested == [LONGFORM_FEED_URL]


# --- Page fetches are reported to Diagnostics ------------------------------


def _fetch_lines(diag_module) -> list[tuple[str, str]]:
    return [(f["url"], f["outcome"]) for f in diag_module.snapshot()["page_fetches"]]


def test_a_filled_in_page_is_reported_with_its_size(monkeypatch, tmp_path):
    from app import diag

    diag.reset()
    _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _empty_description_feed(1),
        _capture_fixture("blog.html"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    [(url, outcome)] = _fetch_lines(diag)
    assert url == "https://blog.test/post-1"
    assert outcome.startswith("filled") and "words" in outcome and "ms" in outcome


def test_an_unreachable_site_is_reported_once_with_the_error_and_what_was_skipped(
    monkeypatch, tmp_path
):
    import httpx

    from app import diag

    diag.reset()
    _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _empty_description_feed(3),
        httpx.ConnectTimeout("site is down"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    lines = _fetch_lines(diag)
    assert len(lines) == 1
    assert lines[0][0] == "https://blog.test/post-3"
    assert "unreachable" in lines[0][1] and "ConnectTimeout" in lines[0][1]
    assert "skipped 2 more" in lines[0][1]


def test_a_refused_page_and_a_page_with_no_text_are_reported_with_the_reason(
    monkeypatch, tmp_path
):
    import httpx

    from app import diag

    def page(url: str):
        if url.endswith("post-2"):
            request = httpx.Request("GET", url)
            return httpx.HTTPStatusError(
                "refused", request=request, response=httpx.Response(403, request=request)
            )
        return "<html><body></body></html>"

    diag.reset()
    _serve_pages(
        monkeypatch, "https://blog.test/feed.xml", _empty_description_feed(2), page
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    outcomes = dict(_fetch_lines(diag))
    assert "HTTP 403" in outcomes["https://blog.test/post-2"]
    assert "no text" in outcomes["https://blog.test/post-1"]


def test_a_failure_in_reporting_never_stops_the_text_being_filled_in(
    monkeypatch, tmp_path
):
    from app import diag

    def broken(url, outcome):
        raise RuntimeError("diagnostics broke")

    monkeypatch.setattr(diag, "record_page_fetch", broken)
    _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _empty_description_feed(1),
        _capture_fixture("blog.html"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    assert _stored_words(conn, source_id)["https://blog.test/post-1"] > 100


# --- Posts whose links point at a dead host --------------------------------


def _feed_linking_elsewhere(count: int, link_host: str) -> str:
    """A feed served from one host whose posts link to another, as Vitalik's
    does: served from vitalik.eth.limo, linking to the vitalik.ca apex, which
    has no DNS record."""
    items = "".join(
        f"""<item><title>Post {n}</title>
<link>https://{link_host}/post-{n}</link><guid>https://{link_host}/post-{n}</guid>
<pubDate>{datetime(2026, 9, n, tzinfo=UTC):%a, %d %b %Y %H:%M:%S +0000}</pubDate>
<description></description></item>"""
        for n in range(1, count + 1)
    )
    return f'<rss version="2.0"><channel><title>Blog</title>{items}</channel></rss>'


def test_a_post_linked_to_a_dead_host_is_fetched_from_the_feeds_own_host(
    monkeypatch, tmp_path
):
    import httpx

    from app import diag

    def page(url: str):
        if url.startswith("https://dead.test/"):
            return httpx.ConnectError("[Errno -5] No address associated with hostname")
        return _capture_fixture("blog.html")

    diag.reset()
    pages = _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _feed_linking_elsewhere(3, "dead.test"),
        page,
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)
    conn.commit()

    # The dead host is tried once; after that the feed's host is used straight away.
    assert pages == [
        "https://dead.test/post-3",
        "https://blog.test/post-3",
        "https://blog.test/post-2",
        "https://blog.test/post-1",
    ]
    assert all(count > 100 for count in _stored_words(conn, source_id).values())
    # The stored link is the feed's own, left as the feed gave it.
    assert set(_stored_words(conn, source_id)) == {
        f"https://dead.test/post-{n}" for n in (1, 2, 3)
    }
    outcomes = dict(_fetch_lines(diag))
    assert "blog.test" in outcomes["https://dead.test/post-3"]
    assert "dead.test" in outcomes["https://dead.test/post-3"]


def test_when_both_the_posts_host_and_the_feeds_host_are_down_it_stops_there(
    monkeypatch, tmp_path
):
    import httpx

    from app import diag

    diag.reset()
    pages = _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _feed_linking_elsewhere(3, "dead.test"),
        httpx.ConnectError("[Errno -5] No address associated with hostname"),
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    assert pages == ["https://dead.test/post-3", "https://blog.test/post-3"]
    [(_url, outcome)] = _fetch_lines(diag)
    assert "unreachable" in outcome and "No address associated" in outcome
    assert "skipped 2 more" in outcome


def test_a_refused_page_is_not_retried_on_another_host(monkeypatch, tmp_path):
    import httpx

    def page(url: str):
        request = httpx.Request("GET", url)
        return httpx.HTTPStatusError(
            "gone", request=request, response=httpx.Response(404, request=request)
        )

    pages = _serve_pages(
        monkeypatch,
        "https://blog.test/feed.xml",
        _feed_linking_elsewhere(1, "other.test"),
        page,
    )
    conn = connect(tmp_path / "reader.db")
    init_db(conn)
    source_id = _blog_source(conn, "https://blog.test/feed.xml")

    ingest_url(conn, "https://blog.test/feed.xml", source_id)

    assert pages == ["https://other.test/post-1"]


def test_a_feed_posts_page_is_cleaned_without_its_inline_image_data(monkeypatch):
    # A post whose page carries multi-megabyte inline images used to take the
    # whole server down: cleaning it cost over 100 MB, the host has about 65.
    payload = "A" * 3_000_000
    page = (
        "<html><head><title>Chip design</title></head><body><article>"
        "<h1>Chip design</h1>"
        f'<p><img src="data:image/png;base64,{payload}" alt="x"></p>'
        + "<p>Open source chips are getting good enough to matter for everyone.</p>" * 6
        + "</article></body></html>"
    )
    seen: dict[str, int] = {}
    real = app_ingest._extract_article

    def watching(html: str, url: str):
        seen["size"] = len(html)
        return real(html, url)

    monkeypatch.setattr("app.ingest.fetch_url", lambda url, timeout=8.0: (url, page))
    monkeypatch.setattr("app.ingest._extract_article", watching)

    body, _why = app_ingest._fetched_text("https://example.test/post")

    assert seen["size"] < 100_000
    assert body is not None and "Open source chips" in body
    assert "AAAAAAAA" not in body
