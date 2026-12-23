"""Scrapes gaming news, Reddit, forum, YouTube and podcast feeds and 4chan's game boards,
matches headlines against the PS2 library and writes a sentiment snapshot to
data/sentiment_feed.json.

Sources live in feeds.json (edit it by hand or from the dashboard's Sources panel).
Each run merges new headlines into the previous snapshot (kept for RETENTION_DAYS),
leaves the file untouched when nothing changed, and exits non-zero when too many
news/Reddit feeds fail so a bad run never overwrites good data. Per-feed health is
written to data/feed_status.json."""

import functools
import html
import json
import os
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import feedparser
import requests
from rapidfuzz import fuzz, process, utils

ROOT = Path(__file__).parent
DATA_DIR = ROOT / "data"
DB_PATH = DATA_DIR / "ps2_database.json"
OUTPUT_PATH = DATA_DIR / "sentiment_feed.json"
RECENT_PATH = DATA_DIR / "sentiment_recent.json"   # the same snapshot without the rows that name no game (the dashboard loads it first)
STATUS_PATH = DATA_DIR / "feed_status.json"
YOUTUBE_IDS_PATH = DATA_DIR / "youtube_channels.json"  # channel link -> channel ID, filled by the scraper
POLL_STATE_PATH = DATA_DIR / "poll_state.json"  # when each source type was last fetched
FEEDS_PATH = ROOT / "feeds.json"

# Regional PS2 title indexes (serial -> title). Titles from every source that
# loads are merged, and the merged set is cached in DB_PATH.
DB_SOURCES = [
    ("EU", "https://raw.githubusercontent.com/garbled1/ps_ripper/master/db_playstation2_official_eu.json"),
    ("US", "https://raw.githubusercontent.com/workhorsylegacy/identify_playstation2_games/master/db_playstation2_official_us.json"),
    # Romanised Japanese names; enable if you want them (adds a lot of noise):
    # ("JP", "https://raw.githubusercontent.com/workhorsylegacy/identify_playstation2_games/master/db_playstation2_official_jp.json"),
]

# Reddit asks for "<platform>:<app-id>:<version> (by /u/<name>)" and throttles
# generic agents harder. Put your own Reddit username here.
USER_AGENT = "python:ps2-sentiment-tracker:1.1 (by /u/SirNovaTofuBlaster)"
REQUEST_TIMEOUT = 15
MAX_ENTRIES_PER_FEED = 50
MATCH_THRESHOLD = 88
BODY_MATCH_THRESHOLD = 93  # body text is noisier than a headline, so it has to match harder
MAX_RATE_LIMIT_WAIT = 90  # seconds
MIN_INDEX_TITLES = 500
SHORT_TITLE_MAX_LEN = 8  # normalised titles shorter than this are matched exactly, not fuzzily
MAX_GRAM_WORDS = 6  # longest run of headline words compared against a title
MIN_GRAM_CHARS = 8  # shorter runs of words match too many titles by accident
MAX_BODY_TOKENS = 120  # only the start of a summary/description is searched
COMMON_TOKEN_SHARE = 0.01  # tokens in more than this share of titles don't narrow the search
RETENTION_DAYS = 14
# A ceiling on the snapshot's size, not the usual limit: RETENTION_DAYS is. It has to hold two
# weeks of items with room to spare. At 5000 it cut the window to nine days; at 12000 it was full
# by 2026-10-13, when Reddit's newest posts brought 1,100-1,550 items a day (two weeks: about
# 18,000, 21,700 on the busiest days). The file is about 600 bytes an item, and GitHub Pages sends
# it compressed (about a tenth of that).
MAX_ITEMS = 30000
# The ceiling raises itself: once the two weeks hold more than 90% of the ceiling, it grows in
# steps of CEILING_STEP so there is always at least 10% room, up to CEILING_HARD_MAX. That last
# limit is about the file, not the count: at about 600 bytes an item, 80,000 items is 48 MB,
# near the 50 MB at which GitHub starts to warn about a file (100 MB is the hard stop).
CEILING_STEP = 5000
CEILING_HARD_MAX = 80000
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M UTC"
FETCH_TIME_BUDGET = 600  # seconds from the first extra feed; YouTube/podcast feeds not reached by then wait
HOST_FAILURE_LIMIT = 3  # consecutive YouTube/podcast host-level failures skip the rest of that host
# ...but a host that answers at once with a server error (YouTube's 503s, which on some nights hit about a third of the
# requests at random) costs no time, so it takes this many in a row: at 3, one bad patch skipped 120 of 125 channels.
HOST_ERROR_LIMIT = 10
# Reddit turning GitHub's servers away (HTTP 401/403/404 for every address, since 2026-11-17): after this many refusals in
# a run that Reddit has not answered once, the rest are not sent. Eleven requests a minute apart were ten minutes an hour.
REDDIT_BLOCKED_AFTER = 2
REDDIT_BLOCKED_CODES = {401, 403, 404}
POLL_TOLERANCE = timedelta(minutes=20)  # at most this early, and at most a twentieth of the interval
# How often each source type may be fetched (feeds.json "poll_every_hours"): a quarter or half
# of an hour, or whole hours from 1 to 24. scrape_loop.py keeps the scraper running and starts
# it whenever a type is due.
SUB_HOUR_INTERVALS = (0.25, 0.5)

# Sources are configured in feeds.json. News and Reddit are the core feeds: when
# too many of them fail the run aborts. Everything else is an extra whose failures
# are only reported, so an outage on one platform can't block updates. The order
# here is the order they are fetched in: forums and boards are a handful of quick
# requests, so they go before the hundreds of YouTube and podcast feeds that can
# use up the time budget.
SOURCE_TYPES = ("news", "reddit", "forum", "4chan", "youtube", "podcast")
CORE_TYPES = {"news", "reddit"}
YOUTUBE_FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id={}"
# Reddit allows roughly one unauthenticated request per minute, so subreddits are fetched
# a few at a time as one combined multireddit feed of their newest posts (not "hot": that
# listing returned the same 50 popular posts and missed most new ones), a minute apart.
REDDIT_FEED_URL = "https://www.reddit.com/r/{}/new/.rss?limit={}"
REDDIT_LIMIT = 100            # the most posts Reddit gives in one listing
REDDIT_SUBS_PER_REQUEST = 3   # subreddits of one group combined into one request
REDDIT_REQUEST_GAP = 61       # seconds between two Reddit requests
SOURCE_PREFIX = {"youtube": "YouTube: ", "podcast": "Podcast: ", "forum": "Forum: "}
# 4chan's boards are read through its read-only JSON API (github.com/4chan/4chan-API): one
# request per board for the catalog, which holds the opening post of every live thread. Its
# rules: at most one request a second, send If-Modified-Since, name 4chan as the source and
# link to it. Nothing a poster wrote is kept or shown: see analyze_thread().
BOARD_TYPE = "4chan"
BOARD_CATALOG_URL = "https://a.4cdn.org/{}/catalog.json"
BOARD_THREAD_URL = "https://boards.4chan.org/{}/thread/{}"
BOARD_THREAD_JSON_URL = "https://a.4cdn.org/{}/thread/{}.json"
# Replies are read for the names of PS2 games and for nothing else (the maintainer's decision of 2026-10-14, which widens
# 2026-10-07's "opening post only"): the last few replies the catalog carries with each thread, and, for a thread that
# already names a game, its other replies from the thread's own file. A board reads at most this many such files per run,
# busiest threads first, and stops after this many seconds of them.
BOARD_THREAD_READS = 20
BOARD_THREAD_BUDGET = 120
BOARD_PATTERN = re.compile(r"[a-z0-9]{1,6}")
BOARD_REQUEST_GAP = 1.1  # seconds between two catalog requests
# A Last-Modified date as servers write it ("Wed, 07 Oct 2026 13:31:02 GMT"). It is sent back
# word for word as If-Modified-Since, so anything of another shape is not stored or sent.
HTTP_DATE_PATTERN = re.compile(r"[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT")
BOARD_GAMES_NAMED = 3  # a thread's line names this many games and counts the rest
BOARD_MAX_AGE = timedelta(days=20 * 365)  # a thread dated outside this (or in the future) has no usable date
LINE_BREAK_PATTERN = re.compile(r"<br\s*/?>", re.IGNORECASE)
# How the matcher's normalise() splits text into words. rapidfuzz does it one way when it is
# compiled (the underscore separates words) and another in pure Python (it does not), so
# post_words() tries both and keeps whichever agrees with normalise().
POST_WORD_PATTERNS = (re.compile(r"[^\W_]+"), re.compile(r"\w+"))
SENTENCE_END_PATTERN = re.compile(r"[.!?\n]")
# After a name's number these make it a count, not part of the name: "Yakuza 2 days ago".
TIME_UNITS = {"second", "seconds", "sec", "secs", "minute", "minutes", "min", "mins", "hour", "hours", "hr", "hrs",
              "day", "days", "week", "weeks", "month", "months", "year", "years", "yr", "yrs", "time", "times"}
SEQUEL_NUMBERS = range(2, 21)  # "Max Payne 2" is another game than Max Payne; "Okami 2006" is a year
CHANNEL_ID_PATTERN = re.compile(r"UC[0-9A-Za-z_-]{22}")
# The dashboard uses this exact pattern too, so a feed link it accepts always loads here:
# http(s), an ASCII host name with at least one dot, an optional port, printable ASCII after.
FEED_URL_PATTERN = re.compile(r"https?://(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+(?::[0-9]{1,5})?(?:[/?#][!-~]*)?")
# YouTube sources can also be added by channel link (the dashboard normalises pasted
# links to this form); the scraper looks the channel ID up once and remembers it.
YOUTUBE_CHANNEL_URL_PATTERN = re.compile(r"https://www\.youtube\.com/(?:@|c/|user/)[^/?#\s]+")
CANONICAL_CHANNEL_PATTERN = re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[0-9A-Za-z_-]{22})"')
SUBREDDIT_PATTERN = re.compile(r"[A-Za-z0-9_]{2,21}")

# Posts from sources with this role count as PS2 context on their own.
PS2_ROLE = "ps2"
PS2_CONTEXT_PATTERN = re.compile(r"\b(?:ps2|ps 2|playstation ?2|pcsx2)\b", re.IGNORECASE)

# Remaster wording splits in two. Strong terms flag on their own; weak ones are
# ordinary English ("my PS2 collection", "he returns to the series") and only
# flag when the item also matched a PS2 game.
REMASTER_STRONG_PATTERN = re.compile(
    r"\b(remaster|remake|reboot|reviv|hd version|director['’]s cut|re-?release)",
    re.IGNORECASE,
)
REMASTER_WEAK_PATTERN = re.compile(
    r"\b(collections?\b|ports?\b|ported\b|returns?\b|enhanced)",
    re.IGNORECASE,
)
# Kept so anything matching either half still matches this name.
REMASTER_PATTERN = re.compile(
    REMASTER_STRONG_PATTERN.pattern + "|" + REMASTER_WEAK_PATTERN.pattern, re.IGNORECASE
)

# News about games going digital-only and discs being phased out: the dashboard's "Digital-Only
# News" view, for gauging how much of it there is. Read from the headline alone, for every item
# whether or not it names a PS2 game, so the whole snapshot can be flagged again whenever these
# words change. Wanted: "Phantom Blade Zero Confirmed Digital-Only Despite Promised Physical
# Release", "... About To Ditch Discs", "No Physical Edition Is Coming", game-key cards, the physical
# media debate. Not wanted: a physical release announced, a "Digital Deluxe Edition", the PS5
# Digital Edition, Digital Foundry, Discord ("disc" is matched as a whole word), an all-digital
# showcase or a digital-only sale, a how-to ("ditch the disc: install to HDD").
DIGITAL_PLATFORM = r"(?:(?:ps[45]|playstation\s*[45]|xbox(?:\s+series\s+[xs])?|switch\s*2?|nintendo\s+switch\s*2?|pc|console)\s+)?"
DIGITAL_PHYSICAL = (r"(?:physical(?:\s+(?:media|games?|copies|copy|editions?|releases?|versions?|discs?))?"
                    r"|discs?(?:\s+(?:drives?|versions?|releases?|editions?|copies|copy))?|cartridges?"
                    r"|retail\s+(?:copies|copy|release|version))\b"
                    r"(?!\s+(?:required|needed|swap\w*|left|remaining)\b)")   # "no disc required", "no physical copies left"
# Wording about digital itself. Shows and sales go digital too ("an all-digital showcase", "digital
# only sale"), so these count only when the headline is not about an event.
DIGITAL_WORDING_PATTERN = re.compile(
    r"\bdigital[\s-]*only\b"
    r"|\b(?:all|fully|entirely|purely|exclusively|full|100%)[\s-]+digital\b"
    r"|\bgo(?:es|ing|ne)?\s+(?:all[\s-]+)?digital\b",
    re.IGNORECASE)
DIGITAL_EVENT_PATTERN = re.compile(
    r"\b(?:showcase|presentation|event|direct|broadcast|livestream|stream|conference|ceremony|sale|bonus|deluxe|"
    r"edition|foundry|bundle|comics?|e3|gamescom|state\s+of\s+play|game\s+awards|summer\s+game\s+fest|tokyo\s+game\s+show)\b",
    re.IGNORECASE)
# Wording about physical copies going away, and the debate around it.
PHYSICAL_GOING_PATTERN = re.compile(
    r"\bdisc[\s-]?less\b"
    r"|\bno\s+(?!(?:\w+\s+){0,3}(?:required|needed|swap\w*|left|remaining)\b)" + DIGITAL_PLATFORM + DIGITAL_PHYSICAL +
    r"|\b(?:won'?t|will\s+not|not|never|no\s+longer)\s+(?:be\s+)?(?:get(?:s|ting)?|have|having|receiv\w*|see\w*|launch\w*\s+with|com\w*\s+with)"
    r"\s+(?:an?\s+|any\s+)?" + DIGITAL_PLATFORM + DIGITAL_PHYSICAL +
    r"|\b" + DIGITAL_PHYSICAL + r".{0,40}?\bno\s+longer\b"
    r"|\bwithout\s+(?:an?\s+)?" + DIGITAL_PHYSICAL +
    r"|\b(?:skip|skips|skipping|skipped|lack|lacks|lacking|ditch|ditches|ditching|ditched|kill|kills|killing|killed|end|ends|ending|ended|"
    r"drop|drops|dropping|dropped|scrap|scraps|scrapping|scrapped|abandon\w*|phas(?:e|es|ed|ing)\s+out|discontinu\w*|"
    r"cancel\w*|pull\w*|(?:stop\w*|no\s+longer)\s+(?:making|producing|releasing|selling|printing|manufacturing))\s+(?:off\s+)?"
    r"(?:(?:its|the|a|all|their|any)\s+)*(?:(?:(?:release|production)\s+)?of\s+)?(?:games?\s+on\s+)?" + DIGITAL_PLATFORM + DIGITAL_PHYSICAL +
    r"|\bend\s+of\s+(?:the\s+)?" + DIGITAL_PHYSICAL +
    r"|\b" + DIGITAL_PHYSICAL + r".{0,40}?\b(?:cancel\w*|scrapped|pulled|dropped|axed|dead|dying|discontinued|phased\s+out|going\s+away)"
    r"|\bgame[\s-]?key\s+cards?\b"
    r"|\bphysical\s+media\b"
    r"|\bphysical\s+(?:vs\.?|versus|or)\s+digital\b|\bdigital\s+(?:vs\.?|versus|or)\s+physical\b"
    r"|\bcode[\s-]+in[\s-]+(?:a[\s-]+)?box\b"
    r"|\b(?:s[oó]lo|solamente|apenas|exclusivamente|somente)\s+(?:em\s+|en\s+)?digital\b"
    r"|\bsem\s+vers[aã]o\s+(?:em\s+)?(?:disco|f[ií]sica)\b|\bsin\s+(?:versi[oó]n\s+)?(?:f[ií]sica|disco)\b"
    r"|\bfim\s+dos\s+discos\b|\bfin\s+de\s+los\s+discos\b",
    re.IGNORECASE)
# How-to and modding headlines use the same words ("Ditch the disc: install PS2 games to HDD").
DIGITAL_HOWTO_PATTERN = re.compile(r"\b(?:opl|hdd|install(?:ing)?|emulat\w*|iso|usb|how\s+to|tutorial)\b", re.IGNORECASE)


# Sentiment is about tone, not subject. Words that describe what a story is
# about (remaster, announce, revival) used to count as positive, which scored
# every remaster announcement as good news; they are tracked separately now.
POSITIVE_STEMS = ("masterpiece", "amazing", "love", "best", "classic", "brilliant",
                  "great", "favourite", "favorite", "underrated", "gorgeous", "perfect")
NEGATIVE_STEMS = ("bug", "worst", "broken", "terrible", "flop", "disaster",
                  "disappoint", "overrated", "awful", "unplayable", "janky")
HYPE_STEMS = ("hype", "announce", "revival", "remaster", "remake", "confirmed", "leak")
NEGATORS = {"not", "no", "never", "isn", "aren", "wasn", "doesn", "didn", "won", "hardly", "barely"}
NEGATION_WINDOW = 3  # tokens before a sentiment word that can flip it

# --- Title cleaning -------------------------------------------------------
# Index entries that are discs/tools rather than games.
JUNK_TITLE_PATTERN = re.compile(
    r"zzz_|demo disc|magazine demo|hits demo|network access disc|swap magic"
    r"|action replay|greatest hits vol|\bsampler\b",
    re.IGNORECASE,
)
BRACKET_PATTERN = re.compile(r"\s*\[[^\]]*\]")  # "[Platinum]", "[Demo]", "[Der Herr der Ringe]"
# "Thing, The" -> "The Thing", and before a subtitle too:
# "Getaway, The: Black Monday" -> "The Getaway: Black Monday".
INVERTED_ARTICLE_PATTERN = re.compile(r"^([^:]+?),\s*(The|A|An)(:.*)?$")
# A word that pins down which entry of a series a title is: "2", "2005", "ex3".
# After normalisation every numeral is a digit run, roman ones included.
NUMERAL_TOKEN = re.compile(r"\d")
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")

# Roman numerals are written both ways ("Jak II" vs "Jak 2", "Final Fantasy X"
# vs "FF10"), so both sides are normalised to digits before anything is compared.
ROMAN_TO_ARABIC = {
    "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7",
    "viii": "8", "ix": "9", "x": "10", "xi": "11", "xii": "12", "xiii": "13",
    "xiv": "14", "xv": "15", "xvi": "16", "xvii": "17", "xviii": "18",
    "xix": "19", "xx": "20",
}

# Words too common to narrow a search by, on top of the ones measured from the index.
STOPWORDS = {
    "the", "a", "an", "of", "and", "or", "in", "on", "at", "to", "for", "with",
    "is", "it", "its", "this", "that", "from", "by", "as", "be", "was", "are",
    "game", "games", "ps2", "playstation", "new", "now", "my", "i", "you",
}

# Short one-word titles that are common English words / names need PS2 context
# in the headline to count as a match. These distinctive ones do not.
DISTINCTIVE_SHORT = {"ico", "okami", "vexx", "genji", "kessen"}

POSSESSIVE = re.compile(r"(\w)['\u2019]s\b")

# Library entries that are not PS2 games (2026-10-17: "The Cabal" is an ordinary phrase; 2026-10-21: "Retro" was
# named by 50 rows in two weeks, 44 of them only because the word "retro" stood in a text that also said PS2).
# They never match, and rows saved with one lose it.
NOT_GAMES = {"the cabal", "retro"}

# A famous game one letter away from a PS2 title: the fuzzy pass must not take the first for the second (2026-10-26:
# "Dragon Age" filled the feed as Dragon Rage, 17 rows; "Astro Bot" as Astro Boy, 8; "Crash Team Racing Nitro-Fueled"
# as Crash Tag Team Racing, 4). Library title (normalised) -> the other game's names, which never match it by fuzz.
LOOKALIKES = {
    "dragon rage": ("dragon age",),
    "astro boy": ("astro bot",),
    "crash tag team racing": ("crash team racing",),
    "legend of herkules": ("legend of heroes",),
    "nba street": ("street fighter",),
    "gran turismo 4": ("gran turismo 5", "gran turismo 6", "gran turismo 7", "gran turismo sport"),
}

# Library titles that are ordinary words or phrases ("Black", "a Christmas gift", "a road trip"). In a text that does not
# itself say PS2 (headline and body together), such a name is not taken for the game, whatever the source: a PS2
# subreddit's post that merely uses the word is not about the game (2026-10-26: Black 22 rows, Scaler 9, Bully 9,
# Gift 4, Road Trip 4, Gun 3, World Fighting 3).
ORDINARY_TITLES = {"black", "gift", "gun", "scaler", "road trip", "world fighting", "bully"}
# ...except these, when the text writes the name with a capital letter ("20th anniversary of Bully"): a real name far
# more often than the lower-case verb.
CAPITALISED_NAMES = {"bully"}


def names_lookalike(title, text_norm):
    """True when the normalised text has a run of words that is a lookalike's name for this title."""
    padded = f" {text_norm} "
    return any(f" {other} " in padded for other in LOOKALIKES.get(normalise(title), ()))


# Half a title that is only an ordinary word ("Hardware" from "Hardware: Online Arena" claimed every text
# about consoles and hardware, 2026-10-17). Such a half is not a name; the whole title still matches.
GENERIC_HALVES = {"hardware", "anniversary"}   # "anniversary" (Tomb Raider: Anniversary) claimed "Happy 26th Anniversary to PlayStation 2", 2026-10-26

# Abbreviations and alternate names that fuzzy matching can't bridge. Roman/Arabic
# pairs are handled by normalisation now, so only true abbreviations belong here.
# Keys are matched against runs of up to 4 words in the headline.
TITLE_ALIASES = {
    "gta 3": "Grand Theft Auto III",
    "gta vice city": "Grand Theft Auto: Vice City",
    "gta vc": "Grand Theft Auto: Vice City",
    "gta san andreas": "Grand Theft Auto: San Andreas",
    "gta sa": "Grand Theft Auto: San Andreas",
    "gta lcs": "Grand Theft Auto: Liberty City Stories",
    "gta vcs": "Grand Theft Auto: Vice City Stories",
    "re4": "Resident Evil 4",
    "code veronica": "Resident Evil Code: Veronica X",
    "mgs2": "Metal Gear Solid 2: Sons of Liberty",
    "mgs3": "Metal Gear Solid 3: Snake Eater",
    "ffx": "Final Fantasy X",
    "ff10": "Final Fantasy X",
    "ffx 2": "Final Fantasy X-2",
    "ff12": "Final Fantasy XII",
    "ffxii": "Final Fantasy XII",
    "kh2": "Kingdom Hearts II",
    "dmc3": "Devil May Cry 3: Dante's Awakening",
    "sh2": "Silent Hill 2",
    "sh3": "Silent Hill 3",
    "sh4": "Silent Hill 4: The Room",
    "sotc": "Shadow of the Colossus",
    "p3fes": "Persona 3 FES",
    "smt nocturne": "Shin Megami Tensei: Nocturne",
    "dq8": "Dragon Quest VIII: Journey of the Cursed King",
    "gow2": "God of War II",
    "jak and daxter": "Jak and Daxter: The Precursor Legacy",
    "rockstar bully": "Bully",
    "canis canem edit": "Bully",
}

# Used only to guarantee coverage of well-known titles; always merged into the
# index titles (e.g. names that differ between regions, like Bully).
# A PS2 game's name is also the start of a newer game's: "God of War" begins "God of War Ragnarök" and
# "God of War (2018)". Words that, right after the PS2 title, mean the text is about the newer game
# (normalised, after normalise()). A text is not about the PS2 game when every place its name appears is
# followed by one of them. Add a series here when a newer game of the same name floods the feed.
NEWER_GAME_FOLLOWERS = {
    "god of war": (("ragnarok",), ("ragnarök",), ("2018",), ("laufey",)),
    # 2026-10-26: each filled the feed with rows about a newer game (Half-Life 2 19 rows, Monster Hunter 28, Max Payne 14,
    # Spider-Man 14). The PS2 had one Half-Life (a port of the first game) and no sequel. Not listed on purpose: remakes and
    # sequels the maintainer's fixtures count ("Persona 4 Revival", "Kingdom Hearts I-III"): they are PS2 franchise news.
    "half life": (("2",), ("3",), ("alyx",), ("blue", "shift"), ("opposing", "force")),
    "monster hunter": (("wilds",), ("world",), ("rise",), ("stories",), ("outlanders",), ("now",), ("sunbreak",), ("iceborne",), ("puzzles",)),
    "max payne": (("3",), ("remake",), ("1", "2"), ("1", "and", "2")),
    "spider man": (("miles",), ("morales",), ("remastered",), ("remake",), ("4",)),
    "miami vice": (("reboot",), ("ps5",), ("movie",), ("film",)),
    "crazy taxi": (("los",), ("city",)),
    "midnight club": (("los",), ("la",)),
}


FALLBACK_TITLES = [
    ".hack//Infection", ".hack//Mutation", ".hack//Outbreak", ".hack//Quarantine",
    ".hack//G.U. Vol. 1//Rebirth", ".hack//G.U. Vol. 2//Reminisce", ".hack//G.U. Vol. 3//Redemption",
    "Silent Hill 2", "Silent Hill 3", "Silent Hill 4: The Room", "Silent Hill: Origins",
    "Silent Hill: Shattered Memories",
    "Metal Gear Solid 2: Sons of Liberty", "Metal Gear Solid 3: Snake Eater", "Metal Gear Solid: Portable Ops",
    "Grand Theft Auto III", "Grand Theft Auto: Vice City", "Grand Theft Auto: San Andreas",
    "Grand Theft Auto: Liberty City Stories", "Grand Theft Auto: Vice City Stories",
    "Shadow of the Colossus", "Ico", "Persona 3", "Persona 3 FES", "Persona 4", "Okami",
    "Final Fantasy X", "Final Fantasy X-2", "Final Fantasy XI", "Final Fantasy XII",
    "God of War", "God of War II",
    "Resident Evil 4", "Resident Evil Code: Veronica X", "Resident Evil Outbreak",
    "Kingdom Hearts", "Kingdom Hearts II", "Bully", "Burnout 3: Takedown", "Burnout Revenge", "Black",
    "SSX Tricky", "SSX 3", "Tony Hawk's Pro Skater 3", "Tony Hawk's Underground", "Tony Hawk's Underground 2",
    "Ratchet & Clank", "Ratchet & Clank: Going Commando", "Ratchet & Clank: Up Your Arsenal",
    "Ratchet: Deadlocked",
    "Jak and Daxter: The Precursor Legacy", "Jak II", "Jak 3", "Jak X: Combat Racing",
    "Sly Cooper and the Thievius Raccoonus", "Sly 2: Band of Thieves", "Sly 3: Honor Among Thieves",
    "Zone of the Enders", "Zone of the Enders: The 2nd Runner",
    "Gran Turismo 3: A-Spec", "Gran Turismo 4", "Tekken 4", "Tekken 5", "Virtua Fighter 4",
    "Soulcalibur II", "Soulcalibur III", "Dragon Ball Z: Budokai 3", "Dragon Ball Z: Budokai Tenkaichi 3",
    "Xenosaga Episode I", "Xenosaga Episode II", "Xenosaga Episode III",
    "Suikoden III", "Suikoden IV", "Suikoden V", "Suikoden Tactics",
    "Star Ocean: Till the End of Time", "Valkyrie Profile 2: Silmeria", "Odin Sphere",
    "Castlevania: Lament of Innocence", "Castlevania: Curse of Darkness",
    "Max Payne", "Max Payne 2: The Fall of Max Payne",
    "Prince of Persia: The Sands of Time", "Prince of Persia: Warrior Within",
    "Prince of Persia: The Two Thrones",
    "Viewtiful Joe", "Viewtiful Joe 2", "Dark Cloud", "Dark Chronicle", "Yakuza", "Yakuza 2",
    "Onimusha: Warlords", "Onimusha 2: Samurai's Destiny", "Onimusha 3: Demon Siege",
    "Onimusha: Dawn of Dreams",
    "Shin Megami Tensei: Nocturne", "Shin Megami Tensei: Digital Devil Saga",
    "Shin Megami Tensei: Digital Devil Saga 2", "Rogue Galaxy",
]


def clean_title(raw):
    """Normalises one index entry; returns None for entries that aren't games."""
    if not isinstance(raw, str) or JUNK_TITLE_PATTERN.search(raw):
        return None
    title = BRACKET_PATTERN.sub("", raw)
    title = re.sub(r"\s+", " ", title).lstrip(". ").rstrip()
    match = INVERTED_ARTICLE_PATTERN.match(title)
    if match:
        title = f"{match.group(2)} {match.group(1)}{match.group(3) or ''}"
    return title or None


def written_as_title(title, text):
    """Whether `text` writes `title` itself, as a word of its own: the letters of "XIII", not a "13" that came from
    a voltage ("13.5-14.5V"), a version ("GoldHen 13.52") or a count. Used for a title that is only a number, which
    normalise() turns into digits like every other 13 in the text (2026-10-21)."""
    return bool(re.search(rf"(?<![\w.]){re.escape(title)}(?!\w)(?!\.\d)", text or "", re.IGNORECASE))


def normalise(text):
    """Lower-cases, strips punctuation (rapidfuzz) and turns roman numerals into digits,
    so "Jak II" and "Jak 2" compare equal on both sides of every match."""
    base = utils.default_process(text or "")
    if not base:
        return ""
    return " ".join(ROMAN_TO_ARABIC.get(tok, tok) for tok in base.split())


def read_cached_titles():
    try:
        raw = json.loads(DB_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {t for t in map(clean_title, raw) if t} if isinstance(raw, list) else set()


def load_ps2_titles(session):
    """Merges the online indexes, the local cache and the fallback list into one sorted title list.
    With TITLES_FROM_CACHE=1 (every round of scrape_loop.py but its first) a full local cache is
    used as it is, instead of downloading the indexes again every few minutes."""
    if os.environ.get("TITLES_FROM_CACHE") == "1":
        cached = read_cached_titles()
        if len(cached) >= MIN_INDEX_TITLES:
            return sorted(cached | set(FALLBACK_TITLES))
    fetched = set()
    for label, url in DB_SOURCES:
        try:
            response = session.get(url, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            entries = list(response.json().values())
        except (requests.RequestException, ValueError, AttributeError) as e:
            print(f"Could not fetch {label} index ({e})")
            continue
        cleaned = {t for t in map(clean_title, entries) if t}
        print(f"Loaded {len(cleaned)} titles from {label} index")
        fetched |= cleaned

    cached = read_cached_titles()
    indexed = fetched | cached  # a failed source never shrinks the cache
    if len(fetched) >= MIN_INDEX_TITLES and indexed != cached:
        DB_PATH.write_text(json.dumps(sorted(indexed), indent=0, ensure_ascii=False) + "\n", encoding="utf-8")
    if not indexed:
        print("No index available; using the built-in fallback list only")
    return sorted(indexed | set(FALLBACK_TITLES))


class TitleMatcher:
    """Matches text to PS2 titles: aliases, exact short titles, name variants, then fuzzy.

    The fuzzy pass compares runs of words from the text against candidate titles.
    It scores with plain ratio, which is strict in the two ways that matter:

    - Length. WRatio rewards a good *substring* match, so a generic run of words
      like "collector s edition" scored 90 against "The Godfather: Collector's
      Edition" simply by appearing inside it. ratio counts what the title has and
      the text doesn't, so a gram has to account for most of a title to match it.
    - Word order. token_sort_ratio sorts the words before comparing, so "Ace
      Combat" scored 100 against the unrelated title "Combat Ace" and every Ace
      Combat headline was filed under it. Titles are written in one order.

    One game is claimed once per text: two database spellings of a title count as
    one, and a title whose words sit inside a longer matched title is dropped (see
    _drop_contained).

    Candidates are narrowed through a token index first, so most text costs a few
    set lookups instead of thousands of string comparisons."""

    def __init__(self, titles):
        self.fuzzy_titles, self.fuzzy_norms, self.fuzzy_required = [], [], []
        self.short = {}  # normalised title -> (title, needs_ps2_context)
        self.variants = {}  # normalised main title / subtitle -> (title, needs_ps2_context)
        # The index lists some games twice ("Need for Speed Most Wanted" and "Need for
        # Speed: Most Wanted"). They are one game, reported under one spelling.
        self.canonical = {}  # normalised title -> the spelling every match of it uses
        seen = set()
        for title in titles:
            norm = normalise(title)
            if not norm or norm in seen or norm in NOT_GAMES:
                continue
            seen.add(norm)
            self.canonical[norm] = title
            if len(norm) >= SHORT_TITLE_MAX_LEN:
                self.fuzzy_titles.append(title)
                self.fuzzy_norms.append(norm)
                self.fuzzy_required.append({t for t in norm.split() if NUMERAL_TOKEN.search(t)})
            else:
                # A one-word title is ambiguous unless a digit pins it down ("ssx 3").
                # A title that is *only* a number is the most ambiguous of all:
                # "XIII" normalises to "13", which is also a date, a count and a version.
                ambiguous = " " not in norm and norm not in DISTINCTIVE_SHORT \
                    and (norm.isdigit() or not any(c.isdigit() for c in norm))
                self.short[norm] = (title, ambiguous)
        self.aliases = {normalise(k): v for k, v in TITLE_ALIASES.items()}
        self._add_possessive_aliases(titles)
        self._build_token_index()
        self._build_variants(titles, seen)

    def _add_possessive_aliases(self, titles):
        """People type "Cabelas Outdoor Adventures" without the apostrophe, which normalise() reads as one
        word and the library's "Cabela's" as two. A title of three or more words with a possessive in it
        (at most four words, the longest run the matcher reads) also answers to its spelling without the
        apostrophe, in any capitals. A spelling two titles share is not used."""
        found = {}
        for title in titles:
            joined = POSSESSIVE.sub(r"\1s", title)
            if joined == title:
                continue
            name = normalise(joined)
            norm = normalise(title)
            tokens = name.split()
            if not 3 <= len(tokens) <= 4 or name in self.aliases or name in self.canonical:
                continue
            found.setdefault(name, set()).add(self.canonical.get(norm, title))
        for name, owners in found.items():
            if len(owners) == 1:
                self.aliases[name] = next(iter(owners))

    def _build_token_index(self):
        """token -> indices of fuzzy titles containing it, skipping tokens so common
        they wouldn't narrow anything down. The distinctive tokens double as the test
        for whether a run of words is worth comparing at all."""
        frequency = Counter()
        for norm in self.fuzzy_norms:
            frequency.update(set(norm.split()))
                # 1% of ~3,100 titles is about 31, which excludes words like "silent" or
        # "hill" that appear across a franchise but still identify it. The cap is
        # on genuinely generic words ("the", "2", "world"), not on series names.
        ceiling = max(30, int(len(self.fuzzy_norms) * COMMON_TOKEN_SHARE))
        self.distinctive_tokens = {t for t, n in frequency.items() if n <= ceiling and t not in STOPWORDS}
        self.token_index = defaultdict(set)
        for index, norm in enumerate(self.fuzzy_norms):
            tokens = set(norm.split()) - STOPWORDS
            distinctive = tokens & self.distinctive_tokens
            # Every title needs at least one way in; a title made only of common
            # words is indexed under its rarest one.
            if not distinctive and tokens:
                distinctive = {min(tokens, key=lambda t: frequency[t])}
            for token in distinctive:
                self.token_index[token].add(index)

    def _build_variants(self, titles, taken):
        """Indexes both halves of a title with a colon as names for it: "Metal Gear
        Solid 3" and "Snake Eater" both mean Metal Gear Solid 3: Snake Eater. A half
        that two different games share ("Prince of Persia", "Silent Hill") is dropped
        as ambiguous.

        Every variant needs the text to mention the PS2, however long it is. A half
        is a fragment of a name rather than the name itself, so on its own it claims
        far too much: "War on Terror" is Fugitive Hunter in a PS2 context and an
        ordinary phrase in a GTA 6 article, and "Zone of the Enders" names the PS2
        game, the GBA one, and the anime. Exempting the longer halves assumed length
        meant specificity; it does not."""
        claims = {}
        for title in titles:
            if ":" not in title:
                continue
            head, tail = title.split(":", 1)
            for part in (head, tail):
                name = normalise(part)
                tokens = name.split()
                if len(name) < SHORT_TITLE_MAX_LEN or name in taken or name in self.aliases or name in GENERIC_HALVES:
                    continue
                if all(t in STOPWORDS for t in tokens):
                    continue
                if not (set(tokens) & self.distinctive_tokens):
                    continue  # nothing here identifies a particular game
                claims.setdefault(name, set()).add(title)
        for name, owners in claims.items():
            if len(owners) != 1:
                continue  # two games share it: not a usable name
            self.variants[name] = (next(iter(owners)), True)

    def summary(self):
        return (f"{len(self.fuzzy_titles)} fuzzy, {len(self.short)} short, "
                f"{len(self.variants)} variants, {len(self.aliases)} aliases, "
                f"{len(self.token_index)} index tokens")

    @staticmethod
    def _has_ps2_context(text, ps2_source):
        return bool(PS2_CONTEXT_PATTERN.search(text)) or ps2_source

    def _grams(self, tokens):
        """Runs of 2..MAX_GRAM_WORDS words that are long enough and specific enough to
        identify a game, longest first. Single words are left to the alias and short-title
        passes; on their own they match franchises too loosely."""
        grams = {" ".join(tokens[i:i + n])
                 for n in range(2, MAX_GRAM_WORDS + 1)
                 for i in range(len(tokens) - n + 1)}
                # Length alone, plus at least one word that isn't a stopword: a run like
        # "back in the day" or "collector s edition" has nothing to anchor on, while
        # "silent hill 2" does even though "silent" and "hill" recur across a series.
        usable = [g for g in grams
                  if len(g) >= MIN_GRAM_CHARS and (set(g.split()) - STOPWORDS)]
        return sorted(usable, key=lambda g: (-len(g), g))

    def _fuzzy_matches(self, norm, threshold):
        """Fuzzy title matches as (title, score, the run of words that matched), best first."""
        tokens = norm.split()
        if len(tokens) < 2:
            return []
        token_set = set(tokens)
        candidates = set()
        for token in token_set - STOPWORDS:
            candidates |= self.token_index.get(token, frozenset())
        if not candidates:
            return []
        candidates = sorted(candidates)
        candidate_norms = [self.fuzzy_norms[i] for i in candidates]
        found = {}
        for gram in self._grams(tokens):
            hit = process.extractOne(gram, candidate_norms,
                                     scorer=fuzz.ratio, score_cutoff=threshold)
            if not hit:
                continue
            index = candidates[hit[2]]
            # A title's numbers must appear in the text, so "Final Fantasy X" doesn't
            # match "Final Fantasy XVI", "FIFA 25" doesn't match "FIFA 2005" and
            # "Street Fighter 6" doesn't match "Street Fighter EX3".
            if not self.fuzzy_required[index] <= token_set:
                continue
            title = self.fuzzy_titles[index]
            if names_lookalike(title, gram):
                continue
            # A title that ends in a number ("Resident Evil 4") is not named by a run of words with no number in it, the
            # number being somewhere else in the text ("4 of Resident Evil's action games"). Another number is a
            # sequel's name and still counts ("Star Wars Battlefront 3" for Battlefront II).
            if self.fuzzy_norms[index].split()[-1].isdigit() and not any(word.isdigit() for word in gram.split()):
                continue
            # A run that starts or ends on a filler word the title does not ("a street" for NBA Street) is a stray match.
            spoken, named = gram.split(), self.fuzzy_norms[index].split()
            if len(named) > 1 and ((spoken[0] in STOPWORDS and spoken[0] != named[0])
                                   or (spoken[-1] in STOPWORDS and spoken[-1] != named[-1])):
                continue
            score = round(hit[1])
            if title not in found or score > found[title][0]:
                found[title] = (score, gram)
        return [(title, score, gram)
                for title, (score, gram) in sorted(found.items(), key=lambda pair: -pair[1][0])]

    @staticmethod
    def _occurrences(tokens, run):
        """Every (start, end) at which a run of words appears in the text."""
        size = len(run)
        return [(i, i + size) for i in range(len(tokens) - size + 1) if tokens[i:i + size] == run]

    @staticmethod
    def _widen(tokens, span, run, title_tokens):
        """Stretches a matched run over as much of its title as the text spells out
        around it. A subtitle match on "metallica" in "guitar hero metallica ps2"
        covers all three words, because those are the words of the title it stands for."""
        best = span
        size = len(run)
        for offset in range(len(title_tokens) - size + 1):
            if title_tokens[offset:offset + size] != run:
                continue
            start, end = span
            before = offset - 1
            while before >= 0 and start > 0 and tokens[start - 1] == title_tokens[before]:
                start, before = start - 1, before - 1
            after = offset + size
            while after < len(title_tokens) and end < len(tokens) and tokens[end] == title_tokens[after]:
                end, after = end + 1, after + 1
            if end - start > best[1] - best[0]:
                best = (start, end)
        return best

    def _drop_contained(self, tokens, claims):
        """Drops a claim whose words sit entirely inside a longer claim's.

        "God of War 2" names one game, but "god of war" is a title of its own and
        used to be claimed alongside it; so were "Cars" next to "Cars: Mater-National",
        "Kingdom Hearts" next to "Kingdom Hearts II" and "Test Drive" next to "Test
        Drive: Eve of Destruction". The longer claim has to be an exact one (an inexact
        fuzzy match can't vouch for the words around it), and every place the shorter
        title appears has to be covered: "God of War and God of War II" still names both.
        """
        if len(claims) < 2:
            return claims
        narrow, wide = [], []
        for title, score, method, gram in claims:
            run = gram.split()
            spans = self._occurrences(tokens, run)
            narrow.append(spans)
            exact = method != "fuzzy" or score == 100
            title_tokens = normalise(title).split()
            wide.append([self._widen(tokens, span, run, title_tokens) for span in spans] if exact else [])
        kept = []
        for i, claim in enumerate(claims):
            contained = bool(narrow[i]) and all(
                any(j != i and start <= s and e <= end and end - start > e - s
                    for j in range(len(claims)) for start, end in wide[j])
                for s, e in narrow[i])
            if not contained:
                kept.append(claim)
        return kept

    def match_all(self, text, ps2_source=False, threshold=MATCH_THRESHOLD, context_text=""):
        """Every PS2 title the text mentions, best first, as (title, score, method). `context_text` is more text of the
        same item (a body's headline) that may say PS2 for the ORDINARY_TITLES rule."""
        norm = normalise(text)
        if not norm:
            return []
        tokens = norm.split()
        grams = {" ".join(tokens[i:i + n]) for n in range(1, 5) for i in range(len(tokens) - n + 1)}
        ordered = sorted(grams, key=lambda g: (-len(g), g))
        has_context = self._has_ps2_context(text, ps2_source)

        claims, seen = [], set()  # (title, score, method, the run of words that matched)

        def add(title, score, method, gram):
            key = normalise(title)  # two spellings of one game are one claim
            if key not in seen:
                seen.add(key)
                claims.append((self.canonical.get(key, title), score, method, gram))

        for gram in ordered:
            if gram in self.aliases:
                add(self.aliases[gram], 100, "alias", gram)
        for gram in ordered:
            if gram in self.short:
                title, ambiguous = self.short[gram]
                if ambiguous and not has_context:
                    continue
                if gram.isdigit() and not written_as_title(title, text):
                    continue
                add(title, 100, "exact", gram)
        for gram in ordered:
            if gram in self.variants:
                title, needs_context = self.variants[gram]
                if needs_context and not has_context:
                    continue
                add(title, 92, "variant", gram)
        for title, score, gram in self._fuzzy_matches(norm, threshold):
            add(title, score, "fuzzy", gram)
        if not PS2_CONTEXT_PATTERN.search(f"{context_text} {text}"):
            claims = [claim for claim in claims if normalise(claim[0]) not in ORDINARY_TITLES
                      or (normalise(claim[0]) in CAPITALISED_NAMES and re.search(rf"\b{re.escape(claim[0])}\b", text))]
        claims = self._drop_contained(tokens, claims)
        return [(title, score, method) for title, score, method, _ in self._drop_newer_games(tokens, claims)]

    def _drop_newer_games(self, tokens, claims):
        """Drops a claim whose every occurrence is followed by words that make it a newer game's name."""
        kept = []
        for claim in claims:
            title, _, _, gram = claim
            followers = NEWER_GAME_FOLLOWERS.get(normalise(title))
            if followers:
                run = gram.split()
                # Places where a longer claim already covers the name ("God of War 2") do not count.
                covered = [span for other in claims if other is not claim and len(other[3].split()) > len(run)
                           for span in self._occurrences(tokens, other[3].split())]
                spans = [(i, e) for i, e in self._occurrences(tokens, run)
                         if not any(start <= i and e <= end for start, end in covered)]
                if spans and all(any(tokens[end:end + len(f)] == list(f) for f in followers) for _, end in spans):
                    continue
            kept.append(claim)
        return kept

    def match(self, text, ps2_source=False):
        """Returns (title, score) or (None, 0) — the best single match, as before."""
        found = self.match_all(text, ps2_source)
        return (found[0][0], found[0][1]) if found else (None, 0)


def _retry_delay(response):
    header = response.headers.get("x-ratelimit-reset") or response.headers.get("retry-after") or 60
    try:
        seconds = int(float(header))
    except ValueError:
        seconds = 60
    return min(seconds + 1, MAX_RATE_LIMIT_WAIT)


def fetch_feed(session, url, retry_rate_limit=True):
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    if response.status_code == 429 and retry_rate_limit:
        wait = _retry_delay(response)
        print(f"  rate limited, retrying in {wait}s")
        time.sleep(wait)
        response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    return feedparser.parse(response.content)


def http_date(value):
    """A Last-Modified date safe to store and to send back, or None."""
    return value if isinstance(value, str) and HTTP_DATE_PATTERN.fullmatch(value) else None


def fetch_board(session, url, modified=None):
    """(the opening post of every live thread on a board, when the board last changed).

    The first is 4chan's catalog.json flattened; the second is the answer's Last-Modified
    date. Hand that date back as `modified` on the next request and a board where nothing
    has been posted since answers "not modified" without sending its catalog again: then the
    threads are None and the date is the one given."""
    modified = http_date(modified)
    response = session.get(url, timeout=REQUEST_TIMEOUT, headers={"If-Modified-Since": modified} if modified else {})
    if response.status_code == 304:
        return None, modified
    response.raise_for_status()
    pages = response.json()
    if not isinstance(pages, list):
        raise ValueError("unreadable catalog")
    # Anything of the wrong shape is passed over, never iterated: an error other than the two
    # the run expects from a feed would stop the whole run, news included.
    threads = [thread for page in pages if isinstance(page, dict) and isinstance(page.get("threads"), list)
               for thread in page["threads"] if isinstance(thread, dict)]
    return threads, http_date(response.headers.get("Last-Modified"))


def fetch_thread(session, url, modified=None):
    """(the replies of one thread, when it last changed) from 4chan's thread file.

    Like fetch_board(): hand the date back as `modified` and a thread nobody has replied to since answers
    "not modified" (replies None, the date given). The opening post is left out, and so is anything that is
    not a post."""
    modified = http_date(modified)
    response = session.get(url, timeout=REQUEST_TIMEOUT, headers={"If-Modified-Since": modified} if modified else {})
    if response.status_code == 304:
        return None, modified
    response.raise_for_status()
    body = response.json()
    posts = body.get("posts") if isinstance(body, dict) else None
    if not isinstance(posts, list):
        raise ValueError("unreadable thread")
    return [post for post in posts[1:] if isinstance(post, dict)], http_date(response.headers.get("Last-Modified"))


def _stem_hit(token, stems):
    return any(token.startswith(stem) for stem in stems)


def analyze_sentiment(text):
    """Tone only. A negator within NEGATION_WINDOW tokens flips a word's sign, so
    "not a masterpiece" no longer reads as praise."""
    tokens = re.findall(r"[a-z]+", (text or "").lower())
    score = 50
    for i, token in enumerate(tokens):
        negated = any(w in NEGATORS for w in tokens[max(0, i - NEGATION_WINDOW):i])
        if _stem_hit(token, POSITIVE_STEMS):
            score += -10 if negated else 10
        elif _stem_hit(token, NEGATIVE_STEMS):
            score += 15 if negated else -15
    return max(10, min(100, score))


def hype_score(text):
    """How much announcement/rumour language an item carries, kept out of sentiment
    so a remaster announcement isn't automatically 'positive'."""
    tokens = re.findall(r"[a-z]+", (text or "").lower())
    return sum(1 for token in tokens if _stem_hit(token, HYPE_STEMS))


def is_digital_only(text):
    """Whether a headline is about a digital-only release or physical media going away."""
    text = text or ""
    if DIGITAL_HOWTO_PATTERN.search(text):
        return False
    if PHYSICAL_GOING_PATTERN.search(text):
        return True
    return bool(DIGITAL_WORDING_PATTERN.search(text)) and not DIGITAL_EVENT_PATTERN.search(text)


def is_remaster(text, matched):
    """Strong wording flags on its own; everyday words like "collection" or "returns"
    only flag alongside a matched PS2 game."""
    if REMASTER_STRONG_PATTERN.search(text):
        return True
    return bool(matched) and bool(REMASTER_WEAK_PATTERN.search(text))


def entry_source(entry, feed, job):
    if job["type"] in SOURCE_PREFIX:  # labelled with the configured name, e.g. "YouTube: IGN"
        return SOURCE_PREFIX[job["type"]] + job["sources"][0]["name"]
    tags = entry.get("tags")
    if "reddit.com" in entry.get("link", "") and tags:
        return f"r/{tags[0]['term']}"
    return feed.feed.get("title", "Unknown source").split(" | ")[0]


def entry_feed_key(entry, job):
    """source_key() of the configured source an entry came from (None if unknown)."""
    if job["type"] == "reddit":
        tags = entry.get("tags")
        term = tags[0].get("term") if tags else None
        return f"reddit:{term.lower()}" if term else None
    return source_key(job["sources"][0])


def entry_body(entry):
    """The start of an entry's summary / description / self-post text, stripped of markup.
    Reddit self-posts, YouTube descriptions and most RSS feeds all carry one, and it
    names games the title doesn't."""
    raw = entry.get("summary") or ""
    if not raw:
        content = entry.get("content") or []
        raw = content[0].get("value", "") if content else ""
    text = HTML_TAG_PATTERN.sub(" ", raw)
    return " ".join(text.split()[:MAX_BODY_TOKENS])


def thread_link(entry):
    """The page of a forum thread itself. A link aggregator (Lemmy) puts the article a post
    shares in <link> and the discussion in <comments> and <guid>. The discussion is the item
    here; using the article's address would also give the post the same link as the article's
    own row from a news feed, and the link is what tells rows apart, so one would replace
    the other."""
    for candidate in (entry.get("comments"), entry.get("id")):
        if isinstance(candidate, str) and candidate.startswith(("http://", "https://")):
            return candidate
    return entry.get("link", "#")


def entry_link(entry, kind, shared_links=frozenset()):
    if kind == "forum":
        return thread_link(entry)
    if kind != "podcast":
        return entry.get("link", "#")
    # Many podcast episodes have no page of their own: no link, a link every episode shares
    # (the show's homepage), or a bare guid instead of a URL. Those use the audio file, so each
    # episode keeps a distinct, working link (the link is also what tells items apart).
    link = entry.get("link") or ""
    if link.startswith(("http://", "https://")) and link not in shared_links:
        return link
    enclosure = next((e.get("href") for e in entry.get("enclosures", []) if e.get("href")), None)
    return enclosure or link or "#"


def shared_links(feed, kind):
    """Episode links that several entries of a podcast feed have in common."""
    if kind != "podcast":
        return frozenset()
    counts = Counter(e.get("link") for e in feed.entries if e.get("link"))
    return frozenset(link for link, count in counts.items() if count > 1)


def entry_timestamp(entry):
    """Returns (timestamp string, whether the entry carried a real date)."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    dt = datetime(*parsed[:6], tzinfo=timezone.utc) if parsed else datetime.now(timezone.utc)
    return dt.strftime(TIMESTAMP_FORMAT), bool(parsed)


def item_key(item):
    link = item.get("link", "#")
    return link if link != "#" else f"{item.get('source', '')}|{item.get('headline', '')}"


def youtube_views(entry):
    """The view count a YouTube feed entry carries, or None when it has none (or not a number)."""
    stats = entry.get("media_statistics") if hasattr(entry, "get") else None
    raw = stats.get("views") if hasattr(stats, "get") else None
    try:
        views = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return views if views >= 0 else None


def analyze_entry(entry, feed, job, matcher, first_seen, ps2_keys, repeated_links=frozenset()):
    headline = entry.title.strip()
    source = entry_source(entry, feed, job)
    key = entry_feed_key(entry, job)
    ps2_source = key in ps2_keys
    found = matcher.match_all(headline, ps2_source=ps2_source)
    matched_in = "title" if found else None
    if not found:
        # Nothing in the title: try the body, which is noisier, so it has to match
        # harder and the item has to be about the PS2 one way or another.
        body = entry_body(entry)
        if body and (ps2_source or PS2_CONTEXT_PATTERN.search(f"{headline} {body}")):
            found = matcher.match_all(body, ps2_source=ps2_source, threshold=BODY_MATCH_THRESHOLD, context_text=headline)
            matched_in = "body" if found else None
    game, score, method = found[0] if found else (None, 0, None)
    timestamp, dated = entry_timestamp(entry)
    item = {
        "headline": headline,
        "source": source,
        "source_type": job["type"],
        "feed": key,
        "link": entry_link(entry, job["type"], repeated_links),
        "matched_game": game,
        "matched_games": [t for t, _, _ in found],
        "match_score": score,
        "match_method": method,
        "matched_in": matched_in,
        "is_remaster_rumor": is_remaster(headline, game),
        "is_digital_only": is_digital_only(headline),
        "sentiment": analyze_sentiment(headline),
        "hype": hype_score(headline),
        "timestamp": timestamp,
    }
    if job["type"] == "youtube":
        # A channel's feed gives each video's view count (media:statistics). Kept as a number for
        # the Demand Index; absent when the feed gives none. Nothing else gets this field.
        views = youtube_views(entry)
        if views is not None:
            item["views"] = views
    if not dated:
        # Undated entries keep the time they were first seen so they don't
        # look "new" (and change the file) on every run.
        item["timestamp"] = first_seen.get(item_key(item), timestamp)
    return item


def board_text(raw):
    """The plain words of a thread's subject or comment: markup out, entities decoded, one
    line of the post per line (a line's first word is the first word of a sentence)."""
    text = LINE_BREAK_PATTERN.sub("\n", str(raw or "").replace("<wbr>", ""))
    text = html.unescape(HTML_TAG_PATTERN.sub(" ", text))
    return "\n".join(line for line in (" ".join(part.split()) for part in text.splitlines()) if line)


def first_words(text, limit):
    """The text up to the end of its limit-th word."""
    words = list(re.finditer(r"\S+", text))
    return text if len(words) <= limit else text[:words[limit - 1].end()]


def games_named(titles):
    """ "Ico", "Ico and Okami", "Ico, Okami and Kuon", "Ico, Okami, Kuon and 2 more"."""
    shown, more = titles[:BOARD_GAMES_NAMED], len(titles) - BOARD_GAMES_NAMED
    if more > 0:
        return f"{', '.join(shown)} and {more} more"
    return shown[0] if len(shown) == 1 else f"{', '.join(shown[:-1])} and {shown[-1]}"


def thread_timestamp(thread):
    """When a thread was started, or None for a thread to leave alone: the pinned threads at
    the top of a board (its rules, not a conversation) and anything without a usable time.
    Times are compared as text further on, so a year that is not four digits long, or a date
    still to come, would sort above everything and never age out."""
    created = thread.get("time")
    if thread.get("sticky") or isinstance(created, bool) or not isinstance(created, int):
        return None
    now = datetime.now(timezone.utc)
    try:
        started = datetime.fromtimestamp(created, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    if not now - BOARD_MAX_AGE <= started <= now + timedelta(days=1):
        return None
    return started.strftime(TIMESTAMP_FORMAT)


def post_words(text):
    """The words of a text as the matcher reads them, each with how it was written:
    [(the matcher's word, the word as written, where it starts, where it ends)]. None when
    the two cannot be lined up (rare scripts), which callers take as "cannot tell"."""
    tokens = normalise(text).split()
    for pattern in POST_WORD_PATTERNS:
        runs = [(found.group(), found.start(), found.end()) for found in pattern.finditer(text)]
        if [ROMAN_TO_ARABIC.get(raw.lower(), raw.lower()) for raw, _, _ in runs] == tokens:
            return [(token, raw, start, end) for token, (raw, start, end) in zip(tokens, runs)]
    return None


@functools.lru_cache(maxsize=8192)
def library_words(title):
    """post_words() of a title as the library spells it (None when it cannot be lined up)."""
    words = post_words(title)
    return tuple(words) if words else None


def long_titles(matcher):
    """{first word: [(words, title)]} for the titles with more words than the matcher's runs
    hold (MAX_GRAM_WORDS). match_all() can only find those by an inexact match, which posts
    are not allowed; here they are found whole. Built once per matcher."""
    index = getattr(matcher, "long_title_index", None)
    if index is None:
        index = defaultdict(list)
        for norm, title in matcher.canonical.items():
            run = norm.split()
            if len(run) > MAX_GRAM_WORDS:
                index[run[0]].append((run, title))
        matcher.long_title_index = index
    return index


def written_as_a_name(text, words, start, end, title, matcher):
    """Whether words[start:end], which spell `title` in full, are written as the name of a
    game rather than as ordinary words that happen to be a title."""
    span, library = words[start:end], library_words(title)
    if not library or [word[0] for word in library] != [word[0] for word in span]:
        return False
    is_number = [bool(NUMERAL_TOKEN.search(token)) for token, _, _, _ in span]
    if all(is_number):
        # A title that is only a number ("XIII") reads as 13, which is also an age, a count
        # and a date. It names the game only when written the way the library writes it.
        return [raw.lower() for _, raw, _, _ in span] == [raw.lower() for _, raw, _, _ in library]
    # A number written as a number settles which game is meant, capitals or not: "silent hill
    # 2", "kingdom hearts ii". A lone I, V or X does not: it is also a pronoun and a letter.
    if any(number and not (len(raw) == 1 and raw.isalpha()) for number, (_, raw, _, _) in zip(is_number, span)):
        following = words[end][0] if end < len(words) else None
        return not (is_number[-1] and following in TIME_UNITS)  # "yakuza 2 days ago" is counting days
    # Otherwise the words the library writes with a capital must have one here, each in its
    # place: "the thing is" does not name The Thing, and "Top tier. Gun..." is not Top Gun.
    needed = [i for i, (token, raw, _, _) in enumerate(library)
              if raw[:1].isupper() and token not in STOPWORDS and not is_number[i]]
    if not needed:
        # The library writes it without capitals: only its exact spelling marks it.
        return text[span[0][2]:span[-1][3]].lower() == title.lower()
    if not any(char.islower() for char in text):
        return False  # a post written all in capitals: its capitals mark nothing
    if not all(span[i][1][:1].isupper() for i in needed):
        return False
    if len(span) == 1 and matcher.short.get(span[0][0], (None, False))[1]:
        # One everyday word that is also a title ("Black", "Retro", "Obscure"): the capital
        # that starts a sentence says nothing, so there it does not count.
        return start > 0 and not SENTENCE_END_PATTERN.search(text[words[start - 1][3]:span[0][2]])
    return True


def another_entry(text, words, end):
    """Whether the name ending at words[end] runs straight into a sequel number it does not
    have. "Max Payne 2" is not Max Payne and "Kingdom Hearts 3" is not Kingdom Hearts; the
    library's own entry with that number, if there is one, is matched under its own name.
    "Silent Hill 2, 3 and 4" lists entries and "Okami 10/10" is a score: those are let be."""
    if end >= len(words) or text[words[end - 1][3]:words[end][2]] != " ":
        return False
    _, raw, _, stop = words[end]
    if raw.isascii() and raw.isdigit():
        number = int(raw)
    elif len(raw) > 1 and raw.lower() in ROMAN_TO_ARABIC:
        number = int(ROMAN_TO_ARABIC[raw.lower()])
    else:
        return False
    return number in SEQUEL_NUMBERS and text[stop:stop + 1] != "/"


def games_in_post(text, matcher, ps2_source=False):
    """The PS2 games a subject or comment on a board names, as (title, score, method).

    Posts are chat, not headlines, so what a headline gets away with is not allowed here:

    - The whole name, spelt as the library spells it. A near miss is usually another game
      ("Dragon Age" is not Dragon Rage), and half a title is usually no game at all ("the
      room" is not Silent Hill 4: The Room).
    - Written as a name (written_as_a_name): with a number written as a number, or with
      capitals where the library has them. Plenty of titles are ordinary phrases.
    - Not another entry of the series (another_entry): "Max Payne 2" is not Max Payne.

    A short name the matcher knows by heart (its aliases, such as "MGS3") counts however it
    is written. Some real mentions are lost to these rules; far fewer wrong ones get in."""
    candidates = matcher.match_all(text, ps2_source=ps2_source, threshold=100)
    words = post_words(text)
    if words is None:
        return [candidate for candidate in candidates if candidate[2] == "alias"]
    tokens = [word[0] for word in words]

    def named(title, run, longer=()):
        for start, end in TitleMatcher._occurrences(tokens, run):
            if any(a <= start and end <= b and b - a > end - start for a, b in longer):
                continue  # these words are part of a longer title
            if written_as_a_name(text, words, start, end, title, matcher) and not another_entry(text, words, end):
                return True
        return False

    whole = sorted(((run, title) for token in set(tokens) for run, title in long_titles(matcher).get(token, ())
                    if TitleMatcher._occurrences(tokens, run)), key=lambda hit: (-len(hit[0]), hit[1]))
    spans = [span for run, _ in whole for span in TitleMatcher._occurrences(tokens, run)]
    kept = [(title, 100, "exact") for run, title in whole if named(title, run, spans)]
    for title, score, method in candidates:
        if any(title == found for found, _, _ in kept):
            continue
        # Half a title (a "variant") is not its name. Anything else is checked where it stands
        # in the text, which also means it is there word for word.
        if method == "alias" or (method != "variant" and named(title, normalise(title).split(), spans)):
            kept.append((title, score, method))
    return kept


NEAR_MISS_THRESHOLD = 85  # how close a spelling must be for post_near_misses() to call it a near miss


def post_near_misses(text, matcher, ps2_source=False):
    """[(library title, why games_in_post() did not keep it)] for a post: the names the strict rules for posts turn
    away, so they can be counted and judged from real boards (tools/try_sources.py prints the counts). Nothing but a
    library title and a reason leaves this function; nothing of the post does (rule 12).

    The reasons: "spelt differently" (not the whole name as the library has it), "runs into a number" (another entry's
    number follows it), "not written as a name" (capitals the library has are missing, or an everyday word) and "inside
    a longer title"."""
    kept = {title for title, _, _ in games_in_post(text, matcher, ps2_source)}
    words = post_words(text)
    found, seen = [], set()
    for title, score, method in matcher.match_all(text, ps2_source=ps2_source, threshold=NEAR_MISS_THRESHOLD):
        if title in kept or method == "variant" or title in seen:
            continue
        seen.add(title)
        if score < 100:
            found.append((title, "spelt differently"))
        elif words is None:
            continue
        else:
            run = normalise(title).split()
            tokens = [word[0] for word in words]
            spans = TitleMatcher._occurrences(tokens, run)
            if not spans:
                continue
            start, end = spans[0]
            if another_entry(text, words, end):
                found.append((title, "runs into a number"))
            elif not written_as_a_name(text, words, start, end, title, matcher):
                found.append((title, "not written as a name"))
            else:
                found.append((title, "inside a longer title"))
    return found


def reply_games(posts, matcher, ps2_source):
    """The PS2 games named in replies, as (title, score, method), each once. Only the names are taken: a reply is
    read the way a comment is (its first MAX_BODY_TOKENS words) and nothing of it is returned but the games."""
    found, seen = [], set()
    for post in posts or ():
        if not isinstance(post, dict):
            continue
        text = first_words(board_text(post.get("com")), MAX_BODY_TOKENS)
        for hit in games_in_post(text, matcher, ps2_source) if text else ():
            if hit[0] not in seen:
                seen.add(hit[0])
                found.append(hit)
    return found


def opens_about_ps2(thread):
    """Whether a thread's subject or opening comment says PS2 / PlayStation 2 / PCSX2. Only that is looked at; the text
    is not kept."""
    return bool(PS2_CONTEXT_PATTERN.search(f"{board_text(thread.get('sub'))} {board_text(thread.get('com'))}"))


def analyze_thread(thread, job, matcher, ps2_keys, more_titles=()):
    """An item for a thread that names a PS2 game, in its opening post or in the replies; None for every other thread.

    Nothing a poster wrote is kept. The item says which games were named, on which board
    and when, and links to the thread; its headline is written here from the game names.
    The text is not scored for sentiment and never raises a remaster flag: these boards are
    counted for the games they mention and for nothing else.

    The replies read here are the few the catalog carries with a thread (`last_replies`); `more_titles` are games
    already found in the rest of its replies (scan_board() reads them from the thread's own file)."""
    number, timestamp = thread.get("no"), thread_timestamp(thread)
    if isinstance(number, bool) or not isinstance(number, int) or timestamp is None:
        return None
    source = job["sources"][0]
    key = source_key(source)
    ps2_source = key in ps2_keys
    subject = board_text(thread.get("sub"))
    comment = first_words(board_text(thread.get("com")), MAX_BODY_TOKENS)
    # A subject is the thread's headline. Most threads have none, and then the comment is all
    # there is: it is read the same way but marked as body text, so that a game named there
    # counts as a mention without counting as a headline (the price checker's "surging" level
    # goes by headlines). A game named only in a reply is body text too.
    found, matched_in = (games_in_post(subject, matcher, ps2_source), "title") if subject else ([], None)
    if not found and comment:
        found, matched_in = games_in_post(comment, matcher, ps2_source), "body"
    preview = thread.get("last_replies")
    heard = reply_games(preview if isinstance(preview, list) else (), matcher, ps2_source)
    if not found and heard:
        found, matched_in = heard, "body"
    extra = [t for t in more_titles if isinstance(t, str)]
    if not found and extra and opens_about_ps2(thread):
        # A thread that is about the PS2 ("PS2 general") but whose opening post names no game: its replies are the
        # mentions. A thread about nothing in particular is not read further (read_replies() does not ask for it).
        found, matched_in = [(title, 100, "exact") for title in extra], "body"
    if not found:
        return None  # replies from the thread's own file only ever add to a thread that is already named, or about the PS2
    game, score, method = found[0]
    titles = [title for title, _, _ in found]
    for title in [hit[0] for hit in heard] + [t for t in more_titles if isinstance(t, str)]:
        if title not in titles:
            titles.append(title)
    return {
        "headline": f"Thread on /{source['board']}/ naming {games_named(titles)}",
        "source": f"4chan /{source['board']}/",
        "source_type": BOARD_TYPE,
        "feed": key,
        "link": BOARD_THREAD_URL.format(source["board"], number),
        "matched_game": game,
        "matched_games": titles,
        "match_score": score,
        "match_method": method,
        "matched_in": matched_in,
        "is_remaster_rumor": False,
        "is_digital_only": False,
        "sentiment": None,  # not scored: nothing about the post but the games it names is used
        "hype": 0,
        "timestamp": timestamp,
    }


def scan_board(session, job, matcher, status, ps2_keys):
    """Items for the threads on one board that name a PS2 game. Also records the board's
    health, with the newest thread as its latest activity.

    A thread counts on the day it was started. On a slow board a thread can stay live for
    months or years, and one started before the feed's window is not a new mention: it is
    left out here, as an old article still listed in a news feed is left out when the
    snapshot is trimmed.

    A thread that names a game and has replies the catalog did not carry gets its own file read for the other
    games its replies name (read_replies()). What is kept per such thread, in the board's status, is only the
    games, the reply count and the file's Last-Modified date, so a thread nobody replied to is not asked for again."""
    key = source_key(job["sources"][0])
    previous = status.get(key, {})
    threads, modified = fetch_board(session, job["url"], previous.get("modified"))
    remembered = previous.get("threads") if isinstance(previous.get("threads"), dict) else {}
    items, kept = [], {}
    if threads is None:  # nothing has been posted on the board since it was last read
        record_success(status, key, None)
        kept = remembered
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).strftime(TIMESTAMP_FORMAT)
        named = [(t, analyze_thread(t, job, matcher, ps2_keys)) for t in threads]
        named = [(t, item) for t, item in named if item and item["timestamp"] >= cutoff]
        # Threads about the PS2 whose opening post names no game are read too: their replies hold the names.
        taken = {t.get("no") for t, _ in named}
        about = [(t, None) for t in threads if isinstance(t.get("no"), int) and not isinstance(t.get("no"), bool)
                 and t["no"] not in taken and opens_about_ps2(t)
                 and (thread_timestamp(t) or "") >= cutoff]
        reading = named + about
        more, kept = read_replies(session, job, matcher, ps2_keys, reading, remembered)
        items = [analyze_thread(t, job, matcher, ps2_keys, more.get(t.get("no"), ())) or item for t, item in reading]
        items = [item for item in items if item]
        record_success(status, key, max(filter(None, map(thread_timestamp, threads)), default=None))
    if modified:
        # When the board itself last changed, as its server said: sent back next time. It is
        # not a "last checked" time, so a board nobody posts on leaves the status file alone.
        status[key]["modified"] = modified
    if kept:
        status[key]["threads"] = kept
    return items


def read_replies(session, job, matcher, ps2_keys, named, remembered):
    """({thread number: the games its replies name}, the notes to keep) for the threads of `named` (the board's
    threads that name a game, with their items) that have replies the catalog did not show.

    The busiest threads first, at most BOARD_THREAD_READS and for at most BOARD_THREAD_BUDGET seconds; one second
    apart, with If-Modified-Since. A thread whose reply count has not changed since the last read is not asked for
    again. A thread that cannot be read keeps what was known of it, and never stops the board."""
    source = job["sources"][0]
    ps2_source = source_key(source) in ps2_keys
    live = {t.get("no") for t, _ in named}
    kept = {number: note for number, note in remembered.items() if isinstance(note, dict) and number.isdigit() and int(number) in live}
    games = {int(number): note.get("games") for number, note in kept.items() if isinstance(note.get("games"), list)}
    wanted = []
    for thread, _ in named:
        replies, shown = thread.get("replies"), thread.get("last_replies")
        if isinstance(replies, bool) or not isinstance(replies, int) or replies <= (len(shown) if isinstance(shown, list) else 0):
            continue
        if kept.get(str(thread["no"]), {}).get("replies") == replies:
            continue
        wanted.append((replies, thread["no"]))
    started = time.monotonic()
    for replies, number in sorted(wanted, reverse=True)[:BOARD_THREAD_READS]:
        if time.monotonic() - started > BOARD_THREAD_BUDGET:
            break
        time.sleep(BOARD_REQUEST_GAP)  # one request a second
        old = kept.get(str(number), {})
        try:
            posts, changed = fetch_thread(session, BOARD_THREAD_JSON_URL.format(source["board"], number), old.get("modified"))
        except (requests.RequestException, ValueError):
            continue
        if posts is None:  # not modified: what was known stands, with the count it was known at
            if old:
                kept[str(number)] = {**old, "replies": replies}
            continue
        titles = [title for title, _, _ in reply_games(posts, matcher, ps2_source)]
        note = {"replies": replies, "games": titles}
        if changed:
            note["modified"] = changed
        kept[str(number)] = note
        games[number] = titles
    return {number: titles for number, titles in games.items() if number in live}, kept


def load_previous_items():
    try:
        items = json.loads(OUTPUT_PATH.read_text(encoding="utf-8")).get("items", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


# --- Source configuration (feeds.json) ------------------------------------

def source_key(src):
    """Stable id linking a source to its items and status; the dashboard derives it the same way."""
    if src["type"] == "youtube":
        return f"youtube:{src.get('channel_id') or src['channel_url'].lower()}"
    if src["type"] == "reddit":
        return f"reddit:{src['subreddit'].lower()}"
    if src["type"] == BOARD_TYPE:
        return f"4chan:{src['board']}"
    return src["url"]


def _is_weight(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 10


def _is_hours(value):
    # A quarter or half of an hour, or whole hours from 1 to 24; 6.0 is accepted because the
    # dashboard's JavaScript can't tell it from 6.
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return value in SUB_HOUR_INTERVALS or (value.is_integer() and 1 <= value <= 24)
    return isinstance(value, int) and 1 <= value <= 24


def _is_http_url(value):
    return isinstance(value, str) and bool(FEED_URL_PATTERN.fullmatch(value))


def validate_config(config):
    """Returns a list of problems with a feeds.json document (empty when it is usable)."""
    if not isinstance(config, dict):
        return ["the top level must be an object"]
    roles, sources = config.get("roles"), config.get("sources")
    if not isinstance(roles, dict) or not roles:
        return ["'roles' must be a non-empty object"]
    if not isinstance(sources, list):
        return ["'sources' must be a list"]
    problems = [f"role {name!r} needs a 'weight' between 0 and 10"
                for name, role in roles.items() if not isinstance(role, dict) or not _is_weight(role.get("weight"))]
    intervals = config.get("poll_every_hours", {})
    if not isinstance(intervals, dict) or any(kind not in SOURCE_TYPES or not _is_hours(hours)
                                              for kind, hours in intervals.items()):
        problems.append("'poll_every_hours' must map source types to 0.25, 0.5 or whole hours between 1 and 24")
    seen = set()
    for i, src in enumerate(sources):
        where = f"sources[{i}]"
        if not isinstance(src, dict) or src.get("type") not in SOURCE_TYPES:
            problems.append(f"{where}: 'type' must be one of {', '.join(SOURCE_TYPES)}")
            continue
        kind = src["type"]
        if not isinstance(src.get("name"), str) or not src["name"].strip():
            problems.append(f"{where}: missing 'name'")
        if not isinstance(src.get("enabled"), bool):
            problems.append(f"{where}: 'enabled' must be true or false")
        if not isinstance(src.get("role"), str) or src["role"] not in roles:
            problems.append(f"{where}: unknown role {src.get('role')!r}")
        if "weight" in src and not _is_weight(src["weight"]):
            problems.append(f"{where}: 'weight' must be between 0 and 10")
        if kind == "youtube" and "channel_id" in src:
            field, valid = "channel_id", isinstance(src["channel_id"], str) and CHANNEL_ID_PATTERN.fullmatch(src["channel_id"])
        elif kind == "youtube":
            field, valid = "channel_id/channel_url", (isinstance(src.get("channel_url"), str)
                                                      and YOUTUBE_CHANNEL_URL_PATTERN.fullmatch(src["channel_url"]))
        elif kind == "reddit":
            field, valid = "subreddit/group", (isinstance(src.get("subreddit"), str)
                                               and SUBREDDIT_PATTERN.fullmatch(src["subreddit"])
                                               and isinstance(src.get("group"), str) and src["group"].strip())
        elif kind == BOARD_TYPE:
            field, valid = "board", isinstance(src.get("board"), str) and BOARD_PATTERN.fullmatch(src["board"])
        else:
            field, valid = "url", _is_http_url(src.get("url"))
        if not valid:
            problems.append(f"{where}: invalid {field}")
            continue
        key = source_key(src)
        if key in seen:
            problems.append(f"{where}: duplicate source {key}")
        seen.add(key)
    return problems


def load_config():
    """Reads feeds.json; exits with a clear message when it is missing or invalid."""
    try:
        config = json.loads(FEEDS_PATH.read_text(encoding="utf-8-sig"))  # tolerate a BOM from hand edits
    except (OSError, ValueError) as e:
        raise SystemExit(f"Cannot read {FEEDS_PATH.name}: {e}")
    problems = validate_config(config)
    if problems:
        raise SystemExit(f"{FEEDS_PATH.name} is invalid:\n  " + "\n  ".join(problems))
    return config


def build_jobs(config, youtube_ids=None):
    """Turns enabled sources into feeds to fetch, core types first. Subreddits that
    share a group become one multireddit feed (in the order they are listed).
    youtube_ids maps channel links to IDs (see resolve_youtube_links); a YouTube
    source added by link is skipped until its ID is known."""
    jobs, reddit_groups = [], {}
    for src in config["sources"]:
        if not src["enabled"]:
            continue
        if src["type"] == "reddit":
            job = reddit_groups.get(src["group"])
            if job is None:
                job = reddit_groups[src["group"]] = {"type": "reddit", "sources": []}
                jobs.append(job)
            job["sources"].append(src)
        elif src["type"] == "youtube":
            channel_id = src.get("channel_id") or (youtube_ids or {}).get(src["channel_url"].lower())
            if channel_id:
                jobs.append({"type": "youtube", "sources": [src], "url": YOUTUBE_FEED_URL.format(channel_id)})
        elif src["type"] == BOARD_TYPE:
            jobs.append({"type": BOARD_TYPE, "sources": [src], "url": BOARD_CATALOG_URL.format(src["board"])})
        else:
            jobs.append({"type": src["type"], "sources": [src], "url": src["url"]})
    # Each group is asked for a few subreddits at a time: one listing holds at most
    # REDDIT_LIMIT posts, and a busy group posts more than that between two fetches.
    for group in reddit_groups.values():
        position = jobs.index(group)
        chunks = [group["sources"][i:i + REDDIT_SUBS_PER_REQUEST]
                  for i in range(0, len(group["sources"]), REDDIT_SUBS_PER_REQUEST)]
        jobs[position:position + 1] = [
            {"type": "reddit", "sources": chunk,
             "url": REDDIT_FEED_URL.format("+".join(s["subreddit"] for s in chunk), REDDIT_LIMIT)}
            for chunk in chunks]
    jobs.sort(key=lambda job: SOURCE_TYPES.index(job["type"]))  # stable: keeps file order within a type
    return jobs


def parse_timestamp(text):
    try:
        return datetime.strptime(text, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def poll_interval(config, kind):
    """How long to wait between two fetches of a source type (feeds.json "poll_every_hours")."""
    return timedelta(hours=float(config.get("poll_every_hours", {}).get(kind, 1)))


def next_poll(config, kind, last_polled=None):
    """When a source type is next due: an interval after its last fetch, less a little slack
    (a twentieth of the interval, at most POLL_TOLERANCE). None when it has never been fetched."""
    last = parse_timestamp((last_polled or {}).get(kind))
    if last is None:
        return None
    interval = poll_interval(config, kind)
    return last + interval - min(POLL_TOLERANCE, interval / 20)


def due_types(config, now, last_polled=None):
    """Source types to fetch this run: each is due once its poll_every_hours have passed since it
    was last fetched (data/poll_state.json), however long ago the last run was. FULL_RUN=1
    fetches everything."""
    if os.environ.get("FULL_RUN") == "1":
        return set(SOURCE_TYPES)
    due = set()
    for kind in SOURCE_TYPES:
        when = next_poll(config, kind, last_polled)
        if when is None or now >= when:
            due.add(kind)
    return due


def load_json_dict(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_whole(path, text):
    """Writes a file so that it is either the old version or the new one, never half of it: a
    round stopped at its time limit must not leave a cut-off file for the next commit."""
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    os.replace(partial, path)


def recent_snapshot(output):
    """The dashboard's first-load file: the snapshot's rows that name a PS2 game or are flagged (remaster news, digital-only
    news), and, for the others, only how many there are per source and when the oldest row is, so that the page's counts
    and its "Items · N days" label stay right. About a tenth of the full file's size (2026-10-20: 2,268 of 18,008 rows)."""
    kept, omitted = [], {}
    for item in output["items"]:
        if item.get("matched_game") or item.get("matched_games") or item.get("is_remaster_rumor") or item.get("is_digital_only"):
            kept.append(item)
        else:
            omitted[item.get("feed")] = omitted.get(item.get("feed"), 0) + 1
    return {
        "last_updated": output["last_updated"],
        "total_tracked_feeds": output["total_tracked_feeds"],
        "partial": True,                 # rows that name no game are in sentiment_feed.json only
        "oldest": min((i["timestamp"] for i in output["items"] if i.get("timestamp")), default=None),
        "omitted": dict(sorted(omitted.items(), key=lambda pair: str(pair[0]))),
        "items": kept,
    }


def save_json_if_changed(path, value, previous):
    if value != previous:
        write_whole(path, json.dumps(value, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def select_entries(feed, kind):
    if kind in CORE_TYPES:
        limit = REDDIT_LIMIT if kind == "reddit" else MAX_ENTRIES_PER_FEED
        return [e for e in feed.entries[:limit] if e.get("title")]
    # YouTube/podcast feeds aren't guaranteed newest-first (some podcasts list oldest episodes first).
    entries = [e for e in feed.entries if e.get("title")]
    entries.sort(key=lambda e: tuple(e.get("published_parsed") or e.get("updated_parsed") or ()), reverse=True)
    return entries[:MAX_ENTRIES_PER_FEED]


# --- Per-feed health (data/feed_status.json) -------------------------------
# Only fields that change when something actually happens are stored, so the file
# (and the hourly commit) stays unchanged on quiet runs.

def feed_error(e):
    response = getattr(e, "response", None)
    if response is not None:
        return f"HTTP {response.status_code}"
    return type(e).__name__ if isinstance(e, requests.RequestException) else str(e) or type(e).__name__


def host_is_down(e):
    """Connection problems, timeouts, 5xx and 429 mean the host is struggling. Other HTTP errors
    (404, 410...) concern one feed, so they don't count towards skipping the whole host."""
    if isinstance(e, (requests.ConnectionError, requests.Timeout)):
        return True
    response = getattr(e, "response", None)
    return response is not None and (response.status_code >= 500 or response.status_code == 429)


def host_is_erroring(e):
    """The host did answer, at once, with a server error (5xx): cheap to ask again, unlike a timeout."""
    response = getattr(e, "response", None)
    return response is not None and response.status_code >= 500


def newest_by_key(feed, job):
    """Newest dated entry per source key in a fetched feed."""
    newest = {}
    for entry in feed.entries:
        timestamp, dated = entry_timestamp(entry)
        key = entry_feed_key(entry, job)
        if dated and key and timestamp > newest.get(key, ""):
            newest[key] = timestamp
    return newest


def record_success(status, key, latest):
    previous_latest = status.get(key, {}).get("latest")
    status[key] = {"ok": True, "latest": max(filter(None, [previous_latest, latest]), default=None)}


def record_failure(status, key, error, now):
    previous = status.get(key, {})
    failing_since = previous.get("failing_since") if previous.get("ok") is False else None
    status[key] = {"ok": False, "error": error, "failing_since": failing_since or now,
                   "latest": previous.get("latest")}


# --- YouTube sources added by channel link ----------------------------------

def fetch_channel_id(session, url):
    """Reads the channel ID from a channel page such as https://www.youtube.com/@IGN."""
    # SOCS=CAI skips the cookie-consent page YouTube shows in some regions.
    response = session.get(url, timeout=REQUEST_TIMEOUT, cookies={"SOCS": "CAI"})
    response.raise_for_status()
    match = CANONICAL_CHANNEL_PATTERN.search(response.text)
    if not match:
        raise ValueError("no channel ID on the page")
    return match.group(1)


def resolve_youtube_links(config, session, status, now):
    """Returns {channel link: channel ID} for enabled YouTube sources added by link.
    IDs are looked up once and remembered in data/youtube_channels.json. A link that
    can't be resolved, or points at a channel that is already listed, is reported in
    the feed status and left out of this run."""
    remembered = load_json_dict(YOUTUBE_IDS_PATH)
    known = dict(remembered)
    listed = {s["channel_id"]: s["name"] for s in config["sources"]
              if s["type"] == "youtube" and s["enabled"] and "channel_id" in s}
    resolved = {}
    for src in config["sources"]:
        if src["type"] != "youtube" or not src["enabled"] or "channel_id" in src:
            continue
        link = src["channel_url"].lower()
        if link not in known:
            try:
                known[link] = fetch_channel_id(session, src["channel_url"])
            except (requests.RequestException, ValueError) as e:
                print(f"  FAILED to resolve {src['channel_url']}: {e}")
                record_failure(status, source_key(src), f"channel link: {feed_error(e)}", now)
                continue
        channel_id = known[link]
        if channel_id in listed:
            record_failure(status, source_key(src), f"already listed as {listed[channel_id]}", now)
            continue
        listed[channel_id] = src["name"]
        resolved[link] = channel_id
    save_json_if_changed(YOUTUBE_IDS_PATH, known, remembered)
    return resolved


def item_ceiling(count):
    """The ceiling for a snapshot of `count` items: MAX_ITEMS while there is room to spare, then
    raised in CEILING_STEPs to leave 10% free, never past CEILING_HARD_MAX."""
    if count <= MAX_ITEMS * 0.9:
        return MAX_ITEMS
    wanted = -(-int(count / 0.9) // CEILING_STEP) * CEILING_STEP
    return max(MAX_ITEMS, min(wanted, max(CEILING_HARD_MAX, MAX_ITEMS)))


def within_ceiling(items, ceiling=None):
    """The snapshot cut to the ceiling (MAX_ITEMS unless one is given; items newest first). Past the
    ceiling, the oldest items that name no PS2 game go first; items naming a game go only when
    nothing else is left to drop."""
    ceiling = MAX_ITEMS if ceiling is None else ceiling
    if len(items) <= ceiling:
        return items
    naming = sum(1 for item in items if item.get("matched_game"))
    room = max(0, ceiling - naming)     # how many items without a game can stay
    kept, others = [], 0
    for item in items:
        if item.get("matched_game"):
            kept.append(item)
        elif others < room:
            kept.append(item)
            others += 1
    return kept[:ceiling]


def without_not_games(item):
    """Drops from a saved row every title in NOT_GAMES, "Hardware Online Arena" unless its headline
    writes the whole name (rows saved when "hardware" alone matched it), and a number-only title ("XIII") that a
    headline reached only through digits. 4chan rows are cleaned from their
    game list only: their headline is the scraper's own (rule 12)."""
    games = item.get("matched_games") or ([item["matched_game"]] if item.get("matched_game") else [])
    if not games:
        return item
    headline = " ".join(normalise(item.get("headline")).split())
    kept = []
    for game in games:
        name = normalise(game)
        if name in NOT_GAMES:
            continue
        if name == "hardware online arena" and item.get("source_type") != "4chan" and name not in headline:
            continue
        # A title that is only a number, matched from the headline's digits ("13.5-14.5V" for "XIII"): its letters
        # have to be in the headline. A row matched from a body has no text to check and is left alone.
        if name.isdigit() and item.get("source_type") != "4chan" and item.get("matched_in") == "title" \
                and not written_as_title(game, item.get("headline")):
            continue
        # An ordinary-word title in a row whose headline does not say PS2 (its body may have, which is not kept here).
        if name in ORDINARY_TITLES and item.get("source_type") != "4chan" and not PS2_CONTEXT_PATTERN.search(item.get("headline") or "") \
                and not (name in CAPITALISED_NAMES and re.search(rf"\b{re.escape(game)}\b", item.get("headline") or "")):
            continue
        # A lookalike's name ("Dragon Age") that the fuzzy pass once took for the PS2 title: the headline has to name the
        # title itself. Only a headline match is checked; a body match has no text here.
        if item.get("source_type") != "4chan" and item.get("matched_in") == "title" \
                and item.get("match_method") == "fuzzy" and names_lookalike(game, headline) and name not in headline:
            continue
        kept.append(game)
    if kept == games:
        return item
    changed = {**item, "matched_games": kept}
    if not kept:
        changed.update(matched_game=None, match_score=0, match_method=None, matched_in=None)
    elif kept[0] != item.get("matched_game"):
        changed["matched_game"] = kept[0]
    return changed


def without_newer_games(item):
    """A saved row whose headline names a newer game that shares a PS2 game's name ("God of War Ragnarök")
    stops counting for the PS2 game, so rows saved before NEWER_GAME_FOLLOWERS listed it go too. Only the
    scraper's own copy of a news headline is read; a 4chan row's headline is written by the scraper and is
    left alone (rule 12)."""
    if item.get("source_type") == "4chan" or not item.get("matched_game"):
        return item
    tokens = normalise(item.get("headline")).split()
    games = [g for g in (item.get("matched_games") or [item["matched_game"]])]
    kept = []
    for game in games:
        followers = NEWER_GAME_FOLLOWERS.get(normalise(game))
        words = normalise(game).split()
        spans = [(i, i + len(words)) for i in range(len(tokens) - len(words) + 1) if tokens[i:i + len(words)] == words]
        if followers and spans and all(any(tokens[end:end + len(f)] == list(f) for f in followers) for _, end in spans):
            continue
        kept.append(game)
    if kept == games:
        return item
    changed = {**item, "matched_games": kept}
    if not kept:
        changed.update(matched_game=None, match_score=0, match_method=None, matched_in=None)
    elif kept[0] != item.get("matched_game"):
        changed["matched_game"] = kept[0]
    return changed


def run_scraper():
    DATA_DIR.mkdir(exist_ok=True)
    config = load_config()
    now = datetime.now(timezone.utc)
    now_text = now.strftime(TIMESTAMP_FORMAT)
    previous_polls = load_json_dict(POLL_STATE_PATH)
    due = due_types(config, now, previous_polls)
    ps2_keys = {source_key(s) for s in config["sources"] if s["enabled"] and s["role"] == PS2_ROLE}
    previous = load_previous_items()
    first_seen = {item_key(i): i["timestamp"] for i in previous if i.get("timestamp")}
    previous_status = load_json_dict(STATUS_PATH)
    known_keys = {source_key(s) for s in config["sources"]}
    status = {k: v for k, v in previous_status.items() if k in known_keys}

    items = []
    core_failures = extra_failures = skipped = 0
    host_failures, host_errors = defaultdict(int), defaultdict(int)
    fetched_types = set()
    with requests.Session() as session:
        session.headers["User-Agent"] = USER_AGENT
        matcher = TitleMatcher(load_ps2_titles(session))
        youtube_ids = resolve_youtube_links(config, session, status, now_text) if "youtube" in due else {}
        jobs = build_jobs(config, youtube_ids)
        core_jobs = [job for job in jobs if job["type"] in CORE_TYPES and job["type"] in due]

        due_jobs = [job for job in jobs if job["type"] in due]
        print(f"Scanning {len(due_jobs)} of {len(jobs)} feeds (due now: {', '.join(t for t in SOURCE_TYPES if t in due)}) "
              f"against PS2 titles ({matcher.summary()})...")
        extras_started = None  # the time budget is for the extras: Reddit's waits don't use it up
        reddit_refused = False  # Reddit said "too many requests" even after waiting, or turns us away: ask no more this run
        reddit_answered = False  # one Reddit feed was read this run
        reddit_blocks, reddit_error, reddit_failures = 0, None, 0
        last_board_request = last_reddit_request = None
        for job in due_jobs:
            url, core = job["url"], job["type"] in CORE_TYPES
            host = urlparse(url).hostname
            if not core and extras_started is None:
                extras_started = time.monotonic()
            if not core and time.monotonic() - extras_started > FETCH_TIME_BUDGET:
                skipped += 1
                print(f"  SKIPPED {url}: fetch time budget used up")
                continue
            if job["type"] == "reddit" and reddit_refused:
                core_failures += 1
                reddit_failures += 1
                if reddit_error:   # turned away: these would have had the same answer, so they are not shown as working
                    for src in job["sources"]:
                        record_failure(status, source_key(src), reddit_error, now_text)
                print(f"  SKIPPED {url}: Reddit is {'turning us away' if reddit_error else 'limiting requests'}")
                continue
            if not core and (host_failures[host] >= HOST_FAILURE_LIMIT or host_errors[host] >= HOST_ERROR_LIMIT):
                skipped += 1
                print(f"  SKIPPED {url}: {host} keeps failing")
                continue
            fetched_types.add(job["type"])
            try:
                if job["type"] == BOARD_TYPE:
                    if last_board_request is not None:  # the API allows one request a second
                        time.sleep(max(0.0, BOARD_REQUEST_GAP - (time.monotonic() - last_board_request)))
                    last_board_request = time.monotonic()
                    feed, named = None, scan_board(session, job, matcher, status, ps2_keys)
                    last_board_request = time.monotonic()  # a board's thread files count as requests too
                else:
                    if job["type"] == "reddit":
                        wait = 0 if last_reddit_request is None else REDDIT_REQUEST_GAP - (time.monotonic() - last_reddit_request)
                        if wait > 0:  # about one unauthenticated request a minute
                            time.sleep(wait)
                        try:
                            feed = fetch_feed(session, url, retry_rate_limit=core)
                        finally:  # counted from the end of the request, a wait for a 429 included
                            last_reddit_request = time.monotonic()
                    else:
                        feed = fetch_feed(session, url, retry_rate_limit=core)
                    if feed.get("bozo") and not feed.entries:
                        raise ValueError("unreadable feed")
            except (requests.RequestException, ValueError) as e:
                if job["type"] == "reddit":
                    code = getattr(getattr(e, "response", None), "status_code", None)
                    reddit_failures += 1
                    reddit_blocks = reddit_blocks + 1 if code in REDDIT_BLOCKED_CODES else 0
                    if code == 429:
                        reddit_refused = True
                    elif reddit_blocks >= REDDIT_BLOCKED_AFTER and not reddit_answered:
                        reddit_refused, reddit_error = True, feed_error(e)
                if core:
                    core_failures += 1
                else:
                    extra_failures += 1
                    if host_is_erroring(e):
                        host_errors[host] += 1
                    else:
                        host_failures[host] = host_failures[host] + 1 if host_is_down(e) else 0
                        host_errors[host] = 0 if not host_is_down(e) else host_errors[host]
                print(f"  FAILED {url}: {e}")
                for src in job["sources"]:
                    record_failure(status, source_key(src), feed_error(e), now_text)
                continue
            host_failures[host] = host_errors[host] = 0
            reddit_answered = reddit_answered or job["type"] == "reddit"
            if feed is None:  # a board: scan_board() has already done the rest
                items.extend(named)
                print(f"  {len(named):3d} threads naming a game  {url}")
                continue
            entries = select_entries(feed, job["type"])
            repeated = shared_links(feed, job["type"])
            items.extend(analyze_entry(e, feed, job, matcher, first_seen, ps2_keys, repeated) for e in entries)
            newest = newest_by_key(feed, job)
            for src in job["sources"]:
                record_success(status, source_key(src), newest.get(source_key(src)))
            print(f"  {len(entries):3d} items  {url}")

    # Never replace a good snapshot with the result of a mostly-failed run. The news and Reddit
    # feeds' health, and when those two were tried, are kept even then: a site that refused us
    # is asked again after its usual interval, not at once. The extras' results are thrown away
    # with the run, so their status and clocks stay as they were and they are fetched again.
    # Reddit turning every request away is one site's outage, not a failed run: the run is then judged on
    # the news feeds alone (and not called off at all when none was due), so what the boards, channels
    # and shows gave is kept and the loop does not sit out the wait it keeps for a failed round.
    judged, judged_failures = len(core_jobs), core_failures
    if reddit_refused and not reddit_answered:
        judged -= sum(1 for job in core_jobs if job["type"] == "reddit")
        judged_failures -= reddit_failures
    aborting = judged > 0 and (not items or judged_failures > judged // 2)
    if aborting:
        core_keys = {source_key(src) for job in core_jobs for src in job["sources"]}
        status = {key: value for key, value in status.items() if key in core_keys}
        status.update({key: value for key, value in previous_status.items() if key not in core_keys and key in known_keys})
        fetched_types &= CORE_TYPES
    save_json_if_changed(STATUS_PATH, status, previous_status)
    polls = {kind: when for kind, when in previous_polls.items() if kind in SOURCE_TYPES}
    polls.update({kind: now_text for kind in fetched_types})
    save_json_if_changed(POLL_STATE_PATH, polls, previous_polls)
    if aborting:
        raise SystemExit(
            f"Aborting: {judged_failures}/{judged} news/Reddit feeds failed and {len(items)} items were "
            "collected; keeping the previous snapshot."
        )
    if not items:
        print("No items collected; leaving snapshot untouched.")
        return

    # A forum thread never takes a row away from another source. Rows are told apart by
    # their link, and a thread can carry the very link of an article or video that has a row
    # of its own; without this the thread, fetched later, would replace it.
    owners = {item_key(i): i.get("feed") for i in previous}
    owners.update((item_key(i), i.get("feed")) for i in items if i.get("source_type") != "forum")
    items = [i for i in items if i.get("source_type") != "forum" or owners.get(item_key(i), i.get("feed")) == i.get("feed")]

    # Merge into the previous snapshot: new data wins, old items age out.
    merged = {item_key(i): i for i in previous}
    merged.update({item_key(i): i for i in items})
    cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).strftime(TIMESTAMP_FORMAT)
    merged_items = [i for i in merged.values() if i.get("timestamp", "") >= cutoff]
    merged_items.sort(key=lambda item: item["timestamp"], reverse=True)
    ceiling = item_ceiling(len(merged_items))
    if ceiling > MAX_ITEMS:
        print(f"{len(merged_items)} items in two weeks: the ceiling is {ceiling} (raised from {MAX_ITEMS}).")
    merged_items = within_ceiling(merged_items, ceiling)
    # Flagged again from the headline every run, so items saved before the flag existed (or
    # before its words last changed) are counted too. Copies: `previous` must stay as it was read.
    merged_items = [{**item, "is_digital_only": is_digital_only(item.get("headline"))} for item in merged_items]
    merged_items = [without_newer_games(without_not_games(item)) for item in merged_items]

    if merged_items == previous:
        print("No new or changed items; leaving snapshot untouched.")
        return
    # Items only ageing out is no news: they go with the next write, rather than each round
    # rewriting (and committing, and republishing) the whole snapshot to drop a few.
    before = {item_key(i): i for i in previous}
    if all(before.get(item_key(i)) == i for i in merged_items) and len(merged_items) < len(previous):
        print("Only old items aged out; they go with the next new item.")
        return

    matched = sum(1 for i in items if i.get("matched_game"))
    from_body = sum(1 for i in items if i.get("matched_in") == "body")
    output = {
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "total_tracked_feeds": sum(1 for s in config["sources"] if s["enabled"]),
        "items": merged_items,
    }
    write_whole(OUTPUT_PATH, json.dumps(output, indent=2, ensure_ascii=False) + "\n")
    write_whole(RECENT_PATH, json.dumps(recent_snapshot(output), ensure_ascii=False, separators=(",", ":")) + "\n")
    print(f"Saved {len(merged_items)} items ({len(items)} fetched this run, {matched} matched a PS2 game "
          f"({from_body} from body text), {core_failures} news/Reddit and {extra_failures} other "
          f"feed failures, {skipped} skipped) to {OUTPUT_PATH}")


if __name__ == "__main__":
    run_scraper()
