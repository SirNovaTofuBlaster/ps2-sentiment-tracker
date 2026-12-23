"""Offline tests for ebay_prices.py and its workflow. Nothing here talks to eBay.

Run:  python -m unittest discover -s tests -v
A fake stands in for eBay's API, and a throwaway server on this machine checks
the real request code. Between them they check which games get priced and how
often, what the script asks eBay for, what it does with the answer, what it
writes, and above all that the key never leaks."""

import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ebay_prices  # noqa: E402

CLIENT_ID = "TestApp-PRD-0123456789ab-cdef0123"
CLIENT_SECRET = "PRD-topsecretcertid-4567-89ab"
BASIC = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
TOKEN = "v^1.1#i^1#fake-application-token-zzzz"
SECRETS = (CLIENT_ID, CLIENT_SECRET, BASIC, TOKEN)
KEY = {"EBAY_CLIENT_ID": CLIENT_ID, "EBAY_CLIENT_SECRET": CLIENT_SECRET}
WORKFLOW = ROOT / ".github" / "workflows" / "ebay.yml"
TESTS_WORKFLOW = ROOT / ".github" / "workflows" / "tests.yml"
SCRAPER_WORKFLOW = ROOT / ".github" / "workflows" / "scraper.yml"

US = ebay_prices.MARKETS["EBAY_US"]
GB = ebay_prices.MARKETS["EBAY_GB"]
DE = ebay_prices.MARKETS["EBAY_DE"]
FR = ebay_prices.MARKETS["EBAY_FR"]
IT = ebay_prices.MARKETS["EBAY_IT"]
ES = ebay_prices.MARKETS["EBAY_ES"]
# Most tests here were written for the first two sites and count lookups, searches and columns for
# exactly those. They run in that world; the sites added since are tested on their own (GermanyTests,
# ExtraSiteGroundworkTests), which put the site back for the length of the test.
EXTRA_SITES = {market_id: ebay_prices.MARKETS.pop(market_id) for market_id in list(ebay_prices.MARKETS)
               if ebay_prices.MARKETS[market_id].get("extra")}


def tearDownModule():
    ebay_prices.MARKETS.update(EXTRA_SITES)
NOON = datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc)
NORMAL_WAIT = ebay_prices.CHECK_EVERY_HOURS["normal"]   # 18 hours since 2026-10-30 (12 from 2026-10-18, 6 before)
AFTER = NORMAL_WAIT + 1                                 # a little more than that: a normal game is due again


def game(title, search=None, exclude=(), siblings=(), level="normal", pinned=False):
    name, queries = ebay_prices.search_terms(search or title)
    return {"title": title, "key": ebay_prices.key_of(title), "search": name, "queries": queries,
            "exclude": list(exclude), "siblings": list(siblings), "level": level, "pinned": pinned,
            "mentions": 0, "surging_until": None}


SH2 = game("Silent Hill 2")


class FakeHttp:
    """Answers the token request, then hands each search to `answer(params, headers)`."""

    def __init__(self, answer=None, token_answer=None):
        self.token_calls, self.searches, self.wanted_calls = [], [], []
        self.wanted = []      # the crowd service's list of game names held in collections
        self.sealed = []      # ...and the names of those held sealed
        self.answer = answer or (lambda params, headers: page())
        self.token_answer = token_answer or (200, {"access_token": TOKEN, "expires_in": 7200,
                                                   "token_type": "Application Access Token"})

    def send(self, url, headers, body=None):
        if url == ebay_prices.WANTED_URL:
            self.wanted_calls.append({"url": url, "headers": headers, "body": body})
            status, payload = 200, {"games": self.wanted, "sealed": self.sealed}
        elif url == ebay_prices.TOKEN_URL:
            self.token_calls.append({"headers": headers, "body": body})
            status, payload = self.token_answer
        else:
            parts = urlsplit(url)
            params = {key: values[0] for key, values in parse_qs(parts.query, strict_parsing=True).items()}
            self.searches.append({"url": url, "base": url.split("?")[0], "query": parts.query,
                                  "params": params, "headers": headers, "body": body})
            result = self.answer(params, headers)
            if isinstance(result, Exception):
                raise result
            status, payload = result
        return status, payload if isinstance(payload, str) else json.dumps(payload)


def listing(title, price, currency="USD", item_id="111", postage=None, **extra):
    item = {
        "title": title,
        "legacyItemId": str(item_id),
        "price": {"value": f"{price:.2f}", "currency": currency},
        "condition": "Good",
        "itemCreationDate": "2026-10-05T09:00:00.000Z",
    }
    if postage is not None:
        costs = postage if isinstance(postage, (list, tuple)) else [postage]
        item["shippingOptions"] = [{"shippingCostType": "FIXED",
                                    "shippingCost": {"value": f"{cost:.2f}", "currency": currency}}
                                   for cost in costs]
    item.update(extra)
    return item


def page(*items, total=None, **extra):
    return 200, {"total": len(items) if total is None else total, "itemSummaries": list(items), **extra}


def two_copies(params, headers, low=24.99, high=31.5):
    """A believable answer: two copies of whatever was asked for, in the site's own currency."""
    currency = "GBP" if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" else "USD"
    name = params["q"].replace(" ps2", "")
    return page(listing(f"{name} PS2", low, currency=currency, item_id=1, postage=3.49),
                listing(f"{name} PS2 boxed", high, currency=currency, item_id=2))


def mention(title, hours_ago, source, headline=None, where="title", now=NOON):
    when = now - timedelta(hours=hours_ago)
    return {"headline": headline or f"{title} news from {source}", "source": source,
            "matched_games": [title], "matched_game": title, "matched_in": where,
            "timestamp": when.strftime(ebay_prices.FEED_TIME_FORMAT)}


class Sandbox:
    """Throwaway copies of every file the script reads or writes, and a clock that can be moved."""

    LIBRARY = ["Silent Hill 2", "Silent Hill 2: Director's Cut", "Silent Hill 3", "Kuon", "Okami", "God Hand",
               "Kingdom Hearts", "Kingdom Hearts II", "Kingdom Hearts Re:Chain of Memories",
               "Getaway, The: Black Monday", "Shin Megami Tensei: Persona 4", "Grand Theft Auto: San Andreas",
               "Jak and Daxter: The Precursor Legacy", "Black", "Combat Ace"]

    def __init__(self, test, pinned=(), never=(), feed=(), archive=()):
        folder = tempfile.TemporaryDirectory()
        test.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.data = self.root / "data"
        (self.data / "archive").mkdir(parents=True)
        self.out = self.root / "out" / "ebay_prices.json"
        self.now = NOON
        self.write("ebay_watchlist.json", {"games": list(pinned), "never": list(never)})
        self.write("data/ps2_database.json", self.LIBRARY)
        self.feed(feed)
        if archive:
            self.write("data/archive/2026-09.json", [{"g": title, "d": "2026-09-01 10:00 UTC", "s": "x", "h": "y"}
                                                     for title in archive])
        for name, value in (("WATCHLIST_PATH", self.root / "ebay_watchlist.json"),
                            ("RARE_PATH", self.root / "rare_games.json"),
                            ("UNDERRATED_PATH", self.root / "underrated.json"),
                            ("COVERS_PATH", self.root / "covers.json"),
                            ("EDITIONS_PATH", self.root / "editions.json"),
                            ("CONSOLES_PATH", self.root / "rare_consoles.json"),
                            ("FEED_PATH", self.data / "sentiment_feed.json"),
                            ("ARCHIVE_DIR", self.data / "archive"),
                            ("LIBRARY_PATH", self.data / "ps2_database.json"),
                            ("PRICES_DIR", self.data / "prices"),
                            ("utc_now", lambda: self.now)):
            patcher = mock.patch.object(ebay_prices, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)
        # These runs test what is recorded, not how often: the cadence is checked by DueTests and the like against the real
        # hours, so a normal game here is still due after 6 hours (it was the real value until 2026-10-18).
        cadence = mock.patch.dict(ebay_prices.CHECK_EVERY_HOURS, {"normal": 6, "staple": 6})
        cadence.start()
        test.addCleanup(cadence.stop)
        sleeper = mock.patch.object(ebay_prices.time, "sleep", lambda seconds: None)
        sleeper.start()
        test.addCleanup(sleeper.stop)

    def write(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def feed(self, items):
        self.write("data/sentiment_feed.json", {"items": list(items)})

    def run(self, fake=None, env=KEY, argv=()):
        """main() against a fake eBay; returns (exit code, everything printed, the fake)."""
        fake = fake or FakeHttp(two_copies)
        printed = io.StringIO()
        with mock.patch.object(ebay_prices, "Http", lambda: fake), \
                mock.patch.dict(ebay_prices.os.environ, env, clear=True), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = ebay_prices.main(["--out", str(self.out), *argv])
        return code, printed.getvalue(), fake

    @property
    def latest(self):
        return json.loads((self.data / "prices" / "latest.json").read_text(encoding="utf-8"))

    def history(self, month="2026-10"):
        path = self.data / "prices" / f"{month}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []

    @property
    def snapshot(self):
        return json.loads(self.out.read_text(encoding="utf-8"))


class Quiet(unittest.TestCase):
    """No real waiting, and nothing printed to the test output."""

    def setUp(self):
        self.slept = []
        for target, name, replacement in ((ebay_prices.time, "sleep", self.slept.append),
                                          (ebay_prices, "say", lambda text: None)):
            patcher = mock.patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)


# ---------------------------------------------------------------------------- the key

class TokenTests(Quiet):
    def test_token_request_is_the_client_credentials_grant(self):
        fake = FakeHttp()
        self.assertEqual(ebay_prices.get_token(fake, CLIENT_ID, CLIENT_SECRET), (TOKEN, BASIC))
        (call,) = fake.token_calls
        self.assertEqual(call["headers"], {"Authorization": f"Basic {BASIC}",
                                           "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(parse_qs(call["body"].decode()), {
            "grant_type": ["client_credentials"], "scope": ["https://api.ebay.com/oauth/api_scope"]})
        self.assertEqual(ebay_prices.TOKEN_URL, "https://api.ebay.com/identity/v1/oauth2/token")

    def test_refused_key_explains_itself_without_showing_the_key(self):
        echo = f"client authentication failed for {CLIENT_ID} / {CLIENT_SECRET} / Basic {BASIC}"
        fake = FakeHttp(token_answer=(401, {"error": "invalid_client", "error_description": echo}))
        with self.assertRaises(ebay_prices.EbayError) as caught:
            ebay_prices.get_token(fake, CLIENT_ID, CLIENT_SECRET)
        message = str(caught.exception)
        self.assertIn("HTTP 401: client authentication failed for *** / *** / Basic ***", message)
        self.assertIn("disabled", message)
        for secret in SECRETS:
            self.assertNotIn(secret, message)

    def test_an_answer_that_is_not_json_is_a_refusal_not_a_crash(self):
        for answer in ((503, "<html>down</html>"), (200, "[]"), (200, {"access_token": ""})):
            with self.assertRaises(ebay_prices.EbayError):
                ebay_prices.get_token(FakeHttp(token_answer=answer), CLIENT_ID, CLIENT_SECRET)

    def test_a_network_failure_names_the_kind_of_failure_only(self):
        fake = FakeHttp()
        fake.send = mock.Mock(side_effect=ebay_prices.NetworkProblem("TimeoutError"))
        with self.assertRaises(ebay_prices.EbayError) as caught:
            ebay_prices.get_token(fake, CLIENT_ID, CLIENT_SECRET)
        self.assertEqual(str(caught.exception), "Could not reach eBay to sign in (TimeoutError).")
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)


# ---------------------------------------------------------------------- asking eBay

class RequestTests(Quiet):
    def test_each_site_is_asked_for_used_buy_it_now_ps2_copies_in_its_own_country(self):
        for market_id, country, location in (("EBAY_US", "US", "country%3DUS%2Czip%3D10001"),
                                             ("EBAY_GB", "GB", "country%3DGB")):
            fake = FakeHttp(lambda params, headers: page(listing("Silent Hill 2 PS2", 30)))
            ebay_prices.search(fake, TOKEN, market_id, "silent hill 2", {"searches": 0})
            (call,) = fake.searches
            self.assertEqual(call["base"], "https://api.ebay.com/buy/browse/v1/item_summary/search")
            self.assertIsNone(call["body"])
            self.assertEqual(call["headers"], {
                "Authorization": f"Bearer {TOKEN}",
                "X-EBAY-C-MARKETPLACE-ID": market_id,
                "X-EBAY-C-ENDUSERCTX": f"contextualLocation={location}"})
            self.assertEqual(call["params"], {
                "q": "silent hill 2",
                "category_ids": "139973",
                "filter": "conditionIds:{2750|3000|4000|5000},buyingOptions:{FIXED_PRICE},"
                          f"itemLocationCountry:{country}",
                "aspect_filter": "categoryId:139973,Platform:{Sony PlayStation 2}",
                "sort": "price",
                "limit": "200"})

    def test_the_address_is_encoded_the_way_ebays_examples_are(self):
        query = urlsplit(ebay_prices.search_url("EBAY_GB", "silent hill 2")).query
        self.assertIn("q=silent%20hill%202&", query)
        self.assertIn("Platform%3A%7BSony%20PlayStation%202%7D", query)
        self.assertIn("conditionIds%3A%7B2750%7C3000%7C4000%7C5000%7D%2CbuyingOptions", query)
        for raw in ("+", "{", "}", "|", " "):
            self.assertNotIn(raw, query)

    def test_the_keyword_search_drops_the_item_specific_and_adds_ps2(self):
        params = parse_qs(urlsplit(ebay_prices.search_url("EBAY_US", "kuon", by_aspect=False)).query)
        self.assertEqual(params["q"], ["kuon ps2"])
        self.assertNotIn("aspect_filter", params)

    def test_a_failed_search_is_tried_three_times_and_every_try_is_counted(self):
        for failure in ((503, {}), ebay_prices.NetworkProblem("TimeoutError")):
            answers = iter([failure, failure, page(listing("Silent Hill 2", 30))])
            fake = FakeHttp(lambda params, headers: next(answers))
            counter = {"searches": 0}
            self.slept.clear()
            status, payload = ebay_prices.search(fake, TOKEN, "EBAY_US", "silent hill 2", counter)
            self.assertEqual((status, counter["searches"], len(fake.searches)), (200, 3, 3))
            self.assertEqual(self.slept, [2, 8])

    def test_a_bad_request_is_not_retried(self):
        fake = FakeHttp(lambda params, headers: (400, {"errors": [{"message": "Invalid filter"}]}))
        counter = {"searches": 0}
        status, payload = ebay_prices.search(fake, TOKEN, "EBAY_US", "x", counter)
        self.assertEqual((status, counter["searches"]), (400, 1))
        self.assertEqual(ebay_prices.error_text(status, payload), "HTTP 400: Invalid filter")

    def test_a_429_that_will_not_clear_is_its_own_signal_with_ebays_words(self):
        fake = FakeHttp(lambda params, headers: (429, {"errors": [{"message": "Too many requests"}]}))
        counter = {"searches": 0}
        with self.assertRaises(ebay_prices.LimitReached) as caught:
            ebay_prices.search(fake, TOKEN, "EBAY_US", "x", counter)
        self.assertEqual(str(caught.exception), "HTTP 429: Too many requests")
        self.assertEqual(counter["searches"], 3)

    def test_a_dropped_connection_becomes_an_error_row_naming_only_the_kind(self):
        fake = FakeHttp(lambda params, headers: ebay_prices.NetworkProblem("ConnectionResetError"))
        result = ebay_prices.check_market(fake, TOKEN, SH2, "EBAY_US", {"searches": 0})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "no answer: network problem (ConnectionResetError)")
        self.assertIs(result["answered"], False)
        self.assertEqual(len(fake.searches), 3, "no keyword search after a failure")


# ------------------------------------------------------------------ words and names

class WordsTests(unittest.TestCase):
    def test_accents_fold_apostrophes_vanish_and_symbols_separate(self):
        self.assertEqual(ebay_prices.words("Ōkami™ (PS2)"), ["okami", "ps2"])
        self.assertEqual(ebay_prices.words("Okami⭐️Complete"), ["okami", "complete"])
        self.assertEqual(ebay_prices.words("Pokémon: Déjà Vu!"), ["pokemon", "deja", "vu"])
        self.assertEqual(ebay_prices.words("Director's Cut / Collector’s"), ["directors", "cut", "collectors"])
        self.assertEqual(ebay_prices.words(None), [])

    def test_two_spellings_of_one_name_compare_equal(self):
        same = [("Kingdom Hearts II", "kingdom hearts 2"), ("Jak & Daxter", "Jak and Daxter"),
                ("Final Fantasy XII", "final fantasy 12"), ("Ratchet and Clank", "ratchet clank")]
        for one, other in same:
            self.assertEqual(ebay_prices.name_words(one), ebay_prices.name_words(other), one)
        self.assertEqual(ebay_prices.name_words("Ubisoft XIII"), ebay_prices.name_words("ubisoft 13"))
        self.assertEqual(ebay_prices.name_words("Mega Man X"), ["mega", "man", "x"], "a lone X or V is a letter")

    def test_one_key_for_a_game_however_the_library_files_it(self):
        self.assertEqual(ebay_prices.key_of("Getaway, The: Black Monday"), ebay_prices.key_of("The Getaway: Black Monday"))
        self.assertEqual(ebay_prices.key_of("ICO"), ebay_prices.key_of("Ico"))
        self.assertEqual(ebay_prices.readable("Godfather, The: Collector's Edition"), "The Godfather: Collector's Edition")
        self.assertEqual(ebay_prices.readable("Okami"), "Okami")

    def test_search_words_come_from_the_title(self):
        cases = {
            "Silent Hill 2": ("silent hill 2", ["silent hill 2"]),
            "Kingdom Hearts II": ("kingdom hearts 2", ["kingdom hearts ii", "kingdom hearts 2"]),
            "Jak and Daxter: The Precursor Legacy": ("jak daxter the precursor legacy", ["jak daxter the precursor legacy"]),
            "Godfather, The: Collector's Edition": ("godfather collectors edition", ["godfather collectors edition"]),
            "Simpsons, The: Hit & Run": ("simpsons hit run", ["simpsons hit run"]),
            "Grand Theft Auto III": ("grand theft auto 3", ["grand theft auto iii", "grand theft auto 3"]),
            "The Thing": ("thing", ["thing"]),
            "A-Train 6": ("a train 6", ["a train 6"]),
            "XIII": ("13", ["xiii"]),
        }
        for title, expected in cases.items():
            self.assertEqual(ebay_prices.search_terms(title), expected, title)


class TitleTests(unittest.TestCase):
    def reason(self, title, wanted, market=US, keyword=False):
        item = listing(title, 10, currency=market["currency"])
        return ebay_prices.reject_reason(item, wanted, market, keyword)

    def test_a_the_in_the_listing_or_the_library_does_not_make_another_game(self):
        pop = game("Prince of Persia: Sands of Time")
        for title in ("Prince of Persia: The Sands of Time (PS2) PEGI 12+", "Prince of Persia Sands of Time PS2",
                      "Ubisoft Prince of Persia: The Sands of Time PS2 NTSC CIB"):
            self.assertIsNone(self.reason(title, pop), title)
        zoe = game("Zone of the Enders")
        for title in ("Zone of Enders PS2 game", "Zone of the Enders PS2 game"):
            self.assertIsNone(self.reason(title, zoe), title)
        spyro = game("Spyro: The Eternal Night")
        self.assertIsNone(self.reason("Spyro Eternal Night PS2 Complete", spyro))

    def test_the_tolerance_does_not_let_sequels_siblings_or_other_games_in(self):
        pop = game("Prince of Persia: Sands of Time", siblings=["prince of persia sands of time warrior within"])
        self.assertEqual(self.reason("Prince of Persia: Warrior Within PS2", pop), "other_game")
        self.assertEqual(self.reason("Prince of Persia: The Two Thrones PS2", pop), "other_game")
        top_gun = game("Top Gun", siblings=["top gun combat zones"])
        self.assertEqual(self.reason("Top Gun: Combat Zones PS2 PAL", top_gun), "other_game")
        hit_run = game("The Simpsons Game")
        self.assertEqual(self.reason("The Simpsons Hit & Run PS2 Game", hit_run), "other_game")
        tag = game("Silent Hill 2")
        self.assertEqual(self.reason("Silent Hill 3 (Sony PlayStation 2, 2003)", tag), "other_game")

    def test_the_2_in_playstation_2_is_not_the_2_in_silent_hill_2(self):
        for title in ("Silent Hill 3 (Sony PlayStation 2, 2003)",
                      "Silent Hill 4: The Room (Sony PlayStation 2, 2004)",
                      "Silent Hill Origins PlayStation 2 PS2",
                      "Silent Hill Shattered Memories - Play Station 2",
                      "Silent Hill PS 2"):
            self.assertEqual(self.reason(title, SH2), "other_game", title)
        self.assertEqual(self.reason("Silent Hill 2 (Sony PlayStation 2) 3 disc", game("Silent Hill 3")),
                         "other_game")

    def test_real_copies_are_counted_however_the_seller_words_them(self):
        for title in ("Silent Hill 2 (Sony PlayStation 2, 2001)",
                      "Silent Hill 2: Director's Cut PS2 Complete",
                      "Silent Hill 2 Greatest Hits PS2 2 Disc Set",
                      "PS2 - Silent Hill 2 - 9/10 condition",
                      "Silent Hill 2 18+ with manual playstation2"):
            self.assertIsNone(self.reason(title, SH2), title)
        self.assertIsNone(self.reason("Shin Megami Tensei: Persona 4 (PS2)", game("SMT P4", "Persona 4")))
        self.assertIsNone(self.reason("Ōkami (Sony PlayStation 2, 2006)", game("Okami")))

    def test_sets_and_sequels_are_not_the_game(self):
        for title in ("Silent Hill 2 3 4 PS2", "Silent Hill 2 & 3 PS2", "Silent Hill 2 and 3 PS2"):
            self.assertEqual(self.reason(title, SH2), "other_game", title)
        hearts = game("Kingdom Hearts")
        for title in ("Kingdom Hearts II PS2", "Kingdom Hearts 2 PS2"):
            self.assertEqual(self.reason(title, hearts), "other_game", title)
        for title in ("Kingdom Hearts PS2 black label", "Kingdom Hearts (Sony PlayStation 2) 3 day post",
                      "Kingdom Hearts PS 2 2 disc"):
            self.assertIsNone(self.reason(title, hearts), title)
        self.assertEqual(self.reason("Persona 3 FES PS2", game("SMT P4", "Persona 4")), "other_game")

    def test_a_numbered_game_is_found_under_either_way_of_writing_its_number(self):
        hearts2 = game("Kingdom Hearts II")
        for title in ("Kingdom Hearts II (Sony PlayStation 2, 2006)", "Kingdom Hearts 2 PS2 complete",
                      "Kingdom Hearts II: Final Mix+ PS2"):
            self.assertIsNone(self.reason(title, hearts2), title)
        for title in ("Kingdom Hearts PS2", "Kingdom Hearts 1 & 2 PS2", "Kingdom Hearts III"):
            self.assertEqual(self.reason(title, hearts2), "other_game", title)
        jak = game("Jak and Daxter: The Precursor Legacy")
        self.assertIsNone(self.reason("Jak & Daxter: The Precursor Legacy PS2", jak))
        self.assertIsNone(self.reason("Jak and Daxter The Precursor Legacy (PS2)", jak))

    @staticmethod
    def different(title, library):
        """The names that must not be counted as `title`, given a library of raw titles."""
        catalogue = []
        for other in library:
            owners = {" ".join(ebay_prices.words(owner + "s")) for owner in re.findall(r"([A-Za-z]+)'s\b", other)}
            catalogue.append({"name": ebay_prices.search_terms(other)[0], "title": ebay_prices.readable(other),
                              "possessive": owners})
        return ebay_prices.other_games(title, ebay_prices.search_terms(title)[0], catalogue)

    def test_another_game_whose_name_contains_this_one_is_left_out(self):
        library = ["Kingdom Hearts", "Kingdom Hearts II", "Kingdom Hearts Re:Chain of Memories",
                   "Spider-Man", "Ultimate Spider-Man", "Spider-Man: Friend or Foe", "Spider-Man: The Movie",
                   "Bully", "Ant Bully, The", "Yakuza", "Wreckless: The Yakuza Missions"]
        self.assertEqual(self.different("Kingdom Hearts", library),
                         ["kingdom hearts 2", "kingdom hearts re chain of memories"])
        self.assertEqual(self.different("Spider-Man", library),
                         ["spider man friend or foe", "spider man the movie", "ultimate spider man"])
        self.assertEqual(self.different("Bully", library), ["ant bully"])
        self.assertEqual(self.different("Yakuza", library), ["wreckless the yakuza missions"])
        hearts = game("Kingdom Hearts", siblings=self.different("Kingdom Hearts", library))
        self.assertEqual(self.reason("Kingdom Hearts Re:Chain of Memories PS2", hearts), "other_game")
        self.assertIsNone(self.reason("Kingdom Hearts PS2 Greatest Hits", hearts))
        spider = game("Spider-Man", siblings=self.different("Spider-Man", library))
        self.assertEqual(self.reason("Ultimate Spider-Man PS2", spider), "other_game")
        self.assertIsNone(self.reason("Spider-Man (Sony PlayStation 2, 2002)", spider))

    def test_the_same_game_under_a_longer_name_is_not_another_game(self):
        library = ["Silent Hill 2", "Silent Hill 2: Director's Cut", "Splinter Cell", "Tom Clancy's Splinter Cell",
                   "Tom Clancy's Splinter Cell: Chaos Theory", "Tarzan Untamed", "Disney's Tarzan Untamed",
                   "Jak X", "Jak X: Combat Racing", "Dynasty Warriors 3", "Dynasty Warriors 3: Xtreme Legends",
                   "Metal Gear Solid 2", "Metal Gear Solid 2: Sons of Liberty", "Metal Gear Solid 2: Substance",
                   "Midnight Club", "Midnight Club: Street Racing", "Midnight Club II", "Midnight Club 3: DUB Edition"]
        self.assertEqual(self.different("Silent Hill 2", library), [], "an edition")
        self.assertEqual(self.different("Splinter Cell", library), ["tom clancys splinter cell chaos theory"],
                         "an owner's name in front is the same game; a subtitle after it is not")
        self.assertEqual(self.different("Tarzan Untamed", library), [], "a brand in front")
        self.assertEqual(self.different("Jak X", library), [], "the library's one full name for it")
        self.assertEqual(self.different("Dynasty Warriors 3", library), ["dynasty warriors 3 xtreme legends"],
                         "an expansion is not the game's full name")
        self.assertEqual(self.different("Metal Gear Solid 2", library), ["metal gear solid 2 substance"])
        self.assertEqual(self.different("Midnight Club", library),
                         ["midnight club 2", "midnight club 3 dub edition"])
        jak = game("Jak X", siblings=self.different("Jak X", library))
        self.assertIsNone(self.reason("Jak X: Combat Racing (Sony PlayStation 2, 2005)", jak))

    def test_whole_words_decide_what_is_not_a_copy(self):
        okami = game("Okami")
        for title in ("Okami PS2 demo", "Capcom Okami - Sony PlayStation 2 Case & Manual Only", "Okami PS2 job lot",
                      "Okami PS2 Manual Booklet", "Okami PS2 NO GAME", "Okami PS2 repro cover",
                      "Okami Sony PlayStation 2 (Cover Art Only)", "Okami PS2 Box And Manual ONLY!! PAL"):
            self.assertEqual(self.reason(title, okami), "not_a_copy", title)
        for title in ("Okami PS2 Demolition seller", "Okami PS2 reproduced nowhere", "Okami PS2 pilot"):
            self.assertIsNone(self.reason(title, okami), title)

    def test_a_games_own_exclude_words_apply(self):
        ico = game("Ico", exclude=["colossus"])
        self.assertIsNone(self.reason("ICO - Sony Playstation 2 PS2", ico))
        self.assertEqual(self.reason("Ico & Shadow of the Colossus PS2", ico), "not_a_copy")

    def test_a_copy_made_for_another_region_is_left_out(self):
        kuon = game("Kuon")
        self.assertEqual(self.reason("Kuon PS2 Japan Import NTSC-J", kuon), "import")
        self.assertEqual(self.reason("Kuon PS2 PAL complete", kuon, US), "import")
        self.assertIsNone(self.reason("Kuon PS2 PAL complete", kuon, GB))
        self.assertEqual(self.reason("Kuon PS2 NTSC USA", kuon, GB), "import")
        self.assertIsNone(self.reason("Kuon PS2 NTSC-U", kuon, US))

    def test_titles_seen_on_real_runs_are_sorted_correctly(self):
        rose, persona, okami, ico = game("Rule of Rose"), game("SMT P4", "Persona 4"), game("Okami"), game("Ico")
        sh3, god_hand, colossus = game("Silent Hill 3"), game("God Hand"), game("Shadow of the Colossus")
        left_out = [
            ("Silent Hill 2 Pyramid Head Hat", SH2, US, "not_a_copy"),
            ("Silent Hill 2 Restless Dreams Original Xbox CIB? Horror Konami Tested", SH2, US, "other_platform"),
            ("SILENT HILL 2 Saigo no Uta Konami Dendo SLPM-65631 PS2 Playstation 2 JP", SH2, US, "import"),
            ("Action Replay Ultimate Cheats For Silent Hill 2 - PS2", SH2, GB, "not_a_copy"),
            ("Action Replay Ultimate Codes for Silent Hill 3 (PlayStation 2 PS2) CIB Complete", sh3, US, "not_a_copy"),
            ("Famitsu 2003 XENOSAGA, Fatal Frame 2, Silent Hill 3 Promo DVD", sh3, GB, "not_a_copy"),
            ("PS2 Silent Hill 2 Special Edition Card Board Case & Silent hill 3 Manual Boxed", sh3, GB, "other_game"),
            ("Silent Hill PS2 PROMO Collection Silent Hill 2, Silent Hill 3, Silent Hill 4 PS2", sh3, GB, "other_game"),
            ("Rule of Rose Original Soundtrack OST CD - Atlus - Sony PlayStation 2 PS2 Promo", rose, US, "not_a_copy"),
            ("Rule of Rose Soundtrack PS2", rose, US, "not_a_copy"),
            ("Rule of Rose \U0001F339 Original Music Soundtrack Promo CD ATLUS PlayStation 2", rose, US, "not_a_copy"),
            ("Underground Jampack Summer 2001 Sony PlayStation 2 PS2 Red Faction ATV Kain ICO", ico, US, "not_a_copy"),
            ("Persona 4 (Sony PlayStation 2 PS2, 2008) JP Version US Seller", persona, US, "import"),
            ("Atlus Persona 4 Persona Series Sony PlayStation 2,Clean,jap,cib banger game !!", persona, US, "import"),
            ("Okami (JP PlayStation 2, 2006) CIB", okami, US, "import"),
            ("Okami PS2 SLES-54439 complete", okami, US, "import"),
            ("Okami PS2 SLUS-21115 complete", okami, GB, "import"),
        ]
        for title, wanted, market, reason in left_out:
            self.assertEqual(self.reason(title, wanted, market), reason, title)
        counted = [
            # Left out by the first version of the rules, though each is a real copy.
            ("Silent Hill 2 Complete With Original Case, Manual With Registration Card & Disc", SH2, US),
            ("PS2 Silent Hill 2 Video Game With Case And Manual + ORIGINAL PURCHASE RECEIPT", SH2, US),
            ("Silent Hill 2 (PlayStation 2, 2001) PS2 w/ Manual and Case", SH2, US),
            ("Silent Hill 3 + soundtrack Sony Playstation 2 PS2 CIB", sh3, US),
            ("Silent Hill 3 & Soundtrack PS2 complete", sh3, US),
            ("Silent Hill 3 + Original Soundtrack PS2", sh3, US),
            ("Capcom God Hand Sony PlayStation 2 PS2 w/ Case + Manual M NTSC-U/C 2006", god_hand, US),
            ("God Hand - PlayStation 2 PS2 PAL PEGI 16+ with Case & Manual VG++", god_hand, GB),
            ("ICO /PlayStation 2, 2001/CIB w/Case And Manual Sony", ico, US),
            ("Sony Shadow of the Colossus Greatest Hits PS2 Game Disc Case Manual T NTSC", colossus, US),
            ("Persona 4 PlayStation 2 Complete with Case, Manual, and Bonus Disc", persona, US),
            ("Persona 4 [PS2] - Complete PAL version + OST, pristine condition", persona, GB),
            ("Okami⭐️Complete CIB Original⭐️Sony PlayStation 2 PS2 Authentic Black Label", okami, US),
            ("Ōkami™ (PlayStation 2) [S-Grade, Complete & Tested] EU Version", okami, GB),
            ("Silent Hill 2 Special 2-Disc Set PlayStation 2 In Very Good Condition PAL UK", SH2, GB),
            ("Silent Hill 2 Special Edition 2 Disc Set PAL Survival Horror PS2 (15)", SH2, GB),
            ("Konami Silent Hill 3 PS2 Disc w/ Soundtrack Survival Horror M NTSC-U/C 2003", sh3, US),
            ("Silent Hill 3 For Ps2, Soundtrack Missing", sh3, US),
            ("Silent Hill 3 PS2 (Unofficial case with soundtrack)", sh3, US),
            ("Silent Hill 3 Playstation 2 Game & Manual VG+!! Tested! HTF!! NO SOUNDTRACK", sh3, US),
            ("Persona 4 PS2 - Manual Included without Original Soundtrack", persona, GB),
            ("Shin Megami Tensei Persona 4 PS2, Manual and Soundtrack CD", persona, GB),
            ("Rule of Rose PS2 PAL French Cover and Manual Disc in English", rose, GB),
            ("Sony Computer Entertainment Europe Ico PS2 PAL PEGI 7 (2001) 1 Player Puzzle", ico, GB),
        ]
        for title, wanted, market in counted:
            self.assertIsNone(self.reason(title, wanted, market), title)

    def test_copies_that_say_they_lack_the_case_or_manual_are_left_out_as_incomplete(self):
        rose, okami, ico = game("Rule of Rose"), game("Okami"), game("Ico", exclude=["colossus"])
        incomplete = [
            ("Silent Hill 2 PlayStation 2 PS2 Greatest Hits Disc Only", SH2, US),
            ("Rule of Rose (Sony PlayStation 2, 2006) PS2 Game Disc & Case! No Manual TESTED!", rose, US),
            ("ICO - PS2 PLAYSTATION GAME 2006 - FULL GAME PROMO-TESTED-DISC ONLY", ico, GB),
            ("Okami PS2 PAL Disc Only SLES-54439#", okami, GB),
            ("Okami, Capcom, PlayStation 2 (PS2), 2006, T, NTSC-U/C, Disc Only", okami, US),
        ]
        for title, wanted, market in incomplete:
            self.assertEqual(self.reason(title, wanted, market), "incomplete", title)

    def test_a_keyword_search_only_counts_titles_that_say_ps2(self):
        rose = game("Rule of Rose")
        self.assertEqual(self.reason("Rule of Rose", rose, keyword=True), "other_game")
        self.assertIsNone(self.reason("Rule of Rose", rose, keyword=False))
        self.assertIsNone(self.reason("Rule of Rose PlayStation 2", rose, keyword=True))


class SummaryTests(Quiet):
    def summary(self, *items, wanted=SH2, market=US, keyword=False, total=None, **extra):
        return ebay_prices.summarise(page(*items, total=total, **extra)[1], wanted, market, keyword)

    def test_median_and_lowest_come_from_the_copies_that_count(self):
        result = self.summary(
            listing("Silent Hill 2 PS2 complete", 40, item_id=1),
            listing("Silent Hill 2 Greatest Hits PlayStation 2", 20, item_id=2),
            listing("Silent Hill 2 Director's Cut", 300, item_id=3),
            listing("Silent Hill 2 CASE ONLY no game", 5, item_id=4),
            listing("Silent Hill 3 (Sony PlayStation 2, 2003)", 60, item_id=5),
            listing("Silent Hill 2 PS2 bundle with guide", 90, item_id=6),
            listing("Silent Hill 2 PS2 Japanese version", 8, item_id=7),
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual((result["on_ebay"], result["fetched"], result["counted"]), (7, 7, 3))
        self.assertEqual(result["skipped"], {"import": 1, "not_a_copy": 2, "other_game": 1})
        self.assertEqual(result["skipped_examples"], {
            "import": ["Silent Hill 2 PS2 Japanese version"],
            "not_a_copy": ["Silent Hill 2 CASE ONLY no game", "Silent Hill 2 PS2 bundle with guide"],
            "other_game": ["Silent Hill 3 (Sony PlayStation 2, 2003)"]})
        self.assertEqual((result["lowest"], result["median"]), (20.0, 40.0))
        self.assertEqual((result["currency"], result["platform_filter"]), ("USD", "item_specific"))
        self.assertFalse(result["truncated"])

    def test_one_silly_price_does_not_move_the_median(self):
        prices = [18, 20, 22, 24, 26]
        calm = self.summary(*[listing("Silent Hill 2", p, item_id=i) for i, p in enumerate(prices)])
        wild = self.summary(*[listing("Silent Hill 2", p, item_id=i) for i, p in enumerate(prices[:-1] + [900])])
        self.assertEqual(calm["median"], wild["median"])

    def test_the_median_is_worked_out_in_exact_pennies(self):
        result = self.summary(listing("Silent Hill 2", 24.99, item_id=1), listing("Silent Hill 2", 31.5, item_id=2))
        self.assertEqual(result["median"], 28.25)

    def test_only_a_few_left_out_titles_are_saved_per_reason(self):
        result = self.summary(*[listing(f"Silent Hill 2 PS2 case only {n}", 5, item_id=n) for n in range(9)],
                              listing("x" * 300 + " Silent Hill 3 PS2", 5, item_id=99))
        self.assertEqual(result["skipped"], {"not_a_copy": 9, "other_game": 1})
        self.assertEqual(len(result["skipped_examples"]["not_a_copy"]), 5)
        self.assertEqual(len(result["skipped_examples"]["other_game"][0]), 120)

    def test_more_listings_than_one_search_returns_is_flagged(self):
        result = self.summary(listing("Silent Hill 2", 20, item_id=1), listing("Silent Hill 2", 30, item_id=2),
                              total=1234)
        self.assertEqual((result["on_ebay"], result["fetched"]), (1234, 2))
        self.assertTrue(result["truncated"])
        line = ebay_prices.describe(SH2, US, result)
        self.assertEqual(line, "  Silent Hill 2 [US]: 2 of 2 listings counted (first 2 of 1234 on eBay)")

    def test_the_ten_cheapest_are_kept_cheapest_first_with_plain_links(self):
        items = [listing("Silent Hill 2 PS2", 50 - n, item_id=1000 + n) for n in range(14)]
        result = self.summary(*items)
        kept = result["listings"]
        self.assertEqual(len(kept), 10)
        self.assertEqual([row["price"] for row in kept], [37.0 + n for n in range(10)])
        self.assertEqual(kept[0], {
            "title": "Silent Hill 2 PS2", "price": 37.0, "postage": None, "condition": "Good",
            "listed": "2026-10-05T09:00:00.000Z", "url": "https://www.ebay.com/itm/1013"})
        self.assertEqual(result["counted"], 14)

    def test_uk_copies_link_to_the_uk_site_and_dollars_are_not_counted_as_pounds(self):
        result = self.summary(
            listing("Silent Hill 2 PS2 PAL", 25, currency="GBP", item_id=7),
            listing("Silent Hill 2 PS2", 30, currency="USD", item_id=8),
            market=GB)
        self.assertEqual((result["counted"], result["skipped"]), (1, {"no_price": 1}))
        self.assertEqual(result["listings"][0]["url"], "https://www.ebay.co.uk/itm/7")
        self.assertEqual(result["currency"], "GBP")

    def test_a_listing_without_a_real_price_is_not_counted(self):
        free = listing("Silent Hill 2 PS2", 0, item_id=1)
        blank = listing("Silent Hill 2 PS2", 5, item_id=2)
        blank["price"] = {"value": "n/a", "currency": "USD"}
        missing = listing("Silent Hill 2 PS2", 5, item_id=3)
        del missing["price"]
        result = self.summary(free, blank, missing, listing("Silent Hill 2 PS2", 22, item_id=4))
        self.assertEqual((result["counted"], result["skipped"], result["lowest"]), (1, {"no_price": 3}, 22.0))

    def test_a_link_that_is_not_on_ebay_is_never_saved(self):
        odd = listing("Silent Hill 2 PS2", 25, item_id="", itemWebUrl="https://evil.example/itm/1")
        lookalike = listing("Silent Hill 2 PS2", 25, item_id="", itemWebUrl="https://www.ebay.com.evil.example/itm/1")
        fine = listing("Silent Hill 2 PS2", 26, item_id="",
                       itemWebUrl="https://www.ebay.com/itm/silent-hill-2/99?hash=abc")
        result = self.summary(odd, lookalike, fine)
        self.assertEqual(result["skipped"], {"no_link": 2})
        self.assertEqual([row["url"] for row in result["listings"]],
                         ["https://www.ebay.com/itm/silent-hill-2/99?hash=abc"])

    def test_postage_is_the_cheapest_option_and_is_reported_apart_from_the_price(self):
        result = self.summary(
            listing("Silent Hill 2", 20, item_id=1, postage=[6, 4, 9]),
            listing("Silent Hill 2", 30, item_id=2, postage=0),
            listing("Silent Hill 2", 40, item_id=3))
        self.assertEqual([row["postage"] for row in result["listings"]], [4.0, 0.0, None])
        self.assertEqual((result["postage_known"], result["median_postage"]), (2, 2.0))
        self.assertEqual(result["median"], 30.0, "the median is the item price, postage not added")
        self.assertIsNone(self.summary(listing("Silent Hill 2", 20))["median_postage"])

    def test_incomplete_copies_are_left_out_and_named_in_the_skipped_counts(self):
        result = self.summary(
            listing("Silent Hill 2 PS2 disc only", 12, item_id=1),
            listing("Silent Hill 2 PS2 no manual", 18, item_id=2),
            listing("Silent Hill 2 PS2 complete", 35, item_id=3))
        self.assertEqual((result["counted"], result["skipped"]), (1, {"incomplete": 2}))
        self.assertEqual(result["median"], 35.0)

    def test_the_confirmed_complete_figure_needs_three_listings_that_say_so(self):
        titles = [("Silent Hill 2 PS2 CIB", 41), ("Silent Hill 2 PS2 complete", 35), ("Silent Hill 2 PS2 boxed", 50),
                  ("Silent Hill 2 PS2", 20)]
        result = self.summary(*[listing(t, p, item_id=i) for i, (t, p) in enumerate(titles)])
        self.assertEqual((result["confirmed_counted"], result["confirmed_median"]), (3, 41.0))
        self.assertEqual(result["median"], 38.0, "the ordinary median counts every copy that is not incomplete")
        whole = ebay_prices.numbers_of(result, "2026-10-06T12:00Z")
        self.assertEqual(whole["complete"], {"copies": 3, "median": 41.0})
        two = self.summary(*[listing(t, p, item_id=i) for i, (t, p) in enumerate(titles[:2] + titles[3:])])
        self.assertNotIn("complete", ebay_prices.numbers_of(two, "2026-10-06T12:00Z"), "two listings are too few")
        every = self.summary(*[listing(t, p, item_id=i) for i, (t, p) in enumerate(titles[:3])])
        self.assertNotIn("complete", ebay_prices.numbers_of(every, "2026-10-06T12:00Z"), "nothing to add when all say so")

    def test_a_cable_a_new_case_or_not_graded_is_not_a_graded_or_sealed_copy(self):
        for title in ("Kuon PS2 CIB not graded", "Silent Hill 2 PS2 complete in new sealed replacement case",
                      "Silent Hill 2 PS2 comes with VGA cable", "Silent Hill 2 PS2 ungraded", "Silent Hill 2 PS2 resealed case"):
            self.assertNotEqual(self.summary(listing(title, 30))["skipped"].get("graded_or_sealed"), 1, title)

    def test_graded_and_sealed_copies_are_left_out(self):
        result = self.summary(
            listing("Silent Hill 2 PS2 WATA 9.4 A+", 900, item_id=1),
            listing("Silent Hill 2 PS2 Factory Sealed", 400, item_id=2),
            listing("Silent Hill 2 PS2 VGA graded 85", 650, item_id=3),
            listing("Silent Hill 2 PS2 complete", 40, item_id=4))
        self.assertEqual(result["counted"], 1)
        self.assertEqual(result["skipped"], {"graded_or_sealed": 3})
        self.assertEqual(result["median"], 40.0)
        self.assertIsNone(self.summary(listing("Silent Hill 2 PS2 resealable case", 30))["skipped"].get("graded_or_sealed"))

    def test_nothing_for_sale_is_not_the_same_as_an_error(self):
        result = self.summary()
        self.assertEqual((result["status"], result["counted"], result["fetched"]), ("none", 0, 0))
        for absent in ("median", "lowest", "listings", "error"):
            self.assertNotIn(absent, result)

    def test_ebays_warnings_are_passed_on(self):
        result = self.summary(listing("Silent Hill 2", 20),
                              warnings=[{"message": "short", "longMessage": "The aspect filter was ignored."}])
        self.assertEqual(result["warning"], "The aspect filter was ignored.")
        self.assertIn("eBay warning: The aspect filter was ignored.", ebay_prices.describe(SH2, US, result))


class FallbackTests(Quiet):
    def test_when_no_listing_carries_the_ps2_item_specific_it_asks_again_by_keyword(self):
        def answer(params, headers):
            if "aspect_filter" in params:
                return page()
            return page(listing("Kuon PS2 PAL", 400, currency="GBP", item_id=1),
                        listing("Kuon blu-ray film", 9, currency="GBP", item_id=2))
        fake = FakeHttp(answer)
        counter = {"searches": 0}
        result = ebay_prices.check_market(fake, TOKEN, game("Kuon"), "EBAY_GB", counter)
        self.assertEqual(counter["searches"], 2)
        self.assertEqual(fake.searches[1]["params"]["q"], "kuon ps2")
        self.assertNotIn("aspect_filter", fake.searches[1]["params"])
        self.assertEqual(result["platform_filter"], "keyword")
        self.assertEqual((result["counted"], result["skipped"]), (1, {"other_game": 1}))
        self.assertEqual(
            result["search_url"],
            "https://www.ebay.co.uk/sch/i.html?_nkw=kuon%20ps2&_sacat=139973"
            "&LH_ItemCondition=2750%7C3000%7C4000%7C5000&LH_BIN=1&LH_PrefLoc=1")

    def test_a_title_with_a_roman_numeral_is_searched_both_ways_and_each_listing_counts_once(self):
        def answer(params, headers):
            if params["q"] == "kingdom hearts ii":
                return page(listing("Kingdom Hearts II PS2", 17, item_id=2), listing("Kingdom Hearts II Greatest Hits PS2", 19, item_id=4))
            return page(listing("Kingdom Hearts 2 PS2", 15, item_id=1), listing("Kingdom Hearts II Greatest Hits PS2", 19, item_id=4),
                        listing("Kingdom Hearts 1 & 2 PS2", 9, item_id=3), total=250)
        fake = FakeHttp(answer)
        counter = {"searches": 0}
        result = ebay_prices.check_market(fake, TOKEN, game("Kingdom Hearts II"), "EBAY_US", counter)
        self.assertEqual([call["params"]["q"] for call in fake.searches], ["kingdom hearts ii", "kingdom hearts 2"])
        self.assertEqual(counter["searches"], 2)
        self.assertEqual((result["fetched"], result["counted"], result["lowest"], result["median"]), (4, 3, 15.0, 17.0))
        self.assertEqual(result["skipped"], {"other_game": 1})
        self.assertEqual(result["on_ebay"], 2 + 250 - 1, "the listing both searches returned is counted once")
        self.assertTrue(result["truncated"], "one of the two searches had more than it returned")
        self.assertTrue(result["search_url"].startswith("https://www.ebay.com/sch/i.html?_nkw=kingdom%20hearts%202%20ps2"))

    def test_an_unmatched_game_is_asked_again_by_name_and_ps2_and_found(self):
        seen = []
        def answer(params, headers):
            seen.append(params["q"])
            if params["q"].endswith(" ps2"):
                return page(listing("Baroque PS2 Sony PlayStation 2 game", 120, item_id=5))
            return page(listing("Jak 3 PS2", 9, item_id=1))
        result = ebay_prices.check_market(FakeHttp(answer), TOKEN, game("Baroque"), "EBAY_US", {"searches": 0})
        self.assertEqual((result["status"], result["counted"], result["platform_filter"]), ("ok", 1, "keyword"))
        self.assertEqual(seen[-1], "baroque ps2")

    def test_listings_that_never_name_the_game_are_unmatched_not_zero_copies(self):
        fake = FakeHttp(lambda params, headers: page(listing("Jak 3 PS2", 9, item_id=1), listing("Jak II PS2", 8, item_id=2)))
        jak = game("Jak X")
        result = ebay_prices.check_market(fake, TOKEN, jak, "EBAY_US", {"searches": 0})
        self.assertEqual((result["status"], result["fetched"], result["counted"]), ("unmatched", 2, 0))
        self.assertEqual(ebay_prices.describe(jak, US, result),
                         "  Jak X [US]: none of the 2 listings eBay returned names this game; it needs its own search words")
        self.assertEqual(ebay_prices.numbers_of(result, "2026-10-06T12:00Z"), {"checked": "2026-10-06T12:00Z", "unmatched": True})
        junk_only = ebay_prices.summarise(page(listing("Jak X PS2 case only", 3))[1], jak, US, False)
        self.assertEqual(junk_only["status"], "none", "the game was found, there is just no copy of it")

    def test_an_error_is_reported_with_ebays_own_words_and_no_second_search(self):
        fake = FakeHttp(lambda params, headers: (
            400, {"errors": [{"errorId": 12001, "message": "short", "longMessage": "The aspect filter is invalid."}]}))
        self.addCleanup(ebay_prices.SORT_BY_PRICE.update, {"on": True, "worked": False})
        ebay_prices.SORT_BY_PRICE.update({"on": True, "worked": True})   # a sorted search was answered: not the sort's fault
        result = ebay_prices.check_market(fake, TOKEN, SH2, "EBAY_US", {"searches": 0})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "HTTP 400: The aspect filter is invalid.")
        self.assertIs(result["answered"], True)
        self.assertNotIn("median", result)
        self.assertEqual(len(fake.searches), 1)


class SortTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(ebay_prices.SORT_BY_PRICE.update, {"on": True, "worked": False})
        ebay_prices.SORT_BY_PRICE.update({"on": True, "worked": False})

    def test_game_searches_are_cheapest_first_and_consoles_are_not_sorted(self):
        self.assertIn("sort=price", ebay_prices.search_url("EBAY_US", "kuon"))
        self.assertNotIn("sort=", ebay_prices.search_url("EBAY_US", "kuon", console="139971"))

    def test_if_ebay_refuses_the_sort_the_search_is_repeated_without_it_for_the_rest_of_the_run(self):
        def answer(params, headers):
            return (400, {"errors": [{"message": "bad sort"}]}) if "sort" in params else page(listing("Kuon PS2", 30))
        fake = FakeHttp(answer)
        counter = {"searches": 0}
        status, payload = ebay_prices.search(fake, TOKEN, "EBAY_US", "kuon", counter)
        self.assertEqual((status, counter["searches"]), (200, 2))
        self.assertFalse(ebay_prices.SORT_BY_PRICE["on"])
        ebay_prices.search(fake, TOKEN, "EBAY_US", "kuon", counter)
        self.assertNotIn("sort", fake.searches[-1]["params"])

    def test_the_search_check_says_whether_a_result_is_cheapest_first_without_printing_a_price(self):
        ordered = page(listing("Kuon PS2", 10, item_id=1), listing("Kuon PS2", 30, item_id=2))[1]
        text = ebay_prices.describe_order(ordered, US)
        self.assertIn("cheapest first: yes", text)
        self.assertNotIn("30", text.replace("2 priced", ""))
        shuffled = page(listing("Kuon PS2", 30, item_id=1), listing("Kuon PS2", 10, item_id=2))[1]
        self.assertIn("cheapest first: NO", ebay_prices.describe_order(shuffled, US))


# ------------------------------------------------------------------- the watchlist

class WatchlistTests(unittest.TestCase):
    def write(self, value):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "ebay_watchlist.json"
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")
        return path

    def test_the_committed_watchlist_loads(self):
        pinned, never = ebay_prices.load_watchlist()
        self.assertLessEqual(len(pinned), ebay_prices.MAX_PINNED)
        self.assertTrue(all(entry["pinned"] and entry["search"] and entry["queries"] for entry in pinned))
        self.assertFalse({entry["key"] for entry in pinned} & never, "a game cannot be pinned and never priced")

    def test_the_hack_games_are_found_under_the_names_sellers_use(self):
        pinned, _ = ebay_prices.load_watchlist()
        games = {entry["title"]: entry for entry in pinned}
        market = ebay_prices.MARKETS["EBAY_US"]

        def counted(title, listing_title):
            game = dict(games[title], siblings=[], require=[], allow=[])
            return ebay_prices.reject_reason(listing(listing_title, 20), game, market, False) is None
        self.assertTrue(counted("Hack: Part 1: Infection", ".hack//INFECTION Part 1 PS2 complete"))
        self.assertTrue(counted("Hack: Part 2: Mutation", ".hack Mutation (Sony PlayStation 2, 2002) with DVD"))
        self.assertTrue(counted("Hack: G.U. Vol.2: Reminisce", ".hack//G.U. Vol. 2//Reminisce PS2 complete"))
        self.assertFalse(counted("Hack: G.U. Vol.1: Rebirth", ".hack//G.U. Vol. 2//Reminisce PS2"), "Vol. 2 is not Vol. 1")
        self.assertFalse(counted("Hack: Part 1: Infection", ".hack//MUTATION Part 2 PS2"), "another part")

    def test_the_committed_watchlist_names_real_ps2_games(self):
        library_path = ROOT / "data" / "ps2_database.json"
        if not library_path.exists():
            self.skipTest("no cached PS2 library")
        library = {ebay_prices.key_of(title) for title in json.loads(library_path.read_text(encoding="utf-8"))}
        pinned, never = ebay_prices.load_watchlist()
        for entry in pinned:
            self.assertIn(entry["key"], library, entry["title"])
        self.assertTrue(never <= library, never - library)

    def test_a_pinned_game_carries_its_own_search_words(self):
        pinned, never = ebay_prices.load_watchlist(self.write({
            "games": [{"title": "Shin Megami Tensei: Persona 4", "search": "Persona 4"},
                      {"title": "Jak II: Renegade", "search": "Jak II (Renegade, PAL)", "exclude": ["Demo!", ""]}],
            "never": ["Combat Ace", "Getaway, The: Black Monday"]}))
        self.assertEqual([(entry["title"], entry["search"], entry["queries"], entry["exclude"]) for entry in pinned], [
            ("Shin Megami Tensei: Persona 4", "persona 4", ["persona 4"], []),
            ("Jak II: Renegade", "jak 2 renegade pal", ["jak ii renegade pal", "jak 2 renegade pal"], ["demo"])])
        self.assertEqual(never, {"combat ace", "the getaway black monday"})

    def test_an_empty_list_of_pinned_games_is_allowed(self):
        self.assertEqual(ebay_prices.load_watchlist(self.write({"games": []})), ([], set()))

    def test_mistakes_get_a_readable_message(self):
        cases = {
            "{not json": "not valid JSON",
            json.dumps({"about": "x"}): '"games" list',
            json.dumps({"games": [{"name": "Ico"}]}): 'needs a "title"',
            json.dumps({"games": [{"title": "Ico"}, {"title": "ICO"}]}): "listed twice",
            json.dumps({"games": [{"title": "Ico", "search": "!!!"}]}): '"search"',
            json.dumps({"games": [{"title": "Ico", "exclude": "colossus"}]}): '"exclude"',
            json.dumps({"games": [{"title": "word " * 30}]}): "shorter",
            json.dumps({"games": [], "never": "Combat Ace"}): '"never"',
            json.dumps({"games": [{"title": f"Game {n}"} for n in range(101)]}): "most allowed",
        }
        for text, expected in cases.items():
            with self.assertRaises(ebay_prices.EbayError) as caught:
                ebay_prices.load_watchlist(self.write(text))
            self.assertIn(expected, str(caught.exception))

    def test_a_missing_file_is_an_error_not_a_crash(self):
        with self.assertRaises(ebay_prices.EbayError):
            ebay_prices.load_watchlist(ROOT / "no_such_watchlist.json")


# -------------------------------------------------- which games, and how often

class LevelTests(unittest.TestCase):
    @staticmethod
    def said(hours_ago, source, headline=None, in_headline=True):
        return {"key": "kuon", "when": NOON - timedelta(hours=hours_ago), "source": source,
                "headline": headline or f"kuon story from {source}", "in_headline": in_headline}

    def level(self, mentions, held=None, pinned=False, now=NOON):
        return ebay_prices.level_of(mentions, now, held, pinned)

    def test_a_quiet_game_named_by_two_sources_in_a_day_is_surging(self):
        level, named, until = self.level([self.said(20, "r/ps2"), self.said(3, "Eurogamer")])
        self.assertEqual((level, named), ("surging", 2))
        self.assertEqual(until, NOON - timedelta(hours=3) + timedelta(hours=48))

    def test_one_earlier_mention_does_not_stop_a_surge_but_two_do(self):
        recent = [self.said(20, "r/ps2"), self.said(3, "Eurogamer")]
        self.assertEqual(self.level(recent + [self.said(200, "IGN")])[0], "surging")
        self.assertEqual(self.level(recent + [self.said(200, "IGN"), self.said(100, "VG247")])[0], "normal")

    def test_what_does_not_count_as_a_surge(self):
        once = [self.said(3, "Eurogamer")]
        one_source_twice = [self.said(20, "r/ps2", "first"), self.said(3, "r/ps2", "second")]
        cross_posted = [self.said(20, "r/ps2", "game appreciation kuon"), self.said(19, "r/playstation2", "game appreciation kuon")]
        only_in_the_text = [self.said(20, "r/ps2", in_headline=False), self.said(3, "Eurogamer", in_headline=False)]
        too_far_apart = [self.said(25, "r/ps2"), self.said(3, "Eurogamer"), self.said(40, "IGN")]
        for mentions in (once, one_source_twice, cross_posted, only_in_the_text, too_far_apart):
            self.assertEqual(self.level(mentions)[0], "normal", mentions)

    def test_a_post_shared_with_its_words_in_another_order_is_one_story(self):
        # 2026-10-19: "Game Appreciation #3: Way of the Samurai" on three subreddits made Way of the Samurai surge.
        shared = [self.said(20, "r/ps2", "game appreciation 3 kuon"), self.said(19, "r/ps2homebrew", "game appreciation kuon 3")]
        self.assertEqual(self.level(shared)[0], "normal")

    def test_mentions_that_only_fuzzily_resemble_the_name_do_not_start_a_surge(self):
        # 2026-10-19: three ordinary uses of "road trip" made Road Trip surge.
        fuzzy = [{**self.said(20, "r/gaming"), "sure": False}, {**self.said(3, "Polygon"), "sure": False}]
        self.assertEqual(self.level(fuzzy)[0], "normal")
        self.assertEqual(self.level([fuzzy[0], {**fuzzy[1], "sure": True}])[0], "surging")

    def test_a_surge_is_held_for_two_days_after_the_last_mention_then_ends(self):
        mentions = [self.said(20, "r/ps2"), self.said(3, "Eurogamer")]
        level, named, until = self.level(mentions)
        for hours_later, expected in ((24, "surging"), (44, "surging"), (46, "normal")):
            later = NOON + timedelta(hours=hours_later)
            self.assertEqual(ebay_prices.level_of(mentions, later, until)[0], expected, hours_later)

    def test_a_game_named_on_many_days_is_a_staple_and_never_surges(self):
        daily = [self.said(24 * day + 2, f"source {day}") for day in range(5)]
        self.assertEqual(self.level(daily), ("staple", 5, None))
        burst = daily + [self.said(1, "Eurogamer"), self.said(3, "IGN")]
        self.assertEqual(self.level(burst, held=NOON + timedelta(hours=10))[0], "staple")
        self.assertEqual(self.level(daily[:4])[0], "normal", "four days is not yet a staple")
        one_busy_day = [self.said(hour, f"source {hour}") for hour in range(30, 36)]
        self.assertEqual(self.level(one_busy_day)[0], "normal", "six mentions on one day are not six days")
        unlabelled = [dict(self.said(20, "r/ps2"), in_headline=True), dict(self.said(3, "IGN"), in_headline=True)]
        self.assertEqual(self.level(unlabelled)[0], "surging")

    def test_old_mentions_make_a_game_dormant_unless_it_is_pinned(self):
        old = [self.said(24 * 20, "r/ps2")]
        self.assertEqual(self.level(old), ("dormant", 0, None))
        self.assertEqual(self.level([]), ("dormant", 0, None))
        self.assertEqual(self.level([], pinned=True), ("normal", 0, None))

    def test_a_mention_only_in_the_text_keeps_a_game_normal(self):
        self.assertEqual(self.level([self.said(50, "r/ps2", in_headline=False)]), ("normal", 0, None))

    def test_a_mention_dated_in_the_future_is_ignored(self):
        self.assertEqual(self.level([self.said(-5, "r/ps2"), self.said(-6, "IGN")])[0], "dormant")


class PlanTests(unittest.TestCase):
    def plan(self, sandbox, state=None):
        pinned, never = ebay_prices.load_watchlist()
        mentions, ever = ebay_prices.load_mentions()
        library, catalogue = ebay_prices.load_library()
        return ebay_prices.plan_games(sandbox.now, pinned, never, mentions, ever, library, catalogue, state or {})

    def test_every_mentioned_library_game_is_tracked_and_the_rest_is_explained(self):
        sandbox = Sandbox(self, pinned=[{"title": "Silent Hill 2"}], never=["Combat Ace"], feed=[
            mention("Kuon", 5, "r/ps2"), mention("Kingdom Hearts", 30, "IGN"), mention("Black", 2, "r/ps2"),
            mention("Combat Ace", 2, "IGN"), mention("Halo 2", 2, "IGN"),
            mention("The Getaway: Black Monday", 2, "r/ps2")], archive=["Okami", "Kuon"])
        games, left_out = self.plan(sandbox)
        self.assertEqual({entry["title"]: entry["level"] for entry in games}, {
            "Getaway, The: Black Monday": "normal", "Kingdom Hearts": "normal", "Kuon": "normal",
            "Okami": "dormant", "Silent Hill 2": "normal"})
        self.assertEqual([entry["title"] for entry in games], sorted((entry["title"] for entry in games), key=str.lower))
        self.assertEqual(left_out, {"one_word": ["Black"], "not_in_library": ["Halo 2"], "never": ["Combat Ace"]})
        hearts = next(entry for entry in games if entry["title"] == "Kingdom Hearts")
        self.assertEqual((hearts["search"], hearts["queries"], hearts["pinned"]),
                         ("kingdom hearts", ["kingdom hearts"], False))
        self.assertEqual(hearts["siblings"], ["kingdom hearts 2", "kingdom hearts re chain of memories"])

    def test_a_one_word_title_is_tracked_when_it_is_distinctive_or_pinned(self):
        feed = [mention("Okami", 3, "r/ps2"), mention("Black", 3, "r/ps2")]
        games, left_out = self.plan(Sandbox(self, feed=feed))
        self.assertEqual([(entry["title"], entry["pinned"]) for entry in games], [("Okami", False)])
        self.assertEqual(left_out["one_word"], ["Black"])
        games, left_out = self.plan(Sandbox(self, pinned=[{"title": "Black", "search": "Black Criterion"}], feed=feed))
        self.assertEqual([(entry["title"], entry["pinned"], entry["search"]) for entry in games],
                         [("Black", True, "black criterion"), ("Okami", False, "okami")])
        self.assertEqual(left_out["one_word"], [])

    def test_every_distinctive_one_word_title_is_a_real_library_title(self):
        library_path = ROOT / "data" / "ps2_database.json"
        if not library_path.exists():
            self.skipTest("no cached PS2 library")
        one_word = {ebay_prices.search_terms(title)[1][0]
                    for title in json.loads(library_path.read_text(encoding="utf-8"))}
        self.assertTrue(ebay_prices.ONE_WORD_TITLES <= one_word, sorted(ebay_prices.ONE_WORD_TITLES - one_word))
        for ordinary in ("black", "cars", "gift", "gun", "retro", "thing", "driven", "sims"):
            self.assertNotIn(ordinary, ebay_prices.ONE_WORD_TITLES)

    def test_the_feeds_short_name_for_a_pinned_game_counts_as_that_game(self):
        feed = [mention("Persona 4", 24 * day + 1, f"source {day}") for day in range(6)]
        sandbox = Sandbox(self, pinned=[{"title": "Shin Megami Tensei: Persona 4", "search": "Persona 4"}], feed=feed)
        games, left_out = self.plan(sandbox)
        self.assertEqual([(entry["title"], entry["level"], entry["mentions"]) for entry in games],
                         [("Shin Megami Tensei: Persona 4", "staple", 6)])
        self.assertEqual(left_out["not_in_library"], [])

    def test_two_library_spellings_of_one_game_are_tracked_once(self):
        sandbox = Sandbox(self, feed=[mention("Getaway, The: Black Monday", 3, "r/ps2"),
                                      mention("Getaway: Black Monday", 2, "IGN")])
        sandbox.write("data/ps2_database.json", ["Getaway, The: Black Monday", "Getaway: Black Monday"])
        games, left_out = self.plan(sandbox)
        self.assertEqual([(entry["title"], entry["mentions"]) for entry in games], [("Getaway: Black Monday", 2)])

    def test_an_item_that_does_not_say_where_the_name_was_counts_as_a_headline(self):
        feed = [mention("God Hand", 20, "r/ps2"), mention("God Hand", 3, "IGN")]
        for item in feed:
            del item["matched_in"]
        games, _ = self.plan(Sandbox(self, feed=feed))
        self.assertEqual((games[0]["level"], games[0]["mentions"]), ("surging", 2))

    def test_a_surge_is_remembered_between_runs(self):
        sandbox = Sandbox(self, feed=[mention("Kuon", 20, "r/ps2"), mention("Kuon", 3, "Eurogamer")])
        games, _ = self.plan(sandbox)
        self.assertEqual((games[0]["level"], games[0]["surging_until"]), ("surging", NOON + timedelta(hours=45)))
        sandbox.feed([])   # the mentions have gone, but the surge is on record
        games, _ = self.plan(sandbox, {"games": {"Kuon": {"surging_until": "2026-10-08T09:00Z"}}})
        self.assertEqual(games, [], "a game no longer mentioned anywhere is not tracked")
        sandbox.feed([mention("Kuon", 40, "r/ps2")])
        games, _ = self.plan(sandbox, {"games": {"Kuon": {"surging_until": "2026-10-08T09:00Z"}}})
        self.assertEqual(games[0]["level"], "surging")

    def test_the_real_feed_can_be_planned(self):
        if not (ROOT / "data" / "sentiment_feed.json").exists():
            self.skipTest("no scraped feed")
        pinned, never = ebay_prices.load_watchlist()
        mentions, ever = ebay_prices.load_mentions()
        library, catalogue = ebay_prices.load_library()
        games, left_out = ebay_prices.plan_games(ebay_prices.utc_now(), pinned, never, mentions, ever, library,
                                                 catalogue, {})
        titles = [entry["title"] for entry in games]
        self.assertEqual(len(titles), len(set(titles)))
        names = [entry["search"] for entry in games]
        self.assertEqual(len(names), len(set(names)), "two library spellings of one game are tracked once")
        for entry in games:
            self.assertTrue(all(0 < len(query) + 4 <= ebay_prices.MAX_QUERY_CHARS for query in entry["queries"]))
            self.assertNotIn(entry["search"], entry["siblings"])
        self.assertTrue({entry["title"] for entry in pinned} <= set(titles))
        for entry in games:
            self.assertIn(entry["level"], ebay_prices.CHECK_EVERY_HOURS)
            self.assertTrue(entry["pinned"] or " " in entry["search"]
                            or entry["queries"][0] in ebay_prices.ONE_WORD_TITLES, entry["title"])


class SteadyTests(unittest.TestCase):
    """A game that has priced the same for days is looked up every 48 hours instead of every 6."""
    @staticmethod
    def rows(entry, label, days, changes=None, copies=100, median=10.0):
        """One history row per day for `days` days back from NOON (noon each day); changes={0: (copies, median)}
        replaces the row that many days back."""
        out = []
        for ago in range(days, -1, -1):
            c, m = (changes or {}).get(ago, (copies, median))
            stamp = (NOON - timedelta(days=ago)).strftime(ebay_prices.STAMP_FORMAT)
            out.append([stamp, entry["title"], label, c, None if m is None else m * 0.8, m])
        return out

    def due(self, entry, hours_ago, history, now=NOON):
        stamp = (now - timedelta(hours=hours_ago)).strftime(ebay_prices.STAMP_FORMAT)
        state = {"games": {entry["title"]: {"US": {"checked": stamp}, "UK": {"checked": stamp}}}}
        return len(ebay_prices.due_lookups([entry], state, now, history))

    def test_steady_game_waits_48_hours_not_6(self):
        entry = game("Grand Theft Auto San Andreas")
        history = self.rows(entry, "US", 5) + self.rows(entry, "UK", 5)
        self.assertEqual(self.due(entry, AFTER, history), 0)
        self.assertEqual(self.due(entry, 30, history), 0)
        self.assertEqual(self.due(entry, 48, history), 2)

    def test_a_steady_figure_is_marked_so_the_dashboard_does_not_call_it_overdue(self):
        entry = game("Grand Theft Auto San Andreas")
        history = self.rows(entry, "US", 5)
        stamp = (NOON - timedelta(hours=49)).strftime(ebay_prices.STAMP_FORMAT)
        state = {"games": {entry["title"]: {"US": {"checked": stamp}, "UK": {"checked": stamp}}}}
        self.assertEqual(len(ebay_prices.due_lookups([entry], state, NOON, history)), 2)
        self.assertEqual(entry["steady_on"], ["US"])
        result = {"status": "ok", "counted": 100, "lowest": 8.0, "median": 10.0, "truncated": False,
                  "median_postage": None, "fetched": 100, "on_ebay": 100}
        run = {"results": [(entry, "EBAY_US", result), (entry, "EBAY_GB", result)], "searches": 2}
        latest, _ = ebay_prices.update_records(state, [entry], run, NOON)
        row = latest["games"][entry["title"]]
        self.assertIs(row["US"].get("steady"), True)
        self.assertNotIn("steady", row["UK"])

    def test_a_figure_not_looked_up_this_run_gets_its_steady_mark_brought_up_to_date(self):
        entry = game("Grand Theft Auto San Andreas")
        history = self.rows(entry, "US", 5)
        stamp = (NOON - timedelta(hours=30)).strftime(ebay_prices.STAMP_FORMAT)
        old = {"checked": stamp, "copies": 100, "lowest": 8.0, "median": 10.0, "recorded": "2026-10-13"}
        state = {"games": {entry["title"]: {"US": dict(old), "UK": {**old, "steady": True}}}}
        self.assertEqual(len(ebay_prices.due_lookups([entry], state, NOON, history)), 1, "only the UK (no history) is due")
        self.assertEqual(entry["steady_on"], ["US"])
        run = {"results": [], "searches": 0}
        latest, _ = ebay_prices.update_records(state, [entry], run, NOON)
        row = latest["games"][entry["title"]]
        self.assertIs(row["US"].get("steady"), True, "a steady game's older figure is marked too")
        self.assertNotIn("steady", row["UK"], "a mark on a game that is no longer steady is dropped")

    def test_without_history_it_stays_on_six_hours(self):
        entry = game("Grand Theft Auto San Andreas")
        self.assertEqual(self.due(entry, AFTER, []), 2)

    def test_each_break_in_the_pattern_returns_it_to_six_hours(self):
        entry = game("Grand Theft Auto San Andreas")
        cases = {"price jump": {0: (100, 12.0)},
                 "few copies": {2: (40, 10.0)},
                 "copies jump": {0: (160, 10.0)},
                 "nothing found": {1: (0, None)}}
        for name, changes in cases.items():
            history = self.rows(entry, "US", 5, changes) + self.rows(entry, "UK", 5, changes)
            self.assertEqual(self.due(entry, AFTER, history), 2, name)

    def test_too_little_history_is_not_steady(self):
        entry = game("Grand Theft Auto San Andreas")
        self.assertEqual(self.due(entry, AFTER, self.rows(entry, "US", 2) + self.rows(entry, "UK", 2)), 2)

    def test_only_normal_and_staple_games_are_slowed(self):
        for level, pinned, expected in (("normal", False, 0), ("staple", False, 0), ("surging", False, 2),
                                        ("dormant", False, 2), ("normal", True, 2)):
            entry = game("Grand Theft Auto San Andreas", level=level, pinned=pinned)
            history = self.rows(entry, "US", 5) + self.rows(entry, "UK", 5)
            self.assertEqual(self.due(entry, AFTER if level != "dormant" else 25, history), expected, (level, pinned))

    def test_one_site_being_steady_does_not_slow_the_other(self):
        entry = game("Grand Theft Auto San Andreas")
        history = self.rows(entry, "US", 5)
        self.assertEqual(self.due(entry, AFTER, history), 1)

    def test_bad_rows_are_ignored(self):
        entry = game("Grand Theft Auto San Andreas")
        history = ["junk", [1, 2], ["not a time", entry["title"], "US", 100, 8, 10]] + self.rows(entry, "US", 5)
        self.assertEqual(self.due(entry, AFTER, history), 1, "the US is steady and the UK has no history")


class ExtraSiteGroundworkTests(unittest.TestCase):
    """What a site added later (Germany, say) is given, tested with a made-up one so that nothing
    depends on that site being switched on."""
    DE = {"label": "DE", "site": "www.ebay.de", "country": "DE", "currency": "EUR", "extra": True,
          "min_every_hours": 24, "foreign": ("ntsc", "usa"), "junk": ("nur huelle", "defekt")}

    def markets(self):
        return mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": self.DE})

    def test_the_search_allowance_leaves_a_little_room_under_five_thousand(self):
        self.assertEqual(ebay_prices.DAILY_SEARCHES, 4950)
        self.assertLessEqual(ebay_prices.DAILY_SEARCHES, 5000 - 50)
        self.assertGreater(ebay_prices.DAILY_SEARCHES, ebay_prices.MAX_SEARCHES_PER_RUN)

    def test_the_two_first_sites_are_untouched(self):
        self.assertEqual(list(ebay_prices.MARKETS), ["EBAY_US", "EBAY_GB"], "the world these tests run in")
        for market in (US, GB):
            self.assertFalse({"extra", "min_every_hours", "junk", "incomplete", "names_like"} & set(market))

    def test_an_extra_site_has_its_own_slower_clock(self):
        entry = game("Kuon")
        stamp = lambda hours: (NOON - timedelta(hours=hours)).strftime(ebay_prices.STAMP_FORMAT)   # noqa: E731
        with self.markets():
            state = {"games": {"Kuon": {"US": {"checked": stamp(AFTER)}, "UK": {"checked": stamp(AFTER)},
                                        "DE": {"checked": stamp(AFTER)}}}}
            self.assertEqual([m for _, m in ebay_prices.due_lookups([entry], state, NOON)], ["EBAY_GB", "EBAY_US"])
            state["games"]["Kuon"]["DE"]["checked"] = stamp(24)
            self.assertIn("EBAY_DE", [m for _, m in ebay_prices.due_lookups([entry], state, NOON)])
            state["games"]["Kuon"]["DE"]["checked"] = stamp(23)
            self.assertNotIn("EBAY_DE", [m for _, m in ebay_prices.due_lookups([entry], state, NOON)], "a surging game too")
            surging = game("Kuon", level="surging")
            self.assertNotIn("EBAY_DE", [m for _, m in ebay_prices.due_lookups([surging], state, NOON)])

    def test_the_first_two_sites_are_looked_up_before_an_extra_one(self):
        games = [game("Kuon", level="surging"), game("Okami", pinned=True), game("God Hand")]
        with self.markets():
            order = [m for _, m in ebay_prices.due_lookups(games, {}, NOON)]
        self.assertEqual(order[-3:], ["EBAY_DE"] * 3)
        self.assertNotIn("EBAY_DE", order[:-3])

    def test_a_failing_extra_site_does_not_cost_the_first_two_their_run(self):
        entry = game("Kuon")
        ok = {"status": "ok", "fetched": 2, "counted": 2}
        bad = {"status": "error", "error": "HTTP 500"}
        with self.markets():
            mixed = [(entry, "EBAY_US", ok), (entry, "EBAY_GB", ok)] + [(game(f"G{n}"), "EBAY_DE", bad) for n in range(10)]
            self.assertIsNone(ebay_prices.verdict(mixed, {}))
            self.assertIn("failed", ebay_prices.verdict([(entry, "EBAY_US", bad), (entry, "EBAY_GB", bad),
                                                         (entry, "EBAY_DE", ok)], {}))
            self.assertIn("every lookup failed", ebay_prices.verdict([(entry, "EBAY_DE", bad)], {}))

    def test_a_game_never_checked_on_the_new_site_is_due_there_at_once(self):
        with self.markets():
            self.assertIn("EBAY_DE", [m for _, m in ebay_prices.due_lookups([game("Kuon")], {}, NOON)])

    def test_a_game_only_on_the_rarest_page_is_not_looked_up_on_the_new_site(self):
        entry = dict(game("Kuon", level="rare"), sites=["EBAY_GB"])
        with self.markets():
            self.assertEqual([m for _, m in ebay_prices.due_lookups([entry], {}, NOON)], ["EBAY_GB"])

    def test_junk_words_of_a_site_leave_a_listing_out_only_there(self):
        entry = game("Kuon")
        item = listing("Kuon PS2 nur Huelle", 12, "EUR")
        with self.markets():
            self.assertEqual(ebay_prices.reject_reason(item, entry, self.DE, False), "not_a_copy")
            self.assertIsNone(ebay_prices.reject_reason(listing("Kuon PS2 Spiel", 12, "EUR"), entry, self.DE, False))
            self.assertIsNone(ebay_prices.reject_reason(listing("Kuon PS2 nur Huelle", 12, "GBP"), entry, GB, False))

    def test_consoles_stay_off_an_extra_site_unless_they_name_it(self):
        with tempfile.TemporaryDirectory() as folder, self.markets():
            path = Path(folder) / "rare_consoles.json"
            plain = {"rank": 1, "name": "PS2 Pearl", "search": {"queries": ["ps2 pearl white"], "require": ["pearl"]}}
            path.write_text(json.dumps({"consoles": [plain, dict(plain, rank=2, name="PS2 Pearl DE", sites=["DE"])]}), encoding="utf-8")
            consoles, problems = ebay_prices.load_consoles(path)
            self.assertEqual(problems, [])
            self.assertEqual(consoles[0]["sites"], ["EBAY_US", "EBAY_GB"])
            self.assertEqual(consoles[1]["sites"], ["EBAY_DE"])


class GermanyTests(unittest.TestCase):
    """eBay Germany as it is defined in ebay_prices.py, switched on for the length of each test."""

    def setUp(self):
        patcher = mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": DE})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_definition_is_sound(self):
        self.assertEqual((DE["label"], DE["site"], DE["country"], DE["currency"]), ("DE", "www.ebay.de", "DE", "EUR"))
        self.assertTrue(DE["extra"])
        self.assertEqual(DE["min_every_hours"], 72)
        self.assertEqual(DE["names_like"], "UK")
        self.assertNotIn("zip", DE, "postage is quoted to Germany, not to a postcode of ours")
        for field in ("foreign", "junk", "incomplete"):
            phrases = DE[field]
            self.assertEqual(len(phrases), len(set(phrases)), field)
            for phrase in phrases:
                self.assertEqual(phrase, " ".join(ebay_prices.words(phrase)),
                                 f"{field} {phrase!r} must be spelt the way words() writes it, or it never matches")

    def test_the_request_asks_the_german_site_for_german_listings(self):
        url = ebay_prices.search_url("EBAY_DE", "kuon")
        self.assertIn("itemLocationCountry%3ADE", url)
        self.assertEqual(ebay_prices.buyer_location(DE), "country=DE")
        self.assertTrue(DE["keyword_only"])

    def test_german_sellers_junk_is_left_out(self):
        entry = game("Kuon")
        for title in ("Kuon PS2 nur Hülle", "Kuon PS2 Leerhülle", "Kuon PlayStation 2 ohne Spiel", "Kuon PS2 nur Anleitung",
                      "Kuon PS2 defekt", "Kuon PS2 Sammlung Konvolut", "Kuon PS2 Lösungsbuch", "Kuon PS2 Bastler"):
            self.assertEqual(ebay_prices.reject_reason(listing(title, 12, "EUR"), entry, DE, False), "not_a_copy", title)

    def test_a_copy_made_for_another_region_is_left_out_and_a_normal_one_counts(self):
        entry = game("Kuon")
        self.assertEqual(ebay_prices.reject_reason(listing("Kuon PS2 NTSC USA Version", 30, "EUR"), entry, DE, False), "import")
        self.assertIsNone(ebay_prices.reject_reason(listing("Kuon PS2 PAL Spiel komplett mit Anleitung", 30, "EUR"), entry, DE, False))
        self.assertEqual(ebay_prices.reject_reason(listing("Kuon PS2", 30, "GBP"), entry, DE, False), "no_price",
                         "a price in another currency is no price")

    def test_a_copy_without_its_manual_is_left_out_as_incomplete(self):
        item = listing("Kuon PS2 ohne Anleitung", 20, "EUR")
        result = ebay_prices.summarise(page(item)[1], game("Kuon"), DE, False)
        self.assertEqual((result["counted"], result["skipped"]), (0, {"incomplete": 1}))

    def test_the_names_germany_sells_games_under_are_the_uks(self):
        rules = ebay_prices.load_regional_names()
        self.assertTrue(rules["EBAY_GB"], "the UK has renames")
        self.assertEqual(rules["EBAY_DE"][-len(rules["EBAY_GB"]):], rules["EBAY_GB"], "the UK's renames still apply on Germany")

    def test_germany_has_its_own_names_first_and_a_german_listing_counts(self):
        """2026-10-30: German sellers list the third-person-less "Herr der Ringe: Die zwei Turme"."""
        rules = ebay_prices.load_regional_names()
        towers = game("Lord of the Rings, The: The Two Towers")
        placed = ebay_prices.apply_regional_names([dict(towers, siblings=[])], rules, [])[0]
        self.assertEqual(placed["markets"]["EBAY_DE"]["search"], "herr der ringe die zwei turme")
        on_de = ebay_prices.for_market(placed, "EBAY_DE")
        for number, title in enumerate(("Der Herr der Ringe: Die zwei T\u00fcrme PlayStation 2 (PS2) Spiel komplett",
                                        "Herr der Ringe Die zwei T\u00fcrme Playstation 2 PS2"), 1):
            result = ebay_prices.summarise(page(listing(title, 12, "EUR", item_id=number))[1], on_de, DE, True)
            self.assertEqual(result["counted"], 1, title)
        english = ebay_prices.summarise(page(listing("Lord of the Rings The Two Towers PS2", 12, "EUR", item_id=9))[1], on_de, DE, True)
        self.assertEqual(english["counted"], 0, "on Germany the German name is the one asked for")

    def test_it_is_priced_in_euros_on_its_own_slower_clock_and_the_first_two_sites_are_unchanged(self):
        sandbox = Sandbox(self, feed=[mention("Kuon", 5, "r/ps2")])

        def answer(params, headers):
            market = headers["X-EBAY-C-MARKETPLACE-ID"]
            currency = {"EBAY_GB": "GBP", "EBAY_DE": "EUR"}.get(market, "USD")
            name = params["q"].replace(" ps2", "")
            return page(listing(f"{name} PS2", 20, currency=currency, item_id=1),
                        listing(f"{name} PS2 komplett", 30, currency=currency, item_id=2))

        code, printed, fake = sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        german = [search for search in fake.searches if search["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_DE"]
        self.assertTrue(german)
        for search in german:
            self.assertNotIn("aspect_filter", search["params"], "Germany is searched by keyword only")
            self.assertEqual(search["params"]["q"], "kuon ps2")
        self.assertEqual(sandbox.latest["currencies"], {"US": "USD", "UK": "GBP", "DE": "EUR"})
        kuon = sandbox.latest["games"]["Kuon"]
        self.assertEqual({label: kuon[label]["median"] for label in ("US", "UK", "DE")}, {"US": 25.0, "UK": 25.0, "DE": 25.0})
        self.assertEqual({row[2] for row in sandbox.history()}, {"US", "UK", "DE"})
        sandbox.now = NOON + timedelta(hours=AFTER)
        code, printed, fake = sandbox.run(FakeHttp(answer))
        self.assertIn("Kuon [UK]", printed)
        self.assertNotIn("Kuon [DE]", printed, "nineteen hours later the UK and US are due again, Germany is not")
        sandbox.now = NOON + timedelta(hours=73)
        code, printed, fake = sandbox.run(FakeHttp(answer))
        self.assertIn("Kuon [DE]", printed)


def european_site_tests(name, market_id, market, junk_titles, normal_title, incomplete_title):
    """The tests every extra eurozone site gets: its definition, its sellers' junk words, its clock."""

    class SiteTests(unittest.TestCase):
        def setUp(self):
            patcher = mock.patch.dict(ebay_prices.MARKETS, {market_id: market})
            patcher.start()
            self.addCleanup(patcher.stop)

        def test_the_definition_is_sound(self):
            self.assertEqual((market["currency"], market["extra"], market["keyword_only"]), ("EUR", True, True))
            self.assertEqual((market["min_every_hours"], market["names_like"]), (market["min_every_hours"], "UK"))
            self.assertEqual(market["min_every_hours"], {"DE": 72, "FR": 72, "IT": 72, "ES": 96}[market["label"]])
            self.assertEqual(market["site"], f"www.ebay.{market['country'].lower()}")
            self.assertEqual(market["label"], market["country"])
            for field in ("foreign", "junk", "incomplete"):
                phrases = market[field]
                self.assertEqual(len(phrases), len(set(phrases)), field)
                for phrase in phrases:
                    self.assertEqual(phrase, " ".join(ebay_prices.words(phrase)), f"{field} {phrase!r} is not in words() form")

        def test_its_sellers_junk_is_left_out_and_a_normal_copy_counts(self):
            entry = game("Kuon")
            for title in junk_titles:
                self.assertEqual(ebay_prices.reject_reason(listing(title, 12, "EUR"), entry, market, False), "not_a_copy", title)
            self.assertIsNone(ebay_prices.reject_reason(listing(normal_title, 30, "EUR"), entry, market, False))
            self.assertEqual(ebay_prices.reject_reason(listing("Kuon PS2 NTSC USA", 30, "EUR"), entry, market, False), "import")

        def test_a_copy_without_its_manual_is_left_out_as_incomplete(self):
            result = ebay_prices.summarise(page(listing(incomplete_title, 20, "EUR"))[1], game("Kuon"), market, False)
            self.assertEqual((result["counted"], result["skipped"]), (0, {"incomplete": 1}))

        def test_it_runs_after_the_first_two_sites_and_on_its_own_clock(self):
            stamp = lambda hours: (NOON - timedelta(hours=hours)).strftime(ebay_prices.STAMP_FORMAT)   # noqa: E731
            entry = game("Kuon")
            self.assertEqual([m for _, m in ebay_prices.due_lookups([entry], {}, NOON)], ["EBAY_GB", "EBAY_US", market_id])
            label = market["label"]
            state = {"games": {"Kuon": {label: {"checked": stamp(7)}}}}
            self.assertNotIn(market_id, [m for _, m in ebay_prices.due_lookups([entry], state, NOON)])
            state["games"]["Kuon"][label]["checked"] = stamp(market["min_every_hours"])
            self.assertIn(market_id, [m for _, m in ebay_prices.due_lookups([entry], state, NOON)])

    SiteTests.__name__ = SiteTests.__qualname__ = name
    return SiteTests


FranceTests = european_site_tests(
    "FranceTests", "EBAY_FR", FR,
    ("Kuon PS2 boîtier seul", "Kuon PS2 notice seule", "Kuon PS2 sans jeu", "Kuon PS2 défectueux",
     "Kuon PS2 ne fonctionne pas", "Kuon PS2 pour pièces", "Kuon PS2 guide officiel"),
    "Kuon PS2 PAL complet avec notice", "Kuon PS2 sans notice")
ItalyTests = european_site_tests(
    "ItalyTests", "EBAY_IT", IT,
    ("Kuon PS2 solo custodia", "Kuon PS2 solo manuale", "Kuon PS2 senza gioco", "Kuon PS2 difettoso",
     "Kuon PS2 non funzionante", "Kuon PS2 per ricambi", "Kuon PS2 guida ufficiale"),
    "Kuon PS2 PAL completo con manuale", "Kuon PS2 senza manuale")

SpainTests = european_site_tests(
    "SpainTests", "EBAY_ES", ES,
    ("Kuon PS2 solo caja", "Kuon PS2 solo manual", "Kuon PS2 sin juego", "Kuon PS2 defectuoso",
     "Kuon PS2 no funciona", "Kuon PS2 para piezas", "Kuon PS2 guía oficial"),
    "Kuon PS2 PAL completo con manual", "Kuon PS2 sin manual")


class EveryExtraSiteTests(unittest.TestCase):
    def test_all_the_extra_sites_together_are_priced_in_euros_and_searched_by_keyword(self):
        with mock.patch.dict(ebay_prices.MARKETS, EXTRA_SITES):
            labels = {"US": "USD", "UK": "GBP", **{m["label"]: m["currency"] for m in EXTRA_SITES.values()}}
            sandbox = Sandbox(self, feed=[mention("Kuon", 5, "r/ps2")])

            def answer(params, headers):
                currency = {"EBAY_GB": "GBP", "EBAY_US": "USD"}.get(headers["X-EBAY-C-MARKETPLACE-ID"], "EUR")
                name = params["q"].replace(" ps2", "")
                return page(listing(f"{name} PS2", 20, currency=currency, item_id=1),
                            listing(f"{name} PS2 complet", 30, currency=currency, item_id=2))
            code, printed, fake = sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        self.assertEqual(sandbox.latest["currencies"], labels)
        for market in EXTRA_SITES.values():
            self.assertEqual(sandbox.latest["games"]["Kuon"][market["label"]]["median"], 25.0, market["label"])
        extra_ids = set(EXTRA_SITES)
        seen = {search["headers"]["X-EBAY-C-MARKETPLACE-ID"] for search in fake.searches}
        self.assertTrue(extra_ids <= seen)
        for search in fake.searches:
            if search["headers"]["X-EBAY-C-MARKETPLACE-ID"] in extra_ids:
                self.assertNotIn("aspect_filter", search["params"])


class DueTests(unittest.TestCase):
    @staticmethod
    def state(**checked):
        """state(Kuon=("2026-10-06T06:00Z", None)) -> Kuon was checked on the US site only."""
        return {"games": {title.replace("_", " "): {label: {"checked": stamp} for label, stamp in zip(("US", "UK"), stamps) if stamp}
                          for title, stamps in checked.items()}}

    def due(self, games, state=None, now=NOON):
        return [(entry["title"], market_id) for entry, market_id in ebay_prices.due_lookups(games, state or {}, now)]

    def test_a_game_never_checked_is_due_on_both_sites(self):
        self.assertEqual(self.due([game("Kuon")]), [("Kuon", "EBAY_GB"), ("Kuon", "EBAY_US")])

    def test_each_level_waits_its_own_time(self):
        hours = {"normal": 18, "staple": 18, "dormant": 24, "collection": 24}
        self.assertEqual({level: ebay_prices.CHECK_EVERY_HOURS[level] for level in hours}, hours)
        self.assertEqual(ebay_prices.CHECK_EVERY_HOURS["surging"], 0, "a surging game is checked on every run")
        for level, wait in hours.items():
            entry = game("Kuon", level=level)
            just_checked = (NOON - timedelta(hours=wait - 1)).strftime(ebay_prices.STAMP_FORMAT)
            long_enough = (NOON - timedelta(hours=wait)).strftime(ebay_prices.STAMP_FORMAT)
            self.assertEqual(self.due([entry], self.state(Kuon=(just_checked, just_checked))), [], level)
            self.assertEqual(len(self.due([entry], self.state(Kuon=(long_enough, long_enough)))), 2, level)
        minute_ago = (NOON - timedelta(minutes=1)).strftime(ebay_prices.STAMP_FORMAT)
        self.assertEqual(len(self.due([game("Kuon", level="surging")], self.state(Kuon=(minute_ago, minute_ago)))), 2)

    def test_a_check_may_come_half_an_hour_early_so_eighteen_hours_does_not_become_nineteen(self):
        entry = game("Kuon")
        for minutes_ago, expected in ((17 * 60 + 29, 0), (17 * 60 + 31, 2)):
            stamp = (NOON - timedelta(minutes=minutes_ago)).strftime(ebay_prices.STAMP_FORMAT)
            self.assertEqual(len(self.due([entry], self.state(Kuon=(stamp, stamp)))), expected, minutes_ago)

    def test_each_site_keeps_its_own_clock(self):
        hour_ago = (NOON - timedelta(hours=1)).strftime(ebay_prices.STAMP_FORMAT)
        self.assertEqual(self.due([game("Kuon")], self.state(Kuon=(hour_ago, None))), [("Kuon", "EBAY_GB")])

    def test_surging_games_go_first_then_pinned_then_the_longest_overdue(self):
        stamp = lambda hours: (NOON - timedelta(hours=hours)).strftime(ebay_prices.STAMP_FORMAT)   # noqa: E731
        games = [game("Okami"), game("God Hand"), game("Kuon", level="surging"),
                 game("Silent Hill 2", pinned=True), game("Silent Hill 3")]
        state = self.state(Okami=(stamp(AFTER), stamp(AFTER)), God_Hand=(stamp(30), stamp(30)), Kuon=(stamp(1), stamp(1)),
                           Silent_Hill_2=(stamp(NORMAL_WAIT), stamp(NORMAL_WAIT)))
        order = [title for title, market_id in self.due(games, state) if market_id == "EBAY_US"]
        self.assertEqual(order, ["Kuon", "Silent Hill 2", "Silent Hill 3", "God Hand", "Okami"])


class BudgetTests(Quiet):
    def lookups(self, count):
        return [(game(f"Game Number {n}"), "EBAY_US") for n in range(count)]

    def test_a_run_stops_when_its_allowance_of_searches_is_used(self):
        fake = FakeHttp(two_copies)
        run = ebay_prices.check_all(fake, CLIENT_ID, CLIENT_SECRET, self.lookups(10), allowance=7)
        self.assertEqual((len(run["results"]), run["searches"]), (6, 6), "a seventh lookup might need two searches")
        self.assertIn("allowance", run["stopped"])

    def test_a_run_stops_when_its_time_is_up(self):
        clock = iter(range(0, 100000, 150))
        with mock.patch.object(ebay_prices.time, "monotonic", lambda: next(clock)):
            run = ebay_prices.check_all(FakeHttp(two_copies), CLIENT_ID, CLIENT_SECRET, self.lookups(10), allowance=500)
        self.assertEqual(len(run["results"]), 2, "the clock passes seven minutes before the third lookup")
        self.assertIn("time is up", run["stopped"])

    def test_ebay_saying_stop_ends_the_run_but_keeps_what_was_learned(self):
        calls = {"n": 0}

        def answer(params, headers):
            calls["n"] += 1
            return two_copies(params, headers) if calls["n"] <= 3 else (429, {"errors": [{"message": "Limit hit"}]})
        run = ebay_prices.check_all(FakeHttp(answer), CLIENT_ID, CLIENT_SECRET, self.lookups(10), allowance=500)
        self.assertEqual((len(run["results"]), run["searches"]), (3, 6))
        self.assertIn("HTTP 429: Limit hit", run["stopped"])

    def test_the_settings_fit_inside_ebays_daily_allowance(self):
        self.assertLessEqual(ebay_prices.DAILY_SEARCHES, 5000)
        self.assertLessEqual(ebay_prices.MAX_SEARCHES_PER_RUN, ebay_prices.DAILY_SEARCHES)


# ------------------------------------------------------------------ what gets written

class RecordTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Sandbox(self, pinned=[{"title": "Silent Hill 2"}], feed=[mention("Kuon", 5, "r/ps2")])

    def test_the_first_run_records_every_game_on_both_sites(self):
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        latest = self.sandbox.latest
        self.assertEqual(list(latest["games"]), ["Kuon", "Silent Hill 2"])
        self.assertEqual(latest["games"]["Kuon"], {
            "level": "normal", "mentions": 1,
            "US": {"checked": "2026-10-06T12:00Z", "copies": 2, "lowest": 24.99, "median": 28.25,
                   "postage": 3.49, "listed": 2, "recorded": "2026-10-06"},
            "UK": {"checked": "2026-10-06T12:00Z", "copies": 2, "lowest": 24.99, "median": 28.25,
                   "postage": 3.49, "listed": 2, "recorded": "2026-10-06"}})
        self.assertIs(latest["games"]["Silent Hill 2"]["pinned"], True)
        self.assertEqual(latest["currencies"], {"US": "USD", "UK": "GBP"})
        self.assertEqual(latest["searches"], {"day": "2026-10-06", "used": 4})
        self.assertIn("Not sold prices", latest["what"])
        self.assertEqual(sorted(self.sandbox.history()), [
            ["2026-10-06T12:00Z", "Kuon", "UK", 2, 24.99, 28.25],
            ["2026-10-06T12:00Z", "Kuon", "US", 2, 24.99, 28.25],
            ["2026-10-06T12:00Z", "Silent Hill 2", "UK", 2, 24.99, 28.25],
            ["2026-10-06T12:00Z", "Silent Hill 2", "US", 2, 24.99, 28.25]])

    def test_what_is_kept_under_data_is_numbers_only(self):
        self.sandbox.run()
        kept = "".join(path.read_text(encoding="utf-8") for path in (self.sandbox.data / "prices").iterdir())
        for forbidden in ("http", "ebay.com", "ebay.co.uk", "/itm/", "boxed", "Good", "2026-10-05T09", "title",
                          "url", "seller", "condition"):
            self.assertNotIn(forbidden, kept, forbidden)
        for secret in SECRETS:
            self.assertNotIn(secret, kept)
        self.assertIn("/itm/", self.sandbox.out.read_text(encoding="utf-8"), "the listings file is where links go")

    def test_nothing_is_asked_again_until_a_game_is_due(self):
        self.sandbox.run()
        self.sandbox.now = NOON + timedelta(hours=2)
        self.sandbox.out.unlink()
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0)
        self.assertIn("Nothing is due, so eBay was not asked.", printed)
        self.assertEqual((fake.token_calls, fake.searches), ([], []))
        self.assertFalse(self.sandbox.out.exists())
        self.assertEqual(len(self.sandbox.history()), 4)

    def test_unchanged_prices_add_no_rows_the_same_day_and_one_row_the_next(self):
        self.sandbox.run()
        self.sandbox.now = NOON + timedelta(hours=7)
        self.sandbox.run()
        self.assertEqual(len(self.sandbox.history()), 4, "same day, same numbers: nothing new to record")
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["US"]["checked"], "2026-10-06T19:00Z")
        self.sandbox.now = NOON + timedelta(hours=14)
        self.sandbox.run()
        history = self.sandbox.history()
        self.assertEqual(len(history), 8, "a new day gets its own row even when nothing moved")
        self.assertEqual(history[-1][0], "2026-10-07T02:00Z")
        self.assertEqual(self.sandbox.latest["searches"], {"day": "2026-10-07", "used": 4})

    def test_a_changed_price_is_recorded_straight_away(self):
        self.sandbox.run()
        self.sandbox.now = NOON + timedelta(hours=7)
        self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers, low=19.99)))
        history = self.sandbox.history()
        self.assertEqual(len(history), 8)
        self.assertIn(["2026-10-06T19:00Z", "Kuon", "US", 2, 19.99, 25.75], history)
        self.assertEqual(self.sandbox.latest["searches"], {"day": "2026-10-06", "used": 8})

    def test_a_game_the_search_cannot_find_is_marked_and_kept_out_of_the_history(self):
        def answer(params, headers):
            if params["q"].startswith("kuon"):
                return page(listing("Some other game PS2", 5, currency="GBP" if "GB" in headers["X-EBAY-C-MARKETPLACE-ID"] else "USD"))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["US"], {"checked": "2026-10-06T12:00Z", "unmatched": True})
        self.assertEqual([row[1] for row in self.sandbox.history()], ["Silent Hill 2", "Silent Hill 2"])
        self.assertIn("Kuon [US]: none of the 1 listings eBay returned names this game", printed)
        self.sandbox.now = NOON + timedelta(hours=2)
        self.assertIn("Nothing is due", self.sandbox.run()[1], "it is still only checked at its usual pace")

    def test_no_copies_for_sale_is_recorded_as_none_not_as_zero_pounds(self):
        def answer(params, headers):
            return page() if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" else two_copies(params, headers)
        self.sandbox.run(FakeHttp(answer))
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["UK"], {
            "checked": "2026-10-06T12:00Z", "copies": 0, "lowest": None, "median": None, "postage": None,
            "listed": 0, "recorded": "2026-10-06"})
        self.assertIn(["2026-10-06T12:00Z", "Kuon", "UK", 0, None, None], self.sandbox.history())

    def test_a_failed_lookup_keeps_the_old_figures_and_is_tried_again_next_run(self):
        self.sandbox.run()
        before = self.sandbox.latest["games"]["Kuon"]["UK"]
        self.sandbox.now = NOON + timedelta(hours=7)

        def answer(params, headers):
            if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" and params["q"].startswith("kuon"):
                return 500, {"errors": [{"message": "oops"}]}
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["UK"], before)
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["US"]["checked"], "2026-10-06T19:00Z")
        self.sandbox.now = NOON + timedelta(hours=8)
        code, printed, fake = self.sandbox.run()
        self.assertEqual([call["params"]["q"] for call in fake.searches], ["kuon"])
        self.assertEqual(fake.searches[0]["headers"]["X-EBAY-C-MARKETPLACE-ID"], "EBAY_GB")

    def test_history_is_one_row_per_line_and_months_get_their_own_file(self):
        self.sandbox.run()
        text = (self.sandbox.data / "prices" / "2026-10.json").read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual((lines[0], lines[-1], len(lines)), ("[", "]", 6))
        self.assertTrue(all(line.startswith('  ["2026-10-06T12:00Z",') for line in lines[1:-1]))
        self.sandbox.now = datetime(2026, 11, 1, 0, 30, tzinfo=timezone.utc)
        self.sandbox.run()
        self.assertEqual(len(self.sandbox.history("2026-11")), 4)
        self.assertEqual(len(self.sandbox.history("2026-10")), 4)

    def test_a_surging_game_is_checked_on_every_run_and_the_log_says_so(self):
        self.sandbox.feed([mention("Kuon", 20, "r/ps2"), mention("Kuon", 3, "Eurogamer")])
        code, printed, fake = self.sandbox.run()
        self.assertIn("  surging: Kuon\n", printed)
        self.assertIn("  Kuon [US]: 2 of 2 listings counted (surging)\n", printed)
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["level"], "surging")
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["surging_until"], "2026-10-08T09:00Z")
        self.assertEqual([call["params"]["q"] for call in fake.searches[:2]], ["kuon", "kuon"], "surging goes first")
        self.sandbox.now = NOON + timedelta(hours=1)
        code, printed, fake = self.sandbox.run()
        self.assertEqual([call["params"]["q"] for call in fake.searches], ["kuon", "kuon"])


class WeekTests(unittest.TestCase):
    """Beside each median, the median of a week before, for the change the dashboard shows."""

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Kuon", 5, "r/ps2")])

    def kuon(self, site="UK"):
        return self.sandbox.latest["games"]["Kuon"][site]

    def test_a_week_later_each_median_carries_the_one_recorded_a_week_before(self):
        self.sandbox.run()
        self.assertNotIn("week", self.kuon(), "nothing a week old yet")
        self.sandbox.now = NOON + timedelta(days=2)
        self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers, low=19.99)))
        self.assertNotIn("week", self.kuon(), "two days of history is too little to compare")
        self.sandbox.now = NOON + timedelta(days=3)
        self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers, low=19.99)))
        self.assertEqual(self.kuon()["week"], {"checked": "2026-10-06T12:00Z", "median": 28.25},
                         "three days of history: compared with the oldest check, which the page calls '3 days before'")
        self.sandbox.now = NOON + timedelta(days=6)
        self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers, low=19.99)))
        self.assertEqual(self.kuon()["week"]["checked"], "2026-10-06T12:00Z", "six days: still the oldest check")
        self.sandbox.now = NOON + timedelta(days=7)
        self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers, low=29.99)))
        self.assertEqual(self.kuon(), {"checked": "2026-10-13T12:00Z", "copies": 2, "lowest": 29.99, "median": 30.75,
                                       "postage": 3.49, "listed": 2, "recorded": "2026-10-13",
                                       "week": {"checked": "2026-10-06T12:00Z", "median": 28.25}})
        self.assertEqual(self.kuon("US")["week"], {"checked": "2026-10-06T12:00Z", "median": 28.25})
        self.sandbox.now = NOON + timedelta(days=7, hours=1)
        code, printed, fake = self.sandbox.run()
        self.assertIn("Nothing is due", printed)
        self.assertEqual(self.kuon()["week"]["median"], 28.25, "a run that asks nobody leaves the file alone")

    def test_the_latest_figure_from_up_to_two_days_further_back_is_used_and_no_older(self):
        self.sandbox.write("data/prices/2026-10.json", [
            ["2026-10-03T12:00Z", "Kuon", "UK", 4, 10.0, 12.5],     # ten days before: too old to be "a week"
            ["2026-10-05T11:00Z", "Kuon", "UK", 4, 10.0, 14.0],     # eight days and a hour: the one to use
            ["2026-10-04T12:00Z", "Kuon", "UK", 4, 10.0, 13.0],     # older, though written later
            ["2026-10-07T12:00Z", "Kuon", "UK", 4, 10.0, 99.0],     # six days: too recent
            ["2026-10-05T11:00Z", "Kuon", "US", 4, 10.0, 15.0]])
        self.sandbox.now = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)
        self.sandbox.feed([mention("Kuon", 5, "r/ps2", now=self.sandbox.now)])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.kuon()["week"], {"checked": "2026-10-05T11:00Z", "median": 14.0})
        self.assertEqual(self.kuon("US")["week"], {"checked": "2026-10-05T11:00Z", "median": 15.0})
        self.sandbox.write("data/prices/2026-10.json", [["2026-10-03T12:00Z", "Kuon", "UK", 4, 10.0, 12.5]])
        self.sandbox.now += timedelta(hours=7)
        self.sandbox.run()
        self.assertNotIn("week", self.kuon(), "nothing from the right days: no change shown")

    def test_early_in_a_month_the_week_before_comes_from_the_month_before(self):
        self.sandbox.write("data/prices/2026-09.json", [["2026-09-29T12:00Z", "Kuon", "UK", 3, 20.0, 25.0]])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.kuon()["week"], {"checked": "2026-09-29T12:00Z", "median": 25.0})
        self.assertNotIn("week", self.kuon("US"), "each site has its own history")
        self.assertEqual(self.sandbox.history("2026-09"), [["2026-09-29T12:00Z", "Kuon", "UK", 3, 20.0, 25.0]],
                         "the month before is only read")

    def test_no_copies_a_week_ago_or_none_now_means_no_change_to_show(self):
        self.sandbox.write("data/prices/2026-09.json", [["2026-09-29T12:00Z", "Kuon", "UK", 0, None, None],
                                                        ["2026-09-29T12:00Z", "Kuon", "US", 3, 20.0, 25.0]])
        self.sandbox.run(FakeHttp(lambda params, headers: page() if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
                                  else two_copies(params, headers)))
        self.assertNotIn("week", self.kuon())
        self.assertNotIn("week", self.kuon("US"))

    def test_a_damaged_month_before_costs_the_changes_not_the_run(self):
        (self.sandbox.data / "prices").mkdir(parents=True, exist_ok=True)
        (self.sandbox.data / "prices" / "2026-09.json").write_text("[not json", encoding="utf-8")
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("week", self.kuon())
        self.assertEqual((self.sandbox.data / "prices" / "2026-09.json").read_text(encoding="utf-8"), "[not json")

    def test_rows_in_another_shape_are_passed_over(self):
        self.sandbox.write("data/prices/2026-09.json", [
            "junk", ["2026-09-29T12:00Z", "Kuon", "UK"], ["yesterday", "Kuon", "UK", 3, 20.0, 25.0],
            ["2026-09-29T12:00Z", "Kuon", "UK", 3, 20.0, True], ["2026-09-29T12:00Z", "Kuon", "UK", 3, 20.0, "25"],
            ["2026-09-29T12:00Z", "Kuon", "US", 3, 20.0, 26.0]])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("week", self.kuon())
        self.assertEqual(self.kuon("US")["week"], {"checked": "2026-09-29T12:00Z", "median": 26.0})

    def test_nine_days_is_the_furthest_back_and_the_same_price_is_kept_as_no_change(self):
        self.sandbox.write("data/prices/2026-09.json", [
            ["2026-09-27T11:59Z", "Kuon", "UK", 3, 20.0, 99.0],    # nine days and a minute: too old
            ["2026-09-27T12:00Z", "Kuon", "US", 3, 20.0, 28.25]])  # nine days exactly: used, same as now
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("week", self.kuon())
        self.assertEqual(self.kuon("US")["week"], {"checked": "2026-09-27T12:00Z", "median": 28.25},
                         "an unchanged price is kept, for the dashboard to say so")

    def test_the_month_before_is_found_on_the_first_of_a_month_and_in_january(self):
        for now, month, row_time in ((datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc), "2026-09", "2026-09-24T12:00Z"),
                                     (datetime(2027, 1, 5, 12, 0, tzinfo=timezone.utc), "2026-12", "2026-12-29T12:00Z")):
            with self.subTest(month=month):
                sandbox = Sandbox(self, feed=[mention("Kuon", 5, "r/ps2", now=now)])
                sandbox.now = now
                sandbox.write(f"data/prices/{month}.json", [[row_time, "Kuon", "UK", 3, 20.0, 25.0]])
                code, printed, fake = sandbox.run()
                self.assertEqual(code, 0, printed)
                self.assertEqual(sandbox.latest["games"]["Kuon"]["UK"]["week"], {"checked": row_time, "median": 25.0})

    def test_the_title_may_be_spelt_another_way_from_one_week_to_the_next(self):
        self.sandbox.write("data/prices/2026-09.json", [["2026-09-29T12:00Z", "KUON", "UK", 3, 20.0, 25.0]])
        self.sandbox.run()
        self.assertEqual(self.kuon()["week"]["median"], 25.0)

    def test_figures_no_browser_can_read_never_reach_the_file(self):
        (self.sandbox.data / "prices").mkdir(parents=True, exist_ok=True)
        (self.sandbox.data / "prices" / "2026-09.json").write_text(
            '[["2026-09-29T12:00Z","Kuon","UK",3,20.0,Infinity],["2026-09-29T12:00Z","Kuon","US",3,20.0,NaN]]', encoding="utf-8")
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        text = (self.sandbox.data / "prices" / "latest.json").read_text(encoding="utf-8")
        self.assertNotIn("Infinity", text)
        self.assertNotIn("NaN", text)

    def test_a_figure_from_a_week_before_goes_when_it_no_longer_holds_and_odd_entries_pass(self):
        latest = {"games": {
            "Kuon": {"UK": {"checked": "2026-10-13T12:00Z", "copies": 2, "median": 30.0,
                            "week": {"checked": "2026-10-06T12:00Z", "median": 1.0}},
                     "US": {"checked": "not a time", "copies": 2, "median": 30.0},
                     "level": "normal"}}}
        rows = [["2026-10-06T12:00Z", 7, "UK", 3, 20.0, 25.0], ["2026-10-06T12:00Z", "Kuon", 7, 3, 20.0, 25.0],
                ["2026-10-06T12:00Z", "Kuon", "US", 3, 20.0, 25.0]]
        ebay_prices.add_week_before(latest, rows)
        self.assertNotIn("week", latest["games"]["Kuon"]["UK"], "no row for it any more: the old figure goes")
        self.assertNotIn("week", latest["games"]["Kuon"]["US"], "a check time that cannot be read gets none")


class QuietTests(unittest.TestCase):
    """On the euro sites a game with no copies (or whose words find none) is asked every 48 hours; US and UK keep their pace."""

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Kuon", 5, "r/ps2")])

    def test_us_and_uk_are_never_slowed_for_empty_games(self):
        self.sandbox.run(FakeHttp())
        first = self.sandbox.latest["games"]["Kuon"]["UK"]
        self.assertEqual(first.get("copies"), 0)
        self.sandbox.now += timedelta(hours=7)
        code, printed, fake = self.sandbox.run()
        self.assertIn("Kuon [UK]", printed, "the UK is never slowed: asked again after 7 hours")
        self.assertIn("Kuon [US]", printed, "the US is never slowed either")
        self.sandbox.now += timedelta(hours=42)
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: two_copies(params, headers)))
        self.assertNotIn("Nothing is due", printed, "after 48 hours it is asked again")
        self.assertGreater(self.sandbox.latest["games"]["Kuon"]["UK"].get("copies", 0), 0)


class MergeSpellingsTests(unittest.TestCase):
    """One spelling stands for a group of spellings of one game; the others are looked at weekly to prove nothing is missed."""

    SAME = {"soul calibur 2": "soulcalibur 2"}

    @staticmethod
    def state(**copies):
        """state(Soul_Calibur_2=(37, 73)) -> that title had 37 copies on the US and 73 on the UK at its last check."""
        return {"games": {title.replace("_", " "): {label: {"checked": "2026-10-06T06:00Z", "copies": n}
                                                    for label, n in zip(("US", "UK"), pair)}
                          for title, pair in copies.items()}}

    def merge(self, games, state, groups=()):
        return ebay_prices.merge_duplicates(games, state, self.SAME, [list(g) for g in groups])

    def test_the_spelling_with_fewer_copies_everywhere_is_dropped_and_the_busier_one_stands(self):
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        kept, dropped, apart = self.merge([a, b], self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(18, 49)))
        self.assertEqual([g["title"] for g in kept], ["Soul Calibur 2"])
        self.assertEqual([(g["title"], k["title"]) for g, k in dropped], [("SoulCalibur II", "Soul Calibur 2")])
        self.assertEqual(apart, [])

    def test_a_spelling_that_finds_more_on_either_site_is_kept_apart(self):
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        kept, dropped, apart = self.merge([a, b], self.state(Soul_Calibur_2=(37, 10), SoulCalibur_II=(18, 49)))
        self.assertEqual(len(kept), 2)
        self.assertFalse(dropped)
        self.assertEqual(apart, ["Soul Calibur 2"], "the busier spelling overall stands, and the other site would lose copies the keeper cannot see")

    def test_a_pinned_game_is_the_keeper_and_a_pinned_game_is_never_dropped(self):
        a, b = game("Soul Calibur 2"), game("SoulCalibur II", pinned=True)
        kept, dropped, _ = self.merge([a, b], self.state(Soul_Calibur_2=(1, 1), SoulCalibur_II=(90, 90)))
        self.assertEqual([(g["title"], k["title"]) for g, k in dropped], [("Soul Calibur 2", "SoulCalibur II")])
        busier = game("Soul Calibur 2")
        kept, dropped, apart = self.merge([busier, b], self.state(Soul_Calibur_2=(90, 90), SoulCalibur_II=(1, 1)))
        self.assertEqual((len(kept), dropped, apart), (2, [], ["Soul Calibur 2"]), "the pinned game stands and is not dropped, even if the other finds more")

    def test_the_weekly_audit_undoes_a_merge_that_loses_copies(self):
        """2026-11-03: SoulCalibur II listed 120 UK copies to Soul Calibur 2's 73, so it is searched again."""
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        state = self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(18, 49))
        audit = {"spellings": {"SoulCalibur II": {"keeper": "Soul Calibur 2",
                                                  "US": {"copies": 101, "keeper_copies": 37},
                                                  "UK": {"copies": 120, "keeper_copies": 73}}}}
        self.assertEqual(ebay_prices.audit_flagged(audit), {"SoulCalibur II"})
        kept, dropped, apart = ebay_prices.merge_duplicates([a, b], state, self.SAME, [], audit)
        self.assertEqual(len(kept), 2)
        self.assertFalse(dropped)
        self.assertEqual(apart, ["SoulCalibur II"])
        # without the audit the same figures merge them, as before
        self.assertEqual(len(ebay_prices.merge_duplicates([game("Soul Calibur 2"), game("SoulCalibur II")], state, self.SAME, [])[1]), 1)

    def test_the_audit_flags_only_a_clear_gap_on_the_us_or_uk(self):
        def flagged(own, keeper, **more):
            row = dict({"copies": own, "keeper_copies": keeper}, **more)
            return bool(ebay_prices.audit_flagged({"spellings": {"X": {"keeper": "Y", "US": row}}}))
        self.assertTrue(flagged(30, 20))                      # 10 more and 1.5 times
        self.assertFalse(flagged(22, 20), "2 more is noise")
        self.assertFalse(flagged(100, 98), "3 more but not half as many again")
        self.assertFalse(flagged(30, 20, unmatched=True), "a search that found nothing says nothing")
        self.assertFalse(flagged(None, 20))
        self.assertFalse(ebay_prices.audit_flagged({}))
        self.assertFalse(ebay_prices.audit_flagged({"spellings": {"X": {"keeper": "Y", "DE": {"copies": 90, "keeper_copies": 1}}}}), "only the US and UK")

    def test_the_limits_match_the_report_tool(self):
        spec = importlib.util.spec_from_file_location("merged_report", ROOT / "tools" / "merged_report.py")
        report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(report)
        self.assertEqual((ebay_prices.MERGED_MORE_COPIES, ebay_prices.MERGED_MORE_RATIO), (report.MORE_COPIES, report.MORE_RATIO))

    def test_soulcalibur_ii_is_pinned_so_both_spellings_are_searched(self):
        watch = json.loads((ROOT / "ebay_watchlist.json").read_text(encoding="utf-8"))
        titles = [row["title"] for row in watch["games"]]
        self.assertIn("SoulCalibur II", titles)
        self.assertLessEqual(len(titles), 100)
        a, b = game("Soul Calibur 2"), game("SoulCalibur II", pinned=True)
        kept, dropped, apart = self.merge([a, b], self.state(Soul_Calibur_2=(37, 73)))
        self.assertEqual((len(kept), dropped), (2, []))

    def test_surging_rare_and_unchecked_games_stay_as_they_are(self):
        state = self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(1, 1))
        for change in ({"level": "surging"}, {"level": "rare"}, {"level": "underrated"}, {"level": "collection"}, {"sites": ["EBAY_GB"]}):
            a, b = game("Soul Calibur 2"), dict(game("SoulCalibur II"), **change)
            kept, dropped, _ = self.merge([a, b], state)
            self.assertFalse(dropped, change)
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        self.assertFalse(self.merge([a, b], {})[1], "with no figures nobody knows which spelling finds more")

    def test_the_watchlists_same_game_lists_join_titles_the_covers_file_does_not(self):
        a, b = game("Project Zero"), game("Fatal Frame")
        kept, dropped, _ = self.merge([a, b], self.state(Project_Zero=(2, 9), Fatal_Frame=(30, 20)), groups=[["Project Zero", "Fatal Frame"]])
        self.assertEqual([(g["title"], k["title"]) for g, k in dropped], [("Project Zero", "Fatal Frame")])

    def test_the_keeper_inherits_mentions_the_faster_level_and_sealed_sites(self):
        a, b = game("Soul Calibur 2", level="dormant"), game("SoulCalibur II", level="staple")
        a["mentions"], b["mentions"], b["sealed_tier"] = 1, 6, ["EBAY_US"]
        kept, dropped, _ = self.merge([a, b], self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(18, 49)))
        self.assertEqual((kept[0]["mentions"], kept[0]["level"], kept[0]["sealed_tier"]), (7, "staple", ["EBAY_US"]))

    def test_a_dropped_spelling_is_looked_at_weekly_on_the_us_and_uk_only_and_marked_merged(self):
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        kept, dropped, _ = self.merge([a, b], self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(18, 49)))
        looks = ebay_prices.audit_lookups(dropped, {}, NOON)
        self.assertEqual([(g["title"], m, g["level"], g["audit"]) for g, m in looks],
                         [("SoulCalibur II", "EBAY_GB", "merged", True), ("SoulCalibur II", "EBAY_US", "merged", True)])
        week = (NOON - timedelta(hours=ebay_prices.MERGED_AUDIT_HOURS - 1)).strftime(ebay_prices.STAMP_FORMAT)
        old = {"spellings": {"SoulCalibur II": {"UK": {"checked": week}, "US": {"checked": week}}}}
        self.assertEqual(ebay_prices.audit_lookups(dropped, old, NOON), [], "not yet a week")
        self.assertEqual(len(ebay_prices.audit_lookups(dropped, old, NOON + timedelta(hours=2))), 2)

    def test_the_audit_file_holds_numbers_beside_the_keepers_and_forgets_spellings_no_longer_merged(self):
        a, b = game("Soul Calibur 2"), game("SoulCalibur II")
        _, dropped, _ = self.merge([a, b], self.state(Soul_Calibur_2=(37, 73), SoulCalibur_II=(18, 49)))
        result = {"status": "ok", "counted": 5, "on_ebay": 9, "truncated": False, "median": 20.0, "lowest": 10.0}
        latest = {"games": {"Soul Calibur 2": {"US": {"copies": 37, "median": 25.0}}}}
        old = {"spellings": {"Gone Game": {"US": {"checked": "x"}}}}
        audit = ebay_prices.update_audit(old, dropped, [(dict(dropped[0][0], level="merged", audit=True), "EBAY_US", result)], latest, NOON)
        self.assertEqual(list(audit["spellings"]), ["SoulCalibur II"])
        row = audit["spellings"]["SoulCalibur II"]
        self.assertEqual((row["keeper"], row["US"]["copies"], row["US"]["keeper_copies"], row["US"]["keeper_median"]),
                         ("Soul Calibur 2", 5, 37, 25.0))
        self.assertNotIn("UK", row)


class MergeRunTests(unittest.TestCase):
    """The whole job with two spellings of one game: one is searched, the other is looked at weekly into audit.json."""

    def setUp(self):
        self.box = Sandbox(self, feed=[mention("Silent Hill 2", 50, "A"), mention("Silent Hill 2", 120, "A"),
                                       mention("Silent Hill 3", 60, "A"), mention("Silent Hill 3", 130, "A")])
        self.box.write("covers.json", {"same": {"silent hill 3": "silent hill 2"}})
        stamp = (NOON - timedelta(hours=40)).strftime(ebay_prices.STAMP_FORMAT)
        figures = lambda n: {label: {"checked": stamp, "copies": n, "lowest": 5.0, "median": 9.0} for label in ("US", "UK")}   # noqa: E731
        self.box.write("data/prices/latest.json", {"currencies": {"US": "USD", "UK": "GBP"},
                                                   "games": {"Silent Hill 2": dict(figures(50), level="normal", mentions=2),
                                                             "Silent Hill 3": dict(figures(10), level="normal", mentions=2)}})
        self.box.write("data/prices/2026-10.json", [])

    def test_only_the_busier_spelling_is_searched_and_kept_in_latest(self):
        code, printed, fake = self.box.run()
        self.assertEqual(code, 0, printed)
        asked = {search["params"]["q"].replace(" ps2", "") for search in fake.searches}
        self.assertIn("silent hill 2", asked)
        self.assertIn("silent hill 3", asked, "the dropped spelling is looked at once, as its weekly audit")
        self.assertIn("Spellings of one game: 1 merged", printed)
        self.assertNotIn("Silent Hill 3", self.box.latest["games"], "the dashboard shows it the keeper's figure instead")
        audit = json.loads((self.box.data / "prices" / "audit.json").read_text(encoding="utf-8"))
        row = audit["spellings"]["Silent Hill 3"]
        self.assertEqual((row["keeper"], row["US"]["copies"], row["UK"]["copies"]), ("Silent Hill 2", 2, 2))
        self.assertTrue(all("checked" in row[label] and "title" not in row[label] for label in ("US", "UK")))

    def test_the_second_run_does_not_look_again_for_a_week(self):
        self.box.run()
        self.box.now = NOON + timedelta(hours=30)
        code, printed, fake = self.box.run()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("silent hill 3", {search["params"]["q"].replace(" ps2", "") for search in fake.searches})


class CheaperChecksTests(unittest.TestCase):
    """2026-10-30: cheap common copies wait 48 hours, quiet games are looked at weekly on the euro sites, steady limits are wider."""

    @staticmethod
    def stamp(hours):
        return (NOON - timedelta(hours=hours)).strftime(ebay_prices.STAMP_FORMAT)

    def state(self, title, hours, **figures):
        return {"games": {title: {label: dict({"checked": self.stamp(hours)}, **figures) for label in ("US", "UK", "DE")}}}

    def due(self, entry, state):
        return [market for _, market in ebay_prices.due_lookups([entry], state, NOON)]

    def test_a_cheap_common_game_waits_48_hours_on_the_us_and_uk_and_is_marked_steady(self):
        entry = game("Kuon")
        state = self.state("Kuon", 30, copies=40, median=6.0)
        self.assertEqual(self.due(entry, state), [])
        self.assertEqual(sorted(entry["steady_on"]), ["UK", "US"])
        self.assertEqual(sorted(self.due(game("Kuon"), self.state("Kuon", 49, copies=40, median=6.0))), ["EBAY_GB", "EBAY_US"])

    def test_a_dearer_or_scarcer_game_keeps_its_normal_clock(self):
        for figures in (dict(copies=40, median=12.0), dict(copies=19, median=6.0), dict(copies=40, median=None), dict(unmatched=True)):
            entry = game("Kuon")
            self.assertEqual(sorted(self.due(entry, self.state("Kuon", AFTER, **figures))), ["EBAY_GB", "EBAY_US"], figures)

    def test_pinned_and_surging_games_are_never_slowed_that_way(self):
        for change in ({"pinned": True}, {"level": "surging"}):
            entry = dict(game("Kuon"), **change)
            self.assertEqual(sorted(self.due(entry, self.state("Kuon", AFTER, copies=40, median=6.0))), ["EBAY_GB", "EBAY_US"], change)

    def test_a_quiet_game_is_looked_up_weekly_on_a_euro_site_and_marked_slow(self):
        free = {market_id: dict(market, min_every_hours=0) for market_id, market in EXTRA_SITES.items()}
        patcher = mock.patch.dict(ebay_prices.MARKETS, free)
        patcher.start()
        self.addCleanup(patcher.stop)
        entry = game("Kuon", level="dormant")
        state = self.state("Kuon", 100, copies=5, median=30.0)
        self.assertNotIn("EBAY_DE", self.due(entry, state))
        self.assertIn("DE", entry["slow_on"])
        self.assertIn("EBAY_DE", self.due(game("Kuon", level="dormant"), self.state("Kuon", 170, copies=5, median=30.0)))
        normal = game("Kuon")
        self.assertIn("EBAY_DE", self.due(normal, self.state("Kuon", 100, copies=5, median=30.0)))
        self.assertEqual(normal["slow_on"], [])

    def test_the_figure_of_a_slow_pair_carries_the_mark(self):
        entry = game("Kuon", level="dormant")
        entry["slow_on"], entry["steady_on"] = ["DE"], []
        result = {"status": "ok", "counted": 5, "lowest": 8.0, "median": 10.0, "truncated": False,
                  "median_postage": None, "fetched": 5, "on_ebay": 5}
        with mock.patch.dict(ebay_prices.MARKETS, EXTRA_SITES):
            latest, _ = ebay_prices.update_records({}, [entry], {"results": [(entry, "EBAY_DE", result)], "searches": 1}, NOON)
        self.assertIs(latest["games"]["Kuon"]["DE"]["slow"], True)

    def test_the_steady_limits_are_the_wider_ones(self):
        self.assertEqual((ebay_prices.STEADY_MIN_COPIES, ebay_prices.STEADY_PRICE_RANGE, ebay_prices.STEADY_COPIES_RANGE), (20, 0.15, 0.40))
        rows = [(NOON - timedelta(days=d), 25 + d, 10.0 + d * 0.2) for d in range(5, -1, -1)]
        self.assertTrue(ebay_prices.is_steady(rows, NOON))
        self.assertFalse(ebay_prices.is_steady([(w, 15, m) for w, _, m in rows], NOON), "under 20 copies is not steady")


class QuietEuroTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": DE})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_german_pair_waits_72_hours_whether_stocked_or_empty(self):
        stamp = lambda hours: (NOON - timedelta(hours=hours)).strftime(ebay_prices.STAMP_FORMAT)   # noqa: E731
        for record, hours, due in (({"copies": 0}, 30, False), ({"copies": 0}, 49, False), ({"copies": 0}, 73, True),
                                   ({"copies": 3}, 49, False), ({"copies": 3}, 73, True), ({"unmatched": True}, 30, False)):
            entry = game("Kuon")
            state = {"games": {"Kuon": {"DE": dict(record, checked=stamp(hours))}}}
            got = "EBAY_DE" in [m for _, m in ebay_prices.due_lookups([entry], state, NOON)]
            self.assertEqual(got, due, (record, hours))


class UnderratedPricingTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Sandbox(self, feed=[])
        self.sandbox.write("underrated.json", {"games": [{"title": "Okami"}, {"title": "Kuon"}, {"title": "No Such Game"},
                                                           {"title": "Black"}]})

    def test_untracked_games_are_priced_daily_on_the_us_and_uk_only(self):
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertEqual(asked, {("EBAY_US", "okami"), ("EBAY_GB", "okami"), ("EBAY_US", "kuon"), ("EBAY_GB", "kuon")})
        entry = self.sandbox.latest["games"]["Okami"]
        self.assertEqual((entry["level"], entry["sites"]), ("underrated", ["US", "UK"]))
        self.assertIn("2 underrated", printed)
        self.assertIn("Left out, on the Underrated page but not priced", printed)
        self.assertIn("No Such Game", printed)
        self.sandbox.now = NOON + timedelta(hours=7)
        code, printed, fake = self.sandbox.run()
        self.assertEqual(fake.searches, [], "not again the same day")
        self.sandbox.now = NOON + timedelta(hours=25)
        code, printed, fake = self.sandbox.run()
        self.assertEqual(len(fake.searches), 4, "the next day")

    def test_a_game_the_feed_tracks_keeps_its_own_level(self):
        box = Sandbox(self, feed=[mention("Okami", 5, "r/ps2")])
        box.write("underrated.json", {"games": [{"title": "Okami"}]})
        box.run()
        self.assertEqual(box.latest["games"]["Okami"]["level"], "normal")
        self.assertNotIn("sites", box.latest["games"]["Okami"])

    def test_a_missing_or_broken_file_prices_nothing_and_stops_nothing(self):
        (self.sandbox.root / "underrated.json").write_text("{nope", encoding="utf-8")
        self.assertEqual(ebay_prices.load_underrated(self.sandbox.root / "underrated.json"), [])
        self.assertEqual(ebay_prices.load_underrated(self.sandbox.root / "absent.json"), [])


class CollectionPricingTests(unittest.TestCase):
    """The games in people's collections (the crowd service's /api/wanted) are priced daily on the US and UK."""

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Okami", 5, "r/ps2")])

    def run_with(self, names):
        fake = FakeHttp(two_copies)
        fake.wanted = names
        code, printed, fake = self.sandbox.run(fake)
        self.assertEqual(code, 0, printed)
        return printed, fake

    def test_a_collected_game_nobody_else_tracks_is_priced_on_the_us_and_uk(self):
        printed, fake = self.run_with(["kuon", "okami", "not a game in the library", "black"])
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertIn(("EBAY_US", "kuon"), asked)
        self.assertIn(("EBAY_GB", "kuon"), asked)
        entry = self.sandbox.latest["games"]["Kuon"]
        self.assertEqual((entry["level"], entry["sites"]), ("collection", ["US", "UK"]))
        self.assertEqual(self.sandbox.latest["games"]["Okami"]["level"], "normal", "a game the feed names keeps its own level")
        self.assertNotIn("Black", self.sandbox.latest["games"], "an ordinary one-word name is still not priced")
        self.assertIn("1 collection", printed)

    NEW_FILTER = "1000|1500|1750"

    def sealed_answer(self, params, headers):
        if self.NEW_FILTER in params.get("filter", ""):
            currency = "GBP" if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" else "USD"
            return page(listing("Kuon PS2 Factory Sealed", 300.0, currency=currency, item_id=7, condition="New"),
                        listing("Kuon (PS2) brand new", 340.0, currency=currency, item_id=8, condition="New"))
        return two_copies(params, headers)

    def test_a_sealed_game_is_due_on_its_own_and_first_and_only_while_the_day_has_room(self):
        game = {"key": "kuon", "title": "Kuon", "level": "normal", "pinned": False, "search": "kuon", "sealed_tier": ["EBAY_US", "EBAY_GB"]}
        other = {"key": "okami", "title": "Okami", "level": "normal", "pinned": False, "search": "okami"}
        now = NOON
        stamp = now.strftime("%Y-%m-%dT%H:%MZ")
        state = {"games": {k: {s: {"checked": stamp} for s in ("US", "UK", "DE", "FR", "IT", "ES")} for k in ("kuon", "okami")}}
        due = ebay_prices.due_lookups([other, game], state, now)
        self.assertEqual(sorted((g["key"], m) for g, m in due), [("kuon", "EBAY_GB"), ("kuon", "EBAY_US")], "just checked, yet sealed is due")
        flagged = {"key": "kuon", "title": "Kuon", "level": "normal", "kind": "game"}
        ebay_prices.mark_sealed([flagged], ["Kuon"], {}, now, room=0)
        self.assertNotIn("sealed_tier", flagged, "no room, no flag")

    def test_a_game_held_sealed_gets_a_search_for_new_copies_on_the_us_and_uk_once_a_day(self):
        fake = FakeHttp(self.sealed_answer)
        fake.wanted, fake.sealed = ["kuon", "okami"], ["kuon"]
        code, printed, fake = self.sandbox.run(fake)
        self.assertEqual(code, 0, printed)
        new = [c for c in fake.searches if self.NEW_FILTER in c["params"].get("filter", "")]
        self.assertEqual(sorted(c["headers"]["X-EBAY-C-MARKETPLACE-ID"] for c in new), ["EBAY_GB", "EBAY_US"])
        self.assertTrue(all(c["params"]["q"].startswith("kuon") for c in new), "only the sealed game")
        us = self.sandbox.latest["games"]["Kuon"]["US"]
        self.assertEqual(us["new"], {"copies": 2, "lowest": 300.0, "median": 320.0})
        self.assertEqual(us["copies"], 2, "the used figures never include them")
        self.assertIn("new_checked", us)
        self.assertNotIn("new_checked", self.sandbox.latest["games"]["Okami"]["US"])
        # Four hours later the lookups are not due again, and nor are the new copies.
        self.sandbox.now = NOON + timedelta(hours=13)
        fake2 = FakeHttp(self.sealed_answer)
        fake2.wanted, fake2.sealed = ["kuon", "okami"], ["kuon"]
        self.sandbox.run(fake2)
        self.assertFalse([c for c in fake2.searches if self.NEW_FILTER in c["params"].get("filter", "")],
                         "asked within 24 hours")
        self.assertIn("new", self.sandbox.latest["games"]["Kuon"]["US"], "the last answer is kept")
        self.sandbox.now = NOON + timedelta(hours=26)
        fake3 = FakeHttp(self.sealed_answer)
        fake3.wanted, fake3.sealed = ["kuon", "okami"], ["kuon"]
        self.sandbox.run(fake3)
        self.assertEqual(len([c for c in fake3.searches if self.NEW_FILTER in c["params"].get("filter", "")]), 2)

    def test_new_copies_are_only_searched_while_the_day_has_room(self):
        self.sandbox.write("data/prices/latest.json", {"searches": {"day": "2026-10-06", "used": 4100}, "games": {}})
        fake = FakeHttp(self.sealed_answer)
        fake.wanted, fake.sealed = ["kuon"], ["kuon"]
        code, printed, fake = self.sandbox.run(fake)
        self.assertEqual(code, 0, printed)
        self.assertTrue(fake.searches, "the ordinary lookups still go ahead")
        self.assertFalse([c for c in fake.searches if self.NEW_FILTER in c["params"].get("filter", "")])
        self.assertNotIn("new_checked", self.sandbox.latest["games"]["Kuon"]["US"])

    def test_an_older_service_without_the_sealed_list_changes_nothing(self):
        fake = FakeHttp(self.sealed_answer)
        fake.wanted = ["kuon"]
        original = fake.send
        fake.send = lambda url, headers, body=None: ((200, json.dumps({"games": ["kuon"]})) if url == ebay_prices.WANTED_URL
                                                      else original(url, headers, body))
        code, printed, fake = self.sandbox.run(fake)
        self.assertEqual(code, 0, printed)
        self.assertFalse([c for c in fake.searches if self.NEW_FILTER in c["params"].get("filter", "")])

    def test_the_request_carries_no_key_and_asks_for_names_only(self):
        _, fake = self.run_with(["kuon"])
        self.assertEqual(len(fake.wanted_calls), 1)
        call = fake.wanted_calls[0]
        self.assertEqual(call["url"], ebay_prices.WANTED_URL)
        self.assertIsNone(call["body"])
        self.assertNotIn(TOKEN, json.dumps(call))
        self.assertNotIn("Authorization", call["headers"])

    def test_a_game_on_the_never_list_is_left_out(self):
        box = Sandbox(self, never=["Kuon"], feed=[])
        fake = FakeHttp(two_copies)
        fake.wanted = ["kuon", "okami"]
        box.run(fake)
        self.assertNotIn("Kuon", box.latest["games"])
        self.assertEqual(box.latest["games"]["Okami"]["level"], "collection")

    def test_an_unreadable_list_adds_nothing_and_stops_nothing(self):
        for answer in ((500, "oops"), (200, "not json"), (200, {"games": "nope"}), (200, {})):
            fake = FakeHttp(two_copies)
            fake.send_wanted = answer
            original = fake.send
            fake.send = lambda url, headers, body=None, original=original, answer=answer: (
                (answer[0], answer[1] if isinstance(answer[1], str) else json.dumps(answer[1])) if url == ebay_prices.WANTED_URL
                else original(url, headers, body))
            code, printed, fake = self.sandbox.run(fake)
            self.assertEqual(code, 0, printed)
            self.assertIn("could not be read", printed)
            self.assertNotIn("Kuon", self.sandbox.latest["games"])

    def test_the_names_are_the_dashboards_price_keys(self):
        library = {"kuon": "Kuon", "final fantasy x 2": "Final Fantasy X-2", "tekken 5": "Tekken 5"}
        titles = ebay_prices.collection_titles(["final fantasy 10 2", "kuon", "kuon", "x"], library, set())
        self.assertEqual(titles, ["Kuon"], "only a name search_terms() gives a library title counts, once")
        self.assertEqual(ebay_prices.collection_titles(["tekken 5"], library, {"tekken 5"}), [])


class WatchedGameTests(unittest.TestCase):
    """A mention of a game on the Rarest or Underrated page has it looked up again, whatever its clock."""

    def entry(self, level, watch=True, mentioned=None):
        item = game("Okami", level=level)
        item.update({"watch": watch, "latest_mention": mentioned, "sites": ["EBAY_US", "EBAY_GB", "EBAY_DE"]})
        return item

    def due(self, item, hours_since_check, label_checked="UK"):
        stamp = (NOON - timedelta(hours=hours_since_check)).strftime(ebay_prices.STAMP_FORMAT)
        state = {"games": {"Okami": {label_checked: {"checked": stamp, "copies": 3}}}}
        return [m for _, m in ebay_prices.due_lookups([item], state, NOON)]

    def test_rare_games_are_checked_every_12_hours_but_consoles_and_editions_daily(self):
        self.assertEqual(ebay_prices.CHECK_EVERY_HOURS["rare"], 12)
        self.assertIn("EBAY_GB", self.due(self.entry("rare"), 13))
        self.assertNotIn("EBAY_GB", self.due(self.entry("rare"), 11))
        console = self.entry("rare")
        console["kind"] = "console"
        self.assertNotIn("EBAY_GB", self.due(console, 13))
        self.assertIn("EBAY_GB", self.due(console, 25))

    def test_a_new_mention_brings_the_next_check_forward_on_the_first_two_sites(self):
        mentioned = NOON - timedelta(hours=1)
        self.assertIn("EBAY_GB", self.due(self.entry("underrated", mentioned=mentioned), 3))
        self.assertNotIn("EBAY_GB", self.due(self.entry("underrated", mentioned=NOON - timedelta(hours=5)), 3),
                         "a mention before the last check is not new")
        self.assertNotIn("EBAY_GB", self.due(self.entry("underrated", watch=False, mentioned=mentioned), 3))
        self.assertNotIn("EBAY_GB", self.due(self.entry("underrated", mentioned=mentioned), 0.2),
                         "never twice within the hour")

    def test_a_mention_does_not_hurry_a_euro_site(self):
        stamp = (NOON - timedelta(hours=3)).strftime(ebay_prices.STAMP_FORMAT)
        item = self.entry("underrated", mentioned=NOON - timedelta(hours=1))
        state = {"games": {"Okami": {"DE": {"checked": stamp, "copies": 3}}}}
        with mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": DE}):
            self.assertNotIn("EBAY_DE", [m for _, m in ebay_prices.due_lookups([item], state, NOON)])


class RareListTests(unittest.TestCase):
    """The Rarest page: each list priced once a day on its own region's site only."""

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Silent Hill 2", 5, "r/ps2")])

    def lists(self, pal=(), us=()):
        self.sandbox.write("rare_games.json", {"lists": {"PAL": list(pal), "US": list(us)}})

    def test_without_the_file_nothing_changes(self):
        self.assertEqual(ebay_prices.load_rare(self.sandbox.root / "rare_games.json"), ([], []))
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertNotIn("rare", self.sandbox.latest)
        self.assertNotIn("Rarest", printed)

    def test_a_broken_file_or_entry_is_left_out_and_named_but_never_stops_the_run(self):
        (self.sandbox.root / "rare_games.json").write_text("{not json", encoding="utf-8")
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertIn("Rarest page, left out: rare_games.json cannot be read", printed)
        self.assertEqual(self.sandbox.latest["games"]["Silent Hill 2"]["UK"]["copies"], 2, "the other games are priced")
        self.lists(pal=[{"title": ""}, {"title": "Gun Club", "exclude": "nra"}, {"title": "Kuon"}])
        entries, problems = ebay_prices.load_rare(self.sandbox.root / "rare_games.json")
        self.assertEqual([entry["title"] for entry in entries], ["Kuon"])
        self.assertEqual(len(problems), 2, problems)
        self.sandbox.write("rare_games.json", {"lists": {"EU": []}})
        self.assertEqual(ebay_prices.load_rare(self.sandbox.root / "rare_games.json")[0], [])

    def test_each_list_is_priced_on_its_own_site_once_a_day(self):
        self.lists(pal=[{"rank": 1, "title": "Sengoku Anthology"}, {"rank": 2, "title": "Kuon"}],
                   us=[{"rank": 1, "title": "Kuon"}, {"rank": 2, "title": "Chulip"}])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertIn(("EBAY_GB", "sengoku anthology"), asked)
        self.assertNotIn(("EBAY_US", "sengoku anthology"), asked, "a PAL rarity is not looked for in America")
        self.assertIn(("EBAY_US", "chulip"), asked)
        self.assertNotIn(("EBAY_GB", "chulip"), asked)
        self.assertTrue({("EBAY_GB", "kuon"), ("EBAY_US", "kuon")} <= asked, "on both lists: both sites")
        self.assertEqual(sum(1 for site, q in asked if q == "kuon"), 2, "and once each")
        latest = self.sandbox.latest
        self.assertEqual(latest["rare"], {"PAL": {"Sengoku Anthology": "Sengoku Anthology", "Kuon": "Kuon"},
                                          "US": {"Kuon": "Kuon", "Chulip": "Chulip"}})
        sengoku = latest["games"]["Sengoku Anthology"]
        self.assertEqual((sengoku["level"], sengoku["sites"], sengoku["UK"]["copies"]), ("rare", ["UK"], 2))
        self.assertNotIn("US", sengoku)
        self.assertEqual(latest["games"]["Kuon"]["sites"], ["US", "UK"])
        self.assertIn("Rarest page: 4 entries, 2 PAL, 2 US; 3 of the games are priced for it alone.", printed)
        self.assertIn(["2026-10-06T12:00Z", "Sengoku Anthology", "UK", 2, 24.99, 28.25], self.sandbox.history())

        self.sandbox.now = NOON + timedelta(hours=7)
        code, printed, fake = self.sandbox.run()
        self.assertFalse({call["params"]["q"] for call in fake.searches} & {"sengoku anthology", "kuon", "chulip"},
                         "not again the same day")
        self.assertEqual(self.sandbox.latest["rare"]["PAL"]["Kuon"], "Kuon", "the lists stay in the file between checks")
        self.sandbox.now = NOON + timedelta(hours=24)
        code, printed, fake = self.sandbox.run()
        self.assertIn("sengoku anthology", {call["params"]["q"] for call in fake.searches}, "the next day")

    def test_a_rare_games_new_and_sealed_copies_are_counted_apart_on_its_lists_site(self):
        self.lists(pal=[{"rank": 1, "title": "Kuon"}], us=[])
        def answer(params, headers):
            if "1000|1500|1750" in params.get("filter", ""):
                return page(listing("Kuon PS2 PAL Factory Sealed", 800.0, currency="GBP", item_id=7, condition="New"),
                            listing("Kuon (PS2) brand new", 950.0, currency="GBP", item_id=8, condition="New"))
            if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" and params["q"].startswith("kuon"):
                return page()      # no used copy for sale
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        uk = self.sandbox.latest["games"]["Kuon"]["UK"]
        self.assertEqual((uk["copies"], uk["new"]), (0, {"copies": 2, "lowest": 800.0, "median": 875.0}))
        new_searches = [c for c in fake.searches if "1000|1500|1750" in c["params"].get("filter", "")]
        self.assertTrue(new_searches and all(c["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" for c in new_searches),
                        "only on the list's own site")
        for call in new_searches:
            self.assertNotIn("conditionIds:{2750", call["params"]["filter"], "never mixed with the used search")
        self.assertIn("2 new or sealed", printed)
        listed = [row for row in self.sandbox.snapshot["games"] if row["title"] == "Kuon"][0]["markets"]["EBAY_GB"]["new"]
        self.assertEqual(listed["counted"], 2, "the listings themselves go to the latest-run file only")
        self.assertNotIn("Sealed", json.dumps(self.sandbox.latest))

    def test_with_no_used_copy_at_home_a_rare_game_gets_a_figure_from_abroad_kept_apart(self):
        self.lists(pal=[{"rank": 1, "title": "Kuon"}], us=[])
        def answer(params, headers):
            if "1000|1500|1750" in params.get("filter", ""):
                return page()
            if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" and params["q"].startswith("kuon"):
                if "itemLocationCountry" in params.get("filter", ""):
                    return page()      # none located in the UK
                return page(listing("Kuon PS2 PAL", 400.0, currency="GBP", item_id=11),
                            listing("Kuon PS2 PAL boxed", 500.0, currency="GBP", item_id=12),
                            listing("Kuon PS2 NTSC USA", 300.0, currency="GBP", item_id=13))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        uk = self.sandbox.latest["games"]["Kuon"]["UK"]
        self.assertEqual((uk["copies"], uk["median"]), (0, None), "the UK figure itself stays empty")
        self.assertEqual(uk["abroad"], {"copies": 2, "lowest": 400.0, "median": 450.0}, "the American disc is still left out")
        self.assertIn("2 from abroad", printed)
        self.assertFalse([row for row in self.sandbox.history() if row[1] == "Kuon" and row[2] == "UK" and row[3]],
                         "nothing from abroad reaches the history")

    def test_a_game_that_is_not_on_the_rarest_lists_gets_no_second_look(self):
        self.lists(pal=[{"rank": 1, "title": "Kuon"}])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        silent_hill = [c for c in fake.searches if c["params"]["q"] == "silent hill 2"]
        self.assertTrue(silent_hill)
        self.assertFalse(any("1000|1500|1750" in c["params"].get("filter", "") for c in silent_hill))
        self.assertNotIn("new", self.sandbox.latest["games"]["Silent Hill 2"]["UK"])

    def test_a_game_the_feed_tracks_and_a_rare_list_names_still_gets_the_second_look_on_the_lists_site_only(self):
        # Kuon, 2026-10-15: tracked by the feed, so its lookup was reused and the second look was skipped.
        self.lists(pal=[{"rank": 1, "title": "Silent Hill 2"}], us=[])
        def answer(params, headers):
            if "1000|1500|1750" in params.get("filter", ""):
                return page(listing("Silent Hill 2 PS2 PAL brand new", 120.0, currency="GBP", item_id=9, condition="New"))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        games = self.sandbox.latest["games"]["Silent Hill 2"]
        self.assertEqual(games["level"], "normal", "still the feed's game, priced on both sites")
        self.assertEqual(games["UK"]["new"]["copies"], 1)
        self.assertEqual(games["UK"]["copies"], 2, "the used figures are untouched")
        self.assertNotIn("new", games["US"], "not on the other site")
        new_searches = [c for c in fake.searches if "1000|1500|1750" in c["params"].get("filter", "")]
        self.assertTrue(new_searches and all(c["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" for c in new_searches))

    def test_sealed_titles_count_as_new_copies_but_never_as_used_ones(self):
        market = ebay_prices.MARKETS["EBAY_GB"]
        game = {"title": "Kuon", "search": "kuon", "queries": ["kuon"], "exclude": [], "require": [], "allow": [], "siblings": []}
        item = listing("Kuon PS2 PAL Factory Sealed", 800.0, currency="GBP", item_id=7)
        self.assertEqual(ebay_prices.reject_reason(item, game, market, False), "graded_or_sealed")
        self.assertIsNone(ebay_prices.reject_reason(item, game, market, False, sealed_ok=True))

    def test_the_main_search_is_unchanged_by_the_new_look(self):
        url = ebay_prices.search_url("EBAY_GB", "kuon")
        self.assertIn("conditionIds", url)
        self.assertNotIn("1000", url)

    def test_a_game_the_feed_already_tracks_is_not_looked_up_twice(self):
        self.lists(pal=[{"rank": 1, "title": "Silent Hill 2"}, {"rank": 2, "title": "Project Zero 2", "search": "project zero 2"}],
                   us=[{"rank": 1, "title": "Silent Hill 2"}])
        self.sandbox.write("ebay_watchlist.json", {"games": [], "never": [], "regional_names": {"UK": [{"from": "Fatal Frame", "to": "Project Zero"}]}})
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["Fatal Frame 2"])
        self.sandbox.feed([mention("Silent Hill 2", 5, "r/ps2"), mention("Fatal Frame 2", 4, "r/ps2")])
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        # The used lookups: the second look for new copies (its own condition filter) is another search by design.
        queries = [(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches
                   if "1000|1500|1750" not in call["params"].get("filter", "")]
        self.assertEqual(queries.count(("EBAY_GB", "silent hill 2")), 1)
        self.assertEqual(queries.count(("EBAY_GB", "project zero 2")), 1, "the UK name the feed's game is searched under")
        latest = self.sandbox.latest
        self.assertEqual(latest["rare"]["PAL"], {"Silent Hill 2": "Silent Hill 2", "Project Zero 2": "Fatal Frame 2"})
        self.assertNotIn("sites", latest["games"]["Silent Hill 2"], "still priced on both sites")
        self.assertEqual(latest["games"]["Silent Hill 2"]["level"], "normal")
        self.assertNotIn("Project Zero 2", latest["games"])

    def test_the_other_regions_name_never_borrows_a_game_searched_under_that_name(self):
        self.lists(pal=[{"rank": 1, "title": "Kaido Racer 2", "other_title": "Tokyo Xtreme Racer: Drift 2"}])
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["Tokyo Xtreme Racer: Drift 2"])
        self.sandbox.feed([mention("Tokyo Xtreme Racer: Drift 2", 4, "r/ps2")])
        code, printed, fake = self.sandbox.run()
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertIn(("EBAY_GB", "kaido racer 2"), asked)
        self.assertEqual(self.sandbox.latest["rare"]["PAL"], {"Kaido Racer 2": "Kaido Racer 2"})

    def test_an_edition_needs_its_own_words_and_is_never_the_ordinary_game(self):
        self.lists(us=[{"rank": 1, "title": "Scarface: The World Is Yours Collector's Edition", "search": "scarface",
                        "require": ["collectors"]},
                       {"rank": 2, "title": "Shin Megami Tensei: Persona 3", "search": "persona 3", "exclude": ["fes"]}])
        self.sandbox.feed([mention("Scarface", 3, "r/ps2")])
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["Scarface"])

        def answer(params, headers):
            if params["q"] == "scarface collectors":
                return page(listing("Scarface The World Is Yours Collector's Edition PS2", 120, item_id=1),
                            listing("Scarface PS2 complete", 9, item_id=2))
            if params["q"] == "persona 3":
                return page(listing("Shin Megami Tensei Persona 3 PS2", 60, item_id=3),
                            listing("Persona 3 FES PS2", 40, item_id=4))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        games = self.sandbox.latest["games"]
        edition = games["Scarface: The World Is Yours Collector's Edition"]
        self.assertEqual((edition["US"]["copies"], edition["US"]["median"]), (1, 120.0))
        self.assertEqual(games["Shin Megami Tensei: Persona 3"]["US"]["median"], 60.0, "FES is left out")
        self.assertEqual(self.sandbox.latest["rare"]["US"]["Scarface: The World Is Yours Collector's Edition"],
                         "Scarface: The World Is Yours Collector's Edition")
        self.assertEqual(games["Scarface"]["US"]["copies"], 2, "the ordinary game keeps its own figures")
        self.assertNotIn("120", "\n".join(line for line in printed.splitlines() if "Rarest" in line))

    def test_a_game_on_both_lists_leaves_out_what_either_list_leaves_out(self):
        self.lists(pal=[{"rank": 1, "title": "Wild Arms 5"}],
                   us=[{"rank": 1, "title": "Wild Arms 5", "exclude": ["anniversary"]}])

        def answer(params, headers):
            currency = "GBP" if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" else "USD"
            return page(listing("Wild Arms 5 PS2", 50, currency=currency, item_id=1),
                        listing("Wild Arms 5 10th Anniversary Edition PS2", 150, currency=currency, item_id=2))
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        entry = self.sandbox.latest["games"]["Wild Arms 5"]
        self.assertEqual(entry["sites"], ["US", "UK"])
        self.assertEqual((entry["US"]["copies"], entry["UK"]["copies"]), (1, 1))

    def test_a_one_word_name_that_is_an_ordinary_word_is_not_priced(self):
        self.lists(pal=[{"title": "Obscure"}, {"title": "Kuon"}, {"title": "Obscure Edition", "search": "obscure", "require": ["edition"]}])
        entries, problems = ebay_prices.load_rare(self.sandbox.root / "rare_games.json")
        self.assertEqual([entry["title"] for entry in entries], ["Kuon", "Obscure Edition"])
        self.assertEqual(problems, ['PAL "Obscure": not priced, "obscure" is an ordinary word'])
        game_ = dict(game("Obscure Edition", search="obscure"), require=["edition"])
        self.assertEqual(ebay_prices.reject_reason(listing("Kuon PS2 PAL rare obscure horror game", 300, "GBP"), game_, GB, False), "other_game")

    def test_an_edition_may_come_with_an_art_book_or_a_plush(self):
        self.lists(us=[{"rank": 1, "title": "Raiho Special Edition", "search": "king abaddon", "require": ["raiho"],
                        "allow": ["plush", "art book"]},
                       {"rank": 2, "title": "Wrong Thing", "allow": ["anything goes"]}])
        entries, problems = ebay_prices.load_rare(self.sandbox.root / "rare_games.json")
        self.assertEqual(len(problems), 1, "only junk phrases can be allowed")
        raiho = dict(game("Raiho Special Edition", search="king abaddon"), require=["raiho"], allow=entries[0]["allow"])
        plush = listing("Devil Summoner 2 Raidou Kuzunoha vs King Abaddon Raiho Edition w/ Plush PS2", 150)
        self.assertIsNone(ebay_prices.reject_reason(plush, raiho, US, False))
        self.assertEqual(ebay_prices.reject_reason(plush, dict(raiho, allow=[]), US, False), "not_a_copy")
        self.assertEqual(ebay_prices.reject_reason(listing("King Abaddon Raiho Edition strategy guide PS2", 20), raiho, US, False),
                         "not_a_copy", "what is not allowed still leaves a listing out")
        self.assertEqual(ebay_prices.reject_reason(listing("King Abaddon Raiho Edition Plush only PS2", 20), raiho, US, False),
                         "not_a_copy", "the extra on its own is not a copy")
        for title in ("Raiho Edition King Abaddon + Art Book PS2", "King Abaddon Raiho Edition, includes the plush, PS2",
                      "King Abaddon Raiho Edition & plush PS2"):
            self.assertIsNone(ebay_prices.reject_reason(listing(title, 150), raiho, US, False), title)

    def test_fifa_13_is_never_another_years_fifa(self):
        entries, _ = ebay_prices.load_rare(ROOT / "rare_games.json")
        fifa = next(entry for entry in entries if entry["title"] == "FIFA Soccer 13")
        game_ = dict(game("FIFA Soccer 13", search="fifa"), require=fifa["require"], exclude=fifa["exclude"])
        for title, reason in (("FIFA Soccer 13 (Sony PlayStation 2, 2012) CIB", None), ("FIFA 13 PS2 Legacy Edition", None),
                              ("FIFA 13 and FIFA 14 PS2", "not_a_copy"), ("FIFA Soccer 14 PS2 Complete - 13 available", "not_a_copy"),
                              ("FIFA 12 PS2", "other_game")):
            self.assertEqual(ebay_prices.reject_reason(listing(title, 90), game_, US, False), reason, title)

    def test_a_shorter_search_still_finds_the_tracked_game_by_its_name_on_that_site(self):
        self.lists(pal=[{"rank": 1, "title": "Project Zero 2: Crimson Butterfly", "search": "project zero 2"}])
        self.sandbox.write("ebay_watchlist.json", {"games": [], "never": [], "regional_names": {"UK": [{"from": "Fatal Frame", "to": "Project Zero"}]}})
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["Fatal Frame 2: Crimson Butterfly"])
        self.sandbox.feed([mention("Fatal Frame 2: Crimson Butterfly", 4, "r/ps2")])
        code, printed, fake = self.sandbox.run()
        queries = [call["params"]["q"] for call in fake.searches if call["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB"
                   and "1000|1500|1750" not in call["params"].get("filter", "")]
        self.assertEqual(queries, ["project zero 2 crimson butterfly"], "one UK used lookup, not two")
        self.assertEqual(self.sandbox.latest["rare"]["PAL"], {"Project Zero 2: Crimson Butterfly": "Fatal Frame 2: Crimson Butterfly"})

    def test_an_entry_never_takes_the_place_of_a_tracked_game_with_its_title(self):
        games = [game("Scarface")]
        entry = {"list": "US", "title": "Scarface", "other_title": None, "search": "scarface", "queries": ["scarface collectors"],
                 "require": ["collectors"], "exclude": [], "allow": []}
        placed = ebay_prices.add_rare_games(games, [entry], [])
        self.assertEqual(placed["US"], {}, "left off rather than writing over the tracked game's figures")
        self.assertEqual([entry["title"] for entry in games], ["Scarface"])
        self.assertNotIn("require", games[0])

    def test_the_rarest_pal_games_are_also_priced_on_the_euro_sites(self):
        def entry(title, rank, list_name="PAL"):
            phrase, queries = ebay_prices.search_terms(title)
            return {"list": list_name, "rank": rank, "title": title, "search": phrase, "queries": queries, "require": [],
                    "exclude": [], "allow": [], "kind": None, "other_title": None}
        games = []
        with mock.patch.dict(ebay_prices.MARKETS, EXTRA_SITES):
            ebay_prices.add_rare_games(games, [entry("Ocean Commander", 7), entry("Lowly Rare Game", 90), entry("Kuon Two", 3, "US")], {})
        sites = {g["title"]: g["sites"] for g in games}
        self.assertEqual(sites["Ocean Commander"], ["EBAY_GB", "EBAY_DE", "EBAY_FR", "EBAY_IT", "EBAY_ES"])
        self.assertEqual(sites["Lowly Rare Game"], ["EBAY_GB"], "past the top 50: the British site only")
        self.assertEqual(sites["Kuon Two"], ["EBAY_US"], "the US list is never priced in Europe")

    def test_the_librarys_other_spelling_of_the_same_game_is_not_another_game(self):
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["R.A.D. Robot Alchemic Drive", "Robot Alchemic Drive Turbo"])
        _, catalogue = ebay_prices.load_library()
        entry = {"list": "US", "title": "Robot Alchemic Drive", "other_title": None, "search": "robot alchemic drive",
                 "queries": ["robot alchemic drive"], "require": [], "exclude": [], "allow": []}
        games = []
        ebay_prices.add_rare_games(games, [entry], catalogue)
        self.assertEqual(games[0]["siblings"], ["robot alchemic drive turbo"])
        self.assertIsNone(ebay_prices.reject_reason(listing("R.A.D. Robot Alchemic Drive PS2 complete", 200), games[0], US, False))

    def test_rare_lookups_wait_behind_the_games_the_feed_names(self):
        self.lists(pal=[{"rank": 1, "title": "Sengoku Anthology"}])
        games = [game("Silent Hill 2"), dict(game("Sengoku Anthology", level="rare"), sites=["EBAY_GB"])]
        order = [(entry["title"], market) for entry, market in ebay_prices.due_lookups(games, {}, NOON)]
        self.assertEqual(order[-1], ("Sengoku Anthology", "EBAY_GB"))
        self.assertEqual(len(order), 3)

    def test_the_committed_lists_are_complete_and_sourced(self):
        raw = json.loads((ROOT / "rare_games.json").read_text(encoding="utf-8"))
        entries, problems = ebay_prices.load_rare(ROOT / "rare_games.json")
        self.assertEqual(problems, [f'{name} "{title}": not priced, "{word}" is an ordinary word' for name, title, word in (
            ("PAL", "Buccaneer", "buccaneer"), ("PAL", "Jello", "jello"),
            ("PAL", "Nightshade", "nightshade"),
            ("PAL", "Obscure", "obscure"), ("US", "Obscure", "obscure"))])
        for name in ("PAL", "US"):
            rows = raw["lists"][name]
            self.assertGreaterEqual(len(rows), 100, name)
            self.assertEqual([row["rank"] for row in rows], list(range(1, len(rows) + 1)), name)
            self.assertEqual(len({ebay_prices.key_of(row["title"]) for row in rows}), len(rows), f"{name}: no game twice")
            for row in rows:
                self.assertTrue(row["evidence"], row["title"])
                for proof in row["evidence"]:
                    self.assertTrue(proof["source"].startswith("https://"), row["title"])
                    self.assertRegex(proof["date"], r"20\d\d-\d\d", row["title"])
                self.assertLessEqual(set(row["flags"]), set(raw["flags"]), row["title"])
                # "one source" unless two different sites back the value; an eBay asking price is
                # what the page already shows, so it never counts as backing.
                sites = {re.sub(r"^www\.", "", urlsplit(proof["source"]).hostname or "") for proof in row["evidence"]}
                sites = {site for site in sites if not re.match(r"(?:[a-z]+\.)?ebay\.", site)}
                self.assertEqual("one_source" in row["flags"], len(sites) < 2, row["title"])
                cib = row["value_usd"]["cib"]
                self.assertTrue(isinstance(cib, (int, float)) and cib > 0, row["title"])
            values = [row["value_usd"]["cib"] for row in rows]
            self.assertEqual(values, sorted(values, reverse=True), f"{name} is ranked by the value it states")
        self.assertEqual(len(entries), sum(len(rows) for rows in raw["lists"].values()) - len(problems))


class ConsoleTests(unittest.TestCase):
    """The Rarest page's consoles: priced once a day on both sites, from sellers anywhere."""

    PEARL = {"rank": 1, "name": "PS2 Pearl White (SCPH-50000 PW)",
             "search": {"queries": ["ps2 pearl white", "scph-50000 pw"], "require_any": ["pearl", "50000 pw"],
                        "exclude": ["slim"], "category": "consoles"}}

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Silent Hill 2", 5, "r/ps2")])

    def consoles(self, *rows):
        self.sandbox.write("rare_consoles.json", {"consoles": list(rows)})

    def test_without_the_file_nothing_changes(self):
        self.assertEqual(ebay_prices.load_consoles(self.sandbox.root / "rare_consoles.json"), ([], []))
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertEqual(set(self.sandbox.latest["games"]), {"Silent Hill 2"})

    def test_entries_that_cannot_be_used_are_named_and_left_out(self):
        self.consoles(self.PEARL, {"rank": 2, "name": "No Words", "search": {"queries": ["ps2 thing"]}},
                      {"rank": 3, "name": "Prototype", "price": False},
                      {"rank": 4, "name": "Bad Site", "sites": ["JP"], "search": {"queries": ["x y"], "require": ["y"]}},
                      {"rank": 5, "name": "Bad Category", "search": {"queries": ["x y"], "require": ["y"], "category": "tvs"}},
                      {"rank": 6, "name": "Too Many", "search": {"queries": ["a b", "c d", "e f", "g h"], "require": ["b"]}},
                      {"name": ""})
        consoles, problems = ebay_prices.load_consoles(self.sandbox.root / "rare_consoles.json")
        self.assertEqual([console["title"] for console in consoles], ["PS2 Pearl White (SCPH-50000 PW)"])
        self.assertEqual(len(problems), 5, problems)
        self.assertFalse(any("Prototype" in problem for problem in problems), "not priced on purpose is no problem")
        (self.sandbox.root / "rare_consoles.json").write_text("[", encoding="utf-8")
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        self.assertIn("Rarest page, left out: rare_consoles.json cannot be read", printed)

    def test_a_console_is_searched_among_consoles_from_sellers_anywhere_on_both_sites(self):
        self.consoles(self.PEARL, dict(self.PEARL, rank=2, name="PS2 Slim Pink (Europe)", sites=["UK"],
                                       search={"queries": ["ps2 slim pink"], "require": ["pink"], "require_any": ["slim"],
                                               "category": "any"}))

        def answer(params, headers):
            uk = headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB"
            currency = "GBP" if uk else "USD"
            if "pearl" in params["q"] or "50000" in params["q"]:
                return page(listing("Sony PS2 Pearl White SCPH-50000 PW console Japan boxed", 180, currency, item_id=1),
                            listing("PS2 Pearl White console with 2 controllers bundle", 140, currency, item_id=2),
                            listing("PS2 Pearl White custom shell housing", 30, currency, item_id=3),
                            listing("PS2 Pearl White for parts not working", 20, currency, item_id=4),
                            listing("PS2 Slim Pearl White", 90, currency, item_id=5),
                            listing("PS3 Pearl White", 99, currency, item_id=6),
                            listing("PS2 black SCPH-50000", 40, currency, item_id=7))
            return page(listing("PS2 Slim Pink console PAL", 70, currency, item_id=8))
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        pearl = [call for call in fake.searches if "pearl" in call["params"]["q"] or "50000" in call["params"]["q"]]
        self.assertEqual({call["headers"]["X-EBAY-C-MARKETPLACE-ID"] for call in pearl}, {"EBAY_US", "EBAY_GB"})
        self.assertEqual(len(pearl), 4, "two searches on each site, once")
        for call in pearl:
            self.assertEqual(call["params"]["category_ids"], ebay_prices.CONSOLE_CATEGORY_ID)
            self.assertNotIn("itemLocationCountry", call["params"]["filter"], "sellers anywhere: most are in Japan")
            self.assertNotIn("aspect_filter", call["params"])
            self.assertIn("buyingOptions:{FIXED_PRICE}", call["params"]["filter"])
            self.assertNotIn("7000", call["params"]["filter"], "never for parts")
        pink = [call for call in fake.searches if call["params"]["q"] == "ps2 slim pink"]
        self.assertEqual([call["headers"]["X-EBAY-C-MARKETPLACE-ID"] for call in pink], ["EBAY_GB"])
        self.assertNotIn("category_ids", pink[0]["params"], "a console with \"category\": \"any\" is looked for everywhere")
        games = self.sandbox.latest["games"]
        entry = games["PS2 Pearl White (SCPH-50000 PW)"]
        self.assertEqual((entry["kind"], entry["level"], entry["sites"]), ("console", "rare", ["US", "UK"]))
        self.assertEqual((entry["US"]["copies"], entry["US"]["median"]), (2, 160.0), "a bundle with controllers is a console")
        self.assertEqual(games["PS2 Slim Pink (Europe)"]["sites"], ["UK"])
        self.assertIn("Rarest page: 2 consoles priced.", printed)
        self.assertNotIn("160", printed, "never a price in the log")
        self.assertIn(["2026-10-06T12:00Z", "PS2 Pearl White (SCPH-50000 PW)", "UK", 2, 140.0, 160.0], self.sandbox.history())
        row = next(row for row in self.sandbox.snapshot["games"] if row["title"].startswith("PS2 Pearl"))
        self.assertIn("_nkw=ps2%20pearl%20white&_sacat=139971&LH_BIN=1", row["markets"]["EBAY_US"]["search_url"])

        self.sandbox.now = NOON + timedelta(hours=7)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertFalse([call for call in fake.searches if "pearl" in call["params"]["q"]], "once a day")

    def test_a_console_never_takes_a_games_name_and_figures(self):
        games = [game("Silent Hill 2")]
        consoles, _ = ebay_prices.load_consoles(self.sandbox.root / "missing.json")
        clash = {"title": "Silent Hill 2", "key": "silent hill 2", "kind": "console"}
        self.assertEqual(ebay_prices.add_consoles(games, [clash, dict(clash)]), 0)
        self.assertEqual([entry.get("kind") for entry in games], [None])
        one = {"title": "PS2 Ocean Blue", "key": "ps2 ocean blue", "kind": "console"}
        self.assertEqual(ebay_prices.add_consoles(games, [one, dict(one)]), 1, "nor is one console added twice")

    def test_the_committed_rules_tell_the_console_from_bundles_parts_and_other_colours(self):
        consoles, _ = ebay_prices.load_consoles(ROOT / "rare_consoles.json")

        def verdict(name_part, title):
            console = next(entry for entry in consoles if name_part in entry["title"])
            return ebay_prices.console_reject_reason(listing(title, 100), console, US)
        for name_part, title, expected in (
                ("Final Fantasy XII", "Sony PS2 Slim Console SCPH-75003 Bundle Final Fantasy XII Kingdom Hearts", "other_game"),
                ("Final Fantasy XII", "PS2 Slim SCPH-75000 FF Final Fantasy XII pack Japan", None),
                ("Prologue", "Sony PS2 Fat Console Black SCPH-50003 + Gran Turismo 4 Prologue + 2 controllers", "other_game"),
                ("Ceramic White fat", "PS2 Fat Ceramic White SCPH-55000 GT Gran Turismo 4 Prologue pack", "not_a_copy"),
                ("Ocean Blue", "PS2 Fat Console Black SCPH-39003 with Ocean Blue DualShock 2 controller", "not_a_copy"),
                ("Ocean Blue", "PS2 Controller Ocean Blue DualShock 2", "not_a_copy"),
                ("Ocean Blue", "PS2 Ocean Blue SCPH-37000 L boxed with controller", None),
                ("Midnight Blue", "Sony PS2 Slim Black + Midnight Blue controller", "not_a_copy"),
                ("Midnight Blue", "PS2 Midnight Blue SCPH-50000 MB/NH with replacement laser fitted", None),
                ("250 GB", "Sony PSX DESR-7000 Remote Control RMT-P001", "not_a_copy"),
                ("250 GB", "Sony PSX DESR-7000 with remote and cables", None),
                ("160 GB", "Sony PSX DESR-5000 power cord AC adapter", "not_a_copy"),
                ("Bravia", "Sony Bravia KDL-22PX300 remote control", "not_a_copy"),
                ("Bravia", "Sony Bravia KDL-22PX300 TV with remote, built in PS2", None),
                ("DTL-T10000", "Sony PS2 DTL-T10000 TOOL hard drive HDD", "not_a_copy"),
                ("Silver limited edition (US", "PS2 Slim Satin Silver SCPH-79001 limited edition USA", None),
                ("Pearl White", "PS2 Pearl White console for parts or repair", "not_a_copy"),
                ("Pearl White", "PS2 Pearl White SCPH-50000 PW custom painted", "not_a_copy"),
                ("Pearl White", "PS2 Pearl White SCPH-50000 PW and PS3 bundle", "other_platform")):
            self.assertEqual(verdict(name_part, title), expected, title)

    def test_game_searches_are_untouched_by_the_console_settings(self):
        self.assertEqual(ebay_prices.search_url("EBAY_US", "silent hill 2"),
                         ebay_prices.search_url("EBAY_US", "silent hill 2", console=None))
        self.assertIn("aspect_filter", ebay_prices.search_url("EBAY_US", "silent hill 2"))
        self.assertIn("itemLocationCountry", ebay_prices.search_url("EBAY_US", "silent hill 2"))

    def test_the_committed_list_is_sourced_and_every_priced_entry_can_be_searched(self):
        raw = json.loads((ROOT / "rare_consoles.json").read_text(encoding="utf-8"))
        consoles, problems = ebay_prices.load_consoles(ROOT / "rare_consoles.json")
        self.assertEqual(problems, [])
        rows = raw["consoles"]
        self.assertEqual([row["rank"] for row in rows], list(range(1, len(rows) + 1)))
        self.assertEqual(len(consoles), sum(1 for row in rows if row.get("price", True)))
        self.assertGreaterEqual(len(consoles), 30)
        for row in rows:
            self.assertTrue(row["evidence"], row["name"])
            for proof in row["evidence"]:
                self.assertTrue(proof["source"].startswith("https://"), row["name"])
            if row.get("price") is False:
                self.assertTrue(row["not_priced_because"], row["name"])
            value = row.get("value")
            if value and value.get("usd") is not None:
                self.assertGreater(value["usd"], 0)
                self.assertTrue(value["what"] and value["date"], row["name"])
        self.assertFalse({row["name"] for row in rows} & set(json.loads((ROOT / "rare_games.json").read_text(encoding="utf-8"))["lists"]),
                         "no console shares a name with a list")


class PriceIndexTests(unittest.TestCase):
    """The PS2 price index: 100 on the first day, moved by how each game's median moved."""

    @staticmethod
    def day(date, prices, site="UK", copies=5, hour="12:00"):
        return [[f"{date}T{hour}Z", title, site, copies, price - 1, price] for title, price in prices.items()]

    GAMES = {f"Game {n}": 10.0 for n in range(12)}

    def test_the_pal_index_counts_every_game_on_every_pal_site_and_the_us_stays_out(self):
        games = {f"Game {n}": 10.0 for n in range(12)}
        rows = []
        for site in ("UK", "DE"):
            rows += self.day("2026-10-06", games, site) + self.day("2026-10-07", {t: 11.0 for t in games}, site)
        rows += self.day("2026-10-06", games, "US") + self.day("2026-10-07", {t: 15.0 for t in games}, "US")
        self.assertNotIn("PAL", ebay_prices.price_index(rows), "with one PAL site there is nothing to combine")
        with mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": DE}):
            index = ebay_prices.price_index(rows)
        self.assertEqual(index["PAL"], [["2026-10-06", 100.0, 24], ["2026-10-07", 110.0, 24]], "24 items: 12 games on 2 sites")
        self.assertEqual(index["UK"][-1][1], 110.0)
        self.assertEqual(index["US"][-1][1], 150.0)

    def test_a_site_joining_later_does_not_move_the_pal_index(self):
        games = {f"Game {n}": 10.0 for n in range(12)}
        rows = self.day("2026-10-06", games, "UK") + self.day("2026-10-07", games, "UK") \
            + self.day("2026-10-07", {t: 99.0 for t in games}, "DE") + self.day("2026-10-08", games, "UK") \
            + self.day("2026-10-08", {t: 99.0 for t in games}, "DE")
        with mock.patch.dict(ebay_prices.MARKETS, {"EBAY_DE": DE}):
            index = ebay_prices.price_index(rows)["PAL"]
        self.assertEqual([point[1] for point in index], [100.0, 100.0, 100.0], "Germany's first day is not a move")

    def test_it_moves_by_the_geometric_mean_of_each_games_move(self):
        rows = self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", {title: 11.0 for title in self.GAMES})
        self.assertEqual(ebay_prices.price_index(rows), {"UK": [["2026-10-06", 100.0, 12], ["2026-10-07", 110.0, 12]]})
        half = {title: (21.0 if n < 6 else 4.0) for n, title in enumerate(self.GAMES)}   # more than doubled or halved: left out
        mixed = dict(half, **{"Game 0": 12.0, "Game 1": 12.0, "Game 2": 12.0, "Game 3": 12.0, "Game 4": 12.0,
                              "Game 5": 12.0, "Game 6": 9.0, "Game 7": 9.0, "Game 8": 9.0, "Game 9": 9.0})
        rows = self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", mixed)
        (first, second), = ebay_prices.price_index(rows).values()
        self.assertEqual(second[2], 10, "the two that halved are left out")
        self.assertAlmostEqual(second[1], round(100 * (1.2 ** 6 * 0.9 ** 4) ** (1 / 10), 2))

    def test_a_games_figure_for_the_day_is_its_last_one(self):
        rows = (self.day("2026-10-06", self.GAMES)
                + self.day("2026-10-07", {title: 15.0 for title in self.GAMES}, hour="23:00")
                + self.day("2026-10-07", {title: 11.0 for title in self.GAMES}, hour="09:00"))
        self.assertEqual(ebay_prices.price_index(rows)["UK"][-1], ["2026-10-07", 150.0, 12], "rows are put in time order first")

    def test_games_joining_leaving_thin_or_far_apart_never_move_it(self):
        rows = (self.day("2026-10-06", self.GAMES)
                + self.day("2026-10-07", dict(self.GAMES, **{"Newcomer": 500.0}))   # joins: nothing to compare
                + self.day("2026-10-07", {"Thin": 1.0}) + self.day("2026-10-08", {"Thin": 2.0}, copies=2)
                + self.day("2026-10-08", {title: 10.0 for title in list(self.GAMES)[:11]}))   # one leaves
        points = ebay_prices.price_index(rows)["UK"]
        self.assertEqual([point[1] for point in points], [100.0, 100.0, 100.0])
        self.assertEqual([point[2] for point in points], [12, 12, 11])
        later = rows + self.day("2026-10-20", {title: 12.0 for title in self.GAMES})
        self.assertEqual(ebay_prices.price_index(later)["UK"][-1], ["2026-10-20", 100.0, 0], "too long since: not compared")

    def test_a_day_with_too_few_games_keeps_the_value_and_the_start_needs_enough(self):
        few = dict(list(self.GAMES.items())[:5])
        self.assertEqual(ebay_prices.price_index(self.day("2026-10-05", few)), {}, "no start with five games")
        rows = self.day("2026-10-05", few) + self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", {title: 20.0 for title in few})
        self.assertEqual(ebay_prices.price_index(rows)["UK"], [["2026-10-06", 100.0, 12], ["2026-10-07", 100.0, 5]])

    def test_each_site_has_its_own_index_and_consoles_are_left_out(self):
        rows = (self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", {title: 12.0 for title in self.GAMES})
                + self.day("2026-10-06", self.GAMES, site="US") + self.day("2026-10-07", self.GAMES, site="US")
                + self.day("2026-10-06", {"PS2 Ocean Blue": 100.0}) + self.day("2026-10-07", {"PS2 Ocean Blue": 150.0}))
        latest = {"currencies": {"US": "USD", "UK": "GBP"}, "games": {"PS2 Ocean Blue": {"kind": "console"}}}
        index = ebay_prices.index_file(rows, latest, datetime(2026, 10, 8, tzinfo=timezone.utc))
        self.assertEqual(index["sites"]["UK"][-1], ["2026-10-07", 120.0, 12])
        self.assertEqual(index["sites"]["US"][-1], ["2026-10-07", 100.0, 12])
        self.assertEqual(index["currencies"], {"US": "USD", "UK": "GBP"})
        self.assertNotIn("Game", json.dumps(index["sites"]), "numbers and dates only")

    def test_a_console_once_left_out_stays_out_whatever_happens_to_the_lists(self):
        rows = (self.day("2026-10-06", dict(self.GAMES, **{"PS2 Ocean Blue": 100.0}))
                + self.day("2026-10-07", dict(self.GAMES, **{"PS2 Ocean Blue": 150.0})))
        now = datetime(2026, 10, 8, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as folder:
            listed = Path(folder) / "rare_consoles.json"
            listed.write_text(json.dumps({"consoles": [{"name": "PS2 Ocean Blue", "price": False}]}), encoding="utf-8")
            with mock.patch.object(ebay_prices, "CONSOLES_PATH", listed):
                index = ebay_prices.index_file(rows, {"games": {}}, now)
            self.assertEqual(index["sites"]["UK"][-1], ["2026-10-07", 100.0, 12], "named in rare_consoles.json, even unpriced")
            self.assertEqual(index["left_out"], ["ps2 ocean blue"])
            with mock.patch.object(ebay_prices, "CONSOLES_PATH", Path(folder) / "gone.json"):
                self.assertEqual(ebay_prices.index_file(rows, {"games": {}}, now, index["left_out"])["sites"]["UK"][-1][1], 100.0,
                                 "the list unreadable or the console renamed: still left out")
                self.assertEqual(ebay_prices.index_file(rows, {"games": {}}, now)["sites"]["UK"][-1][2], 13,
                                 "(without that memory it would count)")

    def test_the_run_writes_it_and_a_damaged_month_leaves_it_as_it_was(self):
        sandbox = Sandbox(self, feed=[mention(title, 3, "r/ps2") for title in ("Silent Hill 2", "Kuon", "Okami", "God Hand")])
        sandbox.write("data/prices/2026-09.json", self.day("2026-09-29", self.GAMES) + self.day("2026-09-30", self.GAMES))

        def three_copies(params, headers):
            currency = "GBP" if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" else "USD"
            name = params["q"]
            return page(*(listing(f"{name} PS2", 10 + n, currency=currency, item_id=n) for n in range(3)))
        code, printed, fake = sandbox.run(FakeHttp(three_copies))
        self.assertEqual(code, 0, printed)
        index = json.loads((sandbox.data / "prices" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["sites"]["UK"], [["2026-09-29", 100.0, 12], ["2026-09-30", 100.0, 12]],
                         "finished days only: today is still under way")
        sandbox.now = NOON + timedelta(days=1)
        sandbox.feed([mention("Silent Hill 2", 1, "r/ps2", now=sandbox.now), mention("Silent Hill 2", 2, "Eurogamer", now=sandbox.now)])
        code, printed, fake = sandbox.run(FakeHttp(three_copies))
        index = json.loads((sandbox.data / "prices" / "index.json").read_text(encoding="utf-8"))
        self.assertEqual(index["sites"]["UK"][-1], ["2026-10-06", 100.0, 0], "yesterday, with too few games to move it")
        self.assertEqual(index["min_games"], ebay_prices.INDEX_MIN_GAMES)
        (sandbox.data / "prices" / "2026-09.json").write_text("[", encoding="utf-8")
        before = (sandbox.data / "prices" / "index.json").read_text(encoding="utf-8")
        sandbox.now = NOON + timedelta(days=1, hours=7)
        sandbox.feed([mention("Silent Hill 2", 1, "r/ps2", now=sandbox.now), mention("Silent Hill 2", 2, "Eurogamer", now=sandbox.now)])
        code, printed, fake = sandbox.run(FakeHttp(three_copies))
        self.assertEqual(code, 0, printed)
        self.assertIn("The price index was not updated: data/prices/2026-09.json cannot be read.", printed)
        self.assertEqual((sandbox.data / "prices" / "index.json").read_text(encoding="utf-8"), before)


class RareIndexTests(unittest.TestCase):
    """The Rarest page's index and market cap, one per list, on the list's own site."""

    day = staticmethod(PriceIndexTests.day)
    GAMES = {f"Rare {n}": 100.0 for n in range(12)}

    def rare_file(self, copies=1000, core_below=100000, survival=(0.45, 0.5, 0.85)):
        entries = [{"title": title, "copies": {"low": 1, "mid": copies, "high": copies * 2}} for title in self.GAMES]
        entries.append({"title": "Big Seller", "copies": {"mid": 500000}})
        entries.append({"title": "No Estimate"})
        return {"lists": {"PAL": entries, "US": []},
                "copies": {"survival": {"in_existence": list(survival)}, "core_below": core_below}}

    LATEST = {"games": {}, "rare": {"PAL": dict({title: title for title in GAMES}, **{"Big Seller": "Big Seller",
                                                                                         "No Estimate": "No Estimate"}),
                                    "US": {}}}

    def test_the_cap_is_median_times_copies_times_survival_and_core_leaves_out_big_sellers(self):
        rows = (self.day("2026-10-06", dict(self.GAMES, **{"Big Seller": 20.0, "No Estimate": 900.0}))
                + self.day("2026-10-07", {title: 110.0 for title in self.GAMES})
                + self.day("2026-10-06", {"Rare 0": 5000.0}, site="US"))   # another site: not this list's
        made = ebay_prices.rare_index(rows, self.LATEST, self.rare_file(), "2026-10-08")
        pal = made["lists"]["PAL"]
        self.assertEqual((pal["site"], pal["currency"], pal["games"]), ("UK", "GBP", 13))
        self.assertEqual(pal["points"][0], ["2026-10-06", 100.0, 13, round(12 * 100 * 1000 * 0.5 + 20 * 500000 * 0.5),
                                            12 * 100 * 1000 * 0.5, 13])
        self.assertEqual(pal["points"][1], ["2026-10-07", 110.0, 12, round(12 * 110 * 1000 * 0.5 + 20 * 500000 * 0.5),
                                            12 * 110 * 1000 * 0.5, 13], "the big seller's last price is carried")
        self.assertEqual(made["lists"]["US"]["points"], [])
        self.assertEqual(made["survival"], 0.5)

    def test_a_price_is_carried_a_week_and_the_cap_moves_only_with_games_priced_on_both_days(self):
        rows = (self.day("2026-10-01", self.GAMES)
                + self.day("2026-10-02", {"Rare 0": 150.0, "Big Seller": 40.0}, copies=1)
                + self.day("2026-10-03", {"Rare 1": 300.0})
                + self.day("2026-10-11", {"Rare 2": 110.0}))
        points = ebay_prices.rare_index(rows, self.LATEST, self.rare_file(), "2026-10-12")["lists"]["PAL"]["points"]
        self.assertEqual([point[0] for point in points], ["2026-10-01", "2026-10-02", "2026-10-03", "2026-10-11"])
        self.assertEqual(points[0][3], 12 * 100 * 1000 * 0.5)
        self.assertEqual((points[1][3], points[1][5]), (round((11 * 100 + 150) * 1000 * 0.5), 13),
                         "one copy is enough for the cap; the big seller joins without moving it")
        self.assertEqual(points[1][1], 100.0, "but one copy is no move of the index")
        self.assertEqual(points[2][3], points[1][3], "a median that tripled is taken for a change of search, not the market")
        self.assertEqual(points[3][5], 1, "prices older than a week are dropped")
        self.assertEqual(points[3][3], round(points[1][3] * 1.1), "leaving does not move it; the one game left moved 10%")
        self.assertEqual(points[3][4], round(points[1][4] * 1.1))

    def test_the_lines_start_when_half_the_list_has_a_price(self):
        few = dict(list(self.GAMES.items())[:4])
        rows = self.day("2026-10-05", few) + self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", {t: 120.0 for t in self.GAMES})
        points = ebay_prices.rare_index(rows, self.LATEST, self.rare_file(), "2026-10-08")["lists"]["PAL"]["points"]
        self.assertEqual([point[:2] for point in points], [["2026-10-06", 100.0], ["2026-10-07", 120.0]])

    def test_today_is_left_out_and_nothing_but_numbers_is_written(self):
        rows = self.day("2026-10-06", self.GAMES) + self.day("2026-10-07", self.GAMES)
        made = ebay_prices.rare_index(rows, self.LATEST, self.rare_file(), "2026-10-07")
        self.assertEqual([point[0] for point in made["lists"]["PAL"]["points"]], ["2026-10-06"])
        self.assertNotIn("Rare 0", json.dumps(made))

    def test_a_missing_or_odd_file_gives_empty_lists_not_a_crash(self):
        rows = self.day("2026-10-06", self.GAMES)
        for odd in ({}, {"lists": "x"}, {"lists": {"PAL": ["x", {"title": 3}]}}, {"copies": {"survival": "x"}}, []):
            made = ebay_prices.rare_index(rows, self.LATEST, odd, "2026-10-08")
            self.assertEqual(made["lists"]["PAL"]["points"], [], repr(odd))
        made = ebay_prices.rare_index(rows, self.LATEST, self.rare_file(survival=(0, 7, 0)), "2026-10-08")
        self.assertEqual(made["survival"], ebay_prices.CAP_SURVIVAL, "a share above one is not used")
        for odd in (0.65, {"a": 1}, [0.5], "0.65", [0, True, 1], None):
            made = ebay_prices.rare_index(rows, self.LATEST, {"copies": {"survival": {"in_existence": odd}}}, "2026-10-08")
            self.assertEqual(made["survival"], ebay_prices.CAP_SURVIVAL, repr(odd))
        with mock.patch.object(ebay_prices, "rare_index", side_effect=TypeError("x")), mock.patch.object(ebay_prices, "say") as said:
            index = ebay_prices.index_file(rows, {"games": {}}, datetime(2026, 10, 8, tzinfo=timezone.utc))
        self.assertEqual(index["rare"], {})
        self.assertIn("UK", index["sites"], "the PS2 index is written all the same")
        said.assert_called_once()

    def test_the_committed_list_has_an_estimate_for_every_entry(self):
        raw = json.loads((ROOT / "rare_games.json").read_text(encoding="utf-8"))
        for name, entries in raw["lists"].items():
            for entry in entries:
                copies = entry.get("copies")
                self.assertIsInstance(copies, dict, entry["title"])
                self.assertTrue(0 < copies["low"] <= copies["mid"] <= copies["high"], entry["title"])
                self.assertIn(copies["confidence"], ("low", "medium", "high"), entry["title"])
                self.assertTrue(copies.get("basis"), entry["title"])
        survival = raw["copies"]["survival"]["in_existence"]
        self.assertTrue(0 < survival[0] <= survival[1] <= survival[2] <= 1)


class SeriesTests(unittest.TestCase):
    """series.json: each game's daily median, for its chart."""

    def test_the_last_figure_of_each_finished_day_per_site_in_days_after_the_start(self):
        rows = [["2026-10-06T09:00Z", "Kuon", "US", 3, 800, 1000],
                ["2026-10-06T21:00Z", "Kuon", "US", 2, 900, 1100],
                ["2026-10-08T09:00Z", "Kuon", "US", 4, 700, 950],
                ["2026-10-08T09:00Z", "Kuon", "UK", 0, None, None],
                ["2026-10-07T09:00Z", "Okami", "UK", 9, 20, 30],
                ["2026-10-09T09:00Z", "Kuon", "US", 4, 700, 999],      # today: not finished
                ["2026-06-01T09:00Z", "Kuon", "US", 4, 700, 1]]      # too old
        series = ebay_prices.series_file(rows, datetime(2026, 10, 9, 12, tzinfo=timezone.utc))
        self.assertEqual(series["start"], "2026-10-01", "a fixed start: a point's number never changes")
        self.assertEqual(series["games"], {"Kuon": {"US": [[5, 1100, 2], [7, 950, 4]]}, "Okami": {"UK": [[6, 30, 9]]}})

    def test_the_file_is_json_with_one_game_per_line(self):
        rows = [["2026-10-06T09:00Z", "Kuon", "US", 3, 800, 1000], ["2026-10-06T09:00Z", "Ōkami", "UK", 3, 8, 10]]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "series.json"
            series = ebay_prices.series_file(rows, datetime(2026, 10, 9, tzinfo=timezone.utc))
            ebay_prices.write_series(path, series)
            text = path.read_text(encoding="utf-8")
            self.assertEqual(json.loads(text), series)
            self.assertEqual(sum(1 for line in text.splitlines() if line.startswith('  "')), 2)
            ebay_prices.write_series(path, ebay_prices.series_file([], datetime(2026, 10, 9, tzinfo=timezone.utc)))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["games"], {})


class RegionalNameTests(unittest.TestCase):
    """A game released in Europe under another name is searched on eBay UK under that name."""

    RULES = {"UK": [{"from": "Fatal Frame", "to": "Project Zero"}, {"from": "Siren", "to": "Forbidden Siren"},
                    {"from": "Ratchet & Clank: Up Your Arsenal", "to": "Ratchet & Clank 3"}]}

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Fatal Frame 2: Crimson Butterfly", 5, "r/ps2"),
                                           mention("Fatal Frame", 4, "r/ps2"), mention("Kuon", 3, "r/ps2")])
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + [
            "Fatal Frame", "Fatal Frame II: Crimson Butterfly", "Fatal Frame 2: Crimson Butterfly", "Fatal Frame 3: The Tormented"])
        self.sandbox.write("ebay_watchlist.json", {"games": [], "never": [], "regional_names": self.RULES})

    def rules(self):
        return ebay_prices.load_regional_names(self.sandbox.root / "ebay_watchlist.json")

    def test_a_name_is_renamed_from_its_start_and_only_as_whole_words(self):
        rules = self.rules()["EBAY_GB"]
        self.assertEqual(ebay_prices.renamed("fatal frame 2 crimson butterfly", rules), "project zero 2 crimson butterfly")
        self.assertEqual(ebay_prices.renamed("fatal frame ii crimson butterfly", rules), "project zero ii crimson butterfly",
                         "the search as sellers write it, Roman numeral and all")
        self.assertEqual(ebay_prices.renamed("fatal frame", rules), "project zero")
        self.assertEqual(ebay_prices.renamed("ratchet clank up your arsenal", rules), "ratchet clank 3")
        for untouched in ("sirens call", "the fatal frame", "fatal framework", "kuon"):
            self.assertIsNone(ebay_prices.renamed(untouched, rules), untouched)
        self.assertEqual(set(self.rules()), {"EBAY_GB"}, "nothing changes on eBay US")

    def test_each_site_is_asked_under_its_own_name_and_counts_its_own_copies(self):
        def answer(params, headers):
            uk = headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB"
            q = params["q"]
            if uk and q.startswith("project zero 2"):
                return page(listing("Project Zero II Crimson Butterfly PS2 PAL", 40, currency="GBP", item_id=1),
                            listing("Project Zero 2 Crimson Butterfly Sony PS2", 50, currency="GBP", item_id=2))
            if uk and q.startswith("project zero"):
                return page(listing("Project Zero PS2 complete", 30, currency="GBP", item_id=3),
                            listing("Project Zero 2 Crimson Butterfly PS2", 45, currency="GBP", item_id=4))
            if uk and q.startswith("fatal frame"):
                return page(listing("Fatal Frame NTSC US PS2", 99, currency="GBP", item_id=5))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertIn(("EBAY_GB", "project zero 2 crimson butterfly"), asked)
        self.assertIn(("EBAY_US", "fatal frame 2 crimson butterfly"), asked)
        self.assertFalse({q for site, q in asked if site == "EBAY_GB" and q.startswith("fatal frame")}, "UK never asked for Fatal Frame")
        games = self.sandbox.latest["games"]
        sequel = next(entry for title, entry in games.items() if "Crimson" in title)
        self.assertEqual((sequel["UK"]["copies"], sequel["UK"]["median"]), (2, 45.0))
        self.assertEqual(sequel["US"]["copies"], 2)
        first = games["Fatal Frame"]
        self.assertEqual((first["UK"]["copies"], first["UK"]["median"]), (1, 30.0), "a listing of the sequel is not a copy of the first game")
        self.assertIn("Searched on eBay UK under the name it has there: 2 (Fatal Frame as project zero; ", printed)
        row = next(row for row in self.sandbox.snapshot["games"] if "Crimson" in row["title"])
        self.assertIn("_nkw=project%20zero%202%20crimson%20butterfly%20ps2", row["markets"]["EBAY_GB"]["search_url"],
                      "the link to the source is the UK search")
        self.assertIn("_nkw=fatal%20frame%202", row["markets"]["EBAY_US"]["search_url"])
        self.assertNotIn("45", printed.split("Searched on eBay UK")[1].split("\n")[0], "names in the log, never prices")

    def test_mistakes_get_a_readable_message(self):
        for value, message in (({"EU": []}, "must map US, UK"), ({"UK": {}}, "must be a list"),
                               ({"UK": [{"from": "Fatal Frame"}]}, 'rename 1 for UK needs "from" and "to"'),
                               ({"UK": [{"from": "", "to": "x"}]}, 'needs "from" and "to"'),
                               ({"UK": [{"from": "Bully", "to": "and"}]}, "does not work as eBay search words"),
                               ({"UK": [{"from": "Fatal Frame", "to": "Black"}]}, "two words or more"),
                               ({"UK": [{"from": "Fatal Frame", "to": "x " * 60}]}, "does not work as eBay search words")):
            self.sandbox.write("ebay_watchlist.json", {"games": [], "regional_names": value})
            with self.assertRaises(ebay_prices.EbayError) as raised:
                self.rules()
            self.assertIn(message, str(raised.exception))
        self.sandbox.write("ebay_watchlist.json", {"games": []})
        self.assertEqual(self.rules(), {}, "the list is optional")

    @mock.patch.dict(ebay_prices.MARKETS, EXTRA_SITES)   # the committed file names Germany too
    def test_the_committed_renames_load_and_rename_real_library_titles(self):
        rules = ebay_prices.load_regional_names(ROOT / "ebay_watchlist.json")["EBAY_GB"]
        for title, uk in (("Fatal Frame 2: Crimson Butterfly", "project zero 2 crimson butterfly"),
                          ("Dark Cloud 2", "dark chronicle"), ("Sly Cooper and the Thievius Raccoonus", "sly raccoon"),
                          ("Ace Combat 4: Shattered Skies", "ace combat distant thunder")):
            self.assertEqual(ebay_prices.renamed(ebay_prices.search_terms(title)[0], rules), uk, title)
        for title in ("Bully", "Shin Megami Tensei: Persona 4", "Ant Bully"):
            # Bully kept its name across most of Europe, and Persona its full name.
            self.assertIsNone(ebay_prices.renamed(ebay_prices.search_terms(title)[0], rules), title)

    def test_the_regional_name_is_never_one_of_its_own_other_games(self):
        catalogue = [{"name": name, "title": title, "possessive": set()} for title, name in (
            ("Siren", "siren"), ("Forbidden Siren", "forbidden siren"), ("Forbidden Siren 2", "forbidden siren 2"))]
        game = {"title": "Siren", "search": "siren", "queries": ["siren"],
                "siblings": ebay_prices.other_games("Siren", "siren", catalogue)}
        self.assertIn("forbidden siren", game["siblings"], "on eBay US, Forbidden Siren is another game")
        ebay_prices.apply_regional_names([game], {"EBAY_GB": [("siren", "siren", "forbidden siren", "forbidden siren")]}, catalogue)
        uk = game["markets"]["EBAY_GB"]
        self.assertEqual((uk["search"], uk["siblings"]), ("forbidden siren", ["forbidden siren 2"]))
        listing_ = listing("Forbidden Siren PS2 PAL complete with manual", 30, currency="GBP")
        self.assertIsNone(ebay_prices.reject_reason(listing_, ebay_prices.for_market(game | {"exclude": []}, "EBAY_GB"),
                                                    ebay_prices.MARKETS["EBAY_GB"], False))

    def test_a_game_filed_under_both_names_is_looked_up_once_on_that_site(self):
        fatal = {"title": "Fatal Frame", "key": "fatal frame", "search": "fatal frame", "queries": ["fatal frame"],
                 "siblings": [], "level": "normal", "pinned": False}
        zero = {"title": "Project Zero", "key": "project zero", "search": "project zero", "queries": ["project zero"],
                "siblings": [], "level": "normal", "pinned": False}
        ebay_prices.apply_regional_names([fatal, zero], {"EBAY_GB": [("fatal frame", "fatal frame", "project zero", "project zero")]})
        lookups = [(game["title"], market) for game, market in ebay_prices.due_lookups([fatal, zero], {}, NOON)]
        self.assertEqual(sorted(lookups), [("Fatal Frame", "EBAY_GB"), ("Fatal Frame", "EBAY_US"), ("Project Zero", "EBAY_US")])

    def test_the_search_check_and_the_listings_file_use_the_name_there(self):
        game = {"title": "Fatal Frame", "search": "fatal frame", "queries": ["fatal frame"], "siblings": ["fatal frame 2"],
                "level": "normal", "markets": {"EBAY_GB": {"search": "project zero", "queries": ["project zero"],
                                                            "siblings": ["project zero 2"]}}}
        asked = []

        def search(http_client, token, market_id, query, counter, **kwargs):
            asked.append((market_id, query))
            return 200, {"total": 0, "itemSummaries": []}
        with mock.patch.object(ebay_prices, "search", search), mock.patch.object(ebay_prices, "say"):
            ebay_prices.diagnose(None, "t", game, {"searches": 0}, ())
        self.assertEqual({query for market, query in asked if market == "EBAY_GB"}, {"project zero"})
        self.assertEqual({query for market, query in asked if market == "EBAY_US"}, {"fatal frame"})
        snapshot = ebay_prices.snapshot_of({"results": [(game, "EBAY_GB", {"status": "ok"}), (game, "EBAY_US", {"status": "ok"})],
                                            "searches": 2, "stopped": None}, NOON)
        row = snapshot["games"][0]
        self.assertEqual((row["markets"]["EBAY_GB"]["search_there"], row["markets"]["EBAY_GB"]["left_out_if_named_there"]),
                         ("project zero", ["project zero 2"]))
        self.assertNotIn("search_there", row["markets"]["EBAY_US"])


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.sandbox = Sandbox(self, pinned=[{"title": "Silent Hill 2"}], never=["Combat Ace"], feed=[
            mention("Kuon", 5, "r/ps2"), mention("Black", 5, "r/ps2"), mention("Combat Ace", 5, "IGN"),
            mention("Halo 2", 5, "IGN")])

    def test_a_full_run_never_leaks_the_key(self):
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0, printed)
        written = "".join(path.read_text(encoding="utf-8") for path in self.sandbox.root.rglob("*.json"))
        for secret in SECRETS + ("Bearer", "Basic"):
            self.assertNotIn(secret, written)
            self.assertNotIn(secret, printed)
        self.assertEqual(len(fake.token_calls), 1)

    def test_the_listings_file_holds_this_runs_lookups(self):
        self.sandbox.run()
        snapshot = self.sandbox.snapshot
        self.assertEqual([row["title"] for row in snapshot["games"]], ["Silent Hill 2", "Kuon"])
        self.assertEqual(snapshot["searches_used"], 4)
        self.assertEqual(snapshot["stopped_early"], "")
        self.assertRegex(snapshot["fetched_at"], r"^2026-10-06T12:00:00Z$")
        first = snapshot["games"][0]["markets"]
        self.assertEqual(list(first), ["EBAY_GB", "EBAY_US"])
        self.assertEqual(first["EBAY_US"]["listings"][0]["url"], "https://www.ebay.com/itm/1")
        self.assertNotIn("answered", first["EBAY_US"])
        self.assertEqual(snapshot["markets"]["EBAY_GB"], {"label": "UK", "site": "www.ebay.co.uk", "currency": "GBP"})

    def test_the_public_log_explains_the_plan_and_holds_counts_but_no_prices(self):
        code, printed, fake = self.sandbox.run()
        self.assertIn("Tracking 2 games (1 pinned): 0 surging, 2 normal, 0 staple, 0 dormant.\n", printed)
        self.assertIn("Left out, one-word name that is also an ordinary word (pin it to track it): 1 (Black).\n", printed)
        self.assertIn("Left out, not in the PS2 library: 1 (Halo 2).\n", printed)
        self.assertIn('Left out, on the "never" list: 1 (Combat Ace).\n', printed)
        self.assertIn("Due now: 4 lookups. This run may use 500 searches.\n", printed)
        self.assertIn("  Silent Hill 2 [US]: 2 of 2 listings counted\n", printed)
        self.assertIn("4 searches used; 4 of 4 lookups answered; 0 left for the next run.\n", printed)
        self.assertIn("Wrote latest.json and added 4 rows to this month's price history.\n", printed)
        for price in ("24.99", "31.5", "28.2", "3.49"):
            self.assertNotIn(price, printed)

    def test_the_plan_can_be_shown_without_the_key_and_without_asking_ebay(self):
        code, printed, fake = self.sandbox.run(env={}, argv=["--plan"])
        self.assertEqual(code, 0)
        self.assertIn("Due now: 4 lookups.", printed)
        self.assertEqual((fake.token_calls, fake.searches), ([], []))
        self.assertFalse((self.sandbox.data / "prices").exists())

    def test_the_search_check_prints_counts_for_each_variation(self):
        fake = FakeHttp(lambda params, headers: page(listing("Silent Hill 2 PS2", 24.99), total=37))
        code, printed, fake = self.sandbox.run(fake, env={**KEY, "EBAY_DIAGNOSE": "true"})
        self.assertEqual(code, 0, printed)
        self.assertIn('Search check for "Silent Hill 2" (listings eBay reports):', printed)
        for site in ("US", "UK"):
            for label in ("the search this script uses", "platform by keyword, not item specific",
                          "condition asked for as USED", "any condition"):
                self.assertIn(f"  [{site}] {label}: 37\n", printed)
        filters = [call["params"]["filter"] for call in fake.searches[:4]]
        self.assertTrue(filters[0].startswith("conditionIds:{"))
        self.assertTrue(filters[2].startswith("conditions:{USED},"))
        self.assertEqual(filters[3], "buyingOptions:{FIXED_PRICE},itemLocationCountry:US")
        self.assertEqual(fake.searches[1]["params"]["q"], "silent hill 2 ps2")
        self.assertEqual(self.sandbox.latest["searches"]["used"], 8 + 4 + 2, "Kuon is unmatched on both sites and is asked again by keyword")
        self.assertNotIn("Search check", self.sandbox.run(env={**KEY, "EBAY_DIAGNOSE": ""})[1])
        self.assertNotIn("24.99", printed)

    def test_without_the_key_it_says_what_to_do_and_calls_nobody(self):
        code, printed, fake = self.sandbox.run(env={})
        self.assertEqual(code, 1)
        self.assertIn("STOPPED: The eBay key is not set.", printed)
        self.assertIn("New repository secret", printed)
        self.assertEqual((fake.token_calls, fake.searches), ([], []))
        self.assertFalse((self.sandbox.data / "prices").exists())

    def test_a_refused_key_writes_nothing_and_shows_nothing_secret(self):
        echo = f"bad credentials {CLIENT_ID}:{CLIENT_SECRET}"
        code, printed, fake = self.sandbox.run(FakeHttp(two_copies, token_answer=(401, {"error_description": echo})))
        self.assertEqual(code, 1)
        self.assertIn("STOPPED: eBay refused the key (HTTP 401: bad credentials ***:***)", printed)
        for secret in SECRETS:
            self.assertNotIn(secret, printed)
        self.assertEqual(fake.searches, [])
        self.assertFalse((self.sandbox.data / "prices").exists())
        self.assertFalse(self.sandbox.out.exists())

    def test_when_ebay_stops_answering_the_run_is_abandoned_early(self):
        fake = FakeHttp(lambda params, headers: ebay_prices.NetworkProblem("TimeoutError"))
        code, printed, fake = self.sandbox.run(fake)
        self.assertEqual(code, 1)
        self.assertIn("Stopped early: eBay did not answer 3 lookups in a row.", printed)
        self.assertIn("STOPPED: every lookup failed, so nothing was written.", printed)
        self.assertEqual(len(fake.searches), 9, "three lookups of three tries each, not all four")
        self.assertFalse((self.sandbox.data / "prices").exists())

    def test_what_was_learned_before_ebay_went_quiet_is_kept(self):
        library = [f"Game Number {n}" for n in range(8)]
        self.sandbox.write("data/ps2_database.json", library)
        self.sandbox.write("ebay_watchlist.json", {"games": []})
        self.sandbox.feed([mention(title, 5, "r/ps2") for title in library])
        calls = {"n": 0}

        def answer(params, headers):
            calls["n"] += 1
            return two_copies(params, headers) if calls["n"] <= 9 else ebay_prices.NetworkProblem("TimeoutError")
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        self.assertIn("Stopped early: eBay did not answer 3 lookups in a row.", printed)
        self.assertIn("9 of 12 lookups answered; 4 left for the next run.", printed)
        self.assertEqual(len(self.sandbox.history()), 9)

    def test_a_run_that_starts_with_ten_failures_gives_up_at_once(self):
        library = [f"Game Number {n}" for n in range(30)]
        self.sandbox.write("data/ps2_database.json", library)
        self.sandbox.write("ebay_watchlist.json", {"games": []})
        self.sandbox.feed([mention(title, 5, "r/ps2") for title in library])
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: (403, {"errors": [{"message": "Forbidden"}]})))
        self.assertEqual(code, 1)
        self.assertEqual(len(fake.searches), 10, "ten lookups, not all sixty")
        self.assertIn("Stopped early: the first 10 lookups all failed or came back empty.", printed)
        self.assertIn("STOPPED: every lookup failed", printed)

    def test_when_most_lookups_fail_nothing_is_written(self):
        calls = {"n": 0}

        def answer(params, headers):
            calls["n"] += 1
            return two_copies(params, headers) if calls["n"] == 1 else (500, {"errors": [{"message": "oops"}]})
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 1)
        self.assertIn("STOPPED: 3 of 4 lookups failed", printed)
        self.assertFalse((self.sandbox.data / "prices").exists())
        self.assertFalse(self.sandbox.out.exists())

    def test_many_answers_with_no_listings_at_all_are_treated_as_a_broken_search(self):
        library = [f"Game Number {n}" for n in range(6)]
        self.sandbox.write("data/ps2_database.json", library)
        self.sandbox.write("ebay_watchlist.json", {"games": []})
        self.sandbox.feed([mention(title, 5, "r/ps2") for title in library])
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: page()))
        self.assertEqual(code, 1)
        self.assertIn("no copies counted, 0 returned (keyword search)", printed)
        self.assertIn("Stopped early: the first 10 lookups all failed or came back empty.", printed)
        self.assertIn("STOPPED: eBay answered but returned no listings for any game", printed)
        self.assertEqual(len(fake.searches), 20, "ten lookups of two searches each, then it gives up")
        self.assertFalse((self.sandbox.data / "prices").exists())

    def test_games_that_had_copies_and_now_return_nothing_at_all_mean_a_broken_search(self):
        library = [f"Game Number {n}" for n in range(6)]
        self.sandbox.write("data/ps2_database.json", library)
        self.sandbox.write("ebay_watchlist.json", {"games": []})
        self.sandbox.feed([mention(title, 5, "r/ps2") for title in library])
        self.assertEqual(self.sandbox.run()[0], 0)
        before = self.sandbox.latest
        self.sandbox.now = NOON + timedelta(hours=7)
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: page()))
        self.assertEqual(code, 1)
        self.assertIn("STOPPED: 12 games that had copies listed last time now return nothing at all", printed)
        self.assertEqual(self.sandbox.latest, before)
        self.assertEqual(len(self.sandbox.history()), 12)

    def test_a_few_obscure_games_with_no_listings_are_just_recorded(self):
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: page()))
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.sandbox.latest["games"]["Kuon"]["US"]["copies"], 0)

    def test_new_games_with_no_listings_do_not_fail_a_run_once_prices_are_known(self):
        self.assertEqual(self.sandbox.run()[0], 0)
        library = [f"Game Number {n}" for n in range(8)]
        self.sandbox.write("data/ps2_database.json", library + Sandbox.LIBRARY)
        self.sandbox.feed([mention(title, 5, "r/ps2") for title in library])
        self.sandbox.now = NOON + timedelta(hours=1)
        code, printed, fake = self.sandbox.run(FakeHttp(lambda params, headers: page()))
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.sandbox.latest["games"]["Game Number 7"]["UK"]["copies"], 0)
        self.assertEqual(self.sandbox.latest["games"]["Silent Hill 2"]["US"]["copies"], 2, "not due, so untouched")

    def test_a_price_file_that_cannot_be_read_stops_the_run_before_ebay_is_asked(self):
        self.assertEqual(self.sandbox.run()[0], 0)
        self.sandbox.now = NOON + timedelta(hours=7)
        prices = self.sandbox.data / "prices"
        good = {name: (prices / name).read_text(encoding="utf-8") for name in ("latest.json", "2026-10.json")}
        for name, broken in (("2026-10.json", good["2026-10.json"].replace("\n]", ",\n]")),
                             ("2026-10.json", "{}"), ("latest.json", "{not json"),
                             ("latest.json", '{"games": []}'), ("latest.json", '{"searches": {"used": "many"}}')):
            (prices / name).write_text(broken, encoding="utf-8")
            code, printed, fake = self.sandbox.run()
            self.assertEqual(code, 1, (name, broken[:20]))
            self.assertIn(f"STOPPED: data/prices/{name}", printed)
            self.assertIn("Nothing was changed.", printed)
            self.assertEqual((fake.token_calls, fake.searches), ([], []))
            self.assertEqual((prices / name).read_text(encoding="utf-8"), broken, "left exactly as it was found")
            (prices / name).write_text(good[name], encoding="utf-8")
        self.assertEqual(self.sandbox.run()[0], 0)
        self.assertEqual(len(self.sandbox.history()), 4, "the four earlier rows are still there")

    def test_a_game_keeps_its_figures_when_its_spelling_changes(self):
        self.sandbox.write("ebay_watchlist.json", {"games": [{"title": "Ico"}]})
        self.sandbox.write("data/ps2_database.json", ["ICO"])
        self.sandbox.feed([mention("ICO", 5, "r/ps2")])
        self.assertEqual(self.sandbox.run()[0], 0)
        self.assertEqual(list(self.sandbox.latest["games"]), ["Ico"])
        self.sandbox.write("ebay_watchlist.json", {"games": []})     # unpinned: the library's spelling takes over
        self.sandbox.now = NOON + timedelta(hours=2)
        code, printed, fake = self.sandbox.run()
        self.assertIn("Nothing is due", printed)
        self.sandbox.now = NOON + timedelta(hours=7)
        self.assertEqual(self.sandbox.run()[0], 0)
        self.assertEqual(list(self.sandbox.latest["games"]), ["ICO"])
        self.assertEqual(len(self.sandbox.history()), 2, "same numbers, same day: no new rows under the new spelling")

    def test_an_error_from_ebay_is_scrubbed_before_it_is_shown_or_saved(self):
        def answer(params, headers):
            if headers["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_GB" and params["q"].startswith("kuon"):
                return 500, {"errors": [{"message": f"Internal error for {headers['Authorization']}"}]}
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        self.assertNotIn(TOKEN, self.sandbox.out.read_text(encoding="utf-8") + printed)
        kuon = next(row for row in self.sandbox.snapshot["games"] if row["title"] == "Kuon")
        self.assertEqual(kuon["markets"]["EBAY_GB"]["error"], "HTTP 500: Internal error for Bearer ***")
        self.assertIn("Kuon [UK]: FAILED HTTP 500: Internal error for Bearer ***", printed)

    def test_the_days_allowance_carries_over_between_runs_and_stops_the_day(self):
        self.sandbox.write("data/prices/latest.json", {"searches": {"day": "2026-10-06", "used": ebay_prices.DAILY_SEARCHES - 3}, "games": {}})
        code, printed, fake = self.sandbox.run()
        self.assertIn("This run may use 3 searches.", printed)
        self.assertEqual(len(fake.searches), 2)
        self.assertIn("Stopped early: this run's allowance of searches is used.", printed)
        self.assertIn("2 left for the next run.", printed)
        self.assertEqual(self.sandbox.latest["searches"], {"day": "2026-10-06", "used": ebay_prices.DAILY_SEARCHES - 1})
        code, printed, fake = self.sandbox.run()
        self.assertEqual(code, 0)
        self.assertIn("Today's allowance of eBay searches is used up", printed)
        self.assertEqual(fake.token_calls, [])
        self.sandbox.now = NOON + timedelta(days=1)
        code, printed, fake = self.sandbox.run()
        self.assertIn("This run may use 500 searches.", printed)

    def test_by_default_the_listings_file_goes_outside_the_repository(self):
        self.assertNotIn(ROOT, ebay_prices.DEFAULT_OUT.resolve().parents)


# ------------------------------------------------------------ the real request code

class _Handler(BaseHTTPRequestHandler):
    seen = []

    def _reply(self, status, body, headers=()):
        payload = body.encode("utf-8")
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except OSError:
            pass   # the test hung up on purpose

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else None
        type(self).seen.append({"method": self.command, "path": self.path, "body": body,
                                "headers": {key.lower(): value for key, value in self.headers.items()}})
        if self.path == "/redirect":
            self._reply(302, "", [("Location", "/stolen")])
        elif self.path == "/bad":
            self._reply(400, '{"errors": [{"message": "Invalid filter"}]}')
        elif self.path == "/slow":
            time.sleep(1.0)
            self._reply(200, "{}")
        else:
            self._reply(200, '{"ok": "é"}')

    do_GET = do_POST = _handle

    def log_message(self, *args):
        pass


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass   # a client that hangs up mid-answer is part of the test, not news


class RealRequestTests(unittest.TestCase):
    """The real request code against a server on this machine."""

    @classmethod
    def setUpClass(cls):
        cls.server = _QuietServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.seen.clear()

    def test_a_get_sends_the_headers_and_returns_status_and_text(self):
        status, text = ebay_prices.Http().send(self.base + "/ok?q=a%20b", {"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual((status, json.loads(text)), (200, {"ok": "é"}))
        (seen,) = _Handler.seen
        self.assertEqual((seen["method"], seen["path"], seen["body"]), ("GET", "/ok?q=a%20b", None))
        self.assertEqual(seen["headers"]["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(seen["headers"]["user-agent"], ebay_prices.USER_AGENT)

    def test_a_post_sends_its_body(self):
        ebay_prices.Http().send(self.base + "/token", {"Content-Type": "application/x-www-form-urlencoded"},
                                b"grant_type=client_credentials")
        (seen,) = _Handler.seen
        self.assertEqual((seen["method"], seen["body"]), ("POST", "grant_type=client_credentials"))

    def test_an_error_answer_comes_back_with_its_text(self):
        status, text = ebay_prices.Http().send(self.base + "/bad", {})
        self.assertEqual((status, ebay_prices.error_text(status, ebay_prices.parse(text))),
                         (400, "HTTP 400: Invalid filter"))

    def test_a_redirect_is_never_followed_so_the_key_cannot_be_sent_elsewhere(self):
        status, text = ebay_prices.Http().send(self.base + "/redirect", {"Authorization": f"Bearer {TOKEN}"})
        self.assertEqual(status, 302)
        self.assertEqual([seen["path"] for seen in _Handler.seen], ["/redirect"])

    def test_a_slow_or_absent_server_is_a_network_problem_that_names_no_request(self):
        with self.assertRaises(ebay_prices.NetworkProblem) as slow:
            ebay_prices.Http(timeout=0.2).send(self.base + "/slow", {"Authorization": f"Bearer {TOKEN}"})
        with self.assertRaises(ebay_prices.NetworkProblem) as absent:
            ebay_prices.Http(timeout=2).send("http://127.0.0.1:9/nothing", {"Authorization": f"Bearer {TOKEN}"})
        for caught in (slow, absent):
            self.assertRegex(str(caught.exception), r"^[A-Za-z]+$")
            self.assertTrue(caught.exception.__suppress_context__)

    def test_requests_give_up_after_a_fixed_time(self):
        self.assertEqual(ebay_prices.Http().timeout, ebay_prices.REQUEST_TIMEOUT)
        self.assertLessEqual(ebay_prices.REQUEST_TIMEOUT, 20)


# ------------------------------------------------------------------- the workflow

class WorkflowTests(unittest.TestCase):
    def setUp(self):
        text = WORKFLOW.read_text(encoding="utf-8").replace("\r\n", "\n")
        self.lines = [line for line in text.split("\n") if line.strip() and not line.lstrip().startswith("#")]
        self.code = "\n".join(self.lines)
        self.steps = self.code.split("\n      - ")[1:]

    def block(self, key):
        """The lines under a top-level key."""
        start = self.lines.index(f"{key}:")
        rest = self.lines[start + 1:]
        end = next((n for n, line in enumerate(rest) if not line.startswith(" ")), len(rest))
        return rest[:end]

    def test_it_runs_after_the_scraper_or_by_hand_and_never_on_pull_requests(self):
        triggers = [line.strip() for line in self.block("on") if re.match(r"^  \S", line)]
        self.assertEqual(triggers, ["workflow_run:", "workflow_dispatch:"])
        for trigger in ("pull_request:", "pull_request_target", "issue_comment", "schedule", "push:"):
            self.assertNotIn(trigger, self.code)

    def test_the_workflow_it_follows_is_the_scraper_which_never_runs_on_pull_requests(self):
        scraper = SCRAPER_WORKFLOW.read_text(encoding="utf-8")
        name = re.search(r"^name:\s*(.+?)\s*$", scraper, flags=re.MULTILINE).group(1)
        self.assertIn(f'workflows: ["{name}"]', self.code)
        self.assertIn("types: [completed]", self.code)
        self.assertNotIn("pull_request", scraper)

    def test_it_always_runs_the_code_on_main_never_the_code_that_triggered_it(self):
        checkout = next(step for step in self.steps if step.startswith("uses: actions/checkout"))
        self.assertIn("ref: main", checkout)
        self.assertIn("persist-credentials: false", checkout)
        for borrowed in ("head_sha", "head_branch", "head_ref", "github.sha", "github.ref"):
            self.assertNotIn(borrowed, self.code)

    def test_a_scraper_run_from_a_pull_request_or_another_repository_cannot_start_it(self):
        start = self.lines.index("    if: >-")
        condition = " ".join(line.strip() for line in self.lines[start + 1:start + 4])
        self.assertEqual(condition, "github.event_name == 'workflow_dispatch' || "
                                    "(github.event.workflow_run.event != 'pull_request' && "
                                    "github.event.workflow_run.head_repository.full_name == github.repository)")
        self.assertEqual(self.code.count("github.event.workflow_run"), 2, "used to decide whether to run, nowhere else")

    def test_one_run_at_a_time_with_limited_rights_and_a_time_limit(self):
        self.assertEqual(self.block("concurrency"), ["  group: ebay", "  cancel-in-progress: false"])
        self.assertEqual(self.block("permissions"), ["  contents: write"])
        self.assertIn("    timeout-minutes: 15", self.lines)
        self.assertIn("          EBAY_DIAGNOSE: ${{ inputs.diagnose }}", self.lines)

    def test_the_key_reaches_one_step_only(self):
        self.assertEqual(self.code.count("secrets."), 2)
        for name in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET"):
            (line,) = [line for line in self.lines if f"secrets.{name}" in line]
            self.assertEqual(line, f"          {name}: ${{{{ secrets.{name} }}}}", "step-level env only")
        env_lines = [line for line in self.lines if line.strip() == "env:"]
        self.assertTrue(all(line == "        env:" for line in env_lines), "no workflow-level or job-level env")
        holders = [step for step in self.steps if "secrets.EBAY" in step]
        self.assertEqual(len(holders), 1)
        self.assertIn("run: python ebay_prices.py", holders[0])
        self.assertNotIn("git ", holders[0])
        self.assertNotIn("set -x", self.code)

    def test_the_job_that_holds_the_key_installs_nothing(self):
        self.assertNotIn("pip", self.code)
        self.assertNotIn("npm", self.code)
        uses = sorted(line.split("uses:")[1].strip() for line in self.lines if "uses:" in line)
        self.assertEqual(uses, ["actions/checkout@v5", "actions/setup-python@v6"])

    def test_only_the_price_numbers_are_saved_to_main(self):
        (save,) = [step for step in self.steps if step.startswith("name: Save the price history")]
        adds = re.findall(r"git add (.+)", save)
        self.assertEqual(adds, ["data/prices"])
        self.assertIn('git push -q "$remote" HEAD:main', save)
        self.assertIn("git pull -q --rebase", save)
        self.assertNotIn("--force", save)
        self.assertNotIn("ebay_prices.json", save)

    def test_listings_go_to_their_own_replaced_branch(self):
        (publish,) = [step for step in self.steps if step.startswith("name: Publish this run's listings")]
        self.assertIn('--out "$RUNNER_TEMP/ebay/ebay_prices.json"', self.code)
        self.assertIn("git init -q -b ebay-data", publish)
        self.assertIn("--force", publish)
        self.assertTrue(publish.rstrip().endswith(" ebay-data"))
        self.assertNotIn("data/", publish)
        self.assertNotIn("main", publish)

    def test_nothing_is_saved_or_published_after_a_failed_run(self):
        self.assertNotIn("always()", self.code)
        self.assertNotIn("continue-on-error", self.code)
        self.assertNotIn("\n        if:", self.code, "no step decides for itself whether to run")
        self.assertEqual(self.code.count("\n    if:"), 1, "only the job-level check on what started the run")

    def test_commits_use_the_no_reply_address(self):
        self.assertEqual(self.code.count("41898282+github-actions[bot]@users.noreply.github.com"), 2)
        self.assertEqual(self.code.count("git config user.email"), 2)

    def test_the_test_workflow_runs_when_the_price_script_changes(self):
        text = TESTS_WORKFLOW.read_text(encoding="utf-8")
        for path in ("- ebay_prices.py", "- ebay_watchlist.json", "- .github/workflows/ebay.yml"):
            self.assertIn(path, text)
        self.assertNotIn("secrets.", text)


class ProbeTests(unittest.TestCase):
    """The count-only check of other eBay sites, started by hand: counts, nothing else."""

    def run_it(self, answer, rare=("Kuon",)):
        http, lines = FakeHttp(answer=answer), []
        used = ebay_prices.run_probe(http, "the-id", "the-secret", rare_titles=rare, pause=0, out=lines.append)
        return http, lines, used

    def test_each_site_is_asked_for_one_listing_with_its_own_marketplace_and_country(self):
        http, lines, used = self.run_it(lambda params, headers: page(total=7))
        self.assertEqual(used, len(http.searches))
        self.assertEqual({search["headers"]["X-EBAY-C-MARKETPLACE-ID"] for search in http.searches},
                         {"EBAY_GB", "EBAY_DE", "EBAY_FR", "EBAY_IT", "EBAY_ES", "EBAY_PL"})
        for search in http.searches:
            country = ebay_prices.PROBE_MARKETS[search["headers"]["X-EBAY-C-MARKETPLACE-ID"]]["country"]
            self.assertEqual(search["params"]["limit"], "1", "the count only")
            self.assertIn(f"itemLocationCountry:{country}", search["params"]["filter"])
            self.assertTrue(search["params"]["q"].endswith(" ps2"))
        # A few are also asked without the video games category, to see that it is the right one.
        self.assertTrue(any("category_ids" not in search["params"] for search in http.searches))
        self.assertTrue(any("category_ids" in search["params"] for search in http.searches))

    def test_it_reports_how_many_games_show_enough_copies_per_site(self):
        counts = {"Kuon": 0, "Okami": 2}
        def answer(params, headers):
            name = params["q"].replace(" ps2", "")
            return page(total=counts.get(name, 9))
        _, lines, _ = self.run_it(answer, rare=("Kuon",))
        text = "\n".join(lines)
        self.assertIn("[DE] famous: 19 of 20 show 5+ copies, 20 show 1+, 0 could not be counted", text)
        self.assertIn("rare PAL: 0 of 1 show 5+ copies, 0 show 1+", text)

    def test_a_failed_search_is_reported_not_counted_as_zero(self):
        _, lines, _ = self.run_it(lambda params, headers: (400, {"errors": [{"message": "bad marketplace"}]}))
        self.assertIn("20 could not be counted", "\n".join(lines))
        self.assertIn("HTTP 400: bad marketplace", "\n".join(lines))

    def test_the_allowance_running_out_stops_it(self):
        http, lines, used = self.run_it(lambda params, headers: (429, {"errors": [{"message": "limit"}]}))
        self.assertEqual(used, 1)
        self.assertIn("stopped early", lines[-1])

    def test_only_counts_and_our_own_game_names_come_out_and_the_key_never_does(self):
        def answer(params, headers):
            return page(listing("Someone's listing title", 123.45, item_id=99, itemWebUrl="https://www.ebay.de/itm/99"), total=1)
        _, lines, _ = self.run_it(answer)
        text = "\n".join(lines)
        for secret in ("the-id", "the-secret", TOKEN, "Someone", "123.45", "ebay.de/itm"):
            self.assertNotIn(secret, text)

    def test_the_notices_are_one_per_site_and_escaped(self):
        _, lines, _ = self.run_it(lambda params, headers: page(total=3))
        notices = [line for line in lines if line.startswith("::notice title=")]
        self.assertEqual(len(notices), 6, "one per site, under GitHub's limit of ten a step")
        self.assertTrue(all("\n" not in line for line in notices))
        self.assertEqual(ebay_prices.annotation("a: b, c", ["x%y", "z"]), "::notice title=a%3A b%2C c::x%25y%0Az")

    def test_it_writes_nothing_and_the_workflow_only_passes_a_switch(self):
        source = (ROOT / "ebay_prices.py").read_text(encoding="utf-8")
        block = source[source.index("def run_probe"):source.index("def main(argv=None):")]
        for writer in (".write_text(", "open(", "append_history", "write_latest", "write_series"):
            self.assertNotIn(writer, block)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("probe:", text)
        self.assertIn("EBAY_PROBE: ${{ inputs.probe }}", text)

    def test_the_rare_titles_are_plain_pal_entries_from_the_research_file(self):
        titles = ebay_prices.probe_rare_titles()
        self.assertEqual(len(titles), ebay_prices.PROBE_RARE_GAMES)
        self.assertNotIn("Grand Theft Auto Complete Collection", titles, "an Australian box set is left out")

    def test_main_runs_the_probe_and_nothing_else_when_asked(self):
        calls = []
        saved = ebay_prices.run_probe
        ebay_prices.run_probe = lambda *args, **kwargs: calls.append(args[1:3]) or 0
        try:
            with mock.patch.dict(os.environ, {"EBAY_PROBE": "true", "EBAY_CLIENT_ID": "i", "EBAY_CLIENT_SECRET": "s"}):
                with mock.patch.object(ebay_prices, "load_watchlist", side_effect=AssertionError("normal run started")):
                    self.assertEqual(ebay_prices.main([]), 0)
        finally:
            ebay_prices.run_probe = saved
        self.assertEqual(calls, [("i", "s")])


class GameCheckTests(unittest.TestCase):
    """The count-only check of one game, started by hand: which part of the search hides the copies a person can see."""

    def game(self):
        return {"title": "Kuon", "search": "kuon", "queries": ["kuon"], "left_out_if_named": [], "exclude": [], "require": ["kuon"]}

    def run_it(self, answer):
        http = FakeHttp(answer=answer)
        with mock.patch.object(ebay_prices.time, "sleep"):
            lines = ebay_prices.check_game(http, TOKEN, self.game(), ("the-id", "the-secret", TOKEN))
        return http, lines

    def test_each_part_of_the_search_is_relaxed_on_its_own_on_both_sites(self):
        http, lines = self.run_it(lambda params, headers: page(total=4))
        detail = [line for line in lines if "of those" in line]
        order = [line for line in lines if "cheapest first" in line]
        self.assertEqual(len(order), 2, "the search this script uses says whether eBay sorted it, on both sites")
        lines = [line for line in lines if "of those" not in line and "cheapest first" not in line]
        self.assertEqual(len(lines), 2 * len(ebay_prices.GAME_CHECK_VARIANTS))
        self.assertEqual(len(detail), 4, "the new-only and any-condition searches each say what came back, on both sites")
        first, strict = http.searches[0]["params"], http.searches[0]["params"]
        self.assertIn("buyingOptions:{FIXED_PRICE}", strict["filter"])
        self.assertIn("itemLocationCountry:GB", strict["filter"])
        self.assertIn("conditionIds:", strict["filter"])
        by_label = {line.split(": ")[0]: search["params"] for line, search in zip(lines, http.searches)}
        self.assertNotIn("itemLocationCountry", by_label["[UK] listed in any country"].get("filter", ""))
        self.assertNotIn("buyingOptions", by_label["[UK] auctions as well as Buy It Now"]["filter"])
        self.assertNotIn("conditionIds", by_label["[UK] any condition (new and sealed included)"]["filter"])
        self.assertIn("conditionIds:{1000|1500|1750}", by_label["[UK] new condition only (the Rarest page's second look)"]["filter"])
        self.assertNotIn("category_ids", by_label["[UK] any category"])
        self.assertNotIn("filter", by_label["[UK] everything relaxed at once"])
        self.assertEqual({s["headers"]["X-EBAY-C-MARKETPLACE-ID"] for s in http.searches}, {"EBAY_GB", "EBAY_US"})
        self.assertIn("[UK] listed in any country: 4", lines)

    def test_it_says_which_condition_ids_came_back_and_how_many_name_the_game(self):
        def answer(params, headers):
            return page(listing("Kuon PS2 sealed", 800.0, item_id=1, conditionId="1000"),
                        listing("Kuon", 90.0, item_id=2, conditionId="2500"),
                        listing("Something else", 5.0, item_id=3, conditionId="1000"), total=3)
        _, lines = self.run_it(answer)
        detail = [line for line in lines if "of those" in line]
        self.assertIn("[US]   of those: 3 returned, condition ids 1000 x2, 2500 x1; 2 name the game", detail)
        text = "\n".join(lines)
        for leak in ("Kuon PS2 sealed", "800", "Something else"):
            self.assertNotIn(leak, text)

    def test_a_lookup_never_relaxes_anything(self):
        for market_id in ("EBAY_GB", "EBAY_US"):
            url = ebay_prices.search_url(market_id, "kuon")
            self.assertIn("buyingOptions", url)
            self.assertIn("itemLocationCountry", url)
            self.assertIn("conditionIds", url)

    def test_only_counts_come_out_and_the_key_never_does(self):
        def answer(params, headers):
            return page(listing("Someone's listing title", 800.0, item_id=99, itemWebUrl="https://www.ebay.co.uk/itm/99"), total=1)
        _, lines = self.run_it(answer)
        text = "\n".join(lines)
        for secret in ("the-id", "the-secret", TOKEN, "Someone", "800", "ebay.co.uk/itm"):
            self.assertNotIn(secret, text)

    def test_a_failed_search_is_said_not_counted_as_zero(self):
        _, lines = self.run_it(lambda params, headers: (400, {"errors": [{"message": "bad"}]}))
        self.assertIn("[UK] platform by keyword: HTTP 400: bad", lines)

    def test_the_allowance_running_out_stops_it(self):
        _, lines = self.run_it(lambda params, headers: (429, {"errors": [{"message": "limit"}]}))
        self.assertEqual(len(lines), 1)

    def test_main_checks_the_one_game_and_nothing_else_when_asked(self):
        Sandbox(self, pinned=[{"title": "Kuon"}])
        http = FakeHttp(answer=lambda params, headers: page(total=2))
        out = io.StringIO()
        env = {"EBAY_CHECK_GAME": "kuon", "EBAY_CLIENT_ID": "i", "EBAY_CLIENT_SECRET": "s", "GITHUB_ACTIONS": "true"}
        with mock.patch.dict(os.environ, env), mock.patch.object(ebay_prices, "Http", return_value=http), \
                mock.patch.object(ebay_prices, "get_token", return_value=(TOKEN, "basic")), \
                mock.patch.object(ebay_prices, "due_lookups", side_effect=AssertionError("a normal run started")), \
                contextlib.redirect_stdout(out):
            self.assertEqual(ebay_prices.main(["--out", str(self.sandbox_out())]), 0)
        text = out.getvalue()
        self.assertIn('Search check for "Kuon"', text)
        self.assertIn("::notice title=Search check%3A Kuon::", text)
        self.assertEqual(len(http.searches), 2 * len(ebay_prices.GAME_CHECK_VARIANTS))
        with mock.patch.dict(os.environ, {**env, "EBAY_CHECK_GAME": "No Such Game"}), contextlib.redirect_stdout(io.StringIO()) as nothing:
            self.assertEqual(ebay_prices.main([]), 1)
        self.assertIn("is not a game this script tracks", nothing.getvalue())

    def sandbox_out(self):
        return Path(tempfile.mkdtemp()) / "x.json"

    def test_it_writes_nothing_and_the_workflow_only_passes_the_title(self):
        source = (ROOT / "ebay_prices.py").read_text(encoding="utf-8")
        block = source[source.index("def check_game"):source.index("def check_all")]
        for writer in (".write_text(", "open(", "append_history", "write_latest", "write_series"):
            self.assertNotIn(writer, block)
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("check_game:", text)
        self.assertIn("EBAY_CHECK_GAME: ${{ inputs.check_game }}", text)
        self.assertNotIn("inputs.check_game }}\n        run:", text, "the title is an environment variable, never pasted into a command")


class KeyStaysInOnePlaceTests(unittest.TestCase):
    def test_only_the_price_script_knows_about_the_key(self):
        for name in ("scraper.py", "demand.py", "archive.py", "index.html", "guide.html"):
            path = ROOT / name
            if path.exists():
                self.assertNotIn("EBAY_CLIENT", path.read_text(encoding="utf-8"), name)

    def test_the_price_script_needs_nothing_but_python(self):
        source = (ROOT / "ebay_prices.py").read_text(encoding="utf-8")
        imported = set(re.findall(r"^(?:import|from) ([a-z_0-9]+)", source, flags=re.MULTILINE))
        self.assertTrue(imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names))

    def test_the_price_script_only_writes_under_data_prices(self):
        self.assertEqual(ebay_prices.PRICES_DIR, ROOT / "data" / "prices")
        source = (ROOT / "ebay_prices.py").read_text(encoding="utf-8")
        self.assertEqual(source.count(".write_text("), 4, "latest.json (and index.json), a month of history, series.json and the --out file")
        self.assertIn("write_series(PRICES_DIR / SERIES_NAME,", source)


if __name__ == "__main__":
    unittest.main()


class EditionTests(unittest.TestCase):
    """editions.json: limited and collector's editions, priced on their own and kept off the PS2 index."""

    def setUp(self):
        self.sandbox = Sandbox(self, feed=[mention("Silent Hill 2", 5, "r/ps2")])
        self.sandbox.write("data/ps2_database.json", Sandbox.LIBRARY + ["Resident Evil 4"])
        self.sandbox.feed([mention("Silent Hill 2", 5, "r/ps2"), mention("Resident Evil 4", 4, "r/ps2")])

    def editions(self, pal=(), us=()):
        self.sandbox.write("editions.json", {"lists": {"PAL": list(pal), "US": list(us)}})

    RE4 = {"title": "Resident Evil 4 Limited Edition", "search": "resident evil 4", "require": ["limited edition"]}

    def test_an_edition_without_require_words_is_left_out_and_named(self):
        self.editions(pal=[dict(self.RE4), {"title": "Resident Evil 4 Plain", "search": "resident evil 4"}])
        entries, problems = ebay_prices.load_rare(self.sandbox.root / "editions.json", kind="edition")
        self.assertEqual([entry["title"] for entry in entries], ["Resident Evil 4 Limited Edition"])
        self.assertEqual(entries[0]["kind"], "edition")
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("needs \"require\" words", problems[0])

    def test_an_edition_is_priced_on_its_own_site_by_its_words_and_never_as_the_plain_game(self):
        self.editions(pal=[dict(self.RE4)])

        def answer(params, headers):
            if params["q"] == "resident evil 4 limited edition":
                return page(listing("Resident Evil 4 Limited Edition Steelbook PS2 PAL", 80, "GBP", item_id=1),
                            listing("Resident Evil 4 PS2 PAL", 6, "GBP", item_id=2))
            return two_copies(params, headers)
        code, printed, fake = self.sandbox.run(FakeHttp(answer))
        self.assertEqual(code, 0, printed)
        latest = self.sandbox.latest
        edition = latest["games"]["Resident Evil 4 Limited Edition"]
        self.assertEqual((edition["kind"], edition["level"], edition["sites"]), ("edition", "rare", ["UK"]))
        self.assertEqual((edition["UK"]["copies"], edition["UK"]["median"]), (1, 80.0), "the plain copy is not counted")
        self.assertEqual(latest["editions"], {"PAL": {"Resident Evil 4 Limited Edition": "Resident Evil 4 Limited Edition"}, "US": {}})
        self.assertNotIn("rare", latest, "editions are not on the Rarest page")
        asked = {(call["headers"]["X-EBAY-C-MARKETPLACE-ID"], call["params"]["q"]) for call in fake.searches}
        self.assertNotIn(("EBAY_US", "resident evil 4 limited edition"), asked, "a PAL edition is not looked for in America")
        self.assertIn("Editions: 1 entries, 1 PAL, 0 US, each priced on its own.", printed)
        self.assertNotIn("Resident Evil 4 Limited Edition", [row for row in latest["games"] if latest["games"][row].get("level") == "normal"])

    def test_editions_stay_out_of_the_price_index(self):
        latest = {"games": {"Resident Evil 4 Limited Edition": {"kind": "edition"}, "Kuon": {}}, "currencies": {}}
        index = ebay_prices.index_file([], latest, NOON, ())
        self.assertIn("resident evil 4 limited edition", index["left_out"])
        self.assertNotIn("kuon", index["left_out"])

    def test_the_committed_file_is_well_formed_and_every_edition_has_a_source(self):
        path = Path(__file__).resolve().parent.parent / "editions.json"
        entries, problems = ebay_prices.load_rare(path, kind="edition")
        self.assertEqual(problems, [])
        raw = json.loads(path.read_text(encoding="utf-8"))
        rows = [row for rows in raw["lists"].values() for row in rows]
        self.assertEqual(len(entries), len(rows))
        titles = [row["title"] for row in rows]
        self.assertEqual(len(titles), len(set(titles)), "titles are unique")
        for row in rows:
            self.assertTrue(row["require"], row["title"])
            self.assertTrue(row["evidence"] and all(item["source"].startswith("https://") and item["date"] for item in row["evidence"]), row["title"])
            self.assertTrue(row["contents"] and row["released"] and row["publisher"], row["title"])
        for row in rows:
            if row.get("cover", "").startswith("covers/"):   # a picture of its own box, kept small in covers/
                self.assertRegex(row["cover"], r"^covers/[\w.-]+\.jpg$", row["title"])
                self.assertTrue((path.parent / row["cover"]).is_file(), row["cover"])
                self.assertLess((path.parent / row["cover"]).stat().st_size, 60000, row["title"])
        self.assertIn("Resident Evil 4 Limited Edition", [row["title"] for row in raw["lists"]["PAL"]])
        self.assertIn("Resident Evil 4 Premium Edition", [row["title"] for row in raw["lists"]["US"]])


class WinningEleven7Tests(unittest.TestCase):
    """Winning Eleven 7 World Soccer: International showed no price (2026-10-17): sellers write "Winning Eleven 7
    International", and on eBay UK it is Pro Evolution Soccer 3, so the library's long name matched no listing."""

    @mock.patch.dict(ebay_prices.MARKETS, EXTRA_SITES)   # the committed file names Germany too
    def test_it_is_searched_by_its_short_name_and_by_its_pal_name_on_the_euro_and_uk_sites(self):
        pinned, _ = ebay_prices.load_watchlist()
        game = next(row for row in pinned if row["title"] == "Winning Eleven 7 World Soccer: International")
        self.assertEqual(game["search"], "winning eleven 7")
        placed = ebay_prices.apply_regional_names([dict(game, siblings=[])], ebay_prices.load_regional_names(), [])[0]
        self.assertEqual(placed["markets"]["EBAY_GB"]["search"], "pro evolution soccer 3")

    def test_the_dashboard_shares_a_figure_between_the_two_names(self):
        path = Path(__file__).resolve().parent.parent / "ebay_watchlist.json"
        groups = json.loads(path.read_text(encoding="utf-8"))["same_game"]
        self.assertIn(["Pro Evolution Soccer 3", "Winning Eleven 7 World Soccer: International"], groups)


class EditionNameClashTests(unittest.TestCase):
    """An edition whose title is already a priced game's (the Rarest page lists it) points at that game."""

    def test_an_edition_with_the_name_of_a_priced_game_uses_its_figures(self):
        sandbox = Sandbox(self, feed=[mention("Silent Hill 2", 5, "r/ps2")])
        sandbox.write("rare_games.json", {"lists": {"PAL": [], "US": [{"title": "Resident Evil 4 Premium Edition"}]}})
        sandbox.write("editions.json", {"lists": {"PAL": [], "US": [
            {"title": "Resident Evil 4 Premium Edition", "search": "resident evil 4", "require": ["premium edition"]}]}})
        games, rare_titles = [], None
        library, catalogue = ebay_prices.load_library()
        rare, _ = ebay_prices.load_rare(sandbox.root / "rare_games.json")
        editions, _ = ebay_prices.load_rare(sandbox.root / "editions.json", kind="edition")
        ebay_prices.add_rare_games(games, rare, catalogue)
        placed = ebay_prices.add_rare_games(games, editions, catalogue)
        self.assertEqual(placed["US"], {"Resident Evil 4 Premium Edition": "Resident Evil 4 Premium Edition"})
        self.assertEqual(len(games), 1, "no second game is made for it")
        self.assertNotEqual(games[0].get("kind"), "edition")


class RespaceAndNearMissTests(Quiet):
    """2026-10-30: a name sellers split into words is still the game; the left-out listings that nearly were are counted."""

    def summary(self, *items, wanted, market=US, keyword=False):
        return ebay_prices.summarise(page(*items)[1], wanted, market, keyword)

    def test_a_name_written_as_two_words_is_the_game(self):
        splitters = game("TimeSplitters: Future Perfect")
        result = self.summary(listing("Jeu sony PS2 : TIME SPLITTERS FUTURE PERFECT - complet", 20, "EUR", item_id=1), wanted=splitters, market=DE)
        self.assertEqual((result["status"], result["counted"]), ("ok", 1))

    def test_only_long_words_are_joined_and_a_following_number_still_makes_a_sequel(self):
        splitters = game("TimeSplitters")
        self.assertEqual(self.summary(listing("Time Splitters 2 PS2", 20, item_id=1), wanted=splitters)["counted"], 0)
        self.assertEqual(self.summary(listing("Time Splitters PS2", 20, item_id=2), wanted=splitters)["counted"], 1)
        self.assertIsNone(ebay_prices.respace("silent hill 2", "silent hill 2"), "an exact match needs no joining")
        self.assertEqual(ebay_prices.respace("sil ent hill 2 ps2", "silent hill 2"), "silent hill 2 ps2", "a word of 5+ letters may be split")
        self.assertIsNone(ebay_prices.respace("ho p 2", "hop 2"), "short words are never glued")
        self.assertIsNone(ebay_prices.respace("time splitters 2", "timesplitters 3"), "other words still have to agree")

    def test_unmatched_pairs_count_how_the_left_out_listings_nearly_matched(self):
        turtles = game("Teenage Mutant Ninja Turtles 3: Mutant Nightmare", search="Turtles 3 Mutant Nightmare")
        result = self.summary(listing("TEENAGE MUTANT NINJA TURTLES 3 TMNT MUTANT NIGHTMARE PS2", 20, item_id=1),
                              listing("Board games PS2 value", 5, item_id=2), wanted=turtles)
        self.assertEqual((result["status"], result["near"]), ("unmatched", {"scattered": 1}))
        hunters = self.summary(listing("Zombie Hunters 2 PS2", 10, item_id=3), wanted=game("Zombie Hunters"))
        self.assertEqual(hunters["near"], {"number": 1})
        self.assertNotIn("near", self.summary(listing("Silent Hill 2 PS2", 10, item_id=4), wanted=SH2))
        counted = ebay_prices.summarise(page(listing("Silent Hill 2 PS2", 10, item_id=5), listing("Silent Hill 3 PS2", 10, item_id=6))[1], SH2, US, False)
        self.assertNotIn("near", counted, "pairs that counted a copy keep no near misses")

    def test_the_search_log_adds_near_misses_by_kind_and_game_without_any_title(self):
        kuon = {"title": "Kuon", "level": "normal"}
        run = {"spent": [], "other_searches": 0, "results": [(kuon, "EBAY_US", {"near": {"scattered": 2, "number": 1}}),
                                                                (kuon, "EBAY_GB", {"near": {"scattered": 1}}), (kuon, "EBAY_DE", {})]}
        day = ebay_prices.update_search_log({}, run, NOON)["days"]["2026-10-06"]
        self.assertEqual(day["near"], {"scattered": 3, "number": 1})
        self.assertEqual(day["near_games"], {"Kuon": {"scattered": 3, "number": 1}})


class OwnNameWordsTests(unittest.TestCase):
    """2026-12-23: a word that marks junk or an import must not count when it is part of the game's own name."""

    def reason(self, title, listing_title, market_id):
        market = ebay_prices.MARKETS[market_id]
        item = listing(listing_title, 10.0, currency=market["currency"])
        item["itemWebUrl"] = f"https://{market['site']}/itm/111"
        return ebay_prices.reject_reason(item, game(title), market, True)

    def test_a_collection_is_a_game_on_ebay_france_and_a_pile_of_others_is_not(self):
        self.assertIsNone(self.reason("Sonic Mega Collection Plus", "Sonic Mega Collection Plus PS2 complet", "EBAY_FR"))
        self.assertEqual(self.reason("Okami", "Okami PS2 collection jeux", "EBAY_FR"), "not_a_copy")
        self.assertEqual(self.reason("Sonic Mega Collection Plus", "Sonic Mega Collection Plus PS2 boite seule", "EBAY_FR"), "not_a_copy")

    def test_a_country_in_the_name_is_not_an_import(self):
        self.assertIsNone(self.reason("Arcade USA", "Arcade USA PS2 PAL", "EBAY_GB"))
        self.assertEqual(self.reason("Arcade USA", "Arcade USA PS2 NTSC", "EBAY_GB"), "import")
        self.assertEqual(self.reason("Okami", "Okami PS2 USA", "EBAY_GB"), "import")

    def test_an_edition_keeps_every_rule(self):
        phrases = ("figure", "lot")
        named = {"title": "Batman Action Figure Edition", "search": "batman action figure edition"}
        self.assertEqual(ebay_prices.outside_name(phrases, named), ("lot",))
        self.assertEqual(ebay_prices.outside_name(phrases, {**named, "require": ["figure"]}), phrases)


class SearchLogTests(unittest.TestCase):
    GAME = {"title": "Kuon", "level": "normal"}

    def run_of(self, *spent, other=0):
        return {"spent": [(game, market, n) for game, market, n in spent], "other_searches": other}

    def test_searches_are_added_by_level_site_and_game(self):
        log = ebay_prices.update_search_log({}, self.run_of((self.GAME, "EBAY_US", 2), (self.GAME, "EBAY_GB", 1), other=3), NOON)
        day = log["days"]["2026-10-06"]
        self.assertEqual(day["total"], 6)
        self.assertEqual(day["other"], 3)
        self.assertEqual(day["levels"]["normal"], {"US": 2, "UK": 1})
        self.assertEqual(day["games"], {"Kuon": 3})
        again = ebay_prices.update_search_log(log, self.run_of((self.GAME, "EBAY_US", 2)), NOON)
        self.assertEqual(again["days"]["2026-10-06"]["games"], {"Kuon": 5})

    def test_the_top_games_of_each_level_are_kept_apart(self):
        rare = {"title": "Kuon", "level": "rare"}
        other = {"title": "Okami", "level": "normal"}
        log = ebay_prices.update_search_log({}, self.run_of((self.GAME, "EBAY_US", 2), (rare, "EBAY_GB", 1), (other, "EBAY_US", 4)), NOON)
        day = log["days"]["2026-10-06"]
        self.assertEqual(day["level_games"], {"normal": {"Okami": 4, "Kuon": 2}, "rare": {"Kuon": 1}})
        self.assertEqual(day["games"], {"Okami": 4, "Kuon": 3})

    def test_a_new_day_starts_afresh_and_only_14_days_are_kept(self):
        log = {}
        for day in range(20):
            log = ebay_prices.update_search_log(log, self.run_of((self.GAME, "EBAY_US", 1)), NOON + timedelta(days=day))
        self.assertEqual(len(log["days"]), 14)
        self.assertTrue(all(entry["total"] == 1 for entry in log["days"].values()))

    def test_only_our_own_names_and_counts_are_kept(self):
        log = ebay_prices.update_search_log({}, self.run_of((self.GAME, "EBAY_US", 2)), NOON)
        self.assertNotIn("http", json.dumps(log))
