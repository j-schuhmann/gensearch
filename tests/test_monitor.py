import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from monitor import (
    Offer,
    SourceAccessDeniedError,
    SourceTimeoutError,
    _request,
    _fetch_changed_wohnenat_units,
    _fetch_wohnenat_units,
    fetch_source,
    format_message,
    is_operating_time,
    matches_filters,
    parse_offers,
    parse_telegram_chat_ids,
    run,
    send_telegram,
)


class OfferParsingTests(unittest.TestCase):
    def test_sozialbau_reads_at_most_two_result_pages(self) -> None:
        source = {
            "id": "sozialbau",
            "name": "SOZIALBAU AG",
            "url": "https://angebote.sozialbau.at/sobitvX/htmlprospect/home.xhtml",
        }
        initial_page = """
        <form id="menuform">
          <input name="javax.faces.ViewState" value="state-0">
          <a onclick='PrimeFaces.ab({s:"menu-action"})'>Sofort verf\u00fcgbar</a>
        </form>
        """.encode("utf-8")
        ajax_page = b"""
        <partial-response><changes>
          <update id="f1:ajax-main"><![CDATA[first results page]]></update>
          <update id="javax.faces.ViewState"><![CDATA[state-1]]></update>
        </changes></partial-response>
        """
        second_ajax_page = b"""
        <partial-response><changes>
          <update id="f1:ajax-main"><![CDATA[second results page]]></update>
          <update id="javax.faces.ViewState"><![CDATA[state-2]]></update>
        </changes></partial-response>
        """

        with (
            patch(
                "monitor._request",
                side_effect=[initial_page, ajax_page, second_ajax_page],
            ) as request,
            patch(
                "monitor._sozialbau_next_page_action",
                return_value="next-page",
            ) as next_page,
            patch("monitor.parse_offers", return_value=[]) as parse_page,
            patch("monitor.time.sleep"),
        ):
            offers = fetch_source(source)

        self.assertEqual(offers, [])
        self.assertEqual(request.call_count, 3)
        self.assertEqual(parse_page.call_count, 2)
        next_page.assert_called_once()

    def test_extracts_public_sozialbau_cards_without_an_offer_permalink(self) -> None:
        source = {"id": "sozialbau", "name": "SOZIALBAU AG"}
        page = """
        <div class="card">
          <a id="f1:j_idt148:0:j_idt155" href="#" class="stretched-link">
            <h4>45 m<sup>2</sup> | 2 Zimmer € 465,18</h4>
            <span class="flat-address">
              <strong>1100 WIEN, Inzersdorfer Straße 60/2/70</strong>
            </span>
            <div>Finanzierungsbeitrag: € 13.410,00</div>
          </a>
        </div>
        """

        offers = parse_offers(
            source,
            "https://angebote.sozialbau.at/sobitvX/htmlprospect/home.xhtml",
            page,
        )

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].title, "1100 WIEN, Inzersdorfer Straße 60/2/70")
        self.assertEqual(offers[0].location, "1100 WIEN")
        self.assertEqual(offers[0].area_m2, 45)
        self.assertEqual(offers[0].rooms, 2)
        self.assertEqual(offers[0].monthly_cost, 465.18)
        self.assertEqual(
            offers[0].url,
            "https://angebote.sozialbau.at/sobitvX/htmlprospect/home.xhtml",
        )
        self.assertIn("SOZIALBAU-Angebotsliste öffnen", format_message(offers[0]))

    def test_extracts_heimbau_offer_and_german_number_formats(self) -> None:
        source = {"id": "heimbau", "name": "Heimbau"}
        page = """
        <article class="listing-card">
          <h2><a href="/wohnung/0/6c">1220 Wien Arakawastraße 10/1/6C</a></h2>
          <p>Postleitzahl: 1220</p>
          <p>Anzahl der Zimmer: 1</p>
          <p>Wohnnutzfläche: 35,26 m2</p>
          <p>monatl. Entgelt ca.: € 1.251,75</p>
        </article>
        """

        offers = parse_offers(source, "https://www.heimbau.at/wiedervermietung", page)

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].url, "https://www.heimbau.at/wohnung/0/6c")
        self.assertEqual(offers[0].area_m2, 35.26)
        self.assertEqual(offers[0].rooms, 1)
        self.assertEqual(offers[0].monthly_cost, 1251.75)
        self.assertIsNone(offers[0].purchase_price)
        self.assertEqual(offers[0].location, "1220 Wien")

    def test_bauhilfe_fetch_reads_monthly_burden_from_rental_detail(self) -> None:
        source = {
            "id": "bauhilfe",
            "name": "Bauhilfe",
            "url": "https://www.bauhilfe.at/wp/angebote-sofort-wohnen",
        }
        listing_page = """
        <article class="elementor-post elementor-grid-item wohnungen">
          <a href="/wp/archive/wohnungen/timeout">Timeout-Wohnung</a>
        </article>
        <article class="elementor-post elementor-grid-item wohnungen">
          <a href="/wp/archive/wohnungen/musterwohnung">Musterwohnung</a>
          <p>1220 Wien, Musterstraße 1</p>
        </article>
        """
        detail_page = """
        <h1>Musterstraße 1/4</h1>
        <p>1220 Wien Musterstraße 1</p>
        <p>3 Zimmer, 78,5 m²</p>
        <p>Monatliche Belastung: € 834,38</p>
        <p>Eigentumsoption: nein</p>
        """

        output = StringIO()
        with (
            patch(
                "monitor._request",
                side_effect=[
                    listing_page.encode("utf-8"),
                    SourceTimeoutError("The read operation timed out"),
                    detail_page.encode("utf-8"),
                ],
            ) as request,
            patch("monitor.time.sleep"),
            redirect_stdout(output),
        ):
            offers = fetch_source(source)

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].title, "Musterstraße 1/4")
        self.assertEqual(offers[0].location, "1220 Wien")
        self.assertEqual(offers[0].rooms, 3)
        self.assertEqual(offers[0].area_m2, 78.5)
        self.assertEqual(offers[0].monthly_cost, 834.38)
        self.assertIsNone(offers[0].purchase_price)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(
            request.call_args_list[1].kwargs["timeout_seconds"],
            15,
        )
        self.assertIn("Detailangebot wird übersprungen", output.getvalue())

    def test_lebenswert_posts_apartment_rental_filters(self) -> None:
        source = {
            "id": "lebenswert",
            "name": "Lebenswert Wohnen",
            "url": "https://www.lebenswert-wohnen.at/suche",
        }
        search_form = """
        <form action="/search/suche/584516?sort_by=">
          <select name="f[all][realty_type][]">
            <option value="2">Wohnung</option>
          </select>
          <select name="f[all][federal_state]">
            <option value="134">Wien</option>
          </select>
        </form>
        """
        results = """
        <div class="realty-wrapper">
          <h3>Schöne Wohnung mit Loggia</h3>
          <a href="/objekt/123">Details ansehen</a>
          <span class="zip-city">1220 Wien</span>
          <p>3 Zimmer | 78 m² | Miete € 1.200,00 | Stellplatz optional</p>
        </div>
        """

        with (
            patch(
                "monitor._request",
                side_effect=[
                    search_form.encode("utf-8"),
                    b'{"target":"/suche?from=123"}',
                    results.encode("utf-8"),
                ],
            ) as request,
            patch("monitor.time.sleep"),
        ):
            offers = fetch_source(
                source,
                {
                    "locations": ["Wien"],
                    "min_rooms": 3,
                    "max_monthly_cost": 1500,
                },
            )

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].title, "Schöne Wohnung mit Loggia")
        self.assertEqual(offers[0].location, "1220 Wien")
        self.assertEqual(offers[0].rooms, 3)
        self.assertEqual(offers[0].monthly_cost, 1200)
        self.assertTrue(matches_filters(offers[0], {
            "locations": ["Wien"],
            "min_rooms": 3,
            "max_monthly_cost": 1500,
        }))
        form_data = parse_qs(request.call_args_list[1].kwargs["data"].decode())
        self.assertEqual(form_data["f[all][marketing_type]"], ["rent"])
        self.assertEqual(form_data["f[all][realty_type][]"], ["2"])
        self.assertEqual(form_data["f[all][rooms][min]"], ["3"])
        self.assertEqual(form_data["f[all][price][max]"], ["1500"])
        self.assertEqual(form_data["f[all][federal_state]"], ["134"])

    def test_sgn_only_includes_rental_apartment_rows(self) -> None:
        source = {
            "id": "sgn",
            "name": "SGN",
            "url": "https://www.sgn.at/suche/filter/bezugsfertig/topart/wohnung.html",
        }
        page = """
        <div class="row object">
          1100 Wien Musterstraße 1 3 Einheiten
          <div class="table_wrapper">
            <table><tbody>
              <tr>
                <td class="typ grow">Wohnung</td>
                <td>2/3</td>
                <td>Miete</td>
                <td>3 Zi</td>
                <td>72,5 m²</td>
                <td>845,00 €</td>
                <td><a href="suche/wohnung/id/23526.html">Wohnung</a></td>
              </tr>
              <tr>
                <td class="typ grow">Wohnung</td>
                <td>2/4</td>
                <td>Kauf</td>
                <td>3 Zi</td>
                <td>72,5 m²</td>
                <td>245.000,00 €</td>
                <td><a href="suche/wohnung/id/23527.html">Wohnung</a></td>
              </tr>
              <tr>
                <td class="typ grow">Stellplatz</td>
                <td>2/5</td>
                <td>Miete</td>
                <td></td>
                <td></td>
                <td>80,00 €</td>
                <td><a href="suche/wohnung/id/23528.html">Stellplatz</a></td>
              </tr>
            </tbody></table>
          </div>
        </div>
        """

        with patch("monitor._request", return_value=page.encode("utf-8")):
            offers = fetch_source(source)

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].url, "https://www.sgn.at/suche/wohnung/id/23526.html")
        self.assertEqual(offers[0].title, "Musterstraße 1 – Top 2/3")
        self.assertEqual(offers[0].location, "1100 Wien")
        self.assertEqual(offers[0].rooms, 3)
        self.assertEqual(offers[0].area_m2, 72.5)
        self.assertEqual(offers[0].monthly_cost, 845)

    def test_wiensued_only_includes_immediately_available_objects(self) -> None:
        source = {"id": "wiensued", "name": "Wien-Süd"}
        page = """
        <article><a href="/object/available/">Drösing</a>
          Status Sofort verfügbar Fläche in m² 54 Zimmer 2</article>
        <article><a href="/object/planned/">Neubau</a>
          Status In Planung Fläche in m² 70 Zimmer 3</article>
        """

        offers = parse_offers(source, "https://www.wiensued.at/list/", page)

        self.assertEqual([offer.title for offer in offers], ["Drösing"])
        self.assertEqual(offers[0].area_m2, 54)
        self.assertEqual(offers[0].rooms, 2)

    def test_wiensued_title_stops_before_structured_fields(self) -> None:
        source = {"id": "wiensued", "name": "Wien-Süd"}
        page = """
        <article>
          <a href="/object/engelhartstetten/">
            2292 Engelhartstetten Bachgasse 27 Wohnverhältnis Miete
            Status Sofort verfügbar Fläche in m² 56 Zimmer 2
          </a>
        </article>
        """

        offers = parse_offers(source, "https://www.wiensued.at/list/", page)

        self.assertEqual(offers[0].title, "2292 Engelhartstetten Bachgasse 27")

    def test_wiensued_room_range_passes_minimum_and_is_reported_as_range(self) -> None:
        source = {"id": "wiensued", "name": "Wien-Süd"}
        page = """
        <article>
          <a href="/object/1100-wien/">
            1100 Wien Musterstraße 1 Status Sofort verfügbar
            Fläche in m² 80 Zimmer 2 - 4
          </a>
        </article>
        """

        offers = parse_offers(source, "https://www.wiensued.at/list/", page)
        filters = json.loads(
            (Path(__file__).resolve().parents[1] / "config.json").read_text(
                encoding="utf-8"
            )
        )["filters"]

        self.assertEqual(offers[0].rooms, 2)
        self.assertEqual(offers[0].rooms_max, 4)
        self.assertTrue(matches_filters(offers[0], filters))
        self.assertIn("Zimmer:</b> 2–4", format_message(offers[0]))

    def test_gesiba_card_does_not_borrow_details_from_adjacent_offer(self) -> None:
        source = {"id": "gesiba", "name": "GESIBA"}
        page = """
        <div>
          <a href="/immobilien/wohnungen/planned">
            In Planung Kurbadstraße 3 1100 Wien 73 Wohnungen
          </a>
          <a href="/immobilien/wohnungen/available">
            Sofort verfügbar Besichtigung möglich Musterstraße 1
            1140 Wien 39,25 m² 1 Zimmer ab € 820,67
          </a>
        </div>
        """

        offers = parse_offers(source, "https://www.gesiba.at/immobilien/wohnungen", page)

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].title, "Sofort verfügbar Besichtigung möglich Musterstraße 1")
        self.assertEqual(offers[0].monthly_cost, 820.67)
        self.assertEqual(offers[0].area_m2, 39.25)

    def test_bwsg_sale_price_is_not_reported_as_monthly_rent(self) -> None:
        source = {"id": "bwsg", "name": "BWSG"}
        page = """
        <a href="/objekt/for-sale">Wohnung 85,19 m² 4 Zimmer 2340 Mödling 649.000,00 €</a>
        <a href="/objekt/for-rent">Wohnung 74,88 m² 3 Zimmer 3500 Krems 948,02 €</a>
        """

        offers = parse_offers(source, "https://www.bwsg.at/immobilien/", page)

        self.assertEqual(offers[0].monthly_cost, None)
        self.assertEqual(offers[0].purchase_price, 649000)
        self.assertEqual(offers[1].monthly_cost, 948.02)
        self.assertIsNone(offers[1].purchase_price)
        self.assertEqual(offers[1].rooms, 3)
        self.assertEqual(offers[1].location, "3500 Krems")

    def test_bwsg_mietangebote_respect_monthly_cost_filter(self) -> None:
        source = {"id": "bwsg", "name": "BWSG"}
        page = """
        <a href="/objekt/1100-wien/">3 Zimmer 1100 Wien 1.427,00 €</a>
        <a href="/objekt/mietkauf-praterstern/">
          *Mietkauf* 3-Zimmer Gartenwohnung beim Praterstern
          1020 Wien 1.653,60 €
        </a>
        """
        offers = parse_offers(
            source,
            "https://www.bwsg.at/immobilien/immobilie-suchen/",
            page,
        )
        filters = json.loads(
            (Path(__file__).resolve().parents[1] / "config.json").read_text(
                encoding="utf-8"
            )
        )["filters"]

        self.assertEqual([offer.location for offer in offers], ["1100 Wien", "1020 Wien"])
        self.assertEqual([offer.rooms for offer in offers], [3, 3])
        self.assertTrue(matches_filters(offers[0], filters))
        self.assertFalse(matches_filters(offers[1], filters))

    def test_bwsg_fetch_uses_extended_request_timeout(self) -> None:
        source = {
            "id": "bwsg",
            "name": "BWSG",
            "url": "https://www.bwsg.at/immobilien/immobilie-suchen/"
            "?_vermarktungsart=miete",
        }

        with patch("monitor._request", return_value=b"") as request:
            self.assertEqual(fetch_source(source), [])

        request.assert_called_once_with(source["url"], timeout_seconds=20)

    def test_oesw_fetches_three_and_four_room_results(self) -> None:
        source = {
            "id": "oesw",
            "name": "ÖSW",
            "url": (
                "https://www.oesw.at/immobilienangebot/sofort-wohnen.html"
                "?objectType=1&financingType=2&size=80m2+-+100m2"
            ),
        }
        two_room_page = """
        <div>Größe 80m2 - 100m2 50m2 - 60m2</div>
        <ul id="og-grid"><li>
          <a href="/immobilienangebot/projektdetail/mhimmo/anzeigen/Wohnhaus/1100-wien-a.html"
             data-title="1100 Wien" data-title2="Gasse 1"
             data-description="Zwei-Zimmer-Projekt">
            <article>1 sofort verfügbar 1100 Wien Gasse 1</article>
          </a>
        </li></ul>
        """
        three_room_page = """
        <div>Größe 80m2 - 100m2 50m2 - 60m2</div>
        <ul id="og-grid"><li>
          <a href="https://www.oesw.at/das-lee"
             data-title="1220 Wien" data-title2="Am Rain 5"
             data-description="Das Lee">
            <article>73 sofort verfügbar 1220 Alles Am Rain 5</article>
          </a>
        </li></ul>
        """

        with (
            patch(
                "monitor._request",
                side_effect=[
                    two_room_page.encode("utf-8"),
                    three_room_page.encode("utf-8"),
                ],
            ) as request,
            patch("monitor.time.sleep"),
        ):
            offers = fetch_source(source)

        self.assertEqual([offer.rooms for offer in offers], [3, 4])
        self.assertEqual(
            [offer.title for offer in offers],
            ["Zwei-Zimmer-Projekt", "Das Lee"],
        )
        self.assertEqual([offer.location for offer in offers], ["1100 Wien", "1220 Wien"])
        self.assertEqual([offer.area_m2 for offer in offers], [None, None])
        filters = json.loads(
            (Path(__file__).resolve().parents[1] / "config.json").read_text(
                encoding="utf-8"
            )
        )["filters"]
        self.assertTrue(all(matches_filters(offer, filters) for offer in offers))
        self.assertIn("rooms=3", request.call_args_list[0].args[0])
        self.assertIn("rooms=4", request.call_args_list[1].args[0])

    def test_oesw_empty_room_query_ignores_recommendations(self) -> None:
        source = {
            "id": "oesw",
            "name": "ÖSW",
            "url": "https://www.oesw.at/immobilienangebot/sofort-wohnen.html",
        }
        empty_page = """
        Es wurden keine passenden Immobilien gefunden!
        <a href="/immobilienangebot/projektdetail/recommendation.html"
           data-title="1100 Wien">Empfehlung</a>
        """

        with (
            patch("monitor._request", return_value=empty_page.encode("utf-8")),
            patch("monitor.time.sleep"),
        ):
            self.assertEqual(fetch_source(source), [])

    def test_oevw_posts_filters_and_parses_matching_apartment(self) -> None:
        source = {
            "id": "oevw",
            "name": "ÖVW",
            "url": "https://www.oevw.at/suche",
        }
        results = """
        1;<section class="thumbsection">
          <ul class="thumblist"><li><div class="thumb">
            <div>Wohnung – Miete – 1210 Wien Rautenkranzgasse 39-41/2/3</div>
            <div>70 m²</div>
            <div>€ 1.314,65</div>
            <div>3 Zimmer 2. Obergeschoss</div>
            <a href="/suche/6180-rautenkranzgasse-39-41-2-3">Zum Objekt</a>
          </div></li></ul>
        </section>
        """
        filters = {
            "locations": ["Wien"],
            "min_rooms": 3,
            "max_rooms": None,
            "max_monthly_cost": 1500,
            "min_area_m2": None,
            "max_area_m2": None,
        }

        with (
            patch(
                "monitor._request",
                side_effect=[
                    b'<script>var csrfToken = "test-token";</script>',
                    results.encode("utf-8"),
                ],
            ) as request,
            patch("monitor.time.sleep"),
        ):
            offers = fetch_source(source, filters)

        self.assertEqual(len(offers), 1)
        offer = offers[0]
        self.assertEqual(offer.title, "Rautenkranzgasse 39-41/2/3")
        self.assertEqual(offer.location, "1210 Wien")
        self.assertEqual(offer.area_m2, 70)
        self.assertEqual(offer.rooms, 3)
        self.assertEqual(offer.monthly_cost, 1314.65)
        self.assertTrue(matches_filters(offer, filters))
        posted_filters = json.loads(request.call_args_list[1].kwargs["data"])
        self.assertEqual(posted_filters["unittypes"], "apartment")
        self.assertEqual(posted_filters["legalform"], "rent")
        self.assertEqual(posted_filters["rooms"], ["3", "more"])
        self.assertEqual(posted_filters["price_to"], "1500")
        self.assertEqual(posted_filters["available_immediately"], "1")
        self.assertEqual(
            request.call_args_list[1].kwargs["extra_headers"]["X-CSRF-Token"],
            "test-token",
        )

    def test_wohnenat_parses_project_count_and_filters_available_units(self) -> None:
        source = {
            "id": "wohnenat",
            "name": "wohnen.at",
            "url": (
                "https://www.wohnen.at/immobilienangebot/"
                "genossenschaftswohnung/filter/v1-mt:rent-oc:residential-ps:finished/"
            ),
        }
        project_page = """
        <article>
          <a class="app-SearchResultBlock-Result"
             href="/immobilienangebot/genossenschaftswohnung/dueckegasse-1220-wien/">
            <h3>
              <span>1220 Wien · Kleine möblierte Apartments</span>
              <span>Dückegasse 11 - DG - Wohnheim</span>
            </h3>
            <div>Miete 3 Wohnungen Bezugsfertig</div>
          </a>
        </article>
        """

        with patch("monitor._request", return_value=project_page.encode("utf-8")):
            projects = fetch_source(source)

        self.assertEqual(len(projects), 1)
        project = projects[0]
        self.assertEqual(project.title, "Dückegasse 11 - DG - Wohnheim")
        self.assertEqual(project.location, "1220 Wien")
        self.assertEqual(project.project_units, 3)

        detail_page = """
        <table>
          <tr>
            <th>Stiege/Top</th><th>Geschoß</th><th>Zimmer</th>
            <th>Fläche</th><th>Freifläche</th><th>Miete</th><th>Details</th>
          </tr>
          <tr><td>Dückegasse 11 - DG - Wohnheim</td></tr>
          <tr>
            <td>DG 2</td><td>DG</td><td>2 Zimmer</td><td>47,15 m²</td>
            <td>-</td><td>€ 1.139,28</td><td><a href="/unit/2">Zum Objekt</a></td>
          </tr>
          <tr>
            <td>DG 24</td><td>DG</td><td>1 Zimmer</td><td>35,08 m²</td>
            <td>-</td><td>€ 921,04</td><td><a href="/unit/24">Zum Objekt</a></td>
          </tr>
          <tr>
            <td>DG 50</td><td>DG</td><td>1 Zimmer</td><td>31,74 m²</td>
            <td>-</td><td>€ 778,33</td><td><a href="/unit/50">Zum Objekt</a></td>
          </tr>
        </table>
        """
        with patch("monitor._request", return_value=detail_page.encode("utf-8")):
            units = _fetch_wohnenat_units(project)

        self.assertEqual(len(units), 3)
        self.assertEqual([unit.rooms for unit in units], [2, 1, 1])
        self.assertEqual([unit.monthly_cost for unit in units], [1139.28, 921.04, 778.33])
        self.assertTrue(all(unit.url == project.url for unit in units))
        filters = {"locations": ["Wien"], "min_rooms": 3, "max_monthly_cost": 1500}
        self.assertFalse(any(matches_filters(unit, filters) for unit in units))

    def test_wohnenat_unknown_project_count_is_sent_as_link_once(self) -> None:
        source = {
            "id": "wohnenat",
            "name": "wohnen.at",
            "url": "https://www.wohnen.at/immobilienangebot/genossenschaftswohnung/",
        }
        project_url = (
            "https://www.wohnen.at/immobilienangebot/genossenschaftswohnung/"
            "elisenstrasse-31-korbgasse-13-1230-wien/"
        )
        project_page = """
        <a class="app-SearchResultBlock-Result"
           href="/immobilienangebot/genossenschaftswohnung/elisenstrasse-31-korbgasse-13-1230-wien/">
          <h3>
            <span>1230 Wien · Elisenstraße 31 / Korbgasse 13</span>
            <span>Elisenstraße 31 - Korbgasse 13</span>
          </h3>
          <div>Miete Bezugsfertig</div>
        </a>
        """
        with patch("monitor._request", return_value=project_page.encode("utf-8")):
            projects = fetch_source(source)

        self.assertEqual(len(projects), 1)
        project = projects[0]
        self.assertEqual(project.url, project_url)
        self.assertIsNone(project.project_units)

        state = {
            "__source_initialized__wohnenat": datetime.now(timezone.utc).isoformat()
        }
        with patch("monitor.time.sleep"), redirect_stdout(StringIO()):
            offers = _fetch_changed_wohnenat_units(projects, state, False, False)
            repeated_offers = _fetch_changed_wohnenat_units(
                projects,
                state,
                False,
                False,
            )

        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].url, project_url)
        self.assertTrue(offers[0].project_link_only)
        message = format_message(offers[0])
        self.assertIn("Wohnungsanzahl nicht erkennbar", message)
        self.assertIn(project_url, message)
        self.assertEqual(repeated_offers, [])
        self.assertIn(
            f"__wohnenat_project__{project.offer_id}:unknown",
            state,
        )
        self.assertTrue(
            matches_filters(
                offers[0],
                {
                    "locations": ["Wien"],
                    "min_rooms": 3,
                    "max_monthly_cost": 1500,
                },
            )
        )

    def test_siedlungsunion_parses_rent_and_filters_rooms_and_monthly_cost(self) -> None:
        source = {"id": "siedlungsunion", "name": "Siedlungsunion"}

        def card(slug: str, title: str, rooms: int, area: str, price: str) -> str:
            return f"""
            <div class="uk-grid settlers-estate">
              <div class="uk-width-2-3">
                <div class="settlers-wohnen-title uk-grid uk-width-1-1">
                  <div class="uk-width-7-10">
                    <div class="uk-width-1-1 uk-text-bold">
                      <a href="/wohnen/sofort/{slug}">{title}</a>
                    </div>
                  </div>
                </div>
                <div class="uk-grid uk-width-1-1">
                  <div class="uk-width-1-3 settlers-wohnen-properities">
                    <div class="uk-grid uk-text-center">
                      <div><div class="uk-text-bold">{rooms} Zimmer</div></div>
                      <div><div class="uk-text-bold">{area} m<sup>2</sup></div></div>
                      <div><div class="uk-text-bold">
                        {price} <i class="uk-icon-euro"></i>
                      </div></div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
            """

        page = "".join(
            (
                card(
                    "1210-wien-katsushikastrasse",
                    "1210 Wien Katsushikastraße 1/1/EG/32 3-Zimmer-Wohnung",
                    3,
                    "89.19",
                    "826.20",
                ),
                card(
                    "22-esslinger-kaufoption",
                    "22., Esslinger Hauptstraße 66 2-Zimmer-Neubauwohnung mit Kaufoption",
                    2,
                    "62.96",
                    "815.12",
                ),
                card(
                    "22-eigentum-wulzendorfstrasse",
                    "22., Eigentum Wulzendorfstraße 32 Top 19",
                    3,
                    "99.75",
                    "461116.00",
                ),
                card(
                    "1100-wien-over-budget",
                    "1100 Wien Musterstraße 1 3-Zimmer-Wohnung",
                    3,
                    "75.00",
                    "1650.00",
                ),
            )
        )

        offers = parse_offers(
            source,
            "https://www.siedlungsunion.at/wohnen/sofort",
            page,
        )
        filters = {"locations": ["Wien"], "min_rooms": 3, "max_monthly_cost": 1500}
        matching = [offer for offer in offers if matches_filters(offer, filters)]

        self.assertEqual(len(offers), 3)
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0].location, "1210 Wien")
        self.assertEqual(matching[0].rooms, 3)
        self.assertEqual(matching[0].area_m2, 89.19)
        self.assertEqual(matching[0].monthly_cost, 826.20)
        self.assertIsNone(matching[0].purchase_price)
        esslinger = next(offer for offer in offers if "esslinger" in offer.url)
        self.assertEqual(esslinger.location, "1220 Wien")
        self.assertEqual(esslinger.monthly_cost, 815.12)

    def test_frieden_parses_rent_results_and_deep_links(self) -> None:
        source = {"id": "frieden", "name": "FRIEDEN"}
        page_url = (
            "https://www.frieden.at/immobiliensuche"
            "?pt=mietemitgesetzlicherkaufoption&pt=mieteohnekaufoption"
            "&ty=Flat&st=Wien&nr=3-_&ar=61-_&pd=_-1532"
        )
        route_data = {
            "statusCode": 200,
            "model": {
                "units": {
                    "totalCount": 2,
                    "items": [
                        {
                            "id": 17817,
                            "type": {"code": "Flat"},
                            "street": "Fickeysstraße 7",
                            "staircase": "2",
                            "floor": "",
                            "label": "18",
                            "usableArea": 74.5,
                            "numberOfRooms": 3,
                            "postCode": "1110",
                            "city": "Wien",
                            "buildingAddress": "1110 Wien, Fickeysstraße 5-7",
                            "financingOptions": [
                                {
                                    "deposit": 4350.0,
                                    "paymentDemand": 871.88,
                                    "price": None,
                                    "proposalType": {
                                        "code": "MieteOhneKaufoption",
                                        "label": "Miete ohne Kaufoption",
                                    },
                                }
                            ],
                        },
                        {
                            "id": 17818,
                            "type": {"code": "Flat"},
                            "street": "Wulzendorfstraße 12",
                            "staircase": "1",
                            "floor": "1",
                            "label": "5",
                            "usableArea": 80,
                            "numberOfRooms": 4,
                            "postCode": "1220",
                            "city": "Wien",
                            "buildingAddress": "1220 Wien, Wulzendorfstraße 12",
                            "financingOptions": [
                                {
                                    "paymentDemand": None,
                                    "proposalType": {
                                        "code": "MieteMitGesetzlicherKaufoption",
                                        "label": "Miete mit gesetzlicher Kaufoption",
                                    },
                                }
                            ],
                        },
                    ],
                }
            },
        }
        page = f"<script>window.__ROUTE_DATA__={json.dumps(route_data)};</script>"

        offers = parse_offers(source, page_url, page)

        self.assertEqual(len(offers), 2)
        offer = offers[0]
        self.assertEqual(offer.location, "1110 Wien")
        self.assertEqual(offer.title, "Fickeysstraße 7 Stiege 2 Tür 18")
        self.assertEqual(offer.area_m2, 74.5)
        self.assertEqual(offer.rooms, 3)
        self.assertEqual(offer.monthly_cost, 871.88)
        self.assertIsNone(offer.purchase_price)
        self.assertIn("/immobiliensuche/17817?returnUrl=", offer.url)
        self.assertTrue(
            matches_filters(
                offer,
                {"locations": ["Wien"], "min_rooms": 3, "max_monthly_cost": 1500},
            )
        )
        self.assertIsNone(offers[1].monthly_cost)
        self.assertTrue(
            matches_filters(
                offers[1],
                {"locations": ["Wien"], "min_rooms": 3, "max_monthly_cost": 1500},
            )
        )

    def test_arwag_fetches_rent_and_rent_to_buy_without_monthly_cost_cap(self) -> None:
        source = {
            "id": "arwag",
            "name": "ARWAG",
            "urls": {
                "miete": "https://rent.example.test/immobiliensuche/#suche:rent",
                "mietkauf": "https://buy.example.test/immobiliensuche/#suche:rentToBuy",
            },
        }
        rent_card = """
        <div class="app-ObjectBlockEntry">
          <div class="app-ObjectBlockEntry-details">
            <h3 class="app-ObjectBlockEntry-headline">
              Wohnpark Rennweg | Stiege 13 / Top 9
            </h3>
            <p class="app-ObjectBlockEntry-address">
              <strong>1030 Wien</strong> - Landstraßer Hauptstraße 146/13
            </p>
            <p class="app-ObjectBlockEntry-Info">
              Zimmer: 4 Zimmer Fläche: 104,94 m² Miete: € 1.988,26
            </p>
            <a class="app-ObjectBlockEntry-ifNot-marketingTypeRentToBuy"
               href="/immobilien/rennweg-miete/">Zum Angebot</a>
            <a class="app-ObjectBlockEntry-if-marketingTypeRentToBuy"
               href="/immobilien/rennweg-mietkauf/">Zum Angebot</a>
          </div>
        </div>
        """
        rent_to_buy_card = """
        <div class="app-ObjectBlockEntry">
          <div class="app-ObjectBlockEntry-details">
            <h3 class="app-ObjectBlockEntry-headline">
              Leben in der Kagraner Flur | Stiege 1 / Top 4
            </h3>
            <p class="app-ObjectBlockEntry-address">
              <strong>1220 Wien</strong> - Breitenleer Straße 16/1
            </p>
            <p class="app-ObjectBlockEntry-Info">
              Zimmer: 3 Zimmer Fläche: 64,82 m²
              Kaufpreis: € 398.100,00 Anzahlung: € 104.501,00
            </p>
            <a class="app-ObjectBlockEntry-ifNot-marketingTypeRentToBuy"
               href="/immobilien/kagraner-flur-eigentum/">Eigentum</a>
            <a class="app-ObjectBlockEntry-if-marketingTypeRentToBuy"
               href="/immobilien/kagraner-flur-mietkauf/">Mietkauf</a>
          </div>
        </div>
        """
        responses = [
            json.dumps(
                {"list": [{"id": "rent-1", "viewToken": "rent-token"}]}
            ).encode(),
            json.dumps(
                {"views": [{"id": "rent-1", "view": rent_card}]}
            ).encode(),
            json.dumps(
                {"list": [{"id": "buy-1", "viewToken": "buy-token"}]}
            ).encode(),
            json.dumps(
                {"views": [{"id": "buy-1", "view": rent_to_buy_card}]}
            ).encode(),
        ]
        filters = {
            "locations": ["Wien"],
            "min_rooms": 3,
            "max_monthly_cost": 1500,
        }

        with (
            patch("monitor._request", side_effect=responses) as request,
            patch("monitor.time.sleep"),
        ):
            offers = fetch_source(source, filters)

        self.assertEqual(len(offers), 2)
        rent_offer, rent_to_buy_offer = offers
        self.assertEqual(rent_offer.monthly_cost, 1988.26)
        self.assertEqual(
            rent_offer.url,
            "https://rent.example.test/immobilien/rennweg-miete/",
        )
        self.assertTrue(rent_offer.ignore_monthly_cost_filter)
        self.assertTrue(matches_filters(rent_offer, filters))
        self.assertIsNone(rent_to_buy_offer.monthly_cost)
        self.assertEqual(rent_to_buy_offer.purchase_price, 398100)
        self.assertEqual(
            rent_to_buy_offer.url,
            "https://buy.example.test/immobilien/kagraner-flur-mietkauf/",
        )
        self.assertEqual(rent_to_buy_offer.location, "1220 Wien")
        self.assertEqual(rent_to_buy_offer.rooms, 3)
        self.assertEqual(rent_to_buy_offer.area_m2, 64.82)
        self.assertTrue(rent_to_buy_offer.ignore_monthly_cost_filter)
        self.assertFalse(
            matches_filters(replace(rent_offer, rooms=2), filters)
        )

        self.assertEqual(request.call_count, 4)
        for request_index, marketing_type in ((0, "rent"), (2, "rentToBuy")):
            request_url = request.call_args_list[request_index].args[0]
            query = parse_qs(urlsplit(request_url).query)
            context = json.loads(query["context"][0])
            expected_host = (
                "rent.example.test"
                if marketing_type == "rent"
                else "buy.example.test"
            )
            self.assertEqual(urlsplit(request_url).netloc, expected_host)
            self.assertEqual(context["filter_marketingType"], marketing_type)
            self.assertEqual(context["filter_occupancy"], "residential")
            self.assertEqual(context["filter_roomCount_min"], 3)
            self.assertIsNone(context["filter_totalRent_max"])
            self.assertIsNone(context["filter_downPayment_max"])

    def test_wohnenat_only_fetches_project_details_on_count_changes(self) -> None:
        project = Offer(
            source="wohnen.at",
            title="Dückegasse 11 - DG - Wohnheim",
            url="https://www.wohnen.at/project",
            location="1220 Wien",
            area_m2=None,
            rooms=None,
            monthly_cost=None,
            purchase_price=None,
            offer_id="project-id",
            searchable_text="3 Wohnungen",
            project_units=2,
        )
        state: dict[str, str] = {}
        with (
            patch("monitor._fetch_wohnenat_units", return_value=[]) as fetch_detail,
            patch("monitor.time.sleep"),
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(
                _fetch_changed_wohnenat_units([project], state, False, False),
                [],
            )
            self.assertEqual(
                _fetch_changed_wohnenat_units([project], state, False, False),
                [],
            )
            fetch_detail.assert_not_called()

            changed_project = replace(project, project_units=3)
            _fetch_changed_wohnenat_units([changed_project], state, False, False)
            fetch_detail.assert_called_once_with(changed_project)
            self.assertIn(
                "__wohnenat_project__project-id:3",
                state,
            )
            self.assertNotIn(
                "__wohnenat_project__project-id:2",
                state,
            )

    def test_extracts_multiword_place_names(self) -> None:
        source = {"id": "wiensued", "name": "Wien-Süd"}
        page = """
        <article><a href="/object/st-poelten/">3100 St. Pölten</a>
          Status Sofort verfügbar Fläche in m² 72 Zimmer 3</article>
        """

        offers = parse_offers(source, "https://www.wiensued.at/list/", page)

        self.assertEqual(offers[0].location, "3100 St. Pölten")


class FilterAndNotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.offer = Offer(
            source="Heimbau",
            title="Wohnung <neu>",
            url="https://example.test/wohnung/1?a=1&b=2",
            location="1220 Wien",
            area_m2=54,
            rooms=2,
            monthly_cost=820.5,
            purchase_price=None,
            offer_id="abc",
            searchable_text="1220 Wien, sofort verfügbar",
        )

    def test_filters_reject_missing_values_and_support_combined_criteria(self) -> None:
        self.assertTrue(
            matches_filters(
                self.offer,
                {
                    "locations": ["1220"],
                    "max_monthly_cost": 900,
                    "min_area_m2": 50,
                    "min_rooms": 2,
                },
            )
        )
        self.assertFalse(matches_filters(self.offer, {"max_monthly_cost": 800}))
        self.assertFalse(
            matches_filters(
                self.offer,
                {"min_area_m2": 55, "max_monthly_cost": 1000},
            )
        )

    def test_monthly_cost_cap_keeps_unknown_and_rejects_over_budget(self) -> None:
        filters = {"max_monthly_cost": 1500}

        self.assertTrue(
            matches_filters(replace(self.offer, monthly_cost=None), filters)
        )
        self.assertTrue(
            matches_filters(replace(self.offer, monthly_cost=1500), filters)
        )
        self.assertFalse(
            matches_filters(replace(self.offer, monthly_cost=1500.01), filters)
        )

    def test_location_filter_uses_parsed_location_not_other_card_text(self) -> None:
        filters = {"locations": ["Wien"]}
        kapfenberg = replace(
            self.offer,
            location="8605 KAPFENBERG",
            searchable_text="8605 KAPFENBERG; additional text mentions Wien",
        )
        unknown_location = replace(
            self.offer,
            location=None,
            searchable_text="Wien",
        )
        wiener_neustadt = replace(
            self.offer,
            location="2700 Wiener Neustadt",
        )

        self.assertFalse(matches_filters(kapfenberg, filters))
        self.assertFalse(matches_filters(unknown_location, filters))
        self.assertFalse(matches_filters(wiener_neustadt, filters))
        self.assertTrue(matches_filters(self.offer, filters))

    def test_run_reports_and_lists_only_offers_matching_filters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {"locations": ["Wien"]},
                        "sources": [
                            {
                                "id": "heimbau",
                                "name": "Heimbau",
                                "url": "https://example.test",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            out_of_area = replace(
                self.offer,
                title="Kapfenberg listing",
                location="8605 Kapfenberg",
                searchable_text="8605 Kapfenberg",
                offer_id="kapfenberg",
            )
            output = StringIO()
            with (
                patch("monitor.fetch_source", return_value=[self.offer, out_of_area]),
                redirect_stdout(output),
            ):
                run(config, state, dry_run=True)

            result = output.getvalue()
            self.assertIn("Heimbau: 1 passende Angebote gefunden", result)
            self.assertIn("Wohnung &lt;neu&gt;", result)
            self.assertNotIn("Kapfenberg", result)

    def test_run_saves_completed_source_state_before_fetching_next_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state_path = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {"locations": ["Wien"]},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"},
                            {"id": "bwsg", "name": "BWSG", "url": "https://example.test"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {"__initialized__": datetime.now(timezone.utc).isoformat()}
                ),
                encoding="utf-8",
            )
            unmatched_offer = replace(
                self.offer,
                location="Graz",
                searchable_text="Graz",
                offer_id="unmatched",
            )
            with (
                patch.dict(
                    "os.environ",
                    {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"},
                ),
                patch("monitor.is_operating_time", return_value=True),
                patch(
                    "monitor.fetch_source",
                    side_effect=[[unmatched_offer], RuntimeError("source failed")],
                ),
                patch("monitor.time.sleep"),
            ):
                with self.assertRaisesRegex(RuntimeError, "source failed"):
                    run(config, state_path)

            saved_state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn(unmatched_offer.offer_id, saved_state)

    def test_timed_out_source_is_skipped_and_later_sources_continue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state_path = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"},
                            {"id": "bwsg", "name": "BWSG", "url": "https://example.test"},
                            {"id": "gesiba", "name": "GESIBA", "url": "https://example.test"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {"__initialized__": datetime.now(timezone.utc).isoformat()}
                ),
                encoding="utf-8",
            )

            def fetch_source_for_test(source, filters):
                if source["id"] == "bwsg":
                    raise SourceTimeoutError("The read operation timed out")
                if source["id"] == "gesiba":
                    return [self.offer]
                return []

            output = StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"},
                ),
                patch("monitor.is_operating_time", return_value=True),
                patch("monitor.fetch_source", side_effect=fetch_source_for_test),
                patch("monitor.send_telegram") as send_telegram,
                patch("monitor.time.sleep"),
                redirect_stdout(output),
            ):
                run(config, state_path)

            self.assertIn("BWSG: Zeitüberschreitung", output.getvalue())
            self.assertIn("GESIBA: 1 passende Angebote gefunden", output.getvalue())
            send_telegram.assert_called_once()

    def test_access_denied_source_is_skipped_and_later_sources_continue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state_path = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {
                                "id": "blocked",
                                "name": "Blockierte Quelle",
                                "url": "https://example.test",
                            },
                            {"id": "gesiba", "name": "GESIBA", "url": "https://example.test"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {"__initialized__": datetime.now(timezone.utc).isoformat()}
                ),
                encoding="utf-8",
            )

            def fetch_source_for_test(source, filters):
                if source["id"] == "blocked":
                    raise SourceAccessDeniedError("HTTP 403 beim Abruf der Quelle")
                return [self.offer]

            output = StringIO()
            with (
                patch.dict(
                    "os.environ",
                    {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"},
                ),
                patch("monitor.is_operating_time", return_value=True),
                patch("monitor.fetch_source", side_effect=fetch_source_for_test),
                patch("monitor.send_telegram") as send_telegram,
                patch("monitor.time.sleep"),
                redirect_stdout(output),
            ):
                run(config, state_path)

            self.assertIn("Blockierte Quelle: Zugriff verweigert", output.getvalue())
            self.assertIn("GESIBA: 1 passende Angebote gefunden", output.getvalue())
            send_telegram.assert_called_once()

    def test_chat_id_list_is_deduplicated_and_keeps_legacy_single_id(self) -> None:
        self.assertEqual(
            parse_telegram_chat_ids("123, 456\n123;789"),
            ("123", "456", "789"),
        )
        self.assertEqual(parse_telegram_chat_ids(None, "123"), ("123",))

    def test_telegram_http_error_includes_safe_api_description(self) -> None:
        error = HTTPError(
            "https://api.telegram.org/botsecret/sendMessage",
            400,
            "Bad Request",
            None,
            BytesIO(b'{"ok":false,"description":"Bad Request: chat not found"}'),
        )
        with patch("monitor.urlopen", side_effect=error):
            with self.assertRaisesRegex(
                RuntimeError,
                r"HTTP 400 bei Telegram API: Bad Request: chat not found",
            ):
                _request(
                    "https://api.telegram.org/botsecret/sendMessage",
                    b"{}",
                    error_context="Telegram API",
                )

    def test_provider_request_timeouts_raise_source_timeout_error(self) -> None:
        for error in (
            TimeoutError("The read operation timed out"),
            URLError(TimeoutError("The read operation timed out")),
        ):
            with patch("monitor.urlopen", side_effect=error):
                with self.assertRaisesRegex(
                    SourceTimeoutError,
                    "The read operation timed out",
                ):
                    _request("https://example.test")

        timeout_response = HTTPError(
            "https://example.test",
            504,
            "Gateway Timeout",
            None,
            BytesIO(b""),
        )
        with patch("monitor.urlopen", side_effect=timeout_response):
            with self.assertRaisesRegex(SourceTimeoutError, "HTTP 504"):
                _request("https://example.test")

    def test_provider_http_403_raises_source_access_denied_error(self) -> None:
        denied_response = HTTPError(
            "https://example.test",
            403,
            "Forbidden",
            None,
            BytesIO(b""),
        )
        with patch("monitor.urlopen", side_effect=denied_response):
            with self.assertRaisesRegex(
                SourceAccessDeniedError,
                "HTTP 403 beim Abruf von https://example.test",
            ):
                _request("https://example.test")

    def test_telegram_request_declares_json_content_type(self) -> None:
        captured = {}

        def fake_urlopen(request, timeout):
            captured["request"] = request
            return BytesIO(b'{"ok":true}')

        with patch("monitor.urlopen", side_effect=fake_urlopen):
            send_telegram("<b>Test</b>", "test-token", "123")

        request = captured["request"]
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(json.loads(request.data)["text"], "<b>Test</b>")

    def test_telegram_retries_connection_reset_and_succeeds(self) -> None:
        reset = URLError(ConnectionResetError(104, "Connection reset by peer"))
        with (
            patch(
                "monitor.urlopen",
                side_effect=[reset, BytesIO(b'{"ok":true}')],
            ) as request,
            patch("monitor.time.sleep") as sleep,
        ):
            send_telegram("<b>Test</b>", "test-token", "123")

        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_telegram_stops_after_three_connection_attempts(self) -> None:
        reset = URLError(ConnectionResetError(104, "Connection reset by peer"))
        with (
            patch("monitor.urlopen", side_effect=[reset, reset, reset]) as request,
            patch("monitor.time.sleep") as sleep,
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                r"Netzwerkfehler bei Telegram API: .*Connection reset by peer",
            ):
                send_telegram("<b>Test</b>", "test-token", "123")

        self.assertEqual(request.call_count, 3)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list],
            [1.0, 2.0],
        )

    def test_message_escapes_html_and_contains_deep_link(self) -> None:
        message = format_message(self.offer)

        self.assertNotIn("-------------TESTRUN----------", message)
        self.assertIn("Wohnung &lt;neu&gt;", message)
        self.assertIn("a=1&amp;b=2", message)
        self.assertIn("€ 820,50", message)
        self.assertIn('href="https://example.test/wohnung/1?a=1&amp;b=2"', message)

    def test_test_run_message_is_wrapped_with_marker(self) -> None:
        marker = "-------------TESTRUN----------"

        message = format_message(self.offer, test_run=True)

        self.assertTrue(message.startswith(f"{marker}\n"))
        self.assertTrue(message.endswith(f"\n{marker}"))

    def test_operating_window_uses_weekdays_and_vienna_local_time(self) -> None:
        utc = timezone.utc
        self.assertTrue(is_operating_time(datetime(2026, 12, 21, 5, 0, tzinfo=utc)))
        self.assertTrue(is_operating_time(datetime(2026, 12, 21, 19, 59, tzinfo=utc)))
        self.assertFalse(is_operating_time(datetime(2026, 12, 21, 20, 0, tzinfo=utc)))
        self.assertFalse(is_operating_time(datetime(2026, 12, 19, 11, 0, tzinfo=utc)))
        self.assertTrue(is_operating_time(datetime(2026, 6, 22, 4, 0, tzinfo=utc)))
        self.assertTrue(is_operating_time(datetime(2026, 6, 22, 5, 0, tzinfo=utc)))
        self.assertFalse(is_operating_time(datetime(2026, 6, 22, 19, 0, tzinfo=utc)))

    def test_initial_run_seeds_existing_offers_without_notifying(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.dict(
                    "os.environ",
                    {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"},
                ),
                patch("monitor.is_operating_time", return_value=True),
                patch("monitor.fetch_source", return_value=[self.offer]),
                patch("monitor.send_telegram") as send_telegram,
            ):
                run(config, state)

            send_telegram.assert_not_called()
            self.assertIn("__initialized__", json.loads(state.read_text(encoding="utf-8")))

    def test_force_runs_outside_operating_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.dict(
                    "os.environ",
                    {"TELEGRAM_BOT_TOKEN": "test-token", "TELEGRAM_CHAT_ID": "123"},
                ),
                patch("monitor.is_operating_time", return_value=False),
                patch("monitor.fetch_source", return_value=[]) as fetch_source,
            ):
                run(config, state, force=True)

            fetch_source.assert_called_once()

    def test_notifies_every_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state.write_text(
                json.dumps(
                    {"__initialized__": datetime.now(timezone.utc).isoformat()}
                ),
                encoding="utf-8",
            )
            with (
                patch.dict(
                    "os.environ",
                    {
                        "TELEGRAM_BOT_TOKEN": " \ntest-token \r\n",
                        "TELEGRAM_CHAT_IDS": "123,456",
                    },
                ),
                patch("monitor.is_operating_time", return_value=True),
                patch("monitor.fetch_source", return_value=[self.offer]),
                patch("monitor.send_telegram") as send_telegram,
            ):
                run(config, state)

            self.assertEqual(
                [call.args[2] for call in send_telegram.call_args_list],
                ["123", "456"],
            )
            self.assertTrue(
                all(call.args[1] == "test-token" for call in send_telegram.call_args_list)
            )

    def test_notify_existing_resends_known_offers_to_every_recipient(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            state_path = root / "state.json"
            config.write_text(
                json.dumps(
                    {
                        "filters": {},
                        "sources": [
                            {"id": "heimbau", "name": "Heimbau", "url": "https://example.test"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            old_timestamp = datetime.now(timezone.utc).isoformat()
            state_path.write_text(
                json.dumps(
                    {
                        "__initialized__": old_timestamp,
                        self.offer.offer_id: old_timestamp,
                    }
                ),
                encoding="utf-8",
            )
            with (
                patch.dict(
                    "os.environ",
                    {
                        "TELEGRAM_BOT_TOKEN": "test-token",
                        "TELEGRAM_CHAT_IDS": "123,456",
                    },
                ),
                patch("monitor.is_operating_time", return_value=False),
                patch("monitor.fetch_source", return_value=[self.offer]),
                patch("monitor.send_telegram") as send_telegram,
            ):
                run(config, state_path, force=True, notify_existing=True)

            self.assertEqual(
                [call.args[2] for call in send_telegram.call_args_list],
                ["123", "456"],
            )
            marker = "-------------TESTRUN----------"
            self.assertTrue(
                all(
                    call.args[0].startswith(f"{marker}\n")
                    and call.args[0].endswith(f"\n{marker}")
                    for call in send_telegram.call_args_list
                )
            )


if __name__ == "__main__":
    unittest.main()
