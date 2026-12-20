import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

from monitor import (
    Offer,
    _request,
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
        <ul id="og-grid"><li>
          <a href="/immobilienangebot/projektdetail/mhimmo/anzeigen/Wohnhaus/1100-wien-a.html"
             data-title="1100 Wien" data-title2="Gasse 1"
             data-description="Zwei-Zimmer-Projekt">
            <article>1 sofort verfügbar 1100 Wien Gasse 1</article>
          </a>
        </li></ul>
        """
        three_room_page = """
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

    def test_message_escapes_html_and_contains_deep_link(self) -> None:
        message = format_message(self.offer)

        self.assertIn("Wohnung &lt;neu&gt;", message)
        self.assertIn("a=1&amp;b=2", message)
        self.assertIn("€ 820,50", message)
        self.assertIn('href="https://example.test/wohnung/1?a=1&amp;b=2"', message)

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


if __name__ == "__main__":
    unittest.main()
