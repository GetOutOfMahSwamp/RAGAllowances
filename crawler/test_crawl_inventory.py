"""
Tests for crawl_inventory.py. Run with:  python -m pytest test_crawl_inventory.py

Made with AI: drafted with Claude (Anthropic) in this conversation:
https://claude.ai/code/session_011r3FUrg3UpfgQi7tmZ2UBD

The HTML below is small, hand-written HTML that copies the structure of
belastingdienst.nl pages (checked on 2026-12-07). No real page content.
No network access is needed.
"""
from crawl_inventory import (
    FetchResult, build_inventory, classify_link, crawl, parse_page, url_key,
)

BASE = "https://www.belastingdienst.nl/wps/wcm/connect/nl"


def hub(title, cards, extra=""):
    """A hub page like /nl/zorgtoeslag/ with a 'Snel naar' block of cards."""
    card_html = ""
    for heading, links in cards:
        items = "".join(f'<li><a href="{h}">{t}</a></li>' for t, h in links)
        card_html += (f'<div class="card"><div class="card-header"><h3>{heading}</h3></div>'
                      f'<div class="card-body"><ul class="bld-hyperlink">{items}</ul></div></div>')
    return f"""<html><head><title>{title} | Dienst Toeslagen</title></head><body>
<main id="mainContentSkip">
 <div class="bld-layer-title-v3"><header><h1>{title}</h1></header></div>
 <section class="bld-layer-featured"><h2>Uitgelicht</h2>
   <a href="https://apps.apple.com/nl/app/toeslagen/id1">App</a></section>
 <section class="bld-layer-contentoverview">
   <div class="rs_skip rsbtn"><a class="rsbtn_play" href="//app-eu.readspeaker.com/x">Lees voor</a></div>
   <h2 class="bld-layer-title">Snel naar</h2>{card_html}</section>
 {extra}
</main></body></html>"""


def article(h1, body, modified="2026-11-19"):
    """An article page like /nl/zorgtoeslag/content/... ."""
    return f"""<html><head><title>{h1} | Dienst Toeslagen</title>
<link rel="canonical" href="https://www.belastingdienst.nl/x">
<meta name="DCTERMS.modified" content="{modified}"></head><body>
<main id="mainContentSkip"><article>
 <div class="rs_skip rsbtn"><a class="rsbtn_play" href="//app-eu.readspeaker.com/y">Lees voor</a></div>
 <div id="bld-main-content" class="content_main"><h1>{h1}</h1>{body}</div>
</article>
<section class="bld-layer-video"><h2>Animatie</h2><iframe src="https://video.example/1"></iframe></section>
<section class="bld-feedback"><div id="bld-feedback"></div></section>
</main></body></html>"""


# ---------------------------------------------------------------- parsing --

def test_seed_reads_only_snel_naar_cards():
    html = hub("Zorgtoeslag", [
        ("Kan ik zorgtoeslag krijgen?", [("Voorwaarden", "/wps/wcm/connect/nl/zorgtoeslag/content/a")]),
        ("Er klopt iets niet", [("Geen toeslag", "/wps/wcm/connect/nl/toeslagen/content/b")]),
    ])
    p = parse_page(html, BASE + "/zorgtoeslag/", snel_naar_only=True)
    assert p.snel_naar_found is True
    assert [ln.text for ln in p.links] == ["Voorwaarden", "Geen toeslag"]   # no app, no "Lees voor"
    assert [ln.block for ln in p.links] == ["Kan ik zorgtoeslag krijgen?", "Er klopt iets niet"]
    assert p.page_type == "hub"


def test_article_text_tables_and_exclusions():
    body = ("<p class='lead'>Inkomen&nbsp;max €&nbsp;43.017. Zie "
            "<a href='/wps/wcm/connect/nl/toeslagen/content/toeslagpartner'>toeslagpartner</a>.</p>"
            "<h2>Per jaar</h2><table><tr><th><p>Jaar</p></th><th><p>Max</p></th></tr>"
            "<tr><th>2027</th><td>€ 43.017</td></tr><tr><th>2026</th><td>€ 40.857</td></tr></table>"
            "<ul><li>een</li><li>twee</li></ul><img src='/plaatje.png'>")
    p = parse_page(article("Hoeveel mag ik verdienen?", body), BASE + "/zorgtoeslag/content/c")
    assert p.page_type == "article"
    assert p.text.startswith("# Hoeveel mag ik verdienen?")
    assert "Inkomen max € 43.017. Zie toeslagpartner." in p.text
    assert "| Jaar | Max |\n| 2027 | € 43.017 |\n| 2026 | € 40.857 |" in p.text
    assert "- een\n- twee" in p.text
    assert "Lees voor" not in p.text and "Animatie" not in p.text
    assert [ln.url for ln in p.links] == [BASE + "/toeslagen/content/toeslagpartner"]
    assert p.n_images == 1 and p.has_video
    assert p.meta["DCTERMS.modified"] == "2026-11-19"
    assert "<img" not in p.clean_html and "<iframe" not in p.clean_html


def test_legacy_page_skips_side_navigation():
    html = """<html><body><main><div class="container"><div class="row">
      <div class="col"><nav><div class="bld-subnavigatie"><ul>
        <li><a href="/wps/wcm/connect/bldcontentnl/belastingdienst/prive/toeslagen/kinderopvangtoeslag">Kinderopvangtoeslag</a></li>
      </ul><nav class="well"><a href="/wps/wcm/connect/nl/productenoverzicht/p?product=nws">Nieuws</a></nav></div></nav></div>
      <div class="col"><div id="mainContentSkip">
        <article class="content_main" id="hoofd_content"><h1>Toeslagpartner</h1>
          <ul class="hyperlinks"><li><a href="/wps/wcm/connect/nl/toeslagen/content/toeslagpartner">Wat is een toeslagpartner?</a></li></ul>
        </article></div></div></div></div></main></body></html>"""
    p = parse_page(html, "https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/belastingdienst/prive/toeslagen/x/")
    assert [ln.text for ln in p.links] == ["Wat is een toeslagpartner?"]
    assert "Kinderopvangtoeslag" not in p.text


def test_url_key_and_link_classes():
    assert url_key(BASE + "/zorgtoeslag/content/Zorgtoeslag-Student/#top") == \
        url_key("http://belastingdienst.nl/wps/wcm/connect/nl/zorgtoeslag/content/zorgtoeslag-student")
    assert classify_link(BASE + "/a") == "page"
    assert classify_link(BASE + "/folder.pdf") == "file"
    assert classify_link(BASE + "/infographic.png") == "media"
    assert classify_link("https://www.rijksoverheid.nl/x") == "external"


# ---------------------------------------------------------------- crawling --

class FakeFetcher:
    """Serves pages from a dict instead of the internet."""

    def __init__(self, site, redirects=None):
        self.site = site
        self.redirects = redirects or {}
        self.requested = []

    def allowed(self, url):
        return True

    def get(self, url):
        self.requested.append(url)
        final = self.redirects.get(url, url)
        if final not in self.site:
            return FetchResult(url, final_url=final, status=404, error="HTTP 404")
        return FetchResult(url, final_url=final, status=200, content_type="text/html",
                           body=self.site[final].encode("utf-8"), fetched_at="2026-12-07T12:00:00+01:00")


def test_crawl_depth_overlap_duplicates_and_candidates():
    Z, H = BASE + "/zorgtoeslag/", BASE + "/huurtoeslag/"
    shared, zonly, hub2 = BASE + "/toeslagen/content/shared", BASE + "/zorgtoeslag/content/z", BASE + "/t/t"
    deep, deeper, copy_ = BASE + "/toeslagen/content/deep", BASE + "/toeslagen/content/deeper", BASE + "/toeslagen/content/copy"
    old = "https://www.belastingdienst.nl/wps/wcm/connect/bldcontentnl/old"
    site = {
        Z: hub("Zorgtoeslag", [("Blok Z", [("Gedeeld", shared), ("Alleen zorg", zonly), ("Oud", old)])]),
        H: hub("Huurtoeslag", [("Blok H", [("Gedeeld", shared), ("Overzicht", hub2)])]),
        shared: article("Gedeeld", f"<p>Over kinderopvangtoeslag.</p><a href='{deep}'>diep</a>"),
        zonly: article("Zorg", "<p>Alleen zorg.</p><a href='/wps/wcm/connect/nl/folder.pdf'>pdf</a>"
                               "<a href='https://www.rijksoverheid.nl/x'>extern</a>"),
        old + "/new": article("Oud", "<p>Zelfde tekst.</p>"),
        hub2: article("Overzicht", f"<p>Overzicht.</p><a href='{copy_}'>kopie</a>"),
        deep: article("Diep", f"<p>Diep.</p><a href='{deeper}'>dieper</a>"),
        copy_: article("Oud", "<p>Zelfde tekst.</p>"),          # same text as the old page
    }
    cr = crawl(FakeFetcher(site, redirects={old: old + "/new"}), [("Zorg", Z), ("Huur", H)],
               max_depth=2, log=lambda *a: None)
    rows = {r["url"]: r for r in build_inventory(cr, 2, ["kinderopvangtoeslag"])}

    assert rows[shared]["snel_naar"] == "Both" and rows[shared]["depth"] == 1
    assert rows[zonly]["snel_naar"] == "Zorg"
    assert rows[hub2]["reached_from"] == "Huur"
    assert rows[deep]["depth"] == 2 and rows[deep]["reached_from"] == "Both"
    assert rows[shared]["offtopic_terms"] == "kinderopvangtoeslag (1)"
    assert rows[old + "/new"]["requested_as"] == old                   # redirect recorded
    assert rows[copy_]["duplicate_of"] == rows[old + "/new"]["id"]     # exact same text
    assert rows[deeper]["status"] == "not crawled: beyond depth 2"     # depth 3 is listed only
    assert rows[BASE + "/folder.pdf"]["status"].startswith("not crawled: .pdf")
    assert rows["https://www.rijksoverheid.nl/x"]["status"] == "not crawled: external site"
    assert rows[Z]["id"] == "P001" and rows[H]["id"] == "P002"


def test_limit_stops_fetching():
    Z, H = BASE + "/zorgtoeslag/", BASE + "/huurtoeslag/"
    a = BASE + "/zorgtoeslag/content/a"
    site = {Z: hub("Zorgtoeslag", [("Blok", [("A", a)])]),
            H: hub("Huurtoeslag", [("Blok", [("A", a)])]),
            a: article("A", "<p>a</p>")}
    fetcher = FakeFetcher(site)
    cr = crawl(fetcher, [("Zorg", Z), ("Huur", H)], max_depth=2, limit=2, log=lambda *a: None)
    rows = {r["url"]: r for r in build_inventory(cr, 2, [])}
    assert len(fetcher.requested) == 2
    assert rows[a]["status"] == "not crawled: --limit reached"
