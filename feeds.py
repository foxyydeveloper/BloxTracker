"""Everything Roblox-facing: settings, the Roblox client, game cards, the auto feed, /search, /watch (with CCU alarms) and /remind.

Layout of this file
    1. SETTINGS         IDs, feed channels, prompts          <- the part you edit
    2. Roblox client    paced HTTP, cookie, Discord-link lookup, game data
    3. Game card        GameView
    4. Discovery        chart sorts + keyword searches (shared by the feed and /search)
    5. Feed             scan -> match -> Discord check -> post
    6. /search
    7. /watch           CCU history and alarms
    8. /stats, /feedscan, register(), start()

Rate limits: every Roblox API has its own adaptive speed limit (halves on a 429, creeps up while all is
well) and a 429 pauses that whole API, so one limit hit can't snowball. Scans are time boxed.
Patience: anything someone (or the sampler / feed) is waiting on keeps retrying through rate limits and
Roblox outages until it succeeds or its deadline passes (see "patience" below).
"""

import asyncio
import contextlib
import contextvars
import itertools
import math
import os
import random
import re
import tempfile
import time
import traceback
import unicodedata
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from typing import Optional
from urllib.parse import quote, urlparse

import aiohttp
import discord
from discord import app_commands

import database as db

# ============================================================ 1. SETTINGS

ADMIN_ID = 1546479900377223240  # the only person who can use admin commands
GUILD_ID = 1572605243424772128  # slash commands only exist (and only work) in this server
SCOUT_ROLE_ID = 1574382494143221943  # the ONLY role that can use the bot's commands (the admin always can)
STAFF_ROLE_ID = 1573289357123784835  # role that can see and close every ticket (0 = only admin / Manage Channels)

# Every feed needs a "channel_id" and AT LEAST ONE filter; a game must pass all the filters a feed has.
#   "ccu" / "visits" / "days_old": (min, max), inclusive      "keywords": game name contains ANY (+1 works too)
# A game is only ever posted if it has a Discord link on the GAME or its GROUP.
FEEDS = [
    {"channel_id": 1575364097476927619, "ccu": (100, 499), "visits": (0, 1500000), "days_old": (0, 30)},
    {"channel_id": 1575364134185336872, "ccu": (500, 4999), "visits": (0, 3000000), "days_old": (0, 60)},
    {"channel_id": 1575364167278399588, "ccu": (5000, 10000), "visits": (0, 10000000), "days_old": (0, 60)},
]

# The outreach message used for EVERY feed channel, and what /prompt gives you.
# <game_name> and <game_link> are filled in per game.
PROMPT = "``*Hey there! Hope you're doing well!\nI'm reaching out from Evernight Studios, where we connect Game Owners with Game Studios regarding Game Acquisitions, by any chance, would you be interested into selling your full game or % equity shares of your game **'<game_name>'** maybe? ^ ^\n\nStudios we're connected to are, Ape Studios, Increates, Indigo VC, Creator Exchange, Misfits, Mockybird Studios! Feel free to ask any questions, I'd be happy to answer! 😄*\n\n**Game link:** <game_link>``"

# --- /search
MAX_LIMIT = 100  # most games one /search can return
SEARCH_MAX_SECONDS = 12 * 60  # a search hunts at most this long (Discord's interaction token dies after 15 minutes)
SEARCH_STALL_SECONDS = 240  # no NEW game from Roblox for this long (and nothing left to check) ends the hunt
SEARCH_PAGES = 10  # pages followed per keyword search / chart sort during /search (the feed uses MAX_PAGES)
SEARCH_EXPLORE_WORKERS, SEARCH_SEARCH_WORKERS = 3, 7  # run non-stop in the background for the whole hunt
SEARCH_POOL = 40000  # saved games /search may re-check live (taken in slices, only as many as needed)
POOL_SLICE = 1000  # saved games re-read from Roblox at a time
SEARCH_CHECK_WORKERS = 16  # games Discord-checked side by side during /search
SEARCH_BATCH_MAX = 96  # most games Discord-checked per round
SEARCH_AHEAD = 6  # keep this many unchecked candidates per game still missing, else look for more games
SEARCH_RETRIES = 4  # a game whose Discord lookup keeps failing is given up on after this many tries
SEARCH_STATUS_EVERY = 4  # seconds between progress edits
SEARCH_ABSORB = 400  # most newly found games read in detail per loop (the loop also has checks to run)
SEARCH_BACKLOG = 2500  # discovery pauses while this many found games still wait to be read
SEARCH_SNOWBALL = 1500  # most game names (and their words) fed back in as search queries per hunt
SEARCH_COOLDOWN = 30  # seconds, per user
MAX_KEYWORDS = 5
SEND_DELAY = 0.3  # seconds between result cards

# --- /watch
WATCH_INTERVAL = 15 * 60  # CCU is sampled at :00 :15 :30 :45 (and alarms checked)
SAMPLE_BATCH = 1000  # games read and saved together by the sampler
SAMPLE_REUSE_SECONDS = 120  # a CCU read this recently is saved as the sample instead of asking Roblox again
MAX_WATCHES = 300  # games ONE person can watch
MAX_ALARMS_PER_USER = 10
MAX_REMINDERS_PER_USER = 25
MAX_REMIND_HOURS = 720  # 30 days
REMIND_POLL = 15  # seconds between checks for due reminders

# --- patience: how long to keep retrying while Roblox rate limits or errors
COMMAND_PATIENCE = 13 * 60  # slash commands (Discord stops accepting replies after 15 minutes)
CLAIM_PATIENCE = 60 * 60  # claim links posted in the channel (no Discord time limit)
FEED_PATIENCE = 2 * 60  # one step of a feed scan
OPTIONAL_PATIENCE = 90  # votes / icons / screenshots: after this the card is sent without them
ERROR_RETRIES = 6  # timeouts and Roblox 5xx errors are retried this many times (rate limits: until the deadline)

# --- feed scanning
SCAN_GAP_SECONDS = 1  # pause between scans
DISCOVERY_SECONDS = 90  # each scan reads charts + searches for this long (matching/posting now runs WHILE the next scan discovers)
EXPLORE_WORKERS, SEARCH_WORKERS = 8, 10  # chart sorts / keyword searches read side by side
MAX_PAGES = 5  # pages followed per chart sort / keyword search (when Roblox hands out a nextPageToken)
MAX_PAUSE = 8  # a worker leaves the scan if its API is paused longer than this (after a 429)
SORT_LIST_TTL, MAX_SORTS = 30 * 60, 60
POSTS_PER_CYCLE = 25  # max new games posted per channel per scan
POST_DELAY = 0.2
POST_EVERY = 15 * 60  # queued games are sent this often (use 30 * 60 for half an hour)
NO_REPEAT_SECONDS = 24 * 3600  # a game sent to ANY feed channel isn't sent to another one for this long
_queue: dict = {}  # universe id -> (channel id, card data), ready to send
DETAILS_CHUNK = 50  # Roblox rejects more than 50 universe ids per request
DETAILS_REQUEST_BUDGET = 400
DETAILS_CONCURRENCY = 6
MAX_DISCORD_CHECKS = 600  # games checked for Discord per scan
CHECK_SECONDS = 50
CHECK_WORKERS = 12
STRIKE_LIMIT = 15  # this many failed checks in a row ends the scan's checking
PENDING_TTL, MAX_PENDING = 30 * 60, 1000  # matches that couldn't be checked yet are retried this long

DISCORD_TAGS = ("Game", "Group")  # where a Discord link must be found for a game to count
EXPLORE_URL = "https://apis.roblox.com/explore-api/v1"
SEARCH_URL = "https://apis.roblox.com/search-api/omni-search"
FALLBACK_SORTS = ["top-trending", "up-and-coming", "top-playing-now", "top-revisited", "fun-with-friends"]
FILTERS = ("ccu", "visits", "days_old", "keywords")


def _words(text: str) -> list:
    return list(dict.fromkeys(w.strip().casefold() for w in text.replace("\n", " ").split(",") if w.strip()))


# Charts differ per device and country, so scans read different variants and see many more games over time.
CHART_VARIANTS = (
    [(d, "all") for d in ("computer", "phone", "console", "tablet")]
    + [("computer", c) for c in "us gb br de fr mx id ph tr ca au".split()]
    + [("phone", c) for c in "us gb br de id ph".split()]
    + [("computer", c) for c in "es it ru jp kr th vn pl nl in ar co cl sa za".split()]
    + [("computer", c) for c in "se no dk fi pt ro ua cz hu gr il ae eg ng ke pe ve ec uy my sg nz ie at ch be tw hk".split()]
    + [("phone", c) for c in "es it ru jp kr th vn pl nl in ar co cl sa za mx ca au tr fr de".split()]
    + [("console", c) for c in "us gb br de fr mx ca au".split()]
)

# Words in the titles of brand-new games; one in three searches uses these
PRIORITY_KEYWORDS = _words("""new, [new], update, [update], beta, alpha, early access, release, just released, new game,
    2026, 2027, [2026], [2027], codes, free, [free], v1, v2, demo, test, playtest, wip, unreleased, launch, official,
    grand opening, day 1, soon, fresh, discord, join our discord, community, server, group, reborn, remake, classic,
    revamp, chapter 1, season 1, event, [event]""")

SEARCH_KEYWORDS = _words("""simulator, tycoon, obby, tower defense, rng, idle, clicker, incremental, merge, anime, brainrot,
    grow, steal, pet, egg hatch, gacha, lucky block, luck, spin, trading, collect, upgrade, rebirth, battlegrounds,
    fighting, sword, swordfight, boxing, wrestling, martial arts, ninja, samurai, anime fighters, brawl, arena, pvp,
    duel, assassin, hunters, raid, boss, dungeon, gladiator, superhero, shooter, fps, gun, sniper, war, military, army,
    tank, plane, helicopter, battle royale, zombie, apocalypse, rpg, adventure, quest, fantasy, medieval, kingdom,
    dragon, magic, wizard, knight, loot, treasure, legend, heroes, open world, sandbox, building, build, craft, mining,
    survival, island, castle, base, horror, scary, backrooms, haunted, ghost, creepy, monster, nightmare, scp,
    murder mystery, escape, mystery, detective, story, roleplay, hangout, social, avatar, dress up, fashion, hair,
    family, school, city, town, house, cafe, restaurant, hotel, camping, vacation, beach, party, dance, music,
    concert, karaoke, party games, minigames, obstacle, parkour, tag, hide and seek, prop hunt, color block,
    squid game, floor is lava, trivia, quiz, sports, soccer, football, basketball, baseball, volleyball, tennis,
    golf, hockey, skate, skateboard, bmx, bike, rugby, cricket, fishing, hunting, racing, driving, car, drift,
    truck, bus, train, motorcycle, boat, naval, pirate, ship, flying, flight, airport, farming, farm, garden,
    cooking, bakery, pizza, delivery, shop, store, supermarket, mall, factory, lumber, bee, lawn, cleaning,
    construction, hospital, police, prison, fire, firefighter, taxi, space, alien, robot, mech, cyberpunk,
    futuristic, galaxy, planet, laser, strategy, puzzle, maze, logic, escape room, card, board game, chess, math,
    learn, typing, coding, education, drawing, art, dinosaur, shark, cat, dog, slime, tamer, creature, wolf, bear,
    fox, bunny, fantasy pets, western, cowboy, desert, ocean, jungle, winter, christmas, halloween, summer""")


SEARCH_KEYWORDS = list(dict.fromkeys(SEARCH_KEYWORDS + _words("""skibidi, sigma, rizz, tung tung, sahur, italian brainrot, steal a, garden, plants, fisch, blade, dead rails,
    pls donate, escape, tsunami, cart ride, elevator, climb, speed, run, bank, heist, rob, cops, robbers, bounty, mafia, cartel,
    gang, street, dodgeball, penalty, darts, pool, bowling, paintball, laser tag, capture the flag, king of the hill, bedwars,
    skywars, survive, disaster, flood, tornado, volcano, nuke, bomb, defense, wave, endless, infinite, afk, farm, hatch, evolve,
    fuse, mutation, dna, cube, block, pixel, voxel, toy, doll, 2d, 3d, vr, coop, multiplayer, solo, story mode, campaign, empire,
    city builder, colony, settlement, viking, knights, world, land, adventures, legends, wars, online, rush, clash, ultimate,
    mega, super, extreme, hyper, epic, mini, tiny, giant, crazy, insane, ridiculous, chaos, mayhem, madness, fun, funny,
    meme, troll, noob, pro, hard, impossible, easy, speedrun, rank, level, xp, grind, farm and sell, stock, market, trade,
    auction, bakery tycoon, restaurant tycoon, car dealership, gas station, truck, tow, race, formula, kart, rally, offroad,
    parking, traffic, police chase, jailbreak, prison life, school, high school, college, university, teacher, student,
    baby, mom, dad, brother, sister, adopt, pets, vet, zoo, aquarium, safari, farm life, ranch, horse, unicorn, mermaid,
    fairy, princess, prince, royal, castle tycoon, ice cream, candy, cake, pizza tycoon, burger, sushi, ramen, coffee,
    boba, tea, drink, juice, food, chef, kitchen, mukbang, eat, hungry, feed, grow up, age, time, clock, future, past,
    ancient, egypt, rome, greek, mythology, god, angel, demon, devil, hell, heaven, soul, spirit, ghost hunt, paranormal,
    cursed, curse, evil, dark, shadow, light, fire, water, earth, wind, lightning, storm, rain, snow, ice, lava, rock, sand""")))


# Extra coverage: newer trends, common title formats and a two-letter sweep
EXTRA_KEYWORDS = _words("""
    99 nights, forest, grow a, build a, be a, raise a, my, don't, dont, how to, find the, guess the, choose,
    would you rather, one tap, +1, +1 speed, per step, per click, every second, to escape, for brainrots,
    a brainrot, lucky blocks, aura, mutations, offline, x2""")
_LETTERS = "abcdefghijklmnopqrstuvwxyz"
SEARCH_KEYWORDS = list(dict.fromkeys(SEARCH_KEYWORDS + EXTRA_KEYWORDS + [a + b for a in _LETTERS for b in _LETTERS]))


MORE_KEYWORDS = _words("""
    aimbot training, aim, airsoft, arsenal, rivals, gunfight, zombies tower, siege, conquest, territory, nation, country,
    geography, flag, airline, airport tycoon, cruise, submarine, rocket, mars, moon, asteroid, miner, drill, dig, excavate,
    fossil, gem, crystal, gold, diamond, money, cash, rich, billionaire, business, company, startup, office, job, work,
    cashier, barista, mechanic, garage, repair, wash, power wash, paint, renovate, flip, pawn, thrift, garage sale,
    storage hunt, unbox, case opening, cards, packs, collectible, plushie, figure, museum, library, laundry, salon, nail,
    makeup, tattoo, barber, gym, strength, muscle, lift, training, punch, kick, fight, slap, throw, push, pull, jump,
    swing, grapple, glide, swim, dive, surf, ski, snowboard, sled, slide, waterpark, theme park, roller coaster, carnival,
    circus, casino night, arcade, retro, neon, synth, rhythm, piano, guitar, drum, sing, radio, studio, movie, youtuber,
    streamer, influencer, famous, idol, model, runway, outfit, catalog, emotes, voice chat, mic up, 17+, vibe, chill,
    aesthetic, cozy, comfy, neighborhood, suburb, village, mansion, apartment, dorm, daycare, orphanage, asylum,
    hospital roleplay, emergency, ambulance, rescue, 911, dispatch, sheriff, swat, fbi, spy, agent, stealth, sneak,
    thief, burglar, prisoner, warden, guard, night shift, anomaly, exit, liminal, poolrooms, doors, rooms, hotel horror,
    forest horror, cabin, cave, abyss, deep, underground, sky, cloud, floating, portal, dimension, multiverse, timeline""")
SEARCH_KEYWORDS = list(dict.fromkeys(SEARCH_KEYWORDS + MORE_KEYWORDS))


WIDE_KEYWORDS = _words("""
    run from, escape the, survive the, climb and, jump to, kick a, throw a, punch a, break a, open a, buy a, sell,
    catch a, fish a, hatch a, roll a, spin a, draw a, cut, smash, crush, destroy, explode, shoot, hit, eat to, drink,
    sleep, work at a, work in a, my restaurant, my shop, my farm, my city, idle tycoon, clicker simulator, rng battle,
    anime rng, anime defense, anime adventure, pet simulator, mining simulator, fishing simulator, training simulator,
    speed simulator, strength simulator, color, shape, number, letter, word, spelling, guessing, voting, outfit battle,
    lifting, balloon, bubble, ball, marble, domino, tower, stairs, wall, door, button, box, crate, egg, seed, tree,
    leaf, flower, mushroom, fruit, banana, apple, bread, cheese, milk, noodle, taco, donut, cookie, chocolate,
    animal, bird, fish, frog, duck, chicken, cow, pig, sheep, goat, monkey, lion, tiger, panda, snake, spider, bug,
    insect, ant, worm, whale, octopus, crab, turtle, penguin, sword art, blox, kaiju, titan, giant boss, vampire,
    werewolf, mummy, skeleton, zombie survival, horror story, scary obby, fun obby, easy obby, tower of""")
SEARCH_KEYWORDS = list(dict.fromkeys(SEARCH_KEYWORDS + WIDE_KEYWORDS + list(_LETTERS) + list("0123456789")))
# every three-letter combination, rotated on its own so it doesn't crowd out the real words
SWEEP_KEYWORDS = [a + b + c for a in _LETTERS for b in _LETTERS for c in _LETTERS]


# The words Roblox titles use most: popular genres, title formats, update tags, hit-game themes and the season.
# A /search tries these first. Add your own here any time.
TITLE_KEYWORDS = _words("""
    simulator, tycoon, obby, anime, rng, tower defense, horror, roleplay, rp, simulator 2, battlegrounds, steal a,
    grow a, brainrot, steal an egg, egg, pet, fruit, blox, fish, fishing, garden, forest, 99 nights, nights, survive,
    survival, escape, tsunami, +1, +1 speed, +1 jump, per click, per step, clicker, incremental, idle, merge,
    ragdoll, physics, realistic, crash, destruction, destroy, engine, bike, plane, car, driving, build a, build an,
    build your, be a, raise a, feed, eat, throw, chop, snipe, hunt, flip, sell, clean, craft, mine, dig, one block,
    but, drops, guns, gun, fps, pvp, ffa, 2v2, 1v1, smp, lifesteal, minecraft, multiplayer, 1-4 player, co-op,
    duo, friends, teacher, school, studio, salon, bakery, restaurant, prison, police, army, war, purge, zombie,
    skinwalker, anomaly, train, backrooms, doors, area 51, murder mystery, evade, forsaken, violence, hide and seek,
    dress, avatar, catalog, thrift, volleyball, soccer, football, basketball, parkour, race, anime defense,
    anime simulator, anime adventure, legends, crusaders, pixel, shinobi, ninja, titan, sol's rng, powers, planet,
    army tycoon, monkey, monke, floppa, ai""")
UPDATE_KEYWORDS = _words("""
    update, [update], upd, [upd], new update, update 1, update 2, update 3, new, [new], release, [release], beta,
    [beta], early access, alpha, christmas, [christmas], x-mas, xmas, winter, winterfest, santa, snow, gift,
    holiday, new year, 2027, event, [event], limited, season, x2, double, revamp, overhaul, part 2, chapter 2,
    new map, new pets, new codes""")
SEARCH_KEYWORDS = list(dict.fromkeys(SEARCH_KEYWORDS + TITLE_KEYWORDS + UPDATE_KEYWORDS))
PRIORITY_KEYWORDS = list(dict.fromkeys(PRIORITY_KEYWORDS + UPDATE_KEYWORDS))


# Built-in combinations ("dragon tycoon", "pizza obby", ...): every word above paired with the common title formats,
# filling the total up to KEYWORD_TOTAL. Rotated on their own, like the sweep, so the real words keep their turns.
KEYWORD_TOTAL = 46_000
_FORMATS = _words("""simulator, tycoon, obby, rng, defense, survival, roleplay, battlegrounds, clicker, incremental, horror,
    story, adventure, escape, race, fight, legends, wars, world, tower, evolution, merge, anime, game, update, idle,
    battle, quest, rush, clash, hunt, factory, empire, island, city, run, parkour, arena, training, life""")


def _combo_keywords() -> list:
    single = set(PRIORITY_KEYWORDS) | set(SEARCH_KEYWORDS) | set(SWEEP_KEYWORDS)
    bases = [w for w in dict.fromkeys(SEARCH_KEYWORDS + PRIORITY_KEYWORDS) if len(w) >= 3]
    out: dict = {}
    for fmt in _FORMATS:
        for base in bases:
            if len(single) + len(out) >= KEYWORD_TOTAL:
                return list(out)
            combo = f"{base} {fmt}"
            if fmt not in base.split() and combo not in single:
                out[combo] = None
    return list(out)


COMBO_KEYWORDS = _combo_keywords()


_STOP_WORDS = frozenset("the and for with from you your our all new game games roblox official 2026 2027 2025 beta alpha update".split())
_WORD_RE = re.compile(r"[a-z][a-z0-9']{2,}")
_WORD_COUNTS: dict = {}  # word -> how many games that fit a feed's CCU range had it in their name
_learned_queue: deque = deque()


def mine_words(names, limit: int = 150) -> list:
    """The most common words in game names (casefolded), stop words and one-offs removed."""
    counts: dict = {}
    for name in names:
        for w in set(_WORD_RE.findall((name or "").casefold())):
            if w not in _STOP_WORDS:
                counts[w] = counts.get(w, 0) + 1
    return [w for w, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n >= 2][:limit]


def _learn(games) -> None:
    """Remembers the words in the names of games that fit a feed's CCU range, so scans can search for them."""
    lo = min((f["ccu"][0] for f in FEEDS if "ccu" in f), default=0)
    hi = max((f["ccu"][1] for f in FEEDS if "ccu" in f), default=math.inf)
    for g in games:
        if lo <= g.get("playing", 0) <= hi:
            for w in set(_WORD_RE.findall((g.get("name") or "").casefold())):
                if w not in _STOP_WORDS:
                    _WORD_COUNTS[w] = _WORD_COUNTS.get(w, 0) + 1
    if len(_WORD_COUNTS) > 20000:  # keep the common half
        keep = sorted(_WORD_COUNTS.items(), key=lambda kv: -kv[1])[:10000]
        _WORD_COUNTS.clear()
        _WORD_COUNTS.update(keep)


def _learned_word() -> Optional[str]:
    """Next learned search word (every word gets a turn before any repeats); None until some were learned."""
    if not _learned_queue:
        known = set(SEARCH_KEYWORDS) | set(PRIORITY_KEYWORDS)
        top = [w for w, n in sorted(_WORD_COUNTS.items(), key=lambda kv: -kv[1]) if n >= 3 and w not in known][:300]
        _learned_queue.extend(random.sample(top, len(top)))
    return _learned_queue.popleft() if _learned_queue else None


def _validate_feeds():
    seen = set()
    for feed in FEEDS:
        cid = feed.get("channel_id")
        if not isinstance(cid, int) or isinstance(cid, bool):
            raise ValueError(f"FEEDS entry needs an integer channel_id: {feed}")
        if cid in seen:
            raise ValueError(f"FEEDS: channel {cid} is listed twice (merge the two entries)")
        seen.add(cid)
        if unknown := set(feed) - {"channel_id", *FILTERS}:
            raise ValueError(f"FEEDS {cid}: unknown setting(s) {sorted(unknown)}")
        if "keywords" in feed:  # cleaned before the filter check: blank keywords must not mean 'match everything'
            kw = [feed["keywords"]] if isinstance(feed["keywords"], str) else (feed["keywords"] or ())
            words = tuple(dict.fromkeys(k.strip().casefold() for k in kw if isinstance(k, str) and k.strip()))
            if words:
                feed["keywords"] = words
            elif kw:
                raise ValueError(f"FEEDS {cid}: 'keywords' has no usable words")
            else:
                del feed["keywords"]
        for name in ("ccu", "visits", "days_old"):
            rng = feed.get(name)
            if name in feed and not (
                isinstance(rng, (tuple, list)) and len(rng) == 2 and rng[0] <= rng[1]
                and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in rng)
            ):
                raise ValueError(f"FEEDS {cid}: '{name}' must be (min, max) with min <= max, got {rng!r}")
        if not any(feed.get(f) for f in FILTERS):
            raise ValueError(f"FEEDS {cid}: add at least one of {', '.join(FILTERS)}")


_validate_feeds()
PRIORITY_KEYWORDS = list(dict.fromkeys(PRIORITY_KEYWORDS + [k for f in FEEDS for k in f.get("keywords", ())]))
# A game older / more visited than EVERY feed allows can never match again.
MAX_AGE_DAYS = max(f["days_old"][1] if "days_old" in f else math.inf for f in FEEDS)
MAX_VISITS = max(f["visits"][1] if "visits" in f else math.inf for f in FEEDS)


# ---- permissions


def is_admin(user_id: int) -> bool:
    return bool(ADMIN_ID) and user_id == ADMIN_ID


def is_scout(user) -> bool:
    if is_admin(user.id):
        return True
    if not SCOUT_ROLE_ID:  # no role configured: only the admin gets in (never "everyone")
        return False
    return isinstance(user, discord.Member) and user.get_role(SCOUT_ROLE_ID) is not None


def admin_only():
    """Only ADMIN_ID (server owners and admins are NOT enough)."""

    async def check(interaction: discord.Interaction) -> bool:
        if is_admin(interaction.user.id):
            return True
        raise app_commands.CheckFailure("This command is admin-only.")

    return app_commands.check(check)


def scouts_only():
    async def check(interaction: discord.Interaction) -> bool:
        if is_scout(interaction.user):
            return True
        raise app_commands.CheckFailure("Only scouts can use this command.")

    return app_commands.check(check)


# ============================================================ 2. ROBLOX CLIENT

PLACE_RE = re.compile(r"roblox\.com/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?games/(\d{1,18})(?!\d)", re.I)
DISCORD_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:discord\.gg|discord(?:app)?\.com/invite)/([A-Za-z0-9-]{2,32})", re.I
)
THUMBNAILS = 4  # screenshots on game cards (0 = none)
REQUEST_TIMEOUT = 15
GAME_TTL = 60  # repeated lookups of one game reuse the result this long
DAY = 24 * 3600
EXTRAS_CHUNK = 50  # ids per votes / icons / screenshots request


class GameStatsError(Exception):
    pass


class RateLimited(GameStatsError):
    def __init__(self, message: str, wait: float = 0.0):
        super().__init__(message)
        self.wait = wait  # seconds Roblox asked for


class TTLCache:
    """A dict whose entries expire, with a size cap. get() returns None on a miss."""

    def __init__(self, ttl: float, max_size: int):
        self.ttl, self.max_size, self._data = ttl, max_size, {}

    def get(self, key):
        hit = self._data.get(key)
        return hit[1] if hit and time.monotonic() - hit[0] < self.ttl else None

    def drop(self, key):
        self._data.pop(key, None)

    def put(self, key, value):
        if len(self._data) >= self.max_size:
            now = time.monotonic()
            self._data = {k: v for k, v in self._data.items() if now - v[0] < self.ttl}
            if len(self._data) >= self.max_size:
                self._data.clear()
        self._data[key] = (time.monotonic(), value)


_GAME_CACHE = TTLCache(GAME_TTL, 200)
_SOCIAL_CACHE = TTLCache(DAY, 5000)  # ("game" | "group", id) -> social link entries
_GROUP_CACHE = TTLCache(DAY, 5000)
_BIO_CACHE = TTLCache(DAY, 5000)
LAST_WARNINGS = deque(maxlen=50)  # recent problems from optional lookups, shown by /feedscan
_warned_no_cookie = False


def warn(msg: str):
    print(msg)
    LAST_WARNINGS.append(msg)


_FAST: contextvars.ContextVar = contextvars.ContextVar("roblox_fast", default=False)  # True inside user commands
# True while a /search hunt runs: its requests are paced at the API's full speed but go ahead of the background feed
_HUNT: contextvars.ContextVar = contextvars.ContextVar("roblox_hunt", default=False)


class _Gate:
    """Adaptive pacing for one Roblox API: requests per second, evenly spaced, never in bursts.
    Speeds up while requests succeed; on a 429 it halves, remembers 70% of the old speed as 'safe', and
    pauses EVERY request to that API (even ones already waiting) until Retry-After has passed."""

    def __init__(self, start: float, floor: float, ceiling: float):
        self.rate, self.floor, self.ceiling, self.safe = start, floor, ceiling, ceiling
        self._next = self._blocked_until = self._last_cut = self._hunt_next = self._fast_next = 0.0
        self._streak = 0

    def penalty(self) -> float:
        return max(0.0, self._blocked_until - time.monotonic())

    async def wait(self):
        if _HUNT.get():  # a /search hunt: queues only behind other hunt requests, and pushes the feed's slots back
            while True:
                now = time.monotonic()
                if now < self._blocked_until:
                    await asyncio.sleep(self._blocked_until - now)
                    continue
                start = max(now, self._hunt_next)
                self._hunt_next = start + 1 / self.rate
                self._next = max(self._next, start) + 1 / self.rate
                if start > now:
                    await asyncio.sleep(start - now)
                if time.monotonic() >= self._blocked_until:
                    return
        if _FAST.get():  # a person is waiting on this: skip the line the background scans build up
            while True:
                now = time.monotonic()
                if now < self._blocked_until:
                    await asyncio.sleep(self._blocked_until - now)
                    continue
                start = max(now, self._fast_next)  # spaced, or everyone waiting would fire at once after a pause
                self._fast_next = start + 1 / self.rate
                self._next = max(self._next, start) + 1 / self.rate  # still counts toward the speed limit
                if start > now:
                    await asyncio.sleep(start - now)
                if time.monotonic() >= self._blocked_until:
                    return
        while True:
            now = time.monotonic()
            if now < self._blocked_until:
                await asyncio.sleep(self._blocked_until - now)
                continue
            start = max(now, self._next)  # reserve a slot (no await between read and write, so no race)
            self._next = start + 1 / self.rate
            if start > now:
                await asyncio.sleep(start - now)
            if time.monotonic() >= self._blocked_until:  # a 429 may have landed while we slept
                return

    def ok(self):
        self._streak += 1
        if self._streak >= 20:
            self._streak = 0
            self.rate = min(self.ceiling, self.rate * (1.25 if self.rate < self.safe else 1.03))

    def limited(self, wait: float):
        now = time.monotonic()
        self._streak = 0
        if now - self._last_cut > 2:  # parallel requests share one 429: cut once, not N times
            self.safe = max(self.floor, self.rate * 0.7)
            self.rate = max(self.floor, self.rate * 0.5)
            self._last_cut = now
        self._blocked_until = max(self._blocked_until, now + wait)


# name -> (start, slowest, fastest) in requests per second
_GATES = {
    "explore": _Gate(2.5, 0.15, 6), "search": _Gate(3.0, 0.15, 8), "games": _Gate(6.0, 0.5, 15),
    "thumbs": _Gate(3.0, 0.5, 8), "groups": _Gate(3.0, 0.3, 8), "users": _Gate(3.0, 0.3, 8), "other": _Gate(3.0, 0.3, 8),
}
_GATE_HOSTS = (
    ("explore-api", "explore"), ("search-api", "search"), ("//games.roblox.com", "games"),
    ("//thumbnails.roblox.com", "thumbs"), ("//groups.roblox.com", "groups"), ("//users.roblox.com", "users"),
)


def _gate_for(url: str) -> _Gate:
    return _GATES[next((name for needle, name in _GATE_HOSTS if needle in url), "other")]


def gate_report() -> str:
    return ", ".join(f"{k} {g.rate:.1f}/s" for k, g in _GATES.items() if k != "other")


_session: Optional[aiohttp.ClientSession] = None


def get_session() -> aiohttp.ClientSession:
    """One shared session so connections are reused. The dummy cookie jar stops Roblox cookies leaking into later requests."""
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            connector=aiohttp.TCPConnector(limit=100, ttl_dns_cache=600),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
    return _session


async def close_session():
    if _session is not None and not _session.closed:
        await _session.close()


def _retry_after(resp) -> float:
    try:
        wait = max(1.0, float(resp.headers.get("Retry-After", 4)))
    except (TypeError, ValueError):
        wait = 4.0
    return wait + random.uniform(0, 1)  # jitter, so waiting requests don't all wake together


# ---- patience: wait out rate limits instead of failing


class Patience:
    """How long the current job may keep retrying. notify(seconds) / recovered() tell the person what is going on."""

    def __init__(self, seconds: float, notify=None, recovered=None):
        self.deadline = time.monotonic() + seconds
        self._notify, self._recovered = notify, recovered
        self.told = False
        self._waiters, self._since, self._total = 0, 0.0, 0.0

    def left(self) -> float:
        cap = _CAP.get()
        return (self.deadline if cap is None else min(self.deadline, cap)) - time.monotonic()

    def waited(self) -> float:
        """Seconds spent waiting on Roblox (requests waiting side by side count once)."""
        return self._total + (time.monotonic() - self._since if self._waiters else 0.0)

    async def pause(self, seconds: float):
        if not self._waiters:
            self._since = time.monotonic()
        self._waiters += 1
        try:
            if self._notify and not self.told and seconds >= 3:
                self.told = True
                await self._tell(self._notify, seconds)
            await asyncio.sleep(seconds)
        finally:
            self._waiters -= 1
            if not self._waiters:
                self._total += time.monotonic() - self._since

    async def success(self):
        if self.told and self._recovered:
            callback, self._recovered = self._recovered, None  # once
            await self._tell(callback)

    async def _tell(self, callback, *args):
        try:
            await callback(*args)
        except Exception as e:  # a failed notice must never fail the job
            print(f"[patience] couldn't send a notice: {e!r}")


_PATIENCE: contextvars.ContextVar = contextvars.ContextVar("roblox_patience", default=None)
_CAP: contextvars.ContextVar = contextvars.ContextVar("roblox_patience_cap", default=None)


@contextlib.contextmanager
def patient(seconds: float, notify=None, recovered=None):
    """Roblox requests made inside retry until they succeed or `seconds` pass. An outer patience is kept."""
    if _PATIENCE.get() is not None:
        yield
        return
    token = _PATIENCE.set(Patience(seconds, notify, recovered))
    try:
        yield
    finally:
        _PATIENCE.reset(token)


@contextlib.contextmanager
def patience_cap(seconds: float):
    """Inside, never wait longer than `seconds`, whatever the outer patience allows."""
    end = time.monotonic() + seconds
    cap = _CAP.get()
    token = _CAP.set(end if cap is None else min(cap, end))
    try:
        yield
    finally:
        _CAP.reset(token)


def command_patience(interaction: discord.Interaction):
    """Called for every slash command (main.py): it waits out rate limits and says so while it does."""
    age = (discord.utils.utcnow() - interaction.created_at).total_seconds()

    async def notify(seconds: float):
        if interaction.response.is_done():
            await interaction.edit_original_response(
                content=f"⏳ Roblox is rate limiting me. I'll keep retrying (next try <t:{int(time.time() + seconds) + 1}:R>), "
                        "no need to run the command again."
            )

    async def recovered():
        await interaction.edit_original_response(content="✅ Roblox answered. Your result follows below.")

    _FAST.set(True)  # a person is waiting
    _PATIENCE.set(Patience(COMMAND_PATIENCE - age, notify, recovered))


BUSY = "Roblox is still rate limiting me after a long wait. Please try again in a few minutes."


_inflight: dict = {}  # request -> task, while it is running


async def _attempt(url: str, headers: Optional[dict]):
    """One request to Roblox. Identical requests made at the same time are sent once and share the answer.
    A person's request never joins a background one, so it never waits in the background line."""
    key = (url, bool(headers), _FAST.get(), _HUNT.get())
    if (task := _inflight.get(key)) is None:
        task = _inflight[key] = asyncio.create_task(_fetch_json(url, headers))

        def done(t):
            _inflight.pop(key, None)
            if not t.cancelled():
                t.exception()  # every waiter may have given up: don't log "exception was never retrieved"

        task.add_done_callback(done)
    return await asyncio.shield(task)  # one waiter cancelling must not cancel the others


async def request_json(url: str, headers: dict = None, retries: int = 2):
    """GET json. With patience (see above) a rate limit is retried until the deadline and timeouts / 5xx up to
    ERROR_RETRIES times. Without it: `retries` retries, and only for rate limits of 15s or less.
    4xx answers such as 404 are never retried."""
    gate, patience = _gate_for(url), _PATIENCE.get()
    limited = errors = 0
    while True:
        if patience is not None and (pause := gate.penalty()) > 0:  # this API is already paused
            if pause >= patience.left():
                raise RateLimited(BUSY)
            await patience.pause(pause)
        try:
            data = await _attempt(url, headers)
        except RateLimited as e:
            limited += 1
            if patience is None:
                if limited > retries or e.wait > 15:
                    raise
                continue  # the gate does the waiting
            delay = max(e.wait, gate.penalty()) + min(30, 2 * (limited - 1))  # back off harder each time
            if delay >= patience.left():
                raise RateLimited(BUSY, e.wait) from e
            await patience.pause(delay)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            temporary = not isinstance(e, aiohttp.ClientResponseError) or e.status >= 500
            errors += 1
            delay = min(30, 2 ** errors)
            if patience is None or not temporary or errors > ERROR_RETRIES or delay >= patience.left():
                raise
            await patience.pause(delay)
        else:
            if patience is not None:
                await patience.success()
            return data


async def _fetch_json(url: str, headers: dict = None):
    """One GET, paced per API. On HTTP 429 the whole API pauses for Retry-After."""
    gate, session = _gate_for(url), get_session()
    await gate.wait()
    # a request carrying the Roblox cookie never follows redirects (the cookie must not travel elsewhere)
    async with session.get(url, headers=headers, allow_redirects=not headers) as r:
        if r.status == 429:
            wait = _retry_after(r)
            gate.limited(wait)
            raise RateLimited(f"Roblox is rate limiting me, try again in about {int(wait)}s.", wait)
        r.raise_for_status()
        gate.ok()
        return await r.json(content_type=None)


async def safe_json(url: str, label: str, headers: dict = None, retries: int = 2):
    """For optional lookups. Returns the data, {} when Roblox says there is nothing (400/403/404), or None
    when it failed for a temporary reason: None must never be treated as 'no Discord', only 'try again later'."""
    try:
        return await request_json(url, headers, retries)
    except RateLimited as e:
        warn(f"[{label}] {e}")
    except aiohttp.ClientResponseError as e:
        if e.status in (400, 403, 404):
            return {}
        warn(f"[{label}] HTTP {e.status}")
    except asyncio.TimeoutError:
        warn(f"[{label}] timed out")
    except Exception as e:
        warn(f"[{label}] failed: {e!r}")
    return None


# ---- Roblox cookie (needed to read game / group social links)

ROBLOX_WARNING_PREFIX = (
    "_|WARNING:-DO-NOT-SHARE-THIS.--Sharing-this-will-allow-someone-to-log-in-as-you-"
    "and-to-steal-your-ROBUX-and-items.|_"
)


@lru_cache(maxsize=1)
def _roblox_cookie() -> Optional[str]:
    """ROBLOX_COOKIE env var, or the contents of roblox_cookie.txt next to this file. Forgiving about pasting:
    strips quotes / spaces / line breaks, drops '.ROBLOSECURITY=' and adds Roblox's warning prefix if missing."""
    cookie = os.getenv("ROBLOX_COOKIE")
    if not cookie:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "roblox_cookie.txt")) as f:
                cookie = f.read()
        except OSError:
            return None
    cookie = re.sub(r"\s+", "", cookie or "").strip("\"'")
    if cookie.upper().startswith(".ROBLOSECURITY="):
        cookie = cookie.split("=", 1)[1]
    cookie = cookie.rstrip(";")
    if cookie and not cookie.startswith("_|WARNING") and "|_" not in cookie:
        cookie = ROBLOX_WARNING_PREFIX + cookie
    return cookie or None


def _cookie_headers() -> Optional[dict]:
    cookie = _roblox_cookie()
    return {"Cookie": f".ROBLOSECURITY={cookie}"} if cookie else None


async def check_cookie():
    """Startup self-test: prints whether the Roblox cookie is loaded and accepted."""
    headers = _cookie_headers()
    if not headers:
        print("[cookie] NOT FOUND. Set ROBLOX_COOKIE or create roblox_cookie.txt next to main.py")
        return
    try:
        async with get_session().get(
            "https://users.roblox.com/v1/users/authenticated", headers=headers, allow_redirects=False
        ) as r:
            if r.status == 200:
                print(f"[cookie] OK, logged in as {(await r.json()).get('name')}")
            else:
                print(f"[cookie] REJECTED by Roblox (HTTP {r.status}). Get a fresh cookie and don't log out of that account.")
    except Exception as e:
        print(f"[cookie] couldn't test it: {e}")


# ---- small helpers


def parse_iso(iso: str) -> datetime:
    """Roblox timestamps ('2024-01-02T03:04:05.1234567Z') -> aware UTC datetime."""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")).astimezone(timezone.utc)


def _ts(iso) -> str:
    try:
        return f"<t:{int(parse_iso(iso).timestamp())}:D>"
    except (TypeError, ValueError):
        return "N/A"


def _game_url(game: dict) -> str:
    return f"https://www.roblox.com/games/{game['rootPlaceId']}"


# Custom emojis for the link buttons: key -> (emoji name, fallback). Found by name in every server the bot is in
# AND in the bot's own application emojis (Developer Portal > your app > Emojis).
EMOJI_SPEC = {"discord": ("DISCORD", "💬"), "roblox": ("ROBLOX", "🎮")}
_EMOJIS: dict = {}


async def load_emojis(bot):
    pool = list(bot.emojis)
    try:
        pool += await bot.fetch_application_emojis()
    except Exception as e:
        print(f"[emoji] couldn't read application emojis: {e}")
    by_name = {}
    for e in pool:
        by_name.setdefault(e.name.lower(), e)
    for key, (name, _) in EMOJI_SPEC.items():
        if e := by_name.get(name.lower()):
            _EMOJIS[key] = discord.PartialEmoji(name=e.name, id=e.id, animated=getattr(e, "animated", False))
    if missing := [n for k, (n, _) in EMOJI_SPEC.items() if k not in _EMOJIS]:
        print(f"[emoji] not found: {', '.join(missing)} (using plain emojis instead)")


def get_emoji(key: str):
    return _EMOJIS.get(key) or EMOJI_SPEC[key][1]


# ---- Discord links. A "link set" is {"group": {...}|None, "owner": {...}|None, "discord": [(url, tag)], "complete": bool}
# where tag says where an invite was found: Game / Group / Owner.


def _text_pairs(text: str, tag: str) -> list:
    return [(f"https://discord.gg/{m.group(1)}", tag) for m in DISCORD_RE.finditer(text or "")]


def _social_pairs(entries: list, tag: str) -> list:
    """Discord links among Roblox social-link entries ({'type', 'url', 'title'})."""
    pairs = []
    for link in entries or []:
        raw = (link.get("url") or "").strip()
        if not raw:
            continue
        if invite := DISCORD_RE.search(raw):
            pairs.append((f"https://discord.gg/{invite.group(1)}", tag))
        elif (link.get("type") or "").lower() == "discord":
            url = raw if raw.lower().startswith(("http://", "https://")) else f"https://{raw}"
            host = (urlparse(url).hostname or "").lower()
            if len(url) <= 512 and (host in ("discord.gg", "discord.com", "discordapp.com") or host.endswith((".discord.com", ".discordapp.com"))):
                pairs.append((url, tag))  # anything else could break the link button and the whole post
    return pairs


def _dedupe(pairs: list) -> list:
    seen, out = set(), []
    for url, tag in pairs:
        if url and url.lower() not in seen:
            seen.add(url.lower())
            out.append((url, tag))
    return out


async def _social_entries(kind: str, ident):
    """Social links of a game or group (needs the cookie), cached a day. None = temporary failure (don't treat as 'none')."""
    global _warned_no_cookie
    if (cached := _SOCIAL_CACHE.get((kind, ident))) is not None:
        return cached
    headers = _cookie_headers()
    if not headers:  # Roblox answers 401 to anonymous requests, so don't even try
        if not _warned_no_cookie:
            _warned_no_cookie = True
            warn("[socials] skipped: set ROBLOX_COOKIE to read game/group social links")
        return []
    url = (
        f"https://games.roblox.com/v1/games/{ident}/social-links/list"
        if kind == "game" else f"https://groups.roblox.com/v1/groups/{ident}/social-links"
    )
    data = await safe_json(url, f"{kind}-socials (401 = bad/expired ROBLOX_COOKIE)", headers)
    if data is None:
        return None
    entries = data.get("data") or []
    _SOCIAL_CACHE.put((kind, ident), entries)
    return entries


async def _group_info(group_id):
    if (cached := _GROUP_CACHE.get(group_id)) is not None:
        return cached
    info = await safe_json(f"https://groups.roblox.com/v1/groups/{group_id}", "group")
    if info is not None:
        _GROUP_CACHE.put(group_id, info)
    return info


async def _user_bio(user_id):
    if (cached := _BIO_CACHE.get(user_id)) is not None:
        return cached
    info = await safe_json(f"https://users.roblox.com/v1/users/{user_id}", "user-bio")
    if info is None:
        return None
    bio = info.get("description") or ""
    _BIO_CACHE.put(user_id, bio)
    return bio


def _owner(user_id, name) -> dict:
    return {"name": name or "Owner", "url": f"https://www.roblox.com/users/{user_id}/profile"}


async def collect_links(game: dict, quick: bool = False, owner_links: bool = True) -> dict:
    """The Roblox group, the owner and every Discord link of a game.

    Sources, cheapest first: game description (free) -> game socials -> group socials -> group page -> owner's bio.
    quick=True stops at the first Discord found; quick=False reads them all side by side.
    owner_links=False ignores the owner's profile: only the GAME and its GROUP count.
    "complete" is False when a lookup failed temporarily and no Discord was found, so 'no Discord' isn't certain.
    """
    creator = game.get("creator") or {}
    creator_id = creator.get("id")
    is_group = bool(creator_id) and creator.get("type") == "Group"
    group = owner = owner_id = None
    failed = False
    if is_group:
        group = {"name": creator.get("name") or "Group", "url": f"https://www.roblox.com/communities/{creator_id}"}
    elif creator_id:
        owner_id, owner = creator_id, _owner(creator_id, creator.get("name"))

    async def game_socials():
        nonlocal failed
        if not game.get("id"):
            return []
        entries = await _social_entries("game", game["id"])
        failed |= entries is None
        return _social_pairs(entries, "Game")

    async def group_socials():
        nonlocal failed
        if not is_group:
            return []
        entries = await _social_entries("group", creator_id)
        failed |= entries is None
        return _social_pairs(entries, "Group")

    async def group_page():
        nonlocal owner, owner_id, failed
        if not is_group:
            return []
        info = await _group_info(creator_id)
        if info is None:
            failed = True
            return []
        group["name"] = info.get("name") or group["name"]
        if (info.get("owner") or {}).get("userId"):
            o = info["owner"]
            owner_id, owner = o["userId"], _owner(o["userId"], o.get("username") or o.get("displayName"))
        return _text_pairs(info.get("description"), "Group")

    async def owner_bio():
        nonlocal failed
        if not (owner_links and owner_id):
            return []
        bio = await _user_bio(owner_id)
        failed |= bio is None
        return _text_pairs(bio, "Owner")

    pairs = _text_pairs(game.get("description"), "Game")
    if quick:
        for source in (game_socials, group_socials, group_page, owner_bio):
            if pairs:
                break
            pairs += await source()
    else:
        parallel = [game_socials(), group_socials(), group_page()]
        if not is_group:  # the owner is already known, so their bio can load alongside the rest
            parallel.append(owner_bio())
        for part in await asyncio.gather(*parallel):
            pairs += part
        if is_group:  # the owner is only known once the group page is read
            pairs += await owner_bio()
    found = _dedupe(pairs)
    return {"group": group, "owner": owner, "discord": found, "complete": bool(found) or not failed}


def game_links(links) -> Optional[dict]:
    """Only what the cache and the cards need, restricted to Discord invites on the game or its group (else None)."""
    found = [(u, t) for u, t in (links or {}).get("discord", []) if t in DISCORD_TAGS]
    return {"group": links.get("group"), "discord": found} if found else None


# ---- game data

_VOTES_URL = "https://games.roblox.com/v1/games/votes?universeIds={ids}"
_ICONS_URL = "https://thumbnails.roblox.com/v1/games/icons?universeIds={ids}&size=512x512&format=Png"
_THUMBS_URL = (
    "https://thumbnails.roblox.com/v1/games/multiget/thumbnails"
    "?universeIds={ids}&countPerUniverse={count}&defaults=true&size=768x432&format=Png&isCircular=false"
)


async def _nothing() -> dict:
    return {}


async def _fetch_extras(ids: str, thumbs: int):
    """Votes, icons and screenshots for one or many universes at once -> three dicts keyed by universe id.
    Optional: a failure just leaves gaps."""
    with patience_cap(OPTIONAL_PATIENCE):
        votes, icons, shots = await asyncio.gather(
            safe_json(_VOTES_URL.format(ids=ids), "votes"),
            safe_json(_ICONS_URL.format(ids=ids), "icons"),
            safe_json(_THUMBS_URL.format(ids=ids, count=thumbs), "thumbnails") if thumbs else _nothing(),
        )
    votes, icons, shots = votes or {}, icons or {}, shots or {}
    return (
        {v["id"]: v for v in votes.get("data", []) if "id" in v},
        {i["targetId"]: i["imageUrl"] for i in icons.get("data", []) if i.get("imageUrl") and "targetId" in i},
        {
            e.get("universeId"): [
                t["imageUrl"] for t in e.get("thumbnails", [])
                if t.get("imageUrl") and t.get("state", "Completed") == "Completed"
            ][:thumbs]
            for e in shots.get("data", [])
        },
    )


def _game_data(game: dict, vote_map: dict, icon_map: dict, thumb_map: dict, links: dict) -> dict:
    uid = game["id"]
    up, down = vote_map.get(uid, {}).get("upVotes", 0), vote_map.get(uid, {}).get("downVotes", 0)
    return {
        "universe_id": uid, "game": game, "up": up, "down": down,
        "ratio": f"{up / (up + down) * 100:.1f}%" if up + down else "N/A",
        "icon": icon_map.get(uid), "thumbs": thumb_map.get(uid, []), "links": links,
    }


_UNIVERSE_CACHE = TTLCache(7 * DAY, 100_000)  # place id -> universe id (never changes for a place)


async def _universe_id(place_id: str) -> Optional[int]:
    if (cached := _UNIVERSE_CACHE.get(place_id)) is not None:
        return cached
    universe = await request_json(f"https://apis.roblox.com/universes/v1/places/{place_id}/universe")
    if universe_id := universe.get("universeId"):
        _UNIVERSE_CACHE.put(place_id, universe_id)
    return universe_id


async def fetch_game_data(link: str, with_links: bool = False, thumbs: int = 0) -> dict:
    """Everything a game card needs for one Roblox game link."""
    _FAST.set(True)  # only commands call this (the feed uses build_game_data_batch), so go to the front of the line
    match = PLACE_RE.search(link)
    if not match:
        if re.search(r"roblox\.com/share|ro\.blox\.com/", link, re.I):
            raise GameStatsError(
                "That's a share link from the Roblox app, which I can't read. Open it in a browser and copy the "
                "`roblox.com/games/...` link from the address bar."
            )
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)
    key = (place_id, with_links, thumbs)
    if (cached := _GAME_CACHE.get(key)) is not None:
        return cached
    extras = growth = None
    try:
        if not (universe_id := await _universe_id(place_id)):
            raise GameStatsError("I couldn't find that game.")
        # votes, icon and screenshots only need the universe id, so they load while the details do
        extras = asyncio.create_task(_fetch_extras(str(universe_id), thumbs))
        details = await request_json(f"https://games.roblox.com/v1/games?universeIds={universe_id}")
        if not details.get("data"):
            raise GameStatsError("I couldn't find that game.")
        game = details["data"][0]
        growth = asyncio.create_task(db.growth_baselines([universe_id]))  # local DB read, overlaps the network calls
        links = await collect_links(game) if with_links else {}
        vote_map, icon_map, thumb_map = await extras
    except aiohttp.ClientResponseError as e:
        if e.status in (400, 404):
            raise GameStatsError("I couldn't find that game.") from e
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    finally:
        if extras is not None and not extras.done():
            extras.cancel()
        if growth is not None and not growth.done():
            growth.cancel()
    result = _game_data(game, vote_map, icon_map, thumb_map, links)
    try:
        base = (await growth).get(universe_id, (None, None))
        now_ccu = game.get("playing", 0)
        result["growth"] = tuple(growth_pct(now_ccu, b) for b in base)
    except Exception as e:
        warn(f"[growth] {e!r}")
    _GAME_CACHE.put(key, result)
    try:  # any game a person looks up is tracked too, if its CCU is in range
        now_ccu = game.get("playing", 0)
        if db.AUTO_TRACK_MIN_CCU <= now_ccu <= db.AUTO_TRACK_MAX_CCU and game.get("rootPlaceId"):
            await db.auto_track([(game["id"], (game.get("name") or "Unknown")[:100], game["rootPlaceId"], now_ccu)])
    except Exception as e:
        warn(f"[track] {e!r}")
    return result


async def fetch_game_basic(link: str) -> dict:
    """Only the game record (name, rootPlaceId, ...): two requests, no votes / icons / links. Cached a minute."""
    _FAST.set(True)  # a person is waiting
    match = PLACE_RE.search(link or "")
    if not match:
        raise GameStatsError("That doesn't look like a valid Roblox game link.")
    place_id = match.group(1)
    if (cached := _GAME_CACHE.get((place_id, "basic"))) is not None:
        return cached
    try:
        if not (universe_id := await _universe_id(place_id)):
            raise GameStatsError("I couldn't find that game.")
        details = await request_json(f"https://games.roblox.com/v1/games?universeIds={universe_id}")
    except aiohttp.ClientResponseError as e:
        if e.status in (400, 404):
            raise GameStatsError("I couldn't find that game.") from e
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise GameStatsError("Couldn't reach Roblox right now, try again later.") from e
    if not details.get("data"):
        raise GameStatsError("I couldn't find that game.")
    game = details["data"][0]
    _GAME_CACHE.put((place_id, "basic"), game)
    return game


async def build_game_data_batch(games: list, links: dict = None) -> dict:
    """universe id -> game data for many games at once. links = {universe id: link set} skips the link lookup
    (used when the Discord check already found them); otherwise every game's links are collected (mostly cached)."""
    if not games:
        return {}
    chunks = [games[i : i + EXTRAS_CHUNK] for i in range(0, len(games), EXTRAS_CHUNK)]
    jobs = [asyncio.gather(*(_fetch_extras(",".join(str(g["id"]) for g in c), THUMBNAILS) for c in chunks))]
    if links is None:
        jobs.append(asyncio.gather(*(collect_links(g, owner_links=False) for g in games)))
    results = await asyncio.gather(*jobs)
    vote_map, icon_map, thumb_map = {}, {}, {}
    for v, i, t in results[0]:
        vote_map.update(v), icon_map.update(i), thumb_map.update(t)
    per_game = results[1] if links is None else [links.get(g["id"]) or {} for g in games]
    datas = {g["id"]: _game_data(g, vote_map, icon_map, thumb_map, lk) for g, lk in zip(games, per_game)}
    await _attach_growth(datas)
    return datas


# ---- CCU growth (from the saved watch samples)


def growth_pct(now_ccu, base) -> Optional[float]:
    """% change from `base` to `now_ccu`; None when there is no usable baseline."""
    if base is None or base <= 0:
        return None
    return (now_ccu - base) / base * 100


def fmt_growth(pct: Optional[float]) -> str:
    return "N/A" if pct is None else f"{'▲' if pct >= 0 else '▼'} {abs(pct):.1f}%"


def growth_from_samples(samples: list, now: float) -> tuple:
    """(1d %, 7d %) from [(epoch, ccu)] oldest first; the newest sample is 'now'."""
    if not samples:
        return None, None
    cur, out = samples[-1][1], []
    for days, tol in zip(db.GROWTH_DAYS, db.GROWTH_TOL):
        target = now - days * 86400
        t, c = min(samples, key=lambda s: abs(s[0] - target))
        out.append(growth_pct(cur, c) if abs(t - target) <= tol else None)
    return tuple(out)


async def _attach_growth(datas: dict):
    """data['growth'] = (1d %, 7d %) for every game that has saved history. Optional: never raises."""
    try:
        base = await db.growth_baselines(list(datas))
    except Exception as e:
        warn(f"[growth] {e!r}")
        return
    for uid, d in datas.items():
        now_ccu = d["game"].get("playing", 0)
        d["growth"] = tuple(growth_pct(now_ccu, b) for b in base.get(uid, (None, None)))


# ============================================================ 3. GAME CARD


def fill_prompt(prompt: str, game: dict) -> str:
    """Replaces <game_name> and <game_link> in a prompt ('' = no extra container)."""
    prompt = (prompt or "").strip()
    if not prompt:
        return ""
    # backticks / line breaks in a name would break out of the prompt's code span, so they are flattened
    name = re.sub(r"[`\r\n]+", " ", str(game.get("name") or "")).strip()[:100]
    values = {"<game_name>": name, "<game_link>": _game_url(game)}
    # one pass, so a game NAME containing "<game_link>" can't be rewritten by the second replacement
    return re.sub(r"<game_name>|<game_link>", lambda m: values[m.group(0)], prompt)[:4000]


class GameView(discord.ui.LayoutView):
    """The game card used by /stats, /log, /search and the feed (Components V2): info, stats, images, links.
    image_names are attachments sent with the message (the game's own screenshots follow them).
    detailed=True adds creator and max players. status (/stats only) adds a "Status" line: "DMed by ..." / "Unclaimed"."""

    def __init__(self, data: dict, image_names: list = (), detailed: bool = False, prompt: str = "", status: Optional[str] = None,
                 show_prompt: bool = True):
        super().__init__()
        game, links = data["game"], data.get("links") or {}
        genre = game.get("genre_l1") or game.get("genre") or "N/A"
        header = [
            f"**{discord.utils.escape_markdown(str(game.get('name') or 'Unknown'))}**",
            f"**Universe ID**: `{data['universe_id']}`",
            f"**Genre**: {genre}" + (f" / {game['genre_l2']}" if game.get("genre_l2") else ""),
        ]
        if detailed:
            creator = game.get("creator") or {}
            header.append(f"**Creator**: {discord.utils.escape_markdown(str(creator.get('name', 'N/A')))} ({creator.get('type', 'N/A')})")
        text = discord.ui.TextDisplay("\n".join(header))
        self.add_item(discord.ui.Container(
            discord.ui.Section(text, accessory=discord.ui.Thumbnail(data["icon"])) if data["icon"] else text
        ))

        stats = [
            f"**Active Players:** {game.get('playing', 0):,}", f"**Total Visits:** {game.get('visits', 0):,}",
            f"**Favourites:** {game.get('favoritedCount', 0):,}", f"**Likes:** {data['up']:,} • **Dislikes:** {data['down']:,}",
            f"**Like Ratio:** {data['ratio']}",
        ]
        growth = data.get("growth")
        if growth is not None:  # always shown (N/A until the game has a day / a week of saved CCU)
            stats.append(f"**CCU Growth:** 1d {fmt_growth(growth[0])} • 7d {fmt_growth(growth[1])}")
        if detailed:
            stats.append(f"**Max Players:** {game.get('maxPlayers', 'N/A')}")
        stats += [f"**Created on:** {_ts(game.get('created'))}", f"**Updated on:** {_ts(game.get('updated'))}"]
        if status:
            stats.append(f"**Status:** {status}")
        self.add_item(discord.ui.Container(discord.ui.TextDisplay("\n".join(stats))))

        media = [f"attachment://{n}" for n in image_names] + list(data.get("thumbs") or [])
        if media:  # Discord allows 10 items per gallery
            self.add_item(discord.ui.Container(*(
                discord.ui.MediaGallery(*[discord.MediaGalleryItem(m) for m in media[i : i + 10]])
                for i in range(0, len(media), 10)
            )))

        def button(label, url, emoji):
            return discord.ui.Button(style=discord.ButtonStyle.link, label=label, url=url, emoji=get_emoji(emoji))

        row = [button("ROBLOX [Game]", _game_url(game), "roblox")]
        if links.get("group"):
            row.append(button("ROBLOX [Group]", links["group"]["url"], "roblox"))
        rows = [discord.ui.ActionRow(*row)]
        if discord_row := [button(f"DISCORD [{tag}]", url, "discord") for url, tag in (links.get("discord") or [])[:5]]:
            rows.append(discord.ui.ActionRow(*discord_row))
        self.add_item(discord.ui.Container(*rows))

        if extra := fill_prompt(prompt, game):
            if show_prompt:  # show_prompt=False drops the outreach message but keeps the copyable game link container
                self.add_item(discord.ui.Container(discord.ui.TextDisplay(extra)))
            self.add_item(discord.ui.Container(discord.ui.TextDisplay(fill_prompt("``<game_link>``", game))))


# ============================================================ 4. DISCOVERY (shared by the feed and /search)


class _Rotation:
    """Endless shuffled rotation: every item gets a turn before any item repeats."""

    def __init__(self, items):
        self.items, self._queue = list(items), deque()

    def next(self):
        if not self._queue:
            self._queue.extend(random.sample(self.items, len(self.items)))
        return self._queue.popleft()


_variants, _priority, _general = _Rotation(CHART_VARIANTS), _Rotation(PRIORITY_KEYWORDS), _Rotation(SEARCH_KEYWORDS)
_sweep = _Rotation(SWEEP_KEYWORDS)
_combo = _Rotation(COMBO_KEYWORDS)
_search_turn = itertools.count()
_dead_variants: set = set()
_sort_cache: dict = {}  # (device, country) -> (monotonic time, [sort ids])
_sort_queue: deque = deque()  # ((device, country), sort id) still to read; carries over between scans
_sort_lock: Optional[asyncio.Lock] = None


def _walk(obj):
    """Every dict inside a JSON structure (iterative: no recursion limit)."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(v for v in cur if isinstance(v, (dict, list)))


def _universe_ids(obj) -> list:
    return [d["universeId"] for d in _walk(obj) if isinstance(d.get("universeId"), (int, str))]


_SEEN_CCU: dict = {}  # universe id -> (players, monotonic time) as shown by chart / search results
SEEN_CCU_TTL = 600


def _ids_and_counts(obj) -> tuple:
    """(universe ids, {universe id: players right now}) of one chart / search page; counts only where Roblox shows them."""
    ids, counts = [], {}
    for d in _walk(obj):
        uid = d.get("universeId")
        if not isinstance(uid, (int, str)):
            continue
        ids.append(uid)
        pc = d.get("playerCount")
        if isinstance(pc, int) and not isinstance(pc, bool):
            try:
                counts[int(uid)] = pc
            except ValueError:
                pass
    return ids, counts


def _game_sort_ids(obj) -> list:
    return list(dict.fromkeys(
        d["sortId"] for d in _walk(obj)
        if isinstance(d.get("sortId"), str) and str(d.get("contentType", "Games")).lower() == "games"
    ))


async def _sort_ids_for(variant, qs: str):
    """The sorts of one chart variant, cached. None if Roblox couldn't be asked right now."""
    hit = _sort_cache.get(variant)
    if hit and time.monotonic() - hit[0] < SORT_LIST_TTL:
        return hit[1]
    sorts = await safe_json(f"{EXPLORE_URL}/get-sorts?{qs}", "explore-sorts", retries=1)
    if sorts is None:  # temporary failure: old list if there is one, else the basics
        return hit[1] if hit else FALLBACK_SORTS
    ids = (await asyncio.to_thread(_game_sort_ids, sorts))[:MAX_SORTS]
    if not ids:
        if variant != CHART_VARIANTS[0]:
            _dead_variants.add(variant)  # this device/country gives nothing, stop asking
        return []
    _sort_cache[variant] = (time.monotonic(), ids)
    return ids


async def _next_sort_task(session_id: str):
    """The next (variant, sort id) to read. When the queue runs dry the next chart variant is loaded."""
    global _sort_lock
    _sort_lock = _sort_lock or asyncio.Lock()
    async with _sort_lock:
        for _ in CHART_VARIANTS:
            if _sort_queue:
                break
            variant = next((v for v in (_variants.next() for _ in CHART_VARIANTS) if v not in _dead_variants), CHART_VARIANTS[0])
            ids = await _sort_ids_for(variant, f"sessionId={session_id}&device={variant[0]}&country={variant[1]}")
            _sort_queue.extend((variant, s) for s in random.sample(ids, len(ids)))
        return _sort_queue.popleft() if _sort_queue else None


async def _read_pages(base_url: str, label: str, gate: str, pages: int = MAX_PAGES) -> tuple:
    """-> (universe ids, first page failed). Follows Roblox's nextPageToken (up to `pages` pages) so one chart sort
    or one keyword gives many more games than its first page. Stops when there is no token, a page brings nothing
    new (the token was ignored), or the API is paused. If Roblox never sends a token this is exactly one request."""
    ids, seen, token = [], set(), None
    for n in range(pages):
        url = base_url + (f"&pageToken={quote(str(token))}" if token else "")
        data = await safe_json(url, label, retries=1)
        if data is None:
            return ids, n == 0
        page, counts = await asyncio.to_thread(_ids_and_counts, data)  # big JSON walk: keep it off the event loop
        if counts:
            if len(_SEEN_CCU) > 80000:
                _SEEN_CCU.clear()
            t = time.monotonic()
            _SEEN_CCU.update({k: (v, t) for k, v in counts.items()})
        new = [i for i in page if i not in seen]
        seen.update(new)
        ids.extend(new)
        nxt = data.get("nextPageToken") if isinstance(data, dict) else None
        if not nxt or nxt == token or not new or _GATES[gate].penalty() >= MAX_PAUSE:
            break
        token = nxt
    return ids, False


async def _explore_worker(deadline: float, session_id: str, found: list, report: dict, pages: int = MAX_PAGES):
    """Reads chart sorts one after another until the time is up."""
    while time.monotonic() < deadline and _GATES["explore"].penalty() < MAX_PAUSE:
        task = await _next_sort_task(session_id)
        if task is None:
            return
        (device, country), sort_id = task
        url = f"{EXPLORE_URL}/get-sort-content?sessionId={session_id}&device={device}&country={country}&sortId={quote(sort_id)}"
        ids, failed = await _read_pages(url, f"sort:{sort_id}", "explore", pages)
        if failed:
            report["sorts_failed"] += 1
            continue
        found.extend(ids)
        stats = report["charts"].setdefault(f"{device}/{country}", [0, 0])
        stats[0] += 1
        stats[1] += len(ids)


async def _search_worker(deadline: float, session_id: str, found: list, report: dict, keywords=(), plan=None, pages: int = MAX_PAGES):
    """Runs keyword searches until the time is up. With a `plan` (a /search hunt) every worker pulls the next query
    from it and the worker leaves when the plan is empty. Without one: the given keywords first, then the endless
    rotation (every 3rd search is a 'new game' word, every 4th mixes two words, every 5th is a word learned from
    the names of games that fit the feeds)."""
    queue = list(keywords)
    while time.monotonic() < deadline and _GATES["search"].penalty() < MAX_PAUSE:
        if plan is not None:
            if (kw := plan.next()) is None:
                return
        elif queue:
            kw = queue.pop(0)
        else:
            turn = next(_search_turn)
            if turn % 5 == 2 and (learned := _learned_word()):
                kw = learned
            elif turn % 5 == 4:
                kw = _sweep.next()
            elif turn % 5 == 1:
                kw = _combo.next()
            else:
                kw = _priority.next() if turn % 3 == 0 else (f"{_general.next()} {_general.next()}" if turn % 4 == 1 else _general.next())
        ids, failed = await _read_pages(f"{SEARCH_URL}?searchQuery={quote(kw)}&sessionId={session_id}&pageType=all", f"search:{kw}", "search", pages)
        if failed:
            report["searches_failed"] += 1
            continue
        found.extend(ids)
        report["searches"] += 1
        report["search_games"] += len(ids)


async def discover(seconds: float, explore_workers: int, search_workers: int, keywords=(), plan=None, pages: int = MAX_PAGES) -> tuple:
    """(universe ids, report) from chart sorts and keyword searches read side by side for `seconds`.
    plan = a _Plan of search queries shared by all search workers (a /search hunt); pages = pages followed per read."""
    report = {"charts": {}, "sorts_failed": 0, "searches": 0, "searches_failed": 0, "search_games": 0}
    deadline, session_id, found = time.monotonic() + seconds, str(uuid.uuid4()), []  # one session id per run, like a browser
    tasks = [asyncio.ensure_future(_explore_worker(deadline, session_id, found, report, pages)) for _ in range(explore_workers)]
    tasks += [
        asyncio.ensure_future(_search_worker(deadline, session_id, found, report, keywords if i == 0 else (), plan, pages))
        for i in range(search_workers)
    ]
    # a worker can be stuck waiting out a 429 pause: give them a little time past the deadline, then stop them
    _, pending = await asyncio.wait(tasks, timeout=seconds + 15)
    for t in pending:
        t.cancel()
    for r in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
            warn(f"[discovery] worker crashed: {r!r}")
    ids = []
    for v in found:
        try:
            ids.append(int(v))
        except (TypeError, ValueError):
            pass
    return list(dict.fromkeys(ids)), report


async def _details_batch(ids: list, budget: dict, depth: int = 0) -> list:
    """One details request. On HTTP 400 the batch is split in two and retried (isolates a bad id)."""
    if budget["left"] <= 0:
        return []
    budget["left"] -= 1
    try:
        return (await request_json(f"https://games.roblox.com/v1/games?universeIds={','.join(map(str, ids))}")).get("data", [])
    except RateLimited as e:
        warn(f"[game-details] {e}")
        budget["left"] = 0
    except aiohttp.ClientResponseError as e:
        if e.status == 400 and len(ids) > 1 and depth < 6:  # 2**6 > 50: a bad id ends up alone
            mid = len(ids) // 2
            halves = await asyncio.gather(_details_batch(ids[:mid], budget, depth + 1), _details_batch(ids[mid:], budget, depth + 1))
            return halves[0] + halves[1]
        warn(f"[game-details] HTTP {e.status}")
    except Exception as e:
        warn(f"[game-details] failed: {e!r}")
    return []


async def fetch_game_details(ids: list, budget: int = DETAILS_REQUEST_BUDGET) -> list:
    """Live CCU / visits / created date for many games (50 per request, a few requests at once)."""
    budget, sem = {"left": budget}, asyncio.Semaphore(DETAILS_CONCURRENCY)

    async def one(chunk):
        async with sem:
            return await _details_batch(chunk, budget)

    parts = await asyncio.gather(*(one(ids[i : i + DETAILS_CHUNK]) for i in range(0, len(ids), DETAILS_CHUNK)))
    return [g for part in parts for g in part]


async def ingest(games: list) -> list:
    """Details just fetched -> [(game, age in days)]. Also saves them to the /search pool and remembers the games
    that can never match any feed again (too old / too many visits)."""
    now = time.time()

    def crunch():  # thousands of games: parse dates and build rows off the event loop
        aged, rows, hopeless = [], [], []
        for g in games:
            try:
                created = parse_iso(g["created"]).timestamp()
            except (KeyError, TypeError, ValueError):
                continue
            if g.get("id") is None:
                continue
            age = (now - created) / 86400
            aged.append((g, age))
            updated = _updated_at(g)
            rows.append((g["id"], (g.get("name") or "").casefold()[:100], g.get("playing", 0), g.get("visits", 0), int(created), int(now), int(updated or 0)))
            if age > MAX_AGE_DAYS or g.get("visits", 0) > MAX_VISITS:
                hopeless.append(g["id"])
        return aged, rows, hopeless

    aged, rows, hopeless = await asyncio.to_thread(crunch)
    _learn(g for g, _age in aged)
    db.add_never(hopeless)
    try:
        await db.save_games(rows)
    except Exception as e:
        warn(f"[db] couldn't save the game pool: {e!r}")
    try:  # every game with a CCU in the tracking range joins the watch list (sampled every 15 minutes)
        track = [
            (g["id"], (g.get("name") or "Unknown")[:100], g["rootPlaceId"], g.get("playing", 0))
            for g, _age in aged
            if db.AUTO_TRACK_MIN_CCU <= g.get("playing", 0) <= db.AUTO_TRACK_MAX_CCU and g.get("rootPlaceId")
        ]
        db.remember_low([g["id"] for g, _age in aged if g.get("playing", 0) < db.AUTO_TRACK_MIN_CCU])
        if added := await db.auto_track(track):
            print(f"[track] auto-tracking {added} new game(s) at or above {db.AUTO_TRACK_MIN_CCU} CCU")
    except Exception as e:
        warn(f"[track] couldn't auto-track: {e!r}")
    return aged


# ============================================================ 5. FEED


def _in_range(value, rng) -> bool:
    return rng[0] <= value <= rng[1]


def _updated_at(g: dict) -> Optional[float]:
    """When Roblox says the game was last updated (epoch), or None."""
    try:
        return parse_iso(g["updated"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


_NONWORD = re.compile(r"[^\w+]+")


def _squash(text: str) -> str:
    """'Tower-Defense [NEW]' -> 'tower defense new': punctuation never decides whether a keyword fits."""
    return " ".join(_NONWORD.sub(" ", text.casefold()).split())


_squash_word = lru_cache(maxsize=4096)(_squash)


def _name_has(name: str, squashed: str, word: str) -> bool:
    """The word is inside the name as typed, or (whole words, punctuation ignored) inside the squashed name."""
    if word in name:
        return True
    sq = _squash_word(word)
    return bool(sq) and f" {sq} " in f" {squashed} "


def _latin_only(name: str) -> bool:
    """False if the name has letters from another alphabet (fancy fonts and emojis are fine)."""
    return all(unicodedata.name(c, "").startswith("LATIN") for c in unicodedata.normalize("NFKC", name) if c.isalpha())


def matches(g: dict, rules: dict, age: float) -> bool:
    """Does a game pass a feed's (or a /search's) filters? Keywords are casefolded, so capitals never matter.
    keywords: any of them (all of them when rules['all_keywords']) must be in the name; none of rules['exclude']."""
    if "ccu" in rules and not _in_range(g.get("playing", 0), rules["ccu"]):
        return False
    if "visits" in rules and not _in_range(g.get("visits", 0), rules["visits"]):
        return False
    if "days_old" in rules and not _in_range(age, rules["days_old"]):
        return False
    if "updated" in rules:  # /search only: days since the last update
        at = _updated_at(g)
        if at is None or not _in_range(max(0.0, time.time() - at) / 86400, rules["updated"]):
            return False
    if not _latin_only(g.get("name") or ""):
        return False
    words, banned = rules.get("keywords"), rules.get("exclude")
    if not words and not banned:
        return True
    name = (g.get("name") or "").casefold()
    squashed = _squash(name)
    if banned and any(_name_has(name, squashed, k) for k in banned):
        return False
    if words:
        test = all if rules.get("all_keywords") else any
        return test(_name_has(name, squashed, k) for k in words)
    return True


def _ranked(aged, rules: dict, skip=(), sort: str = "ccu") -> list:
    """Games that fit the rules and aren't in `skip`: highest CCU first (or recently updated / most visited first)."""
    picks = [(g, age) for g, age in aged if g["id"] not in skip and matches(g, rules, age)]
    if sort == "newest":
        picks.sort(key=lambda p: _updated_at(p[0]) or 0, reverse=True)  # most recently updated first
    elif sort == "visits":
        picks.sort(key=lambda p: p[0].get("visits", 0), reverse=True)
    else:
        picks.sort(key=lambda p: p[0].get("playing", 0), reverse=True)
    return [g for g, _ in picks]


@dataclass
class _Budget:
    """What one batch of Discord checking may still use."""

    checks: int = MAX_DISCORD_CHECKS
    deadline: float = 0.0
    found: int = 0
    failed: int = 0
    strikes: int = 0
    known_none: int = 0
    cached: int = 0
    unchecked: set = field(default_factory=set)
    patience: Optional[Patience] = field(default_factory=lambda: _PATIENCE.get())

    def __post_init__(self):
        self._waited0 = self.patience.waited() if self.patience else 0.0

    def _paused(self) -> float:
        """Time spent waiting on Roblox doesn't count against the deadline."""
        return self.patience.waited() - self._waited0 if self.patience else 0.0

    @property
    def spent(self) -> bool:
        return self.checks <= 0 or self.strikes >= STRIKE_LIMIT or time.monotonic() > self.deadline + self._paused()


async def _check_game(g: dict, links_by_id: dict, budget: _Budget):
    """Quick Discord check (game, then its group), cached. A failed or rate-limited lookup never counts as
    'no Discord': the game goes on the retry list and is checked again next time."""
    uid = g["id"]
    if uid in links_by_id:
        return
    if hit := db.discord_hit(uid):
        links_by_id[uid] = hit
        budget.cached += 1
        return
    if db.discord_none(uid):
        budget.known_none += 1
        return
    if budget.spent:
        budget.unchecked.add(uid)
        return
    budget.checks -= 1
    links = await collect_links(g, quick=True, owner_links=False)
    if found := game_links(links):
        links_by_id[uid] = found
        db.remember_discord(uid, found)
        budget.found += 1
        budget.strikes = 0
    elif not links["complete"]:
        budget.failed += 1
        budget.strikes += 1
        budget.unchecked.add(uid)
    else:
        budget.strikes = 0
        db.remember_none(uid)


async def _precheck(candidates: list, links_by_id: dict, budget: _Budget, workers: int = CHECK_WORKERS):
    """Checks many candidate games at once (`workers` at a time)."""
    sem = asyncio.Semaphore(workers)

    async def worker(g):
        async with sem:
            await _check_game(g, links_by_id, budget)

    results = await asyncio.gather(*(worker(g) for g in candidates), return_exceptions=True)
    for g, r in zip(candidates, results):
        if isinstance(r, Exception):
            warn(f"[discord-check] {g.get('id')}: {r!r}")
            budget.unchecked.add(g["id"])


_pending: dict = {}  # universe id -> epoch first seen: matches that couldn't be Discord-checked yet
_scan_lock: Optional[asyncio.Lock] = None  # discovery + details of a scan
_match_lock: Optional[asyncio.Lock] = None  # Discord-check + posting (one pass at a time, may overlap the NEXT discovery)
_finish_task: Optional[asyncio.Task] = None


def _pending_ids(now: float) -> list:
    for uid in [u for u, first in _pending.items() if now - first > PENDING_TTL]:
        del _pending[uid]
    return list(_pending)


def _update_pending(candidates: list, unchecked: set):
    for g in candidates:
        uid = g["id"]
        if uid in unchecked:
            if uid in _pending or len(_pending) < MAX_PENDING:
                _pending.setdefault(uid, time.time())
        else:
            _pending.pop(uid, None)


def _interleave(lists: list) -> list:
    """Round-robin over each channel's match list so a busy channel can't use up the whole check budget."""
    seen, out = set(), []
    for i in range(max((len(lst) for lst in lists), default=0)):
        for lst in lists:
            if i < len(lst) and lst[i]["id"] not in seen:
                seen.add(lst[i]["id"])
                out.append(lst[i])
    return out


async def send_game(bot, channel_id: int, data: dict):
    channel = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
    if not hasattr(channel, "send"):
        raise RuntimeError(f"channel {channel_id} can't receive messages")
    await channel.send(
        view=GameView(data, prompt=PROMPT), allowed_mentions=discord.AllowedMentions.none()
    )


async def _sent_today() -> set:
    rows = await db.query("SELECT uid FROM posted WHERE at > ?", (int(time.time()) - NO_REPEAT_SECONDS,))
    return {r["uid"] for r in rows}


_send_lock: Optional[asyncio.Lock] = None


async def _send_queue(bot, report: dict = None):
    """Sends everything queued. A game leaves the queue only once it was sent, so a failed send is retried next time."""
    global _send_lock
    _send_lock = _send_lock or asyncio.Lock()
    entries = {e["channel_id"]: e for e in (report or {}).get("feeds", ())}
    async with _send_lock:
        await db.flush()
        sent = await _sent_today()
        by_channel = defaultdict(list)
        for uid, (cid, data) in list(_queue.items()):
            if uid in sent or uid in db.posted_ids(cid):
                del _queue[uid]
            else:
                by_channel[cid].append((uid, data))

        async def post_channel(cid, items):
            for uid, data in items:
                try:
                    await send_game(bot, cid, data)
                except Exception as e:
                    print(f"[feed] failed to post {uid} to {cid} (kept for the next batch): {e}")
                    if cid in entries:
                        entries[cid]["errors"].append(str(e)[:80])
                    continue
                db.mark_posted(cid, uid)
                _queue.pop(uid, None)
                await db.flush()  # the 24h block must see it at once, not after the whole batch
                if cid in entries:
                    entries[cid]["posted"].append(data.get("game", {}).get("name", "?"))
                await asyncio.sleep(POST_DELAY)

        try:
            await asyncio.gather(*(post_channel(c, items) for c, items in by_channel.items()))
        finally:
            await db.flush()


async def _post_loop(bot):
    await bot.wait_until_ready()
    while True:
        await asyncio.sleep(POST_EVERY)
        try:
            print(f"[feed] sending {len(_queue)} queued games")
            await _send_queue(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()


async def _match_and_post(bot, aged: list, post: bool, report: dict) -> dict:
    """Feed matching for games whose details were just read: filter, Discord-check, post. Fills report['feeds'] and
    report['discord_check']. Used by the scan AND by the 15-minute pass over every tracked game.
    Returns {universe id: links} for the games found with a Discord."""
    blocked = await _sent_today() | set(_queue)
    per_feed = [(f, _ranked(aged, f, db.posted_ids(f["channel_id"]) | blocked)) for f in FEEDS]
    candidates = _interleave([m for _, m in per_feed])  # take turns between channels so each gets a share
    links_by_id: dict = {}  # universe id -> links, only games with a Discord on the game or group
    budget = _Budget(deadline=time.monotonic() + CHECK_SECONDS)
    await _precheck(candidates, links_by_id, budget)
    _update_pending(candidates, budget.unchecked)

    selected = []
    for feed, found in per_feed:
        room = POSTS_PER_CYCLE - sum(cid == feed["channel_id"] for cid, _ in _queue.values())
        chosen = [g for g in found if g["id"] in links_by_id][:max(0, room)]
        entry = {
            "channel_id": feed["channel_id"], "matches_total": len(found), "with_discord": len(chosen), "posted": [],
            "errors": [], "matches": [(g.get("name", "?"), g.get("playing", 0)) for g in found[:3]],
        }
        report["feeds"].append(entry)
        selected += [(entry, g) for g in chosen]
    used = MAX_DISCORD_CHECKS - budget.checks
    report["discord_check"] = (used, budget.found, budget.failed, budget.cached, budget.known_none, len(_pending))
    print(f"[feed] discord: {used} checked, {budget.found} found, {budget.cached} cached, {budget.known_none} known none, "
          f"{budget.failed} failed, {len(_pending)} waiting | to queue: {sum(e['with_discord'] for e in report['feeds'])}")

    if post and selected:
        unique = list({g["id"]: g for _, g in selected}.values())
        datas = await build_game_data_batch(unique)  # full link lookup, mostly cached by now
        for uid, d in datas.items():
            if found := game_links(d["links"]):
                db.remember_discord(uid, found)
            elif uid in links_by_id:  # the full lookup failed this time, but the quick check had found one
                d["links"] = links_by_id[uid]
        for entry, game in selected:  # store the finished card; _post_loop sends it
            data = datas.get(game["id"])
            if data and game_links(data["links"]):
                _queue.setdefault(game["id"], (entry["channel_id"], data))
    return links_by_id


async def run_cycle(bot, post: bool = True, background: bool = False) -> dict:
    """One scan. With post=False nothing is posted or remembered (dry run). Returns a report.
    background=True (the timed loop): matching / posting is left running and the call returns right after the
    games were read, so the next discovery starts at once instead of idling through the Discord checks."""
    global _scan_lock
    _scan_lock = _scan_lock or asyncio.Lock()
    async with _scan_lock:  # a manual /feedscan never overlaps the timed scan's discovery
        return await _run_cycle(bot, post, background)


async def _finish_cycle(bot, aged: list, post: bool, report: dict):
    """Second half of a scan: filter, Discord-check, post, tell /remind-on-discord people."""
    global _match_lock
    _match_lock = _match_lock or asyncio.Lock()
    async with _match_lock:  # never two matching passes at once (they share the posted / pending memory)
        with patient(FEED_PATIENCE):
            links_by_id = await _match_and_post(bot, aged, post, report)
        if post:  # /remind-on-discord: tell people whose game has linked a Discord since they asked
            try:
                with patient(FEED_PATIENCE):
                    await check_discord_reminders(bot, links_by_id)
            except Exception:
                traceback.print_exc()
        await db.flush()
    report["warnings"] = list(LAST_WARNINGS)


def _log_finish_error(t: asyncio.Task):
    if not t.cancelled() and t.exception():
        traceback.print_exception(type(t.exception()), t.exception(), t.exception().__traceback__)


async def _run_cycle(bot, post: bool, background: bool = False) -> dict:
    global _finish_task
    LAST_WARNINGS.clear()
    ids, report = await discover(DISCOVERY_SECONDS, EXPLORE_WORKERS, SEARCH_WORKERS)
    # Games that can never match a feed are still fetched once so their CCU can be tracked; they are skipped
    # only while already tracked (the watch loop samples them) or recently seen below the tracking minimum.
    tracked = await db.tracked_ids()
    fresh = [i for i in ids if not (db.is_never(i) and (i in tracked or db.recently_low(i)))]
    with patient(FEED_PATIENCE):
        games = await fetch_game_details(list(dict.fromkeys(fresh + _pending_ids(time.time()))))  # plus last scan's unchecked matches
    aged = await ingest(games)
    sorts_read = sum(n for n, _ in report["charts"].values())
    report.update(found=len(ids), details=len(games), skipped=len(ids) - len(fresh), posted_mode=post, feeds=[])
    print(
        f"[feed] {sorts_read} sorts + {report['searches']} searches ({report['sorts_failed'] + report['searches_failed']} failed): "
        f"{len(ids)} games, {report['skipped']} skipped, {len(games)} with details | {gate_report()}"
    )

    if background:
        if _finish_task is not None and not _finish_task.done():
            await _finish_task  # at most one matching pass behind: the next discovery runs while this one works
        _finish_task = asyncio.get_running_loop().create_task(_finish_cycle(bot, aged, post, report), name="feed-match")
        _finish_task.add_done_callback(_log_finish_error)
        return report
    await _finish_cycle(bot, aged, post, report)
    if post:  # a manual /feedscan post:True still sends right away
        await _send_queue(bot, report)
    return report


def format_report(r: dict) -> str:
    lines = [f"**Feed scan** ({'posted' if r['posted_mode'] else 'dry run, nothing posted'})"]
    sorts, games = sum(n for n, _ in r["charts"].values()), sum(g for _, g in r["charts"].values())
    lines.append(f"Charts: {sorts} sorts over {len(r['charts'])} variants → {games} games" + (f" ({r['sorts_failed']} failed)" if r["sorts_failed"] else ""))
    lines.append(f"Searches: {r['searches']} → {r['search_games']} games" + (f" ({r['searches_failed']} failed)" if r["searches_failed"] else ""))
    lines.append(f"Games: {r['found']} found, {r['skipped']} skipped (can never match), details for {r['details']}")
    lines.append("Pacing: " + gate_report())
    if c := r.get("discord_check"):
        lines.append(f"Discord: {c[0]} checked, {c[1]} found, {c[3]} cached, {c[4]} known none, {c[2]} failed, {c[5]} waiting")
    for f in r["feeds"]:
        line = f"#…{str(f['channel_id'])[-4:]}: {f['matches_total']} match(es), {f['with_discord']} with Discord"
        if f["matches"]:
            line += " → " + ", ".join(f"{n} ({c} CCU)" for n, c in f["matches"])
        if f["posted"]:
            line += " | posted: " + ", ".join(f["posted"])
        if f["errors"]:
            line += " | errors: " + "; ".join(f["errors"])
        lines.append(line)
    if r.get("warnings"):
        lines.append("Warnings:\n" + "\n".join(r["warnings"][:8]))
    return "\n".join(lines)[:1900]


async def _feed_loop(bot):
    """A plain loop, not tasks.loop: that starts the next scan right away when a scan ran long, with no pause."""
    await bot.wait_until_ready()
    await load_emojis(bot)  # so the very first post already has the custom emojis
    while True:
        try:
            await run_cycle(bot, background=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(SCAN_GAP_SECONDS)


# ============================================================ 6. /search
# A search is a HUNT that keeps going until `limit` games with a Discord are found (or Roblox truly has no more):
#   1. saved games (SQL on the pool, games already known to have a Discord first) are re-read live in slices
#   2. while that isn't enough, live discovery rounds run on Roblox IN THE BACKGROUND, steered by the search's own
#      keywords / CCU range (keyword + modifier combos, words mined from games of that size, deeper pages)
#   3. candidates are Discord-checked in CCU order, with cooldowns instead of giving up when Roblox rate limits
# Every game shown always has a Discord link on the game or its group. All of them are sent, with retries.

_NUM = r"(\d[\d,_]*(?:\.\d+)?)\s*([kKmM]?)"
_RANGE_RE = re.compile(rf"^\s*{_NUM}\s*(?:-|–|—|to)\s*{_NUM}\s*$")
_MULT = {"": 1, "k": 1_000, "m": 1_000_000}
MAX_NUMBER = 10**15  # larger typed numbers are treated as this
MAX_TERM_LENGTH = 50  # characters per keyword
BLANK_WORDS = {"null", "none"}  # typed into an optional input they mean "leave it blank"
_search_lock: Optional[asyncio.Lock] = None  # one hunt at a time, so /search can't flood Roblox
SORTS = {"ccu": "Most players", "newest": "Recently updated", "visits": "Most visits"}
SEARCH_MODIFIERS = _words("""simulator, tycoon, obby, rng, anime, tower defense, pet, battlegrounds, clicker, idle, brainrot, [new],
    new, update, beta, 2026, 2027, free, roleplay, survival, horror, shooter, fighting, adventure, rpg, defense, factory,
    farm, world, legends, wars, simulator 2, tycoon 2""")


class InputError(Exception):
    pass


def _number(digits: str, suffix: str):
    value = min(float(digits.replace(",", "").replace("_", "")) * _MULT[suffix.lower()], MAX_NUMBER)  # keeps SQLite happy
    return int(value) if value == int(value) else value


def parse_range(text: str, name: str, example: str) -> tuple:
    """'1000-1500' -> (1000, 1500). Also accepts '1,000 - 1,500', '1k-1.5m' and '10 to 20'."""
    m = _RANGE_RE.match(text or "")
    if not m:
        raise InputError(f"**{name}** must look like a range, for example `{example}`.")
    low, high = _number(m[1], m[2]), _number(m[3], m[4])
    if low > high:
        raise InputError(f"**{name}**: the first number can't be bigger than the second (you wrote `{text.strip()}`).")
    return low, high


def is_blank(text: Optional[str]) -> bool:
    return not text or not text.strip() or text.strip().casefold() in BLANK_WORDS


_TERM_RE = re.compile(r'(-?)"([^"]+)"|(-?)([^\s,"]+)')


def parse_search_terms(text: Optional[str]) -> tuple:
    """'+1 "tower defense" -obby' -> (('+1', 'tower defense'), ('obby',)). Words are separated by spaces or commas,
    "quotes" keep a phrase together, a leading - excludes a word. Capitals never matter."""
    if is_blank(text):
        return (), ()
    include, exclude = [], []
    for m in _TERM_RE.finditer(text.casefold()):
        neg, term = (m.group(1), m.group(2)) if m.group(2) is not None else (m.group(3), m.group(4))
        term = " ".join(term.split())[:MAX_TERM_LENGTH].strip()
        if term and term != "-":
            (exclude if neg else include).append(term)
    include, exclude = tuple(dict.fromkeys(include)), tuple(dict.fromkeys(exclude))
    if len(include) > MAX_KEYWORDS or len(exclude) > MAX_KEYWORDS:
        raise InputError(f"Use at most {MAX_KEYWORDS} keywords and {MAX_KEYWORDS} excluded words (you gave {len(include)} + {len(exclude)}).")
    return include, exclude


def parse_keywords(text: Optional[str]) -> tuple:
    """The included words only (kept for callers that don't know about exclusions)."""
    return parse_search_terms(text)[0]


class _Plan:
    """Search queries handed out one at a time to every search worker, never the same one twice. Queries pushed in
    (names of games that fit) go before the planned ones: games that fit tend to have look-alikes that fit too."""

    def __init__(self, gen):
        self._gen, self.done = gen, False
        self._front: deque = deque(maxlen=10000)
        self.seen: set = set()

    def push(self, query: str) -> bool:
        q = " ".join((query or "").split())
        if q and q not in self.seen:
            self._front.append(q)
            return True
        return False

    def next(self) -> Optional[str]:
        while True:
            if self._front:
                q = self._front.popleft()
            elif self.done:
                return None
            else:
                q = next(self._gen, None)
                if q is None:
                    self.done = True
                    return None
                q = " ".join(q.split())
            if q and q not in self.seen:
                self.seen.add(q)
                return q


def _hunt_plan(keywords: tuple, mined: list, recent: bool = False):
    """Every query a hunt will try, best first. With keywords: each one alone, then together, then each with
    modifiers / words common among games of that size (both orders), then pairs, then random mixes.
    Without: words mined from games of that size, popular title words, generic and 'new game' words taken in turns,
    then mixes. recent=True (looking for freshly updated games) also tries update tags, alone and with popular words."""
    rnd = random.Random()
    if keywords:
        base = list(keywords) + ([" ".join(keywords)] if len(keywords) > 1 else [])
        yield from base
        mods = list(dict.fromkeys(SEARCH_MODIFIERS[:12] + mined[:40] + SEARCH_MODIFIERS[12:] + mined[40:100]))
        for mod in mods:
            for kw in keywords:
                yield f"{kw} {mod}"
                yield f"{mod} {kw}"
        if recent:
            for tag in UPDATE_KEYWORDS:
                for kw in keywords:
                    yield f"{kw} {tag}"
        for a, b in itertools.permutations(keywords, 2):
            yield f"{a} {b}"
        for _ in range(5000):
            yield f"{rnd.choice(keywords)} {rnd.choice(SEARCH_KEYWORDS)}"
        return
    tagged = [f"{w} {t}" for w in TITLE_KEYWORDS[:60] for t in ("update", "upd", "christmas", "new")]
    lanes = [list(mined[:200]), list(TITLE_KEYWORDS), rnd.sample(PRIORITY_KEYWORDS, len(PRIORITY_KEYWORDS)),
             rnd.sample(SEARCH_KEYWORDS, len(SEARCH_KEYWORDS)), rnd.sample(SWEEP_KEYWORDS, len(SWEEP_KEYWORDS)),
             rnd.sample(COMBO_KEYWORDS, len(COMBO_KEYWORDS))]
    if recent:
        lanes[1:1] = [list(UPDATE_KEYWORDS), rnd.sample(tagged, len(tagged))]
    iters = [iter(lane) for lane in lanes]
    while iters:
        for it in list(iters):
            if (w := next(it, None)) is None:
                iters.remove(it)
            else:
                yield w
    pool = list(dict.fromkeys(SEARCH_KEYWORDS + mined))
    for _ in range(20000):
        yield f"{rnd.choice(pool)} {rnd.choice(pool)}"


_FRESH_SORT = re.compile(r"up-and-coming|new|trending|rising|fresh|recent|latest|release|hot|spotlight|discover", re.I)


class _SortFeed:
    """Chart sorts for a hunt, across ALL country / device variants (each country's charts show different small
    games). Sorts that look like 'new / rising' ones come first when the search wants young games."""

    def __init__(self, session_id: str, prefer_fresh: bool):
        self.sid, self.prefer = session_id, prefer_fresh
        self.variants = random.sample(CHART_VARIANTS, len(CHART_VARIANTS))
        self.vi = 0
        self.queue: deque = deque()
        self.rest: deque = deque()
        self.lock = asyncio.Lock()

    async def next(self):
        async with self.lock:
            while not self.queue:
                if self.vi < len(self.variants):
                    v = self.variants[self.vi]
                    self.vi += 1
                    if v in _dead_variants:
                        continue
                    ids = await _sort_ids_for(v, f"sessionId={self.sid}&device={v[0]}&country={v[1]}")
                    fresh = [s for s in ids if _FRESH_SORT.search(s)] if self.prefer else list(ids)
                    self.queue.extend((v, s) for s in fresh)
                    self.rest.extend((v, s) for s in ids if s not in fresh)
                elif self.rest:
                    self.queue.extend(random.sample(list(self.rest), len(self.rest)))
                    self.rest.clear()
                else:
                    return None
            return self.queue.popleft()


class _Hunt:
    """One /search: finds games until `limit` of them have a Discord, or time / new games run out.
    Discovery workers run NON-STOP in the background (charts of every country + keyword searches); this loop reads the
    games they bring, Discord-checks the ones that fit, and hands each batch of hits to `on_found` right away."""

    def __init__(self, limit: int, rules: dict, status=None, on_found=None, max_seconds: float = SEARCH_MAX_SECONDS):
        self.limit, self.rules, self.status, self.on_found = limit, rules, status, on_found
        self.t0 = time.monotonic()
        self.deadline = self.t0 + max_seconds
        self.live: dict = {}  # universe id -> (game, age): always the freshest reading
        self.links: dict = {}  # universe id -> links, games that HAVE a Discord
        self.reported: set = set()  # hits already handed to on_found
        self.settled: set = set()  # games whose Discord check is final (none found, or given up on)
        self.locked: set = set()  # claimed games (claims.py): never shown
        self.seen_ids: set = set()  # every id already considered (read, or skipped on purpose)
        self.tries: dict = {}
        self.budget = _Budget(checks=10**9, deadline=self.deadline)
        self.found: list = []  # ids the workers bring in; read from self.pos on
        self.pos = 0
        self.sid = str(uuid.uuid4())
        self.report = {"sorts": 0, "sorts_failed": 0, "searches": 0, "searches_failed": 0}
        self.plan: Optional[_Plan] = None
        self.sorts: Optional[_SortFeed] = None
        self.workers: list = []
        self.stop = "limit"
        self.snow_used = 0
        self.last_novel = self.t0
        self.stats = {"pool": 0, "new_ids": 0, "prefiltered": 0, "checked": 0, "no_discord": 0, "given_up": 0, "cooldowns": 0}
        self._last_say = 0.0

    def left(self) -> float:
        return self.deadline - time.monotonic()

    async def say(self, force: bool = False):
        now = time.monotonic()
        if not self.status or (not force and now - self._last_say < SEARCH_STATUS_EVERY):
            return
        self._last_say = now
        try:
            await self.status(
                f"⏳ Searching... **{len(self.links)}/{self.limit}** games with a Discord so far · "
                f"{self.stats['new_ids']:,} games seen · {self.stats['checked']:,} Discord-checked · {int(now - self.t0)}s"
            )
        except Exception:
            pass  # a failed progress edit must never stop the hunt

    def candidates(self) -> list:
        return _ranked(self.live.values(), self.rules, self.settled | self.links.keys() | self.locked, self.rules.get("sort", "ccu"))

    async def drop_locked(self):
        """Re-reads the claims (a scout may claim a game while the search runs); hits not shown yet are dropped."""
        self.locked = await db.locked_uids()
        for uid in (self.links.keys() & self.locked) - self.reported:
            del self.links[uid]

    # ---- discovery workers (non-stop, restart-proof)
    def start_workers(self):
        keywords = bool(self.rules.get("keywords"))
        n_explore = 1 if keywords else SEARCH_EXPLORE_WORKERS  # charts show some games a keyword search misses
        n_search = SEARCH_SEARCH_WORKERS + (2 if keywords else 0)
        self.workers = [asyncio.ensure_future(self._explore_loop()) for _ in range(n_explore)]
        self.workers += [asyncio.ensure_future(self._search_loop()) for _ in range(n_search)]
        self.last_novel = time.monotonic()

    async def _explore_loop(self):
        _PATIENCE.set(None)  # discovery just moves on to another query
        while self.left() > 0:
            try:
                if _GATES["explore"].penalty() >= MAX_PAUSE:
                    await asyncio.sleep(3)
                    continue
                if len(self.found) - self.pos > SEARCH_BACKLOG:  # far ahead of the reader: let it catch up
                    await asyncio.sleep(0.5)
                    continue
                task = await self.sorts.next()
                if task is None:
                    return
                (device, country), sort_id = task
                url = f"{EXPLORE_URL}/get-sort-content?sessionId={self.sid}&device={device}&country={country}&sortId={quote(sort_id)}"
                ids, failed = await _read_pages(url, f"sort:{sort_id}", "explore", SEARCH_PAGES)
                if failed:
                    self.report["sorts_failed"] += 1
                else:
                    self.report["sorts"] += 1
                    self.found.extend(ids)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                warn(f"[search] chart worker hiccup: {e!r}")
                await asyncio.sleep(2)

    async def _search_loop(self):
        _PATIENCE.set(None)
        while self.left() > 0:
            try:
                if _GATES["search"].penalty() >= MAX_PAUSE:
                    await asyncio.sleep(3)
                    continue
                if len(self.found) - self.pos > SEARCH_BACKLOG:
                    await asyncio.sleep(0.5)
                    continue
                kw = self.plan.next()
                if kw is None:  # plan used up: wait, snowballed queries may still come
                    await asyncio.sleep(3)
                    continue
                url = f"{SEARCH_URL}?searchQuery={quote(kw)}&sessionId={self.sid}&pageType=all"
                ids, failed = await _read_pages(url, f"search:{kw}", "search", SEARCH_PAGES)
                if failed:
                    self.report["searches_failed"] += 1
                else:
                    self.report["searches"] += 1
                    self.found.extend(ids)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                warn(f"[search] search worker hiccup: {e!r}")
                await asyncio.sleep(2)

    # ---- reading games
    def snowball(self, name: str):
        """A game that fits: search for its name and its words, to find look-alikes that fit too."""
        if self.plan is None or self.snow_used >= SEARCH_SNOWBALL:
            return
        clean = " ".join(re.sub(r"[^\w+\[\]']+", " ", (name or "").casefold()).split()[:5])
        if len(clean) < 3:
            return
        added = self.plan.push(clean)
        for w in _WORD_RE.findall(clean):
            if len(w) > 3 and w not in _STOP_WORDS:
                added |= self.plan.push(w)
        self.snow_used += 1 if added else 0

    async def refresh(self, ids: list):
        ids = [i for i in dict.fromkeys(ids) if i not in self.live]
        if not ids:
            return
        games = await fetch_game_details(ids, budget=len(ids) // DETAILS_CHUNK + 10)
        for g, age in await ingest(games):
            self.live[g["id"]] = (g, age)
            if matches(g, self.rules, age):
                self.snowball(g.get("name"))

    async def absorb(self) -> int:
        """Reads the games the workers brought since last time. -> how many ids were new."""
        ids = self.found[self.pos : self.pos + SEARCH_ABSORB]
        self.pos += len(ids)
        if not ids:
            return 0
        lo, hi = self.rules["ccu"]
        now, novel, new = time.monotonic(), 0, []
        for raw in ids:
            try:
                uid = int(raw)
            except (TypeError, ValueError):
                continue
            if uid in self.seen_ids:
                continue
            self.seen_ids.add(uid)
            novel += 1
            shown = _SEEN_CCU.get(uid)  # the chart / search result already told us the players: don't read hopeless games
            if shown and now - shown[1] < SEEN_CCU_TTL and not (lo * 0.4 <= shown[0] <= hi * 2.5 + 5):
                self.stats["prefiltered"] += 1
            else:
                new.append(uid)
        if novel:
            self.last_novel = time.monotonic()
            self.stats["new_ids"] += novel
        await self.refresh(new)
        return novel

    # ---- Discord checks
    async def cooldown(self):
        """Roblox is rate limiting: wait for the pause to end instead of giving up on the rest of the games."""
        wait = max(5.0, min(30.0, max(g.penalty() for g in _GATES.values()) + 2))
        wait = min(wait, max(0.0, self.left()))
        self.stats["cooldowns"] += 1
        if self.status:
            try:
                await self.status(f"⏳ Roblox asked me to slow down, continuing in {int(wait)}s... ({len(self.links)}/{self.limit} so far)")
            except Exception:
                pass
        await asyncio.sleep(wait)

    async def check(self, cands: list):
        """Discord-checks the next batch of candidates, then hands the hits over (highest CCU first)."""
        b, need = self.budget, self.limit - len(self.links)
        batch = cands[: min(SEARCH_BATCH_MAX, max(SEARCH_CHECK_WORKERS, need * 4))]
        await _precheck(batch, self.links, b, SEARCH_CHECK_WORKERS)
        limited = b.strikes >= STRIKE_LIMIT  # then the rest of the batch was skipped, not failed
        for g in batch:
            uid = g["id"]
            if uid in self.links:
                continue
            if uid in b.unchecked:
                b.unchecked.discard(uid)
                if not limited:
                    self.tries[uid] = self.tries.get(uid, 0) + 1
                    if self.tries[uid] >= SEARCH_RETRIES:
                        self.settled.add(uid)
                        self.stats["given_up"] += 1
            else:
                self.settled.add(uid)
                self.stats["no_discord"] += 1
        self.stats["checked"] += len(batch)
        await self.drop_locked()
        if self.on_found:
            hits = [g for g in batch if g["id"] in self.links and g["id"] not in self.reported]
            hits = hits[: max(0, self.limit - len(self.reported))]
            self.reported.update(g["id"] for g in hits)
            if hits:
                try:
                    await self.on_found(hits, self.links)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    traceback.print_exc()
        if limited:
            await self.cooldown()
            b.strikes = 0

    # ---- the hunt
    async def run(self):
        try:
            await self._run()
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
            self.stop = "error"
        finally:
            for w in self.workers:
                w.cancel()
            await asyncio.gather(*self.workers, return_exceptions=True)
            await db.flush()

    async def _run(self):
        r = self.rules
        keywords = r.get("keywords", ())
        updated = r.get("updated")
        recent = updated is not None and updated[1] <= 30
        try:
            mined = mine_words(await db.pool_names(r["ccu"], updated=updated))
        except Exception as e:
            warn(f"[search] couldn't read the pool's words: {e!r}")
            mined = []
        self.plan = _Plan(_hunt_plan(keywords, [w for w in mined if w not in keywords], recent))
        self.sorts = _SortFeed(self.sid, prefer_fresh=recent)
        pool = await db.search_pool(
            r["ccu"], r["visits"], updated, keywords, SEARCH_POOL, r.get("all_keywords", False), r.get("exclude", ())
        )
        self.stats["pool"], pos = len(pool), 0
        while True:
            if len(self.links) >= self.limit:
                self.stop = "limit"
                return
            if self.left() <= 0:
                self.stop = "time"
                return
            got = await self.absorb() if self.workers else 0
            await self.drop_locked()
            cands = self.candidates()
            if len(cands) < (self.limit - len(self.links)) * SEARCH_AHEAD:  # not enough to be sure: widen the net
                if not self.workers:
                    self.start_workers()  # from now on Roblox is searched in the background, non-stop
                if pos < len(pool):
                    part, pos = pool[pos : pos + POOL_SLICE], pos + POOL_SLICE
                    self.seen_ids.update(part)
                    await self.refresh(part)
                    await self.say()
                    continue
            if not cands:
                if self.workers and not got and self.pos >= len(self.found) and time.monotonic() - self.last_novel > SEARCH_STALL_SECONDS:
                    self.stop = "exhausted"  # Roblox hasn't shown one NEW game for a long time, and nothing is left to check
                    return
                await self.say()
                await asyncio.sleep(1.0)
                continue
            await self.check(cands)
            await self.say()


async def find_games(limit: int, rules: dict, status=None, on_found=None, max_seconds: float = SEARCH_MAX_SECONDS) -> tuple:
    """-> (games to show, {universe id: links}, info). Hunts until `limit` games with a Discord are found.
    on_found(games, links) is awaited with each batch of hits as they come in (to post them right away)."""
    hunt = _Hunt(limit, rules, status, on_found, max_seconds)

    async def waiting(seconds: float):
        if status:
            await status(f"⏳ Roblox asked me to slow down, retrying... ({len(hunt.links)}/{limit} so far)")

    token = _PATIENCE.set(Patience(max_seconds, waiting))  # the hunt reports progress itself
    try:
        await hunt.run()
    finally:
        _PATIENCE.reset(token)
    if on_found is None:  # sorted search: nothing is posted yet, so check the claims one last time
        await hunt.drop_locked()
    ranked = _ranked(hunt.live.values(), rules, (), rules.get("sort", "ccu"))
    picked = [g for g in ranked if g["id"] in hunt.links][:limit]
    info = {**hunt.stats, **hunt.report, "scanned": len(hunt.live), "stop": hunt.stop,
            "seconds": int(time.monotonic() - hunt.t0), "hits": len(hunt.links)}
    print(f"[search] limit={limit} -> {info}")
    return picked, hunt.links, info


def _fmt_range(rng: tuple) -> str:
    return f"{rng[0]:,}–{rng[1]:,}"


def _fmt_secs(n: int) -> str:
    return f"{n // 60}m {n % 60:02d}s" if n >= 60 else f"{n}s"


def _summary(shown: int, rules: dict) -> str:
    parts = [f"CCU {_fmt_range(rules['ccu'])}", f"visits {_fmt_range(rules['visits'])}"]
    if "updated" in rules:
        parts.append(f"updated {_fmt_range(rules['updated'])} days ago")
    if rules.get("keywords"):
        parts.append(("all of: " if rules.get("all_keywords") and len(rules["keywords"]) > 1 else "keywords: ")
                     + ", ".join(f"`{k}`" for k in rules["keywords"]))
    if rules.get("exclude"):
        parts.append("without: " + ", ".join(f"`{k}`" for k in rules["exclude"]))
    if rules.get("sort", "ccu") != "ccu":
        parts.append(f"sorted: {SORTS[rules['sort']].lower()}")
    return f"🔎 **{shown} game{'s' if shown != 1 else ''}** with Discord · " + " · ".join(parts)


def _shortfall(shown: int, limit: int, info: dict) -> str:
    if info["stop"] == "time":
        why = "I ran out of search time"
    elif info["stop"] == "error":
        why = "the search hit an error"
    else:
        why = "Roblox stopped showing me new games that fit"
    return (
        f"\n⚠️ Only **{shown}** of the {limit} you asked for turned up ({why}). "
        f"I saw {info['new_ids']:,} different games and Discord-checked {info['checked']:,} of those that fit, in {_fmt_secs(info['seconds'])}. "
        "A narrower range hides in few places: widen the CCU / visits / last-updated range or drop keywords, then run it again."
    )


async def _send_card(interaction, data: dict, ephemeral: bool, state: dict) -> bool:
    """Sends one card. Retries (without screenshots when Discord rejects the media). If the interaction token ran
    out (15 minutes) the rest goes to the channel instead, unless the results are private: then state['dead']."""
    tries, bare = 0, False
    while tries < 3:
        view = GameView({**data, "thumbs": [], "icon": None} if bare else data, prompt=PROMPT)
        try:
            if state["channel"]:
                await interaction.channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.followup.send(view=view, ephemeral=ephemeral)
            return True
        except discord.HTTPException as e:
            if e.status == 401 or e.code in (50027, 10015, 10062):  # the interaction token is gone
                if not ephemeral and not state["channel"] and getattr(interaction, "channel", None) is not None:
                    state["channel"] = True
                    continue
                state["dead"] = True
                return False
            tries += 1
            if e.status == 400:
                bare = True
            else:
                await asyncio.sleep(1.5)
            print(f"[search] card {data['universe_id']} attempt {tries} failed: HTTP {e.status} {str(e.text)[:120]}")
    return False


@app_commands.command(name="search", description="Find Roblox games (with a Discord) by CCU, visits and last update")
@app_commands.describe(
    limit=f"How many games (max {MAX_LIMIT}). I keep searching until I have them all",
    ccu="Players right now, as a range. Example: 1000-1500",
    visits="Total visits, as a range. Example: 0-1500000",
    last_updated="Days since the last update, as a range. Example: 0-7",
    keywords='(Optional) Name words. "quoted phrase" ok, -word excludes. Example: +1 ragdoll -obby',
    sort="Order of the results (default: posted as I find them, best first per batch)",
    ephemeral="Only you can see the results (default: no, everyone sees them). Set to True to keep them private",
)
@app_commands.choices(sort=[app_commands.Choice(name=v, value=k) for k, v in SORTS.items()])
@app_commands.checks.cooldown(1, SEARCH_COOLDOWN)
@scouts_only()
async def search_command(
    interaction: discord.Interaction,
    limit: app_commands.Range[int, 1, MAX_LIMIT],
    ccu: str,
    visits: str,
    last_updated: str,
    keywords: Optional[str] = None,
    sort: Optional[app_commands.Choice[str]] = None,
    ephemeral: bool = False,
):
    try:  # validate before doing any work, so a typo is answered instantly
        rules = {"ccu": parse_range(ccu, "CCU", "1000-1500"), "visits": parse_range(visits, "Visits", "0-1500000"),
                 "updated": parse_range(last_updated, "Last updated", "0-7")}
        include, exclude = parse_search_terms(keywords)
        if include:
            rules["keywords"] = include
        if exclude:
            rules["exclude"] = exclude
        if sort is not None and sort.value in SORTS:
            rules["sort"] = sort.value
    except InputError as e:
        return await interaction.response.send_message(str(e), ephemeral=True)

    await interaction.response.defer(ephemeral=ephemeral)

    async def status(text: str):
        await interaction.edit_original_response(content=text)

    # Default order: every batch of hits is posted the moment it is found (so cards start arriving within seconds and
    # a long hunt never ends with a pile of unsent cards). An explicit sort posts everything at the end instead.
    stream = rules.get("sort", "ccu") == "ccu"
    state, sent = {"channel": False, "dead": False}, {"ok": 0, "failed": 0}

    async def post(games: list, links: dict):
        datas = {}
        for attempt in range(2):
            try:
                datas = await build_game_data_batch(games, links={g["id"]: links[g["id"]] for g in games})
                break
            except Exception as e:
                print(f"[search] building cards failed (try {attempt + 1}): {e!r}")
                await asyncio.sleep(1)
        for g in games:
            data = datas.get(g["id"])
            if state["dead"] or data is None:
                sent["failed"] += 1
            elif await _send_card(interaction, data, ephemeral, state):
                sent["ok"] += 1
            else:
                sent["failed"] += 1
            await asyncio.sleep(SEND_DELAY)

    global _search_lock
    _search_lock = _search_lock or asyncio.Lock()
    if _search_lock.locked():
        await status("⏳ Another search is running, yours is next...")
    async with _search_lock:
        token = _HUNT.set(True)  # this search's Roblox requests go ahead of the background feed's
        try:
            # the reply can only be edited for 15 minutes, counting any wait behind another search
            waited = (discord.utils.utcnow() - interaction.created_at).total_seconds()
            games, links_by_id, info = await find_games(
                limit, rules, status, post if stream else None, max(60.0, min(SEARCH_MAX_SECONDS, 13 * 60 - waited))
            )
            if not stream and games:
                await post(games, links_by_id)
        finally:
            _HUNT.reset(token)

    shown = sent["ok"]
    if not games:
        return await status(
            f"No games with a Discord found.\n{_summary(0, rules)}\n"
            f"I saw {info['new_ids']:,} different games in {_fmt_secs(info['seconds'])} and {info['scanned']:,} were read in detail. "
            "Widen the CCU / visits / last-updated range or drop keywords, then try again."
        )
    note = _shortfall(len(games), limit, info) if len(games) < limit else ""
    footer = (f"\n-# {info['new_ids']:,} games seen · {info['checked']:,} Discord-checked · "
              f"{info['searches']} searches · {info['sorts']} chart reads · {_fmt_secs(info['seconds'])}")
    problems = ""
    if sent["failed"]:
        problems = f"\n⚠️ {sent['failed']} card(s) couldn't be sent" + (" (the private reply expired: run it again with ephemeral False)." if state["dead"] else ".")
    try:
        await status(_summary(shown, rules) + note + problems + footer)
    except discord.HTTPException as e:
        print(f"[search] couldn't edit the summary: HTTP {e.status}")


# ============================================================ 7. /watch (and its alarms)
# Every WATCH_INTERVAL the CCU of all watched games is saved (one request per 50 games) and alarms are checked.

SPARK = "▁▂▃▄▅▆▇█"


def sparkline(values: list, width: int = 16) -> str:
    """A tiny text graph; long series are averaged down to `width` bars."""
    if not values:
        return ""
    n = len(values)
    if n > width:
        values = [sum(values[i * n // width : (i + 1) * n // width]) / ((i + 1) * n // width - i * n // width) for i in range(width)]
    lo, hi = min(values), max(values)
    return "".join(SPARK[int((v - lo) / (hi - lo) * 7)] if hi > lo else SPARK[3] for v in values)


def _chunks(lines: list, limit: int = 1900) -> list:
    out, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > limit:
            out.append(cur)
            cur = ""
        cur += ("\n" if cur else "") + line
    return out + ([cur] if cur else [])


async def sample_watched(bot, slot: int):
    """Saves the CCU of every watched game at `slot` (the exact :00 :15 :30 :45 mark, even if the fetch takes a while),
    then fires any alarm whose condition is met. Saved batch by batch, games people watch first, so graphs and alarms
    don't wait for the whole list."""
    rows = await db.watches()
    if not rows:
        return
    started = time.monotonic()
    token = _HUNT.set(True)  # this task only: the sampler's requests go ahead of the background feed scan's
    # keep retrying until shortly before the next mark
    patience = _PATIENCE.set(Patience(slot + WATCH_INTERVAL - 60 - time.time()))
    try:
        # people's games first; the auto-tracked rest shuffled, so a slow round never leaves out the same ones every time
        rows.sort(key=lambda w: (w["added_by"] == 0, random.random()))
        # games the feed or /search read moments ago don't need asking again
        fresh = await db.recent_ccu(int(time.time()) - SAMPLE_REUSE_SECONDS)
        games: list = []
        saved: set = set()

        async def save(ccu: dict):
            if ccu:
                await db.add_samples([(uid, slot, c) for uid, c in ccu.items()])
                saved.update(ccu)
                await _fire_alarms(bot, ccu)

        async def read(ids: list):
            # stop in time for the next mark (the batches already saved are kept)
            for i in range(0, len(ids), SAMPLE_BATCH):
                if time.time() > slot + WATCH_INTERVAL - 60:
                    return
                part = ids[i : i + SAMPLE_BATCH]
                got = await fetch_game_details(part, budget=len(part) // DETAILS_CHUNK + 5)
                games.extend(got)
                await save({g["id"]: g.get("playing", 0) for g in got})

        await save({w["uid"]: fresh[w["uid"]] for w in rows if w["uid"] in fresh})
        await read([w["uid"] for w in rows if w["uid"] not in fresh])
        await read([w["uid"] for w in rows if w["uid"] not in saved])  # one retry for batches Roblox refused
        print(f"[ccu] saved {len(saved):,} of {len(rows):,} tracked games in {time.monotonic() - started:.0f}s")
    finally:  # the feed pass started below runs at normal priority
        _HUNT.reset(token)
        _PATIENCE.reset(patience)
    _start_tracked_feed(bot, games)


_tracked_feed_task: Optional[asyncio.Task] = None


def _start_tracked_feed(bot, games: list):
    """Every game the 15-minute sampler just read also goes through the feed filters (saved to the pool, matched,
    Discord-checked, posted). Games that climbed into a feed's range are found even if no chart or search shows them.
    Runs in the background (the sampler must not wait for it) and never overlaps a previous run."""
    global _tracked_feed_task
    if not games or (_tracked_feed_task is not None and not _tracked_feed_task.done()):
        return

    async def work():
        global _match_lock
        aged = await ingest(games)  # also refreshes visits / age in the pool, which /games filters on
        _match_lock = _match_lock or asyncio.Lock()
        async with _match_lock:  # never at the same time as another matching pass (a scan's discovery may run meanwhile)
            report: dict = {"feeds": []}
            with patient(FEED_PATIENCE):
                await _match_and_post(bot, aged, True, report)
            await db.flush()
            print(f"[feed] tracked-games pass: {len(games)} games read, {len(_queue)} waiting to be sent")

    def done(t):
        if not t.cancelled() and t.exception():
            traceback.print_exception(type(t.exception()), t.exception(), t.exception().__traceback__)

    _tracked_feed_task = asyncio.get_running_loop().create_task(work(), name="tracked-feed")
    _tracked_feed_task.add_done_callback(done)


async def _fire_alarms(bot, ccu: dict):
    due = []
    for a in await db.alarms():
        cur = ccu.get(a["uid"])
        if cur is not None and (cur >= a["threshold"] if a["above"] else cur <= a["threshold"]):
            due.append((a, cur))
    if not due:
        return
    await db.delete_alarms([a["id"] for a, _ in due])  # first, so a failing send can never repeat forever
    for a, cur in due:
        text = (
            f"⏰ <@{a['user_id']}> **{discord.utils.escape_markdown(a['name'])}** is at **{cur:,} CCU**, "
            f"{'above' if a['above'] else 'below'} your {a['threshold']:,} alarm.\nhttps://www.roblox.com/games/{a['place_id']}"
        )
        pings = discord.AllowedMentions(users=[discord.Object(a["user_id"])])
        try:
            channel = bot.get_channel(a["channel_id"]) or await bot.fetch_channel(a["channel_id"])
            await channel.send(text, allowed_mentions=pings)
        except Exception:  # channel gone or not writable: try a DM
            try:
                await (await bot.fetch_user(a["user_id"])).send(text)
            except Exception as e:
                print(f"[alarm] couldn't notify {a['user_id']}: {e!r}")


async def _watch_loop(bot):
    await bot.wait_until_ready()
    while True:
        await asyncio.sleep(WATCH_INTERVAL - time.time() % WATCH_INTERVAL)  # on the clock: :00 :15 :30 :45
        slot = round(time.time() / WATCH_INTERVAL) * WATCH_INTERVAL  # the mark we just woke up for
        try:
            await sample_watched(bot, slot)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()


async def _start_watching(game: dict, user_id: int) -> str:
    """'added' | 'exists' | 'full'. Watching is per person; the game's CCU is saved once for everyone."""
    if await db.is_watching(game["id"], user_id):
        return "exists"
    if await db.user_watch_count(user_id) >= MAX_WATCHES:
        return "full"
    if await db.watch(game["id"]) is None:  # nobody tracks it yet: save its first sample right away
        await db.add_watch(game["id"], game.get("name") or "Unknown", game["rootPlaceId"], user_id)
        await db.add_samples([(game["id"], db.slot_of(time.time()), game.get("playing", 0))])
    await db.add_watcher(game["id"], user_id)
    return "added"


@app_commands.command(name="watch", description="Track a game's CCU (saved every 15 minutes), optionally with a CCU alarm")
@app_commands.describe(
    link="The Roblox game link", ccu="(Optional) Ping me when the CCU reaches this number",
    direction="Alarm when CCU goes above (default) or below the number",
)
@app_commands.choices(direction=[app_commands.Choice(name="above", value="above"), app_commands.Choice(name="below", value="below")])
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def watch_command(
    interaction: discord.Interaction,
    link: str,
    ccu: Optional[app_commands.Range[int, 0, 10_000_000]] = None,
    direction: Optional[app_commands.Choice[str]] = None,
):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    try:
        game = (await fetch_game_data(link))["game"]
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    now_ccu, name = game.get("playing", 0), discord.utils.escape_markdown(game.get("name") or "Unknown")
    above = direction is None or direction.value == "above"
    if ccu is not None:
        if (now_ccu >= ccu) if above else (now_ccu <= ccu):
            return await interaction.followup.send(
                f"**{name}** is already {'above' if above else 'below'} {ccu:,} (it has {now_ccu:,} CCU right now).", ephemeral=True
            )
        others = [a for a in await db.alarms(user_id) if a["uid"] != game["id"]]  # a new alarm replaces your old one on this game
        if len(others) >= MAX_ALARMS_PER_USER:
            return await interaction.followup.send(
                f"You already have {MAX_ALARMS_PER_USER} alarms on other games. Remove one with `/unwatch alarm_only:True`.", ephemeral=True
            )
    result = await _start_watching(game, user_id)
    if result == "full":
        return await interaction.followup.send(f"You're already watching {MAX_WATCHES} games. Remove one with `/unwatch` first.", ephemeral=True)
    lines = [
        f"👀 Now watching **{name}** ({now_ccu:,} CCU right now). Its CCU is saved every {WATCH_INTERVAL // 60} minutes "
        f"for {db.SAMPLE_KEEP // 86400} days. See your games with `/watchlist`."
        if result == "added" else f"Already watching **{name}** ({now_ccu:,} CCU right now). See it with `/watchlist`."
    ]
    if ccu is not None:
        await db.delete_user_alarms(game["id"], user_id)
        await db.add_alarm(game["id"], user_id, interaction.channel_id, above, ccu)
        lines.append(
            f"⏰ I'll ping you in this channel when it goes {'above' if above else 'below'} **{ccu:,}** CCU "
            f"(checked every {WATCH_INTERVAL // 60} minutes, the alarm fires once)."
        )
    await interaction.followup.send("\n".join(lines), ephemeral=True)


@app_commands.command(name="unwatch", description="Stop watching a game (or just remove its alarm)")
@app_commands.describe(game="Pick from your watched games", alarm_only="Keep watching, only remove the CCU alarm")
@scouts_only()
async def unwatch_command(interaction: discord.Interaction, game: str, alarm_only: bool = False):
    user_id = interaction.user.id
    if not (game.isdecimal() and len(game) <= 18):  # 18 digits always fit SQLite's integer range
        return await interaction.response.send_message("Pick a game from the list.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if alarm_only:
        done = await db.delete_user_alarms(game, user_id)
        text = "🗑️ Alarm removed, you're still watching the game." if done else "You have no alarm on that game."
    elif await db.unwatch(game, user_id):
        text = "🗑️ Stopped watching it (and removed your alarm on it)."
    else:
        text = "You're not watching that game."
    await interaction.followup.send(text, ephemeral=True)


@app_commands.command(name="watchlist", description="Show the games you watch: CCU now, peak and a 24h graph")
@app_commands.describe(game="(Optional) Show one game in detail")
@scouts_only()
async def watchlist_command(interaction: discord.Interaction, game: Optional[str] = None):
    await interaction.response.defer(ephemeral=True)
    now, user_id = int(time.time()), interaction.user.id
    rows = await db.user_watches(user_id)
    if game is not None:
        rows = [w for w in rows if str(w["uid"]) == game]
    if not rows:
        return await interaction.followup.send("You're not watching any games yet. Start with `/watch`. (`/ccu-graph` works for any game link.)", ephemeral=True)
    alarm_of = {a["uid"]: a for a in await db.alarms(user_id)}
    samples = await db.samples_since(now - 8 * 86400, [w["uid"] for w in rows])
    lines = []
    for w in rows:
        history = samples.get(w["uid"], [])
        week = [s for s in history if s[0] >= now - 7 * 86400]
        day = [c for t, c in week if t >= now - 86400]
        g1, g7 = growth_from_samples(history, now)
        growth = f"1d {fmt_growth(g1)} · 7d {fmt_growth(g7)}"
        title = f"**{discord.utils.escape_markdown(w['name'])}**"
        a = alarm_of.get(w["uid"])
        alarm = f"⏰ {'above' if a['above'] else 'below'} {a['threshold']:,}" if a else None
        if not week:
            lines.append(f"{title} · waiting for the first sample" + (f" · {alarm}" if alarm else ""))
        elif game is None:
            lines.append(
                f"{title} · **{week[-1][1]:,}** now · {growth} · 24h peak {max(day or [week[-1][1]]):,} · `{sparkline(day)}`"
                + (f" · {alarm}" if alarm else "")
            )
        else:
            vals, day = [c for _, c in week], day or [week[-1][1]]
            lines += [
                title, f"**Now:** {week[-1][1]:,} CCU (<t:{week[-1][0]}:R>)", f"**Growth:** {growth}",
                f"**24h:** peak {max(day):,} · low {min(day):,} · avg {sum(day) // len(day):,}\n`{sparkline(day, 24)}`",
                f"**{len(vals)} samples ({(week[-1][0] - week[0][0]) / 86400:.1f} days):** peak {max(vals):,} · low {min(vals):,}\n`{sparkline(vals, 24)}`",
            ] + ([f"**Alarm:** {alarm}"] if alarm else [])
    for chunk in _chunks(lines):
        await interaction.followup.send(chunk, ephemeral=True)


# ---- /remind: "ping me in X hours Y minutes with this message"


async def _fire_reminders(bot):
    for r in await db.pop_due_reminders(int(time.time())):
        text = f"⏰ <@{r['user_id']}> **Reminder:** {r['message']}\n-# set <t:{r['at']}:R>"
        pings = discord.AllowedMentions(users=[discord.Object(r["user_id"])])  # only the owner is pinged, never @everyone
        try:
            channel = bot.get_channel(r["channel_id"]) or await bot.fetch_channel(r["channel_id"])
            await channel.send(text, allowed_mentions=pings)
        except Exception:  # channel gone or not writable: try a DM
            try:
                await (await bot.fetch_user(r["user_id"])).send(text)
            except Exception as e:
                print(f"[remind] couldn't notify {r['user_id']}: {e!r}")


async def _remind_loop(bot):
    await bot.wait_until_ready()
    while True:  # reminders live in the database, so ones that came due while the bot was offline fire on startup
        try:
            await _fire_reminders(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(REMIND_POLL)


@app_commands.command(name="remind", description="Get pinged after X hours and Y minutes with your message")
@app_commands.describe(hours="Hours from now", minutes="Minutes from now", message="What to remind you about")
@scouts_only()
async def remind_command(
    interaction: discord.Interaction,
    hours: app_commands.Range[int, 0, MAX_REMIND_HOURS],
    minutes: app_commands.Range[int, 0, 59],
    message: app_commands.Range[str, 1, 500],
):
    seconds = hours * 3600 + minutes * 60
    if seconds <= 0 or seconds > MAX_REMIND_HOURS * 3600:
        return await interaction.response.send_message(f"Pick a time between 1 minute and {MAX_REMIND_HOURS // 24} days.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if len(await db.reminders(interaction.user.id)) >= MAX_REMINDERS_PER_USER:
        return await interaction.followup.send(f"You already have {MAX_REMINDERS_PER_USER} reminders. Cancel one with `/reminders`.", ephemeral=True)
    due = int(time.time()) + seconds
    rid = await db.add_reminder(interaction.user.id, interaction.channel_id, due, message)
    await interaction.followup.send(f"⏰ Reminder **#{rid}** set. I'll ping you here <t:{due}:R> (<t:{due}:f>).", ephemeral=True)


@app_commands.command(name="reminders", description="List your reminders, or cancel one")
@app_commands.describe(cancel="The reminder number to cancel")
@scouts_only()
async def reminders_command(interaction: discord.Interaction, cancel: Optional[int] = None):
    await interaction.response.defer(ephemeral=True)
    user = interaction.user
    if cancel is not None:
        done = await db.delete_reminder(cancel, None if is_admin(user.id) else user.id)
        return await interaction.followup.send(f"🗑️ Reminder #{cancel} cancelled." if done else f"You have no reminder #{cancel}.", ephemeral=True)
    rows = await db.reminders(user.id)
    if not rows:
        return await interaction.followup.send("You have no reminders. Set one with `/remind`.", ephemeral=True)
    lines = [f"**#{r['id']}** · <t:{r['due']}:R> · {discord.utils.escape_markdown(r['message'][:80])}" for r in rows]
    await interaction.followup.send("\n".join(lines) + "\nCancel one with `/reminders cancel:<number>`.", ephemeral=True)


@watchlist_command.autocomplete("game")
@unwatch_command.autocomplete("game")
async def _my_watched_games(interaction: discord.Interaction, current: str):
    if not is_scout(interaction.user):
        return []
    return [app_commands.Choice(name=w["name"][:100], value=str(w["uid"])) for w in await db.find_user_watches(interaction.user.id, current)]


# ---- /remind-on-discord: "ping me when this game links a Discord". Checked by the feed loop.

MAX_DISCORD_WAITS_PER_USER = 15
DISCORD_RECHECK_SECONDS = 10 * 60  # each waited-on game is re-read (fresh, not from the 24h cache) this often
_discord_checked: dict = {}  # universe id -> monotonic time of the last live check


def _forget_social(game: dict):
    """Drop the cached social links / group page of a game so the next read sees a newly added Discord."""
    _SOCIAL_CACHE.drop(("game", game.get("id")))
    creator = game.get("creator") or {}
    if creator.get("type") == "Group" and creator.get("id"):
        _SOCIAL_CACHE.drop(("group", creator["id"]))
        _GROUP_CACHE.drop(creator["id"])


async def _notify_discord(bot, game: dict, links: dict):
    uid = game["id"]
    rows = await db.pop_discord_waiting(uid)  # removed first, so a failing send can never repeat
    if not rows:
        return
    db.remember_discord(uid, links)
    try:
        data = (await build_game_data_batch([game], links={uid: links}))[uid]
    except Exception as e:  # still tell them, just without the card
        warn(f"[discord-remind] couldn't build the card for {uid}: {e!r}")
        data = None
    name = discord.utils.escape_markdown(game.get("name") or "Unknown")
    for r in rows:
        text = f"💬 <@{r['user_id']}> **{name}** just linked a Discord!\n{_game_url(game)}"
        pings = discord.AllowedMentions(users=[discord.Object(r["user_id"])])
        try:
            channel = bot.get_channel(r["channel_id"]) or await bot.fetch_channel(r["channel_id"])
            await channel.send(text, allowed_mentions=pings)
            if data:
                await channel.send(view=GameView(data), allowed_mentions=discord.AllowedMentions.none())
        except Exception:  # channel gone or not writable: try a DM
            try:
                user = await bot.fetch_user(r["user_id"])
                await user.send(text)
                if data:
                    await user.send(view=GameView(data))
            except Exception as e:
                print(f"[discord-remind] couldn't notify {r['user_id']}: {e!r}")


async def check_discord_reminders(bot, known: Optional[dict] = None):
    """Called by every feed scan. `known` = games this scan already found a Discord for (free). Every other
    waited-on game is looked up live at most every DISCORD_RECHECK_SECONDS."""
    waiting = await db.discord_waiting_uids()
    for uid in [u for u in _discord_checked if u not in waiting]:
        del _discord_checked[uid]
    known = {u: lk for u, lk in (known or {}).items() if u in waiting}
    now = time.monotonic()
    due = [u for u in waiting if u in known or now - _discord_checked.get(u, -1e9) >= DISCORD_RECHECK_SECONDS]
    if not due:
        return
    by_id = {g["id"]: g for g in await fetch_game_details(due)}
    found = {u: lk for u, lk in known.items() if u in by_id}
    sem = asyncio.Semaphore(4)

    async def look(game):
        async with sem:
            _forget_social(game)
            links = game_links(await collect_links(game, quick=True, owner_links=False))
            _discord_checked[game["id"]] = time.monotonic()
            if links:
                found[game["id"]] = links

    results = await asyncio.gather(*(look(by_id[u]) for u in due if u in by_id and u not in found), return_exceptions=True)
    for r in results:
        if isinstance(r, Exception):
            warn(f"[discord-remind] check failed: {r!r}")
    for uid, links in found.items():
        await _notify_discord(bot, by_id[uid], links)


@app_commands.command(name="remind-on-discord", description="Ping me when this game links a Discord (it has none yet)")
@app_commands.describe(link="The Roblox game link")
@app_commands.checks.cooldown(1, 5.0)
@scouts_only()
async def remind_on_discord_command(interaction: discord.Interaction, link: str):
    await interaction.response.defer(ephemeral=True)
    try:
        data = await fetch_game_data(link, with_links=True)
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    game = data["game"]
    name = discord.utils.escape_markdown(game.get("name") or "Unknown")
    if found := game_links(data["links"]):
        tags = ", ".join(sorted({t for _, t in found["discord"]}))
        return await interaction.followup.send(
            f"**{name}** already has a Discord linked ({tags}), so there's nothing to wait for.\n{found['discord'][0][0]}", ephemeral=True
        )
    result = await db.add_discord_wait(
        game["id"], interaction.user.id, interaction.channel_id, game.get("name") or "Unknown", game["rootPlaceId"], MAX_DISCORD_WAITS_PER_USER
    )
    await interaction.followup.send({
        "added": f"💬 I'll ping you in this channel when **{name}** links a Discord (on the game or its group). "
                 f"I check every {DISCORD_RECHECK_SECONDS // 60} minutes alongside the feed, for up to {db.DISCORD_REMIND_KEEP // 86400} days.",
        "exists": f"You're already waiting for **{name}**. See your list with `/discord-reminders`.",
        "full": f"You already have {MAX_DISCORD_WAITS_PER_USER} Discord reminders. Cancel one with `/discord-reminders`.",
    }[result], ephemeral=True)


@app_commands.command(name="discord-reminders", description="List your Discord reminders, or cancel one")
@app_commands.describe(cancel="The reminder number to cancel")
@scouts_only()
async def discord_reminders_command(interaction: discord.Interaction, cancel: Optional[int] = None):
    await interaction.response.defer(ephemeral=True)
    user = interaction.user
    if cancel is not None:
        done = await db.delete_discord_wait(cancel, None if is_admin(user.id) else user.id)
        return await interaction.followup.send(
            f"🗑️ Discord reminder #{cancel} cancelled." if done else f"You have no Discord reminder #{cancel}.", ephemeral=True
        )
    rows = await db.discord_waiting(user.id)
    if not rows:
        return await interaction.followup.send("You have no Discord reminders. Set one with `/remind-on-discord`.", ephemeral=True)
    lines = [f"**#{r['id']}** · {discord.utils.escape_markdown(r['name'])} · waiting since <t:{r['at']}:R>" for r in rows]
    await interaction.followup.send("\n".join(lines) + "\nCancel one with `/discord-reminders cancel:<number>`.", ephemeral=True)


# ============================================================ 8. /stats, /feedscan, startup


@app_commands.command(name="prompt", description="Get the outreach message for a Roblox game, ready to copy")
@app_commands.describe(link="The Roblox game link", ephemeral="Only you can see it (default: yes). Set to False to post it for everyone")
@app_commands.checks.cooldown(1, 3.0)
@scouts_only()
async def prompt_command(interaction: discord.Interaction, link: str, ephemeral: bool = True):
    await interaction.response.defer(ephemeral=ephemeral)
    try:
        game = await fetch_game_basic(link)
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    await interaction.followup.send(
        fill_prompt(PROMPT, game)[:2000], allowed_mentions=discord.AllowedMentions.none(), ephemeral=ephemeral
    )


_SUGGEST_CACHE = TTLCache(60, 300)  # typed text -> live Roblox matches, so typing doesn't hammer Roblox


async def _live_search(query: str, limit: int = 10) -> list:
    """Roblox's own search for a typed name -> game records (with rootPlaceId) in Roblox's ranking. Cached a minute."""
    key = query.casefold()[:100]
    if (cached := _SUGGEST_CACHE.get(key)) is not None:
        return cached
    _FAST.set(True)  # a person is waiting
    try:
        result = await safe_json(
            f"{SEARCH_URL}?searchQuery={quote(query[:100])}&sessionId={uuid.uuid4()}&pageType=all", "stats-search", retries=1
        )
    except (aiohttp.ClientError, asyncio.TimeoutError):
        result = None
    if result is None and _PATIENCE.get() is not None:
        raise GameStatsError(BUSY)
    if not result:
        return []
    ids = list(dict.fromkeys(int(i) for i in await asyncio.to_thread(_universe_ids, result) if str(i).isdigit()))[:limit]
    games = await fetch_game_details(ids, budget=2) if ids else []
    if ids and not games and _PATIENCE.get() is not None:
        raise GameStatsError(BUSY)
    order = {uid: n for n, uid in enumerate(ids)}  # keep Roblox's own ranking
    games = sorted((g for g in games if g.get("rootPlaceId")), key=lambda g: order.get(g.get("id"), 99))
    for g in games:  # the place -> universe id is now known, so opening one of these games skips that lookup
        if g.get("id"):
            _UNIVERSE_CACHE.put(str(g["rootPlaceId"]), g["id"])
    if games:
        _SUGGEST_CACHE.put(key, games)
    return games


_TAGS_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")  # "[UPD]", "(2x)" and the like in game names


def best_match(query: str, games: list, need_all: bool = False) -> Optional[dict]:
    """The game a typed name most likely means. Ranked: the name itself (ignoring tags, emojis and punctuation),
    a name starting with it, holding it as a phrase, holding every typed word. Among equals the one with the most
    players wins, so the real game beats its copies. Nothing fits: Roblox's top result (None with need_all)."""
    wanted = _squash(query)
    words = wanted.split()

    def tier(g: dict) -> int:
        full = g.get("name") or ""
        name = _squash(_TAGS_RE.sub(" ", full))
        if not words:
            return 0
        if name == wanted:
            return 4
        if name.startswith(wanted + " "):
            return 3
        if f" {wanted} " in f" {name} ":
            return 2
        return int(all(w in _squash(full) for w in words))

    ranked = [(tier(g), g.get("playing", 0), -i, g) for i, g in enumerate(games)]
    fits = [r for r in ranked if r[0]]
    if fits:
        return max(fits, key=lambda r: r[:3])[3]
    return None if need_all or not games else games[0]


async def resolve_game_query(query: str) -> str:
    """A Roblox link, a bare place id or a game name -> a roblox.com/games link. Names use Roblox's own search
    (any public game), ranked by best_match()."""
    query = (query or "").strip()
    if not query:
        raise GameStatsError("Give me a Roblox game link or a game name.")
    if PLACE_RE.search(query):
        return query
    if query.isdecimal() and len(query) <= 18:  # a bare place id
        return f"https://www.roblox.com/games/{query}"
    games = await _live_search(query)
    if not games:
        raise GameStatsError(
            f"I couldn't find a game called **{discord.utils.escape_markdown(query[:80])}**. "
            "Try more of its name, or paste its Roblox link."
        )
    return f"https://www.roblox.com/games/{best_match(query, games)['rootPlaceId']}"


@app_commands.command(name="stats", description="Show public stats for a Roblox game")
@app_commands.describe(
    game="Pick a game from the list, type its name, or paste its Roblox link",
    prompt="(Optional) Show the outreach message container (default: yes). Set to False to hide it; the game link stays",
)
@app_commands.checks.cooldown(1, 5.0)  # per user: spamming it would get the bot rate limited by Roblox
@scouts_only()
async def stats(interaction: discord.Interaction, game: str, prompt: bool = True):
    await interaction.response.defer()
    try:
        link = await resolve_game_query(game)
        data = await fetch_game_data(link, with_links=True, thumbs=THUMBNAILS)
    except GameStatsError as e:
        return await interaction.followup.send(str(e), ephemeral=True)
    rec = await db.claim(data["universe_id"])  # from the claim system (claims.py)
    status = f"DMed by <@{rec['scout_id']}> <t:{rec['claimed_at']}:R>" if await db.claim_locked(rec) else "Unclaimed"
    await interaction.followup.send(view=GameView(data, detailed=True, status=status, prompt=PROMPT, show_prompt=prompt))


@stats.autocomplete("game")
async def _stats_games(interaction: discord.Interaction, current: str):
    """Selectable suggestions while typing: games the bot tracks first, then any Roblox game. A pasted link gets none."""
    current = (current or "").strip()
    if not is_scout(interaction.user) or PLACE_RE.search(current):  # autocomplete skips the tree's role check
        return []
    choices, seen = [], set()

    def add(name, place_id):
        if place_id and place_id not in seen and len(choices) < 25:
            seen.add(place_id)
            choices.append(app_commands.Choice(name=(name or "Unknown")[:100], value=f"https://www.roblox.com/games/{place_id}"))

    try:
        for w in await db.find_graph_games(interaction.user.id, current, 10):
            add(w["name"], w["place_id"])
    except Exception as e:
        warn(f"[stats-autocomplete] {e!r}")
    if len(current) >= 2 and not current.isdecimal():
        try:  # Discord gives autocomplete 3 seconds: past that, tracked games alone are shown
            for g in await asyncio.wait_for(_live_search(current), timeout=2.2):
                add(g.get("name"), g.get("rootPlaceId"))
        except (asyncio.TimeoutError, Exception) as e:
            if not isinstance(e, asyncio.TimeoutError):
                warn(f"[stats-autocomplete] {e!r}")
    return choices


@app_commands.command(name="feedscan", description="Run a game feed scan now (admin only)")
@app_commands.describe(post="Actually post the matches (default: just show what it found)")
@admin_only()
async def feedscan(interaction: discord.Interaction, post: bool = False):
    await interaction.response.defer(ephemeral=True)
    try:
        report = await run_cycle(interaction.client, post=post)
    except Exception as e:
        traceback.print_exc()
        return await interaction.followup.send(f"Scan failed: {e}", ephemeral=True)
    await interaction.followup.send(format_report(report), ephemeral=True)


@app_commands.command(name="admin-data-request", description="Get every database table as files (admin only)")
@app_commands.guild_only()
@admin_only()
async def admin_data_request(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    limit = interaction.guild.filesize_limit if interaction.guild else 8 * 1024 * 1024
    try:
        with tempfile.TemporaryDirectory() as tmp:
            paths = await db.export_tables(tmp, int(limit * 0.8))
            if not paths:
                return await interaction.followup.send("The database has no tables.", ephemeral=True)
            batches, cur, size = [], [], 0
            for p in paths:  # Discord: 10 files and a total size limit per message
                s = os.path.getsize(p)
                if cur and (len(cur) >= 10 or size + s > limit * 0.95):
                    batches.append(cur)
                    cur, size = [], 0
                cur.append(p)
                size += s
            batches.append(cur)
            await interaction.followup.send(
                f"📦 Database export: **{len(paths)} file(s)** in {len(batches)} message(s). "
                "Big tables (like CCU samples) are `.csv.gz` and split into parts if needed.", ephemeral=True,
            )
            for i, batch in enumerate(batches, 1):
                try:
                    await interaction.followup.send(
                        f"Part {i}/{len(batches)}", files=[discord.File(p, filename=os.path.basename(p)) for p in batch], ephemeral=True
                    )
                except discord.HTTPException as e:
                    await interaction.followup.send(f"Couldn't send part {i}: HTTP {e.status} {e.text[:200]}", ephemeral=True)
    except Exception as e:
        traceback.print_exc()
        await interaction.followup.send(f"Export failed: {e!r}"[:1900], ephemeral=True)


def register(bot):
    for cmd in (stats, prompt_command, feedscan, admin_data_request, search_command, watch_command, unwatch_command, watchlist_command,
                remind_command, reminders_command, remind_on_discord_command, discord_reminders_command):
        bot.tree.add_command(cmd)


def start(bot) -> list:
    """Starts the endless feed scan, the CCU sampler and the reminder checker. Keep the tasks (main.py cancels them on shutdown)."""
    print(f"[feed] active channels: {[f['channel_id'] for f in FEEDS]}")
    loop = asyncio.get_running_loop()
    return [loop.create_task(_feed_loop(bot), name="feed-loop"), loop.create_task(_watch_loop(bot), name="watch-loop"),
            loop.create_task(_remind_loop(bot), name="remind-loop"),
            loop.create_task(_post_loop(bot), name="post-loop")]
