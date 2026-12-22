import json
import os
from pathlib import Path
import unittest

from monitor import fetch_source, matches_filters


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_SOZIALBAU_TEST") == "1",
    "Set RUN_LIVE_SOZIALBAU_TEST=1 to fetch the live Sozialbau page.",
)
class SozialbauLiveTests(unittest.TestCase):
    def test_fetches_and_reports_one_room_offers(self) -> None:
        config_path = Path(__file__).resolve().parents[1] / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        source = next(
            source for source in config["sources"] if source["id"] == "sozialbau"
        )
        filters = {**config["filters"], "min_rooms": 1, "max_rooms": 1}

        offers = fetch_source(source)
        one_room_offers = [
            offer
            for offer in offers
            if offer.rooms == 1
            and (offer.rooms_max is None or offer.rooms_max == 1)
            and matches_filters(offer, filters)
        ]

        print(f"SOZIALBAU: {len(offers)} Angebote insgesamt.")
        print(
            f"SOZIALBAU: {len(one_room_offers)} Einzimmerwohnungen "
            "entsprechen den anderen konfigurierten Filtern."
        )
        for offer in one_room_offers:
            print(
                f"- {offer.title}; {offer.area_m2} m2; "
                f"Monatsentgelt {offer.monthly_cost}; {offer.url}"
            )

        self.assertTrue(
            offers,
            "Die Seite wurde abgerufen, aber es wurden keine Angebote erkannt.",
        )


if __name__ == "__main__":
    unittest.main()
