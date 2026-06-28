from __future__ import annotations

import os
import json
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import html as _html
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import requests
from flask import Flask, jsonify, render_template, request, redirect
from nba_api.stats.endpoints import commonplayerinfo, commonteamroster, leaguestandings, playercareerstats, scoreboardv2
from nba_api.stats.static import teams as static_teams, players as static_players

app = Flask(__name__)

NBA_CDN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Referer": "https://www.nba.com/",
}

NBA2KAPI_BASE = "https://api.nba2kapi.com/api"

_CACHE: dict[str, tuple[float, object]] = {}

_SUPPORTED_LANGS: dict[str, str] = {"en": "English", "zh-Hant": "繁體中文", "zh-Hans": "简体中文"}

# Local roster overrides for trades that need to appear on the site immediately
# even when the upstream nba_api data has not caught up yet.
_PLAYER_TEAM_OVERRIDES: dict[int, dict[str, object]] = {}

VIDEO_GAMES: list[dict[str, str]] = [
    {
        "slug": "basketball-legends-2022",
        "title_key": "games.basketball_legends_2022.title",
        "subtitle_key": "games.basketball_legends_2022.subtitle",
        "provider": "direct",
        "iframe_src": "https://html5.gamemonetize.co/kspasbmlt9b5uihyz8ua7r7hls8bawo7/",
        "thumb": "",
    },
    {
        "slug": "nba-trivia",
        "title_key": "trivia.title",
        "subtitle_key": "trivia.subtitle",
        "provider": "internal",
        "thumb": "",
    },
    {
        "slug": "nba-play-iq",
        "title_key": "games.nba_play_iq.title",
        "subtitle_key": "games.nba_play_iq.subtitle",
        "provider": "direct",
        "iframe_src": "https://play.nba.com/nba-iq",
        "thumb": "",
        "menu_only": "1",
    },
    {
        "slug": "nba-play-full-court-guess",
        "title_key": "games.nba_play_full_court_guess.title",
        "subtitle_key": "games.nba_play_full_court_guess.subtitle",
        "provider": "direct",
        "iframe_src": "https://play.nba.com/nba-full-court-guess",
        "thumb": "",
        "menu_only": "1",
    },
    {
        "slug": "nba-play-hoop-connect",
        "title_key": "games.nba_play_hoop_connect.title",
        "subtitle_key": "games.nba_play_hoop_connect.subtitle",
        "provider": "direct",
        "iframe_src": "https://play.nba.com/nba-hoop-connect",
        "thumb": "",
        "menu_only": "1",
    },
    {
        "slug": "nba-play-rank",
        "title_key": "games.nba_play_rank.title",
        "subtitle_key": "games.nba_play_rank.subtitle",
        "provider": "direct",
        "iframe_src": "https://play.nba.com/nba-rank",
        "thumb": "",
        "menu_only": "1",
    },
]

_TRIVIA_LEGEND_NUMBERS: dict[int, list[str]] = {
    0: ["Jayson Tatum", "Russell Westbrook", "Damian Lillard"],
    1: ["Tracy McGrady", "Derrick Rose"],
    2: ["Kawhi Leonard", "Jason Kidd"],
    3: ["Allen Iverson", "Dwyane Wade", "Chris Paul"],
    5: ["Kevin Garnett", "Jason Kidd"],
    6: ["LeBron James", "Bill Russell"],
    7: ["Kevin Durant", "Carmelo Anthony"],
    8: ["Kobe Bryant"],
    9: ["Tony Parker", "Rajon Rondo"],
    10: ["DeMar DeRozan", "Tim Hardaway"],
    11: ["Kyrie Irving", "Yao Ming"],
    12: ["Ja Morant", "John Stockton"],
    13: ["James Harden", "Steve Nash"],
    15: ["Vince Carter", "Nikola Jokic"],
    20: ["Manu Ginobili", "Gary Payton"],
    21: ["Tim Duncan", "Joel Embiid"],
    22: ["Jimmy Butler", "Clyde Drexler"],
    23: ["Michael Jordan", "LeBron James"],
    24: ["Kobe Bryant"],
    30: ["Stephen Curry"],
    32: ["Magic Johnson"],
    33: ["Kareem Abdul-Jabbar", "Larry Bird"],
    34: ["Shaquille O'Neal", "Hakeem Olajuwon", "Giannis Antetokounmpo"],
    35: ["Kevin Durant"],
    41: ["Dirk Nowitzki"],
    44: ["Jerry West"],
    45: ["Michael Jordan"],
    50: ["David Robinson"],
    77: ["Luka Doncic"],
}


def _cache_get(key: str, ttl_seconds: int) -> object | None:
    hit = _CACHE.get(key)
    if not hit:
        return None
    ts, value = hit
    if time.time() - ts > ttl_seconds:
        return None
    return value


def _cache_set(key: str, value: object) -> None:
    _CACHE[key] = (time.time(), value)


def _norm_name(value: str) -> str:
    s = (value or "").strip().lower()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _player_lookup() -> tuple[dict[str, int], dict[int, dict[str, object]], dict[str, list[str]]]:
    cache_key = "trivia:players:v2"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24)
    if (
        isinstance(cached, dict)
        and isinstance(cached.get("index"), dict)
        and isinstance(cached.get("by_id"), dict)
        and isinstance(cached.get("prefix"), dict)
    ):
        index = cached["index"]
        by_id = cached["by_id"]
        prefix = cached["prefix"]
        if all(isinstance(k, str) and isinstance(v, int) for k, v in index.items()) and all(
            isinstance(k, int) and isinstance(v, dict) for k, v in by_id.items()
        ) and all(isinstance(k, str) and isinstance(v, list) for k, v in prefix.items()):
            return index, by_id, prefix

    index: dict[str, int] = {}
    by_id: dict[int, dict[str, object]] = {}
    prefix_sets: dict[str, set[str]] = {}
    raw = static_players.get_players() or []

    def add_key(key: str, pid: int) -> None:
        if key and key not in index:
            index[key] = pid
        kc = key.replace(" ", "")
        if kc:
            if kc not in index:
                index[kc] = pid
            p1 = kc[:1]
            p2 = kc[:2]
            if p1:
                prefix_sets.setdefault(p1, set()).add(kc)
            if p2:
                prefix_sets.setdefault(p2, set()).add(kc)

    for p in raw:
        try:
            pid = int(p.get("id") or 0)
        except Exception:
            pid = 0
        if not pid:
            continue
        full = str(p.get("full_name") or "").strip()
        first = str(p.get("first_name") or "").strip()
        last = str(p.get("last_name") or "").strip()
        is_active = bool(p.get("is_active"))
        by_id[pid] = {"id": pid, "full_name": full, "first_name": first, "last_name": last, "is_active": is_active}

        if full:
            k = _norm_name(full)
            add_key(k, pid)
        if first and last:
            k2 = _norm_name(f"{first} {last}")
            add_key(k2, pid)
        if last:
            kl = _norm_name(last)
            add_key(kl, pid)

    prefix: dict[str, list[str]] = {k: sorted(v) for k, v in prefix_sets.items()}
    _cache_set(cache_key, {"index": index, "by_id": by_id, "prefix": prefix})
    return index, by_id, prefix


def _guess_to_player(guess: str) -> dict[str, object] | None:
    g = _norm_name(str(guess or ""))
    if not g:
        return None
    index, by_id, prefix = _player_lookup()
    gc = g.replace(" ", "")
    pid = index.get(g) or index.get(gc)
    if not pid:
        max_dist = 1 if len(gc) <= 6 else 2

        def edit_distance_limited(a: str, b: str, limit: int) -> int:
            if abs(len(a) - len(b)) > limit:
                return limit + 1
            prev = list(range(len(b) + 1))
            for i, ca in enumerate(a, start=1):
                cur = [i]
                row_min = cur[0]
                for j, cb in enumerate(b, start=1):
                    cost = 0 if ca == cb else 1
                    cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
                    if cur[j] < row_min:
                        row_min = cur[j]
                if row_min > limit:
                    return limit + 1
                prev = cur
            return prev[-1]

        pref2 = gc[:2] if len(gc) >= 2 else gc
        pref1 = gc[:1]
        candidates = (prefix.get(pref2) or []) + (prefix.get(pref1) or [])
        best_pid: int | None = None
        best_dist = max_dist + 1
        seen: set[str] = set()
        for cand in candidates:
            if cand in seen:
                continue
            seen.add(cand)
            d = edit_distance_limited(gc, cand, max_dist)
            if d >= best_dist:
                continue
            cand_pid = index.get(cand)
            if not cand_pid:
                continue
            best_dist = d
            best_pid = int(cand_pid)
            if best_dist == 0:
                break

        if best_pid is None:
            return None
        pid = best_pid
    return by_id.get(int(pid))


def _player_current_jersey_number(player_id: int) -> int | None:
    pid = int(player_id or 0)
    if not pid:
        return None
    cache_key = f"trivia:player_jersey:{pid}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24)
    if isinstance(cached, int):
        return cached
    if cached is None:
        try:
            data = commonplayerinfo.CommonPlayerInfo(player_id=pid).get_dict() or {}
        except Exception:
            _cache_set(cache_key, -1)
            return None
        rs = (data.get("resultSets") or [])
        if not rs or not isinstance(rs, list) or not isinstance(rs[0], dict):
            _cache_set(cache_key, -1)
            return None
        headers = rs[0].get("headers") or []
        rows = rs[0].get("rowSet") or []
        if not isinstance(headers, list) or not isinstance(rows, list) or not rows or not isinstance(rows[0], list):
            _cache_set(cache_key, -1)
            return None
        try:
            idx_jersey = headers.index("JERSEY")
        except Exception:
            _cache_set(cache_key, -1)
            return None
        jersey_raw = str(rows[0][idx_jersey] or "").strip()
        try:
            jersey = int(jersey_raw)
        except Exception:
            _cache_set(cache_key, -1)
            return None
        _cache_set(cache_key, jersey)
        return jersey
    if isinstance(cached, object):
        return None


def _nba2k_api_key() -> str:
    return (os.environ.get("NBA2K_API_KEY") or "").strip()


def _slugify_player_name(value: str) -> str:
    s = (value or "").strip().lower()
    s = re.sub(r"['’]", "", s)
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s


def _nba2kapi_get_json(path: str, params: dict | None = None, ttl_seconds: int = 60 * 60 * 12) -> dict | None:
    api_key = _nba2k_api_key()
    if not api_key:
        return None
    p = (path or "").strip()
    if not p.startswith("/"):
        p = "/" + p
    cache_key = f"nba2kapi:{p}:{json.dumps(params or {}, sort_keys=True)}"
    cached = _cache_get(cache_key, ttl_seconds=ttl_seconds)
    if isinstance(cached, dict):
        return cached
    try:
        res = requests.get(
            f"{NBA2KAPI_BASE}{p}",
            headers={"X-API-Key": api_key, "User-Agent": NBA_CDN_HEADERS.get("User-Agent", "Mozilla/5.0")},
            params=params or {},
            timeout=12,
        )
        if res.status_code != 200:
            return None
        obj = res.json()
        if not isinstance(obj, dict):
            return None
        _cache_set(cache_key, obj)
        return obj
    except Exception:
        return None


def _nba2kapi_get_player(name: str) -> dict | None:
    nm = (name or "").strip()
    if not nm:
        return None
    slug = _slugify_player_name(nm)
    obj = _nba2kapi_get_json(f"/players/slug/{slug}", params={"teamType": "curr"}, ttl_seconds=60 * 60 * 24)
    if isinstance(obj, dict) and obj.get("success") and isinstance(obj.get("data"), dict):
        return obj["data"]  # type: ignore[return-value]

    q_keys = ["query", "q", "search"]
    for qk in q_keys:
        obj = _nba2kapi_get_json("/players/search", params={qk: nm, "teamType": "curr"}, ttl_seconds=60 * 60 * 24)
        if not (isinstance(obj, dict) and obj.get("success")):
            continue
        data = obj.get("data")
        if isinstance(data, list) and data:
            first = data[0]
            if isinstance(first, dict):
                return first
        if isinstance(data, dict):
            if isinstance(data.get("player"), dict):
                return data["player"]  # type: ignore[return-value]
            if isinstance(data.get("data"), list) and data["data"]:
                first = data["data"][0]
                if isinstance(first, dict):
                    return first
    return None


def _read_lang_file(lang: str) -> dict[str, str]:
    code = (lang or "").strip()
    if code not in _SUPPORTED_LANGS:
        code = "en"
    base_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base_dir, "i18n", f"{code}.json")
    try:
        mtime = int(os.path.getmtime(path))
    except Exception:
        mtime = 0
    cache_key = f"i18n:{code}:{mtime}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24)
    if isinstance(cached, dict):
        return cached  # type: ignore[return-value]

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = {str(k): str(v) for k, v in (data or {}).items()}
    except Exception:
        out = {}
    _cache_set(cache_key, out)
    return out


def _read_player_names_file(lang: str) -> dict[str, str]:
    code = (lang or "").strip()
    if code not in {"zh-Hans", "zh-Hant"}:
        return {}
    base_dir = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base_dir, "i18n", f"player_names_{code}.json")
    try:
        mtime = int(os.path.getmtime(path))
    except Exception:
        mtime = 0
    cache_key = f"player_names:{code}:{mtime}"
    cached = _cache_get(cache_key, ttl_seconds=10)
    if isinstance(cached, dict):
        return cached  # type: ignore[return-value]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = {str(k): str(v) for k, v in (data or {}).items()}
    except Exception:
        out = {}
    _cache_set(cache_key, out)
    return out


def _get_lang() -> str:
    raw = (request.cookies.get("site_lang") or "").strip()
    return raw if raw in _SUPPORTED_LANGS else "en"


@app.after_request
def _cleanup_legacy_lang_cookies(res):
    if request.cookies.get("site_lang_chosen"):
        res.set_cookie("site_lang_chosen", "", max_age=0, samesite="Lax", path="/")
    if request.cookies.get("googtrans"):
        res.set_cookie("googtrans", "", max_age=0, samesite="Lax", path="/")
    return res


def _t(key: str, lang: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    d = _read_lang_file(lang)
    if k in d:
        return d[k]
    if lang != "en":
        de = _read_lang_file("en")
        if k in de:
            return de[k]
    return k


def _wikidata_qid_for_player_id(player_id: int) -> str:
    try:
        pid = int(player_id or 0)
    except Exception:
        pid = 0
    if not pid:
        return ""
    cache_key = f"wikidata:nba_player_qid:{pid}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24 * 30)
    if isinstance(cached, str):
        return cached
    try:
        query = f'SELECT ?item WHERE {{ ?item wdt:P3647 "{pid}" . }} LIMIT 1'
        res = requests.get(
            "https://query.wikidata.org/sparql",
            headers={
                "Accept": "application/sparql-results+json",
                "User-Agent": NBA_CDN_HEADERS.get("User-Agent", "Mozilla/5.0"),
            },
            params={"format": "json", "query": query},
            timeout=8,
        )
        if res.status_code != 200:
            _cache_set(cache_key, "")
            return ""
        data = res.json()
        bindings = (((data.get("results") or {}).get("bindings")) or [])
        item = (((bindings[0] if bindings else {}).get("item")) or {}).get("value")
        qid = str(item or "").rstrip("/").split("/")[-1]
        _cache_set(cache_key, qid)
        return qid
    except Exception:
        return ""


def _wikidata_label_from_qid(qid: str, lang: str) -> str:
    qid = str(qid or "").strip()
    code = (lang or "").strip().lower()
    if not qid or code not in {"zh-hans", "zh-hant"}:
        return ""
    try:
        ent = requests.get(
            "https://www.wikidata.org/w/api.php",
            headers={"User-Agent": NBA_CDN_HEADERS.get("User-Agent", "Mozilla/5.0")},
            params={
                "action": "wbgetentities",
                "format": "json",
                "ids": qid,
                "props": "labels|sitelinks",
                "languages": f"{code}|zh",
            },
            timeout=8,
        ).json()
        entity = ((ent.get("entities") or {}).get(qid) or {})
        labels = (entity.get("labels") or {})
        label = str(((labels.get(code) or {}).get("value") or "")).strip()
        if not label:
            label = str(((labels.get("zh") or {}).get("value") or "")).strip()
            if label:
                label = _zh_wiki_variant_title(label, code)
        if not label:
            sitelinks = entity.get("sitelinks") or {}
            zh_title = str((((sitelinks.get("zhwiki") or {}).get("title")) or "")).strip()
            if zh_title:
                label = _zh_wiki_variant_title(zh_title, code)
        return label
    except Exception:
        return ""


def _wikidata_player_label(english_name: str, lang: str, player_id: int | None = None) -> str:
    name = (english_name or "").strip()
    if not name:
        return ""
    code = (lang or "").strip().lower()
    if code not in {"zh-hans", "zh-hant"}:
        return ""
    pid = 0
    try:
        pid = int(player_id or 0)
    except Exception:
        pid = 0
    cache_key = f"wikidata:player:{code}:id:{pid}:{name.lower()}" if pid else f"wikidata:player:{code}:{name.lower()}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24 * 30)
    if isinstance(cached, str):
        return cached
    try:
        if pid:
            qid = _wikidata_qid_for_player_id(pid)
            if qid:
                label = _wikidata_label_from_qid(qid, code)
                _cache_set(cache_key, label)
                return label
        search = requests.get(
            "https://www.wikidata.org/w/api.php",
            headers={"User-Agent": NBA_CDN_HEADERS.get("User-Agent", "Mozilla/5.0")},
            params={
                "action": "wbsearchentities",
                "format": "json",
                "language": "en",
                "search": name,
                "limit": 5,
            },
            timeout=8,
        ).json()
        results = search.get("search") or []
        picked = None
        for r in results:
            desc = str(r.get("description") or "").lower()
            if "basketball" in desc or "nba" in desc:
                picked = r
                break
        if not picked and results:
            picked = results[0]
        qid = str((picked or {}).get("id") or "")
        if not qid:
            _cache_set(cache_key, "")
            return ""
        label = _wikidata_label_from_qid(qid, code)
        _cache_set(cache_key, label)
        return label
    except Exception:
        return ""


def _zh_wiki_variant_title(title: str, variant: str) -> str:
    raw = (title or "").strip()
    v = (variant or "").strip().lower()
    if not raw or v not in {"zh-hans", "zh-hant"}:
        return raw
    cache_key = f"zhwiki:variant:{v}:{raw}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24 * 30)
    if isinstance(cached, str):
        return cached or raw
    try:
        res = requests.get(
            "https://zh.wikipedia.org/w/api.php",
            headers={"User-Agent": NBA_CDN_HEADERS.get("User-Agent", "Mozilla/5.0")},
            params={
                "action": "parse",
                "format": "json",
                "page": raw,
                "prop": "displaytitle",
                "variant": v,
            },
            timeout=8,
        )
        if res.status_code != 200:
            _cache_set(cache_key, "")
            return raw
        obj = res.json()
        display = str(((obj.get("parse") or {}).get("displaytitle") or "")).strip()
        text = _html.unescape(re.sub(r"<[^>]+>", "", display)).strip()
        out = text or raw
        _cache_set(cache_key, out)
        return out
    except Exception:
        return raw



@app.context_processor
def _inject_i18n():
    lang = _get_lang()
    path = (request.path or "").strip()
    budget = 8
    if path.startswith("/game/"):
        budget = 16
    elif path.startswith("/team/"):
        budget = 24
    elif path.startswith("/player/"):
        budget = 12
    lookup_budget = {"left": budget}

    def t(key: str) -> str:
        return _t(key, lang)

    def _has_translation(key: str) -> bool:
        return _t(key, lang) != key

    def team_name(team_id: object, fallback: str = "") -> str:
        try:
            tid = int(team_id) if team_id is not None and str(team_id).strip() else 0
        except Exception:
            tid = 0
        if tid:
            k = f"team.{tid}.name"
            if _has_translation(k):
                return _t(k, lang)
        return fallback or ""

    def player_name(player_id: object, fallback: str = "") -> str:
        try:
            pid = int(player_id) if player_id is not None and str(player_id).strip() else 0
        except Exception:
            pid = 0
        if pid:
            k = f"player.{pid}.name"
            if _has_translation(k):
                return _t(k, lang)
            if lang in {"zh-Hans", "zh-Hant"}:
                names = _read_player_names_file(lang)
                v = names.get(str(pid))
                if v:
                    return v
        if lang in {"zh-Hans", "zh-Hant"}:
            cache_key = f"player_name_auto:{lang}:{pid}" if pid else f"player_name_auto:{lang}:{(fallback or '').strip().lower()}"
            cached = _cache_get(cache_key, ttl_seconds=60 * 60 * 24 * 30)
            if isinstance(cached, str):
                return cached or (fallback or "")
            if lookup_budget["left"] > 0 and fallback:
                lookup_budget["left"] -= 1
                wikilang = "zh-hans" if lang == "zh-Hans" else "zh-hant"
                label = _wikidata_player_label(fallback, wikilang, pid)
                if label:
                    _cache_set(cache_key, label)
                    return label
                _cache_set(cache_key, "")
        return fallback or ""

    def conference_name(value: str) -> str:
        raw = (value or "").strip().lower()
        mapping = {
            "east": "conference.east",
            "eastern": "conference.east",
            "west": "conference.west",
            "western": "conference.west",
        }
        key = mapping.get(raw)
        return _t(key, lang) if key else (value or "")

    def division_name(value: str) -> str:
        raw = (value or "").strip().lower()
        mapping = {
            "atlantic": "division.atlantic",
            "central": "division.central",
            "southeast": "division.southeast",
            "northwest": "division.northwest",
            "pacific": "division.pacific",
            "southwest": "division.southwest",
        }
        key = mapping.get(raw)
        return _t(key, lang) if key else (value or "")

    def position_name(value: str) -> str:
        raw = (value or "").strip()
        if not raw:
            return ""
        key = f"position.{raw.lower().replace('/', '_').replace('-', '_').replace(' ', '_')}"
        if _has_translation(key):
            return _t(key, lang)
        return raw

    def country_name(country: str) -> str:
        raw = (country or "").strip()
        if not raw:
            return ""
        code = _COUNTRY_FLAG_CODE.get(raw.lower())
        if code:
            k = f"country.{code}"
            if _has_translation(k):
                return _t(k, lang)
        return raw

    return {
        "t": t,
        "team_name": team_name,
        "player_name": player_name,
        "conference_name": conference_name,
        "division_name": division_name,
        "position_name": position_name,
        "country_name": country_name,
        "current_lang": lang,
        "supported_langs": _SUPPORTED_LANGS,
    }


@app.route("/set-lang")
def set_lang():
    lang = (request.args.get("lang") or "").strip()
    next_url = (request.args.get("next") or "").strip() or "/"
    if not next_url.startswith("/"):
        next_url = "/"
    if lang not in _SUPPORTED_LANGS:
        lang = "en"
    res = redirect(next_url)
    res.set_cookie("site_lang", lang, max_age=60 * 60 * 24 * 365, samesite="Lax")
    return res

# #region debug-point A:dbg-reporter
def _dbg(hypothesis_id: str, msg: str, data: dict | None = None, run_id: str | None = None) -> None:
    try:
        import json
        import urllib.request

        p = ".dbg/home-videos-previous-games.env"
        u = "http://127.0.0.1:7777/event"
        s = "home-videos-previous-games"
        r = run_id or (os.environ.get("TRAE_DEBUG_RUN_ID") or "pre-fix")
        try:
            with open(p, "r", encoding="utf-8") as f:
                c = f.read().splitlines()
            for line in c:
                if line.startswith("DEBUG_SERVER_URL="):
                    u = line.split("=", 1)[1].strip() or u
                elif line.startswith("DEBUG_SESSION_ID="):
                    s = line.split("=", 1)[1].strip() or s
        except Exception:
            pass

        payload = {
            "sessionId": s,
            "runId": r,
            "hypothesisId": hypothesis_id,
            "location": "app.py",
            "msg": msg,
            "data": data or {},
            "ts": int(time.time() * 1000),
        }
        urllib.request.urlopen(
            urllib.request.Request(u, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}),
            timeout=2,
        ).read()
    except Exception:
        return
# #endregion


def _team_abbrev_map() -> dict[int, str]:
    cached = _cache_get("team_abbrev_map", ttl_seconds=60 * 60 * 24)
    if cached:
        return cached  # type: ignore[return-value]
    mapping = {int(t["id"]): t["abbreviation"] for t in static_teams.get_teams()}
    _cache_set("team_abbrev_map", mapping)
    return mapping


def _team_name_map() -> dict[int, str]:
    cached = _cache_get("team_name_map", ttl_seconds=60 * 60 * 24)
    if cached:
        return cached  # type: ignore[return-value]
    mapping = {int(t["id"]): str(t.get("full_name") or "").strip() for t in static_teams.get_teams()}
    _cache_set("team_name_map", mapping)
    return mapping


def _player_name_by_id(player_id: int, fallback: str = "") -> str:
    try:
        pid = int(player_id)
    except Exception:
        return fallback
    _, by_id, _ = _player_lookup()
    raw = by_id.get(pid) or {}
    name = str(raw.get("full_name") or "").strip()
    return name or fallback


def _player_team_override(player_id: int) -> dict[str, object] | None:
    try:
        pid = int(player_id)
    except Exception:
        return None
    override = _PLAYER_TEAM_OVERRIDES.get(pid)
    if not override:
        return None
    team_id = int(override.get("team_id") or 0)
    if not team_id:
        return None
    team_name = str(override.get("team_name") or "").strip() or _team_name_map().get(team_id, "")
    merged = dict(override)
    merged["team_id"] = team_id
    merged["team_name"] = team_name
    return merged


def _season_string(dt: datetime) -> str:
    year = dt.year
    if dt.month >= 10:
        start = year
    else:
        start = year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def _team_logo(team_id: int) -> str:
    return f"https://cdn.nba.com/logos/nba/{team_id}/primary/L/logo.svg"


def _player_headshot(player_id: int) -> str:
    return f"https://cdn.nba.com/headshots/nba/latest/1040x760/{player_id}.png"


_TEAM_COLORS: dict[int, tuple[str, str]] = {
    1610612737: ("#E03A3E", "#C1D32F"),
    1610612738: ("#007A33", "#BA9653"),
    1610612751: ("#000000", "#FFFFFF"),
    1610612766: ("#1D1160", "#00788C"),
    1610612741: ("#CE1141", "#000000"),
    1610612739: ("#860038", "#FDBB30"),
    1610612742: ("#00538C", "#B8C4CA"),
    1610612743: ("#0E2240", "#FEC524"),
    1610612765: ("#C8102E", "#1D42BA"),
    1610612744: ("#1D428A", "#FFC72C"),
    1610612745: ("#CE1141", "#000000"),
    1610612754: ("#002D62", "#FDBB30"),
    1610612746: ("#C8102E", "#1D428A"),
    1610612747: ("#552583", "#FDB927"),
    1610612763: ("#5D76A9", "#12173F"),
    1610612748: ("#98002E", "#F9A01B"),
    1610612749: ("#00471B", "#EEE1C6"),
    1610612750: ("#0C2340", "#78BE20"),
    1610612740: ("#0C2340", "#C8102E"),
    1610612752: ("#006BB6", "#F58426"),
    1610612760: ("#007AC1", "#EF3B24"),
    1610612753: ("#0077C0", "#C4CED4"),
    1610612755: ("#006BB6", "#ED174C"),
    1610612756: ("#1D1160", "#E56020"),
    1610612757: ("#E03A3E", "#000000"),
    1610612758: ("#5A2D81", "#63727A"),
    1610612759: ("#C4CED4", "#000000"),
    1610612761: ("#CE1141", "#000000"),
    1610612762: ("#002B5C", "#F9A01B"),
    1610612764: ("#002B5C", "#E31837"),
}


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    s = (value or "").strip().lstrip("#")
    if len(s) != 6:
        return (0, 0, 0)
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except Exception:
        return (0, 0, 0)


def _rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = rgb
    r = max(0, min(int(r), 255))
    g = max(0, min(int(g), 255))
    b = max(0, min(int(b), 255))
    return f"#{r:02x}{g:02x}{b:02x}"


def _blend_hex(a: str, b: str, t: float) -> str:
    ar, ag, ab = _hex_to_rgb(a)
    br, bg, bb = _hex_to_rgb(b)
    tt = max(0.0, min(float(t), 1.0))
    return _rgb_to_hex((ar * (1 - tt) + br * tt, ag * (1 - tt) + bg * tt, ab * (1 - tt) + bb * tt))


def _team_palette(team_id: int | None) -> tuple[str, str]:
    tid = int(team_id or 0)
    primary, secondary = _TEAM_COLORS.get(tid, ("#00e5ff", "#ff3dff"))
    bg = "#0b0b18"
    return (_blend_hex(primary, bg, 0.35), _blend_hex(secondary, bg, 0.35))


_COUNTRY_FLAG_CODE: dict[str, str] = {
    "united states": "us",
    "usa": "us",
    "u.s.a.": "us",
    "us": "us",
    "canada": "ca",
    "china": "cn",
    "pr china": "cn",
    "people's republic of china": "cn",
    "hong kong": "hk",
    "taiwan": "tw",
    "united kingdom": "gb",
    "great britain": "gb",
    "england": "gb",
    "scotland": "gb",
    "france": "fr",
    "spain": "es",
    "australia": "au",
    "serbia": "rs",
    "slovenia": "si",
    "greece": "gr",
    "cameroon": "cm",
    "nigeria": "ng",
    "germany": "de",
    "italy": "it",
    "latvia": "lv",
    "lithuania": "lt",
    "croatia": "hr",
    "bosnia and herzegovina": "ba",
    "switzerland": "ch",
    "turkey": "tr",
    "senegal": "sn",
    "japan": "jp",
    "south korea": "kr",
    "korea": "kr",
    "philippines": "ph",
    "new zealand": "nz",
    "brazil": "br",
    "argentina": "ar",
    "dominican republic": "do",
    "puerto rico": "pr",
    "bahamas": "bs",
    "ukraine": "ua",
    "georgia": "ge",
    "south sudan": "ss",
    "mali": "ml",
    "congo": "cg",
    "democratic republic of the congo": "cd",
}


def _country_flag_url(country: str) -> str:
    key = (country or "").strip().lower()
    code = _COUNTRY_FLAG_CODE.get(key)
    if not code:
        return ""
    return f"https://flagcdn.com/w40/{code}.png"


def _num(value: object) -> float:
    try:
        if value is None or value == "":
            return 0.0
        return float(value)
    except Exception:
        return 0.0


def _rating_linear(value: float, min_v: float, max_v: float) -> int:
    if max_v <= min_v:
        return 50
    x = (value - min_v) / (max_v - min_v)
    x = max(0.0, min(x, 1.0))
    return int(round(45 + x * 54))


def _rating_pct(value: float, min_v: float, max_v: float) -> int:
    return _rating_linear(value, min_v, max_v)


def _badge_tier(rating: int) -> str:
    if rating >= 92:
        return "HOF"
    if rating >= 85:
        return "Gold"
    if rating >= 75:
        return "Silver"
    if rating >= 65:
        return "Bronze"
    return "Starter"


def _build_2k_badges(season_row: dict) -> list[dict]:
    gp = max(1.0, _num(season_row.get("GP")))
    pts = _num(season_row.get("PTS")) / gp
    reb = _num(season_row.get("REB")) / gp
    ast = _num(season_row.get("AST")) / gp
    stl = _num(season_row.get("STL")) / gp
    blk = _num(season_row.get("BLK")) / gp
    tov = _num(season_row.get("TOV")) / gp
    oreb = _num(season_row.get("OREB")) / gp
    dreb = _num(season_row.get("DREB")) / gp
    fg3m = _num(season_row.get("FG3M")) / gp
    fg3_pct = _num(season_row.get("FG3_PCT"))
    fg_pct = _num(season_row.get("FG_PCT"))
    ft_pct = _num(season_row.get("FT_PCT"))
    min_pg = _num(season_row.get("MIN")) / gp

    ast_to = ast / max(1.0, tov)

    shooting_3 = int(round((_rating_linear(fg3m, 0.2, 4.0) * 0.55) + (_rating_pct(fg3_pct, 0.28, 0.45) * 0.45)))
    playmaking = int(round((_rating_linear(ast, 1.0, 10.0) * 0.7) + (_rating_linear(ast_to, 0.7, 3.2) * 0.3)))
    interior_def = int(round((_rating_linear(blk, 0.2, 2.6) * 0.55) + (_rating_linear(dreb, 2.0, 9.0) * 0.45)))
    rebounding = _rating_linear(reb, 2.0, 12.0)
    finishing = int(round((_rating_linear(pts, 6.0, 30.0) * 0.65) + (_rating_pct(fg_pct, 0.42, 0.62) * 0.35)))
    perimeter_def = _rating_linear(stl, 0.4, 2.3)
    free_throws = _rating_pct(ft_pct, 0.60, 0.92)
    endurance = _rating_linear(min_pg, 10.0, 36.0)
    hustle = int(round((_rating_linear(oreb, 0.3, 3.8) * 0.55) + (_rating_linear(stl + blk, 0.6, 3.6) * 0.45)))

    shooting = int(round((shooting_3 * 0.7) + (free_throws * 0.2) + (_rating_pct(fg_pct, 0.42, 0.62) * 0.1)))
    defense_reb = int(round((interior_def * 0.45) + (perimeter_def * 0.25) + (rebounding * 0.30)))

    badges = [
        {"key": "finishing", "name": "Finishing", "category": "finishing", "rating": max(25, min(finishing, 99))},
        {"key": "shooting", "name": "Shooting", "category": "shooting", "rating": max(25, min(shooting, 99))},
        {"key": "playmaking", "name": "Playmaking", "category": "playmaking", "rating": max(25, min(playmaking, 99))},
        {"key": "def_reb", "name": "Defense / Rebounding", "category": "defense", "rating": max(25, min(defense_reb, 99))},
    ]

    for b in badges:
        b["tier"] = _badge_tier(int(b["rating"]))
    return badges


def _nba2k_payload(api_player: dict) -> dict:
    def _iv(key: str) -> int | None:
        v = api_player.get(key)
        try:
            if v is None or v == "":
                return None
            return int(v)
        except Exception:
            return None

    groups_spec = [
        ("Outside Scoring", [("threePointShot", "3PT"), ("midRangeShot", "MID"), ("closeShot", "CSH"), ("freeThrow", "FT"), ("offensiveConsistency", "OFC"), ("shotIQ", "SIQ")]),
        ("Athleticism", [("speed", "SPD"), ("strength", "STR"), ("agility", "AGI"), ("vertical", "VRT"), ("hustle", "HST"), ("stamina", "STA"), ("overallDurability", "DUR")]),
        ("Inside Scoring", [("layup", "LAY"), ("drivingDunk", "DNK"), ("standingDunk", "SDK"), ("postHook", "PHK"), ("postFade", "PFD"), ("postControl", "PCT"), ("drawFoul", "DRF"), ("hands", "HND")]),
        ("Playmaking", [("ballHandle", "BHD"), ("speedWithBall", "SWB"), ("passAccuracy", "PAS"), ("passVision", "PVS"), ("passIQ", "PIQ")]),
        ("Defense", [("block", "BLK"), ("steal", "STL"), ("passPerception", "PPR"), ("interiorDefense", "IDF"), ("perimeterDefense", "PDF"), ("defensiveConsistency", "DFC"), ("helpDefenseIQ", "HIQ")]),
        ("Rebounding", [("defensiveRebound", "DRB"), ("offensiveRebound", "ORB")]),
        ("Other", [("intangibles", "INT"), ("potential", "POT")]),
    ]

    groups: list[dict] = []
    for group_name, fields in groups_spec:
        items = []
        for key, short in fields:
            val = _iv(key)
            if val is None:
                continue
            items.append({"key": key, "short": short, "value": val})
        if items:
            groups.append({"name": group_name, "items": items})

    raw_badges = api_player.get("badges")
    badges: list[dict] = []
    if isinstance(raw_badges, list):
        for b in raw_badges:
            if not isinstance(b, dict):
                continue
            nm = str(b.get("name") or b.get("badge") or "").strip()
            if not nm:
                continue
            tier = str(b.get("tier") or b.get("level") or b.get("rarity") or "").strip()
            if not tier and isinstance(b.get("type"), str):
                tier = str(b.get("type") or "").strip()
            group = str(b.get("category") or b.get("group") or "").strip()
            badges.append({"name": nm, "tier": tier, "group": group})
    elif isinstance(raw_badges, dict):
        for group, arr in raw_badges.items():
            if not isinstance(arr, list):
                continue
            for b in arr:
                if not isinstance(b, dict):
                    continue
                nm = str(b.get("name") or b.get("badge") or "").strip()
                if not nm:
                    continue
                tier = str(b.get("tier") or b.get("level") or b.get("rarity") or "").strip()
                badges.append({"name": nm, "tier": tier, "group": str(group)})

    overall = _iv("overall")
    out = {
        "source": "nba2kapi",
        "overall": overall,
        "team": str(api_player.get("team") or "").strip(),
        "positions": api_player.get("positions") if isinstance(api_player.get("positions"), list) else [],
        "archetype": str(api_player.get("archetype") or "").strip(),
        "groups": groups,
        "badges": badges,
        "last_updated": str(api_player.get("lastUpdated") or "").strip(),
    }
    return out


def _to_float(value: object) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except Exception:
        return None


def _per_game(total: object, gp: object) -> float | None:
    total_f = _to_float(total)
    gp_f = _to_float(gp)
    if total_f is None or gp_f is None or gp_f == 0:
        return None
    return total_f / gp_f


def _stat_items_from_totals(row: dict, per_game: bool) -> list[dict]:
    gp = row.get("GP")
    order = [
        ("GP", "GP"),
        ("GS", "GS"),
        ("PLAYER_AGE", "AGE"),
        ("MIN", "MIN"),
        ("PTS", "PTS"),
        ("REB", "REB"),
        ("AST", "AST"),
        ("STL", "STL"),
        ("BLK", "BLK"),
        ("TOV", "TOV"),
        ("PF", "PF"),
        ("FGM", "FGM"),
        ("FGA", "FGA"),
        ("FG_PCT", "FG%"),
        ("FG3M", "3PM"),
        ("FG3A", "3PA"),
        ("FG3_PCT", "3P%"),
        ("FTM", "FTM"),
        ("FTA", "FTA"),
        ("FT_PCT", "FT%"),
        ("OREB", "OREB"),
        ("DREB", "DREB"),
    ]

    items: list[dict] = []
    for key, label in order:
        if key not in row:
            continue
        value = row.get(key)
        if per_game and key not in {"FG_PCT", "FG3_PCT", "FT_PCT", "GP"}:
            value = _per_game(value, gp)

        if isinstance(value, float):
            if key.endswith("_PCT"):
                value_str = f"{value:.3f}"
            else:
                value_str = f"{value:.1f}"
        else:
            value_str = str(value) if value is not None else ""

        items.append({"label": label, "value": value_str})

    return items


def _fetch_nba_cdn_json(url: str) -> dict:
    res = requests.get(url, headers=NBA_CDN_HEADERS, timeout=15)
    _dbg("C", "cdn_get", {"url": url, "status": res.status_code, "ct": res.headers.get("content-type")})
    try:
        res.raise_for_status()
    except Exception as e:
        _dbg("C", "cdn_raise_for_status", {"url": url, "status": res.status_code, "err": str(e)})
        raise
    try:
        return res.json()
    except Exception as e:
        _dbg("C", "cdn_json_decode", {"url": url, "status": res.status_code, "err": str(e), "text_head": (res.text or "")[:200]})
        raise


def _get_league_schedule() -> dict:
    cached = _cache_get("league_schedule", ttl_seconds=60 * 10)
    if cached:
        return cached  # type: ignore[return-value]

    data = _fetch_nba_cdn_json("https://cdn.nba.com/static/json/staticData/scheduleLeagueV2_1.json")
    _cache_set("league_schedule", data)
    return data


def _parse_schedule_game_date(value: str) -> datetime.date | None:
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%m/%d/%Y %H:%M:%S").date()
    except Exception:
        pass
    try:
        return datetime.fromisoformat(s.split(" ")[0]).date()
    except Exception:
        return None


def _parse_utc_dt(value: str) -> datetime | None:
    s = (value or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _game_item_from_schedule_game(g: dict, local_tz) -> dict:
    utc_dt = _parse_utc_dt(str(g.get("gameDateTimeUTC") or "")) or datetime.now(tz=timezone.utc)
    local_dt = utc_dt.astimezone(local_tz)

    away = g.get("awayTeam") or {}
    home = g.get("homeTeam") or {}
    away_id = int(away.get("teamId") or 0)
    home_id = int(home.get("teamId") or 0)

    status_num = int(g.get("gameStatus") or 0)
    status_text = str(g.get("gameStatusText") or "")
    if not status_text and status_num == 3:
        status_text = "Final"

    away_name = away.get("teamName") or away.get("teamCity") or ""
    home_name = home.get("teamName") or home.get("teamCity") or ""

    return {
        "game_id": g.get("gameId") or "",
        "status": status_text,
        "status_num": status_num,
        "away_id": away_id,
        "home_id": home_id,
        "away_logo": _team_logo(away_id) if away_id else "",
        "home_logo": _team_logo(home_id) if home_id else "",
        "away_team": away_name,
        "away_abbrev": away.get("teamTricode") or "",
        "away_score": away.get("score", "-") if status_num in [2, 3, 4] else "-",
        "home_team": home_name,
        "home_abbrev": home.get("teamTricode") or "",
        "home_score": home.get("score", "-") if status_num in [2, 3, 4] else "-",
        "notes": "",
        "local_time": local_dt.strftime("%b %d, %I:%M %p"),
        "local_date": local_dt.date().isoformat(),
        "local_ts": int(local_dt.timestamp()),
    }


def get_schedule_games_for_date(date_value, local_tz) -> list[dict]:
    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        return []

    selected = date_value.isoformat()
    candidates = {date_value, date_value - timedelta(days=1), date_value + timedelta(days=1)}
    out: list[dict] = []
    for gd in game_dates:
        d = _parse_schedule_game_date(str(gd.get("gameDate") or ""))
        if not d or d not in candidates:
            continue
        games = gd.get("games") or []
        for g in games:
            item = _game_item_from_schedule_game(g, local_tz)
            if item.get("local_date") == selected:
                out.append(item)

    out.sort(key=lambda it: (it.get("status_num", 0), it.get("local_time", "")), reverse=True)
    return out


def get_upcoming_schedule_games(local_tz, limit: int = 5, max_days: int = 21) -> list[dict]:
    now = datetime.now(tz=local_tz)
    now_ts = int(now.timestamp())
    today = now.date()
    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        return []

    upcoming: list[dict] = []
    for gd in game_dates:
        d = _parse_schedule_game_date(str(gd.get("gameDate") or ""))
        if not d:
            continue
        if d < today:
            continue
        if (d - today).days > max_days:
            continue
        games = gd.get("games") or []
        for g in games:
            item = _game_item_from_schedule_game(g, local_tz)
            ts = int(item.get("local_ts") or 0)
            if ts >= now_ts - 60:
                upcoming.append(item)

    upcoming.sort(key=lambda it: int(it.get("local_ts") or 0))
    return upcoming[: max(1, min(int(limit or 5), 20))]


def get_recent_game_dates(local_tz, limit: int = 10, max_days: int = 60) -> list[dict]:
    today = datetime.now(tz=local_tz).date()
    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        game_dates = []

    seen: set[str] = set()
    dates: list[datetime.date] = []
    for gd in game_dates:
        d = _parse_schedule_game_date(str(gd.get("gameDate") or ""))
        if not d:
            continue
        if d > today:
            continue
        if (today - d).days > max_days:
            continue
        if not (gd.get("games") or []):
            continue
        iso = d.isoformat()
        if iso in seen:
            continue
        seen.add(iso)
        dates.append(d)

    dates.sort(reverse=True)
    out: list[dict] = []
    for d in dates[:limit]:
        out.append({"date": d.isoformat(), "label": d.strftime("%b %d")})
    return out


def get_scoreboard() -> dict:
    return get_scoreboard_for_date(datetime.now().date())


def _scoreboardv2_to_live_data(data: dict) -> dict:
    try:
        rs = data.get("resultSets") or []
        gh = next((r for r in rs if r.get("name") == "GameHeader"), None) or {}
        ls = next((r for r in rs if r.get("name") == "LineScore"), None) or {}
        gh_headers = gh.get("headers") or []
        ls_headers = ls.get("headers") or []
        gh_rows = gh.get("rowSet") or []
        ls_rows = ls.get("rowSet") or []

        line_map: dict[tuple[str, int], dict] = {}
        for row in ls_rows:
            m = dict(zip(ls_headers, row))
            gid = str(m.get("GAME_ID") or "")
            tid = int(m.get("TEAM_ID") or 0)
            line_map[(gid, tid)] = m

        games: list[dict] = []
        for row in gh_rows:
            m = dict(zip(gh_headers, row))
            gid = str(m.get("GAME_ID") or "")
            home_id = int(m.get("HOME_TEAM_ID") or 0)
            away_id = int(m.get("VISITOR_TEAM_ID") or 0)
            home_ls = line_map.get((gid, home_id), {})
            away_ls = line_map.get((gid, away_id), {})

            game_date_est = str(m.get("GAME_DATE_EST") or "").strip()
            game_time_utc = ""
            if game_date_est:
                game_time_utc = game_date_est.replace(" ", "").replace("T00:00:00", "T00:00:00Z")

            games.append(
                {
                    "gameId": gid,
                    "gameStatus": int(m.get("GAME_STATUS_ID") or 0),
                    "gameStatusText": str(m.get("GAME_STATUS_TEXT") or ""),
                    "gameTimeUTC": game_time_utc,
                    "seriesText": "",
                    "awayTeam": {
                        "teamId": away_id,
                        "teamName": away_ls.get("TEAM_NAME") or "",
                        "teamTricode": away_ls.get("TEAM_ABBREVIATION") or "",
                        "score": away_ls.get("PTS") if away_ls else "",
                    },
                    "homeTeam": {
                        "teamId": home_id,
                        "teamName": home_ls.get("TEAM_NAME") or "",
                        "teamTricode": home_ls.get("TEAM_ABBREVIATION") or "",
                        "score": home_ls.get("PTS") if home_ls else "",
                    },
                }
            )

        return {"scoreboard": {"games": games}}
    except Exception:
        return {"scoreboard": {"games": []}}


def get_scoreboard_for_date(date_value) -> dict:
    date_key = date_value.isoformat()
    cache_key = f"scoreboard:{date_key}"
    cached = _cache_get(cache_key, ttl_seconds=60)
    if cached:
        _dbg("D", "scoreboard_cache_hit", {"date": date_key})
        return cached  # type: ignore[return-value]

    today = datetime.now().date()
    if date_value == today:
        _dbg("D", "scoreboard_today", {"date": date_key})
        data = _fetch_nba_cdn_json("https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json")
        _cache_set(cache_key, data)
        return data

    try:
        ds = date_value.strftime("%m/%d/%Y")
        _dbg("C", "scoreboardv2_get", {"date": date_key, "ds": ds})
        raw = scoreboardv2.ScoreboardV2(game_date=ds).get_dict()
        data = _scoreboardv2_to_live_data(raw)
        _cache_set(cache_key, data)
        games_count = len((data.get("scoreboard") or {}).get("games") or [])
        _dbg("C", "scoreboardv2_ok", {"date": date_key, "games": games_count})
        return data
    except Exception as e:
        _dbg("C", "scoreboardv2_fail", {"date": date_key, "err": str(e)})

    ymd = date_value.strftime("%Y%m%d")
    urls = [
        f"https://cdn.nba.com/static/json/liveData/scoreboard/scoreboard_{ymd}.json",
        f"https://cdn.nba.com/static/json/liveData/scoreboard/scoreboard_{ymd}_00.json",
    ]
    last_exc: Exception | None = None
    for u in urls:
        try:
            _dbg("D", "scoreboard_try", {"date": date_key, "url": u})
            data = _fetch_nba_cdn_json(u)
            _cache_set(cache_key, data)
            games_count = len((data.get("scoreboard") or {}).get("games") or [])
            _dbg("D", "scoreboard_ok", {"date": date_key, "url": u, "games": games_count})
            return data
        except Exception as e:
            _dbg("D", "scoreboard_fail", {"date": date_key, "url": u, "err": str(e)})
            last_exc = e

    if last_exc:
        raise last_exc
    raise RuntimeError("Unable to load scoreboard")


def _game_item_from_scoreboard_game(g: dict, local_tz) -> dict:
    try:
        utc_time = datetime.fromisoformat(g["gameTimeUTC"].replace("Z", "+00:00")).astimezone(local_tz)
    except Exception:
        utc_time = None

    away = g.get("awayTeam") or {}
    home = g.get("homeTeam") or {}
    away_id = int(away.get("teamId") or 0)
    home_id = int(home.get("teamId") or 0)
    status_num = g.get("gameStatus", 0)

    return {
        "game_id": g.get("gameId") or "",
        "status": g.get("gameStatusText") or "",
        "status_num": status_num,
        "away_id": away_id,
        "home_id": home_id,
        "away_logo": _team_logo(away_id) if away_id else "",
        "home_logo": _team_logo(home_id) if home_id else "",
        "away_team": away.get("teamName"),
        "away_abbrev": away.get("teamTricode"),
        "away_score": away.get("score", "-") if status_num in [2, 3, 4] else "-",
        "home_team": home.get("teamName"),
        "home_abbrev": home.get("teamTricode"),
        "home_score": home.get("score", "-") if status_num in [2, 3, 4] else "-",
        "notes": g.get("seriesText") or "",
        "local_time": utc_time.strftime("%b %d, %I:%M %p") if utc_time else "",
        "local_date": utc_time.date().isoformat() if utc_time else "",
        "local_ts": int(utc_time.timestamp()) if utc_time else 0,
    }


def get_boxscore(game_id: str) -> dict:
    cache_key = f"boxscore:{game_id}"
    cached = _cache_get(cache_key, ttl_seconds=30)
    if cached:
        return cached  # type: ignore[return-value]

    data = _fetch_nba_cdn_json(f"https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{game_id}.json")
    _cache_set(cache_key, data)
    return data


def _format_minutes(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        total_seconds = int(float(value) * 60)
        mm = total_seconds // 60
        ss = total_seconds % 60
        return f"{mm}:{ss:02d}"
    s = str(value).strip()
    if not s:
        return ""
    if s.startswith("PT"):
        m = re.fullmatch(r"PT(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?", s)
        if m:
            h = int(m.group("h") or 0)
            mm = int(m.group("m") or 0)
            sec = int(float(m.group("s") or 0))
            total_seconds = (h * 3600) + (mm * 60) + sec
            out_m = total_seconds // 60
            out_s = total_seconds % 60
            return f"{out_m}:{out_s:02d}"
    if re.fullmatch(r"\d+:\d{2}", s):
        return s
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        total_seconds = int(float(s) * 60)
        mm = total_seconds // 60
        ss = total_seconds % 60
        return f"{mm}:{ss:02d}"
    return s


def build_game_detail(game_id: str) -> dict:
    data = get_boxscore(game_id)
    game = data.get("game") or {}

    def team_payload(team: dict) -> dict:
        name = team.get("teamName") or ""
        tricode = team.get("teamTricode") or ""
        team_id = int(team.get("teamId") or 0)
        score = team.get("score")
        players = []
        for p in team.get("players") or []:
            stats = p.get("statistics") or {}
            first = p.get("firstName") or ""
            last = p.get("familyName") or ""
            full_name = (f"{first} {last}").strip() or (p.get("name") or "")
            try:
                pid = int(p.get("personId") or p.get("playerId") or 0)
            except Exception:
                pid = 0
            players.append(
                {
                    "player_id": pid,
                    "name": full_name,
                    "position": p.get("position") or "",
                    "minutes": _format_minutes(stats.get("minutes")),
                    "fg": f"{stats.get('fieldGoalsMade', '-')}-{stats.get('fieldGoalsAttempted', '-')}",
                    "fg3": f"{stats.get('threePointersMade', '-')}-{stats.get('threePointersAttempted', '-')}",
                    "ft": f"{stats.get('freeThrowsMade', '-')}-{stats.get('freeThrowsAttempted', '-')}",
                    "reb": stats.get("reboundsTotal", "-"),
                    "ast": stats.get("assists", "-"),
                    "stl": stats.get("steals", "-"),
                    "blk": stats.get("blocks", "-"),
                    "tov": stats.get("turnovers", "-"),
                    "pf": stats.get("foulsPersonal", "-"),
                    "pts": stats.get("points", "-"),
                    "plus_minus": stats.get("plusMinusPoints", "-"),
                }
            )

        return {
            "id": team_id,
            "logo": _team_logo(team_id) if team_id else "",
            "name": name,
            "tricode": tricode,
            "score": score,
            "players": players,
        }

    away = team_payload(game.get("awayTeam") or {})
    home = team_payload(game.get("homeTeam") or {})

    return {
        "game_id": game_id,
        "status": game.get("gameStatusText") or "",
        "date": game.get("gameEt") or "",
        "away": away,
        "home": home,
    }


def _videos_from_sitemap(url: str, limit: int) -> list[dict]:
    try:
        res = requests.get(url, headers=NBA_CDN_HEADERS, timeout=30, stream=True)
        _dbg(
            "A",
            "video_sitemap_get",
            {"url": url, "status": res.status_code, "ct": res.headers.get("content-type"), "ce": res.headers.get("content-encoding")},
        )
        res.raise_for_status()
        res.raw.decode_content = True  # type: ignore[attr-defined]

        ns_sm = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        ns_img = "{http://www.google.com/schemas/sitemap-image/1.1}"

        def _parse_lastmod(lastmod: str) -> datetime | None:
            s = (lastmod or "").strip()
            if not s:
                return None
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc)
            except Exception:
                return None

        def _thumb_date(thumb: str) -> datetime | None:
            m = re.search(r"/manage/(?P<y>\\d{4})/(?P<m>\\d{2})/", thumb)
            if m:
                try:
                    return datetime(int(m.group("y")), int(m.group("m")), 1, tzinfo=timezone.utc)
                except Exception:
                    return None
            m2 = re.search(r"(?P<y>\\d{4})[_-](?P<m>\\d{2})[_-](?P<d>\\d{2})", thumb)
            if m2:
                try:
                    return datetime(int(m2.group("y")), int(m2.group("m")), int(m2.group("d")), tzinfo=timezone.utc)
                except Exception:
                    return None
            return None

        def _loc_date(loc: str) -> datetime | None:
            s = (loc or "").lower()
            if not s:
                return None

            m1 = re.search(r"(?P<y>20\\d{2})[-_/](?P<m>\\d{1,2})[-_/](?P<d>\\d{1,2})", s)
            if m1:
                try:
                    return datetime(int(m1.group("y")), int(m1.group("m")), int(m1.group("d")), tzinfo=timezone.utc)
                except Exception:
                    return None

            months = {
                "jan": 1,
                "january": 1,
                "feb": 2,
                "february": 2,
                "mar": 3,
                "march": 3,
                "apr": 4,
                "april": 4,
                "may": 5,
                "jun": 6,
                "june": 6,
                "jul": 7,
                "july": 7,
                "aug": 8,
                "august": 8,
                "sep": 9,
                "sept": 9,
                "september": 9,
                "oct": 10,
                "october": 10,
                "nov": 11,
                "november": 11,
                "dec": 12,
                "december": 12,
            }
            m2 = re.search(r"-(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t)?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)-(?P<d>\\d{1,2})(?:st|nd|rd|th)?-(?P<y>20\\d{2})", s)
            if m2:
                mon = months.get(m2.group("mon"), 0)
                if mon:
                    try:
                        return datetime(int(m2.group("y")), mon, int(m2.group("d")), tzinfo=timezone.utc)
                    except Exception:
                        return None
            return None

        videos: list[dict] = []
        scanned = 0
        max_scan = 1200
        for _, elem in ET.iterparse(res.raw, events=("end",)):
            if elem.tag != f"{ns_sm}url":
                continue

            loc = elem.findtext(f"{ns_sm}loc") or ""
            lastmod = elem.findtext(f"{ns_sm}lastmod") or ""
            img = elem.find(f"{ns_img}image")
            thumb = img.findtext(f"{ns_img}loc") if img is not None else ""
            title = ""
            if img is not None:
                title = (img.findtext(f"{ns_img}title") or "").strip() or (img.findtext(f"{ns_img}caption") or "").strip()

            if not title and loc:
                slug = loc.rstrip("/").split("/")[-1]
                title = slug.replace("-", " ").replace("_", " ").title()

            if loc:
                dt = _thumb_date(thumb or "") or _loc_date(loc) or _parse_lastmod(lastmod)
                videos.append({"title": title, "url": loc, "thumbnail": thumb or "", "date": dt.isoformat() if dt else ""})

            elem.clear()
            scanned += 1
            if len(videos) >= limit or scanned >= max_scan:
                break

        res.close()
        _dbg("A", "video_sitemap_parsed", {"url": url, "videos": len(videos), "scanned": scanned})
        return videos
    except Exception as e:
        _dbg("A", "video_sitemap_error", {"url": url, "err": str(e)})
        return []


class _WatchVideoLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._in_a = False
        self._href = ""
        self._buf: list[str] = []
        self.items: list[dict] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag != "a":
            return
        href = ""
        for k, v in attrs:
            if k == "href":
                href = v or ""
                break
        if "/watch/video/" in href:
            self._in_a = True
            self._href = href
            self._buf = []

    def handle_data(self, data: str) -> None:
        if self._in_a and data:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "a":
            return
        if not self._in_a:
            return
        title = " ".join("".join(self._buf).split()).strip()
        href = self._href
        if href and title and len(title) <= 140:
            self.items.append({"url": href, "title": title})
        self._in_a = False
        self._href = ""
        self._buf = []


def _video_page_meta(url: str, fallback_title: str) -> dict | None:
    full_url = url if url.startswith("http") else ("https://www.nba.com" + url)
    res = requests.get(full_url, headers=NBA_CDN_HEADERS, timeout=25)
    res.raise_for_status()
    html = res.text

    def _meta(prop: str) -> str:
        m = re.search(rf'<meta\\s+property=\"{re.escape(prop)}\"\\s+content=\"([^\"]+)\"', html, re.I)
        return (m.group(1).strip() if m else "")

    title = _meta("og:title") or fallback_title
    thumb = _meta("og:image")
    date_str = _meta("article:published_time") or _meta("og:updated_time")

    dt_iso = ""
    if date_str:
        try:
            s = date_str.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            dt_iso = dt.astimezone(timezone.utc).isoformat()
        except Exception:
            dt_iso = ""

    if not title or not full_url:
        return None
    return {"title": title, "url": full_url, "thumbnail": thumb, "date": dt_iso}


def get_latest_videos(limit: int = 8) -> list[dict]:
    hit = _CACHE.get("latest_videos")
    if hit:
        ts, value = hit
        ttl_seconds = 60 if not value else 60 * 30
        if time.time() - ts <= ttl_seconds:
            _dbg("E", "videos_cache_hit", {"len": len(value) if isinstance(value, list) else -1})
            return value  # type: ignore[return-value]

    urls = [f"https://www.nba.com/sitemap_videos_{i}.xml" for i in range(1, 21)]
    collected: list[dict] = []
    for u in urls:
        collected.extend(_videos_from_sitemap(u, limit=250))
        if len(collected) >= 4000:
            break

    seen_urls: set[str] = set()
    unique: list[dict] = []
    for v in collected:
        u = str(v.get("url") or "")
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        unique.append(v)

    unique.sort(key=lambda v: (1 if v.get("date") else 0, str(v.get("date") or "")), reverse=True)
    videos = unique[:limit]

    for i, v in enumerate(videos):
        if v.get("thumbnail"):
            continue
        try:
            meta = _video_page_meta(str(v.get("url") or ""), str(v.get("title") or ""))
            if meta and meta.get("thumbnail"):
                v["thumbnail"] = meta.get("thumbnail") or ""
                if not v.get("date") and meta.get("date"):
                    v["date"] = meta.get("date") or ""
        except Exception:
            continue

    _dbg("B", "videos_final", {"count": len(videos), "top_date": (videos[0].get("date") if videos else "")})

    _cache_set("latest_videos", videos)
    return videos


def get_latest_news(limit: int = 8) -> list[dict]:
    hit = _CACHE.get("latest_news")
    if hit:
        ts, value = hit
        ttl_seconds = 60 if not value else 60 * 10
        if time.time() - ts <= ttl_seconds:
            return value  # type: ignore[return-value]

    try:
        import json

        res = requests.get("https://www.nba.com/news", headers=NBA_CDN_HEADERS, timeout=25)
        res.raise_for_status()

        m = re.search(r'<script id=\"__NEXT_DATA__\" type=\"application/json\">(.*?)</script>', res.text, re.S)
        if not m:
            _cache_set("latest_news", [])
            _cache_set("latest_news_index", {})
            return []

        data = json.loads(m.group(1))
        page = ((data.get("props") or {}).get("pageProps") or {})
        features = page.get("features") or []
        latest_items = ((page.get("latest") or {}).get("items") or [])

        collected: list[dict] = []

        def add_item(it: dict) -> None:
            news_id = str(it.get("id") or "").strip()
            title = str(it.get("title") or it.get("name") or "").strip()
            url = str(it.get("permalink") or "").strip()
            img = str(it.get("featuredImage") or it.get("coverImage") or "").strip()
            excerpt = str(it.get("excerpt") or "").strip()
            date = str(it.get("date") or it.get("timestamp") or "").strip()

            if not news_id or not title or not url:
                return
            if url.startswith("/"):
                url = "https://www.nba.com" + url
            collected.append({"id": news_id, "title": title, "url": url, "image": img, "excerpt": excerpt, "date": date})

        for it in features:
            if isinstance(it, dict):
                add_item(it)
        for it in latest_items:
            if isinstance(it, dict):
                add_item(it)

        seen: set[str] = set()
        unique: list[dict] = []
        for it in collected:
            u = str(it.get("url") or "")
            if not u or u in seen:
                continue
            seen.add(u)
            unique.append(it)

        unique.sort(key=lambda it: str(it.get("date") or ""), reverse=True)
        news = unique[:limit]
        index = {str(it.get("id") or ""): it for it in unique if it.get("id")}
        _cache_set("latest_news", news)
        _cache_set("latest_news_index", index)
        return news
    except Exception:
        _cache_set("latest_news", [])
        _cache_set("latest_news_index", {})
        return []


def get_news_item(news_id: str) -> dict | None:
    nid = (news_id or "").strip()
    if not nid:
        return None

    idx = _cache_get("latest_news_index", ttl_seconds=60 * 10)
    if isinstance(idx, dict) and idx.get(nid):
        return idx.get(nid)  # type: ignore[return-value]

    try:
        get_latest_news(limit=30)
    except Exception:
        pass

    idx = _cache_get("latest_news_index", ttl_seconds=60 * 10)
    if isinstance(idx, dict) and idx.get(nid):
        return idx.get(nid)  # type: ignore[return-value]

    try:
        import json

        res = requests.get("https://www.nba.com/news", headers=NBA_CDN_HEADERS, timeout=25)
        res.raise_for_status()
        m = re.search(r'<script id=\"__NEXT_DATA__\" type=\"application/json\">(.*?)</script>', res.text, re.S)
        if not m:
            return None
        data = json.loads(m.group(1))
        page = ((data.get("props") or {}).get("pageProps") or {})
        for it in (page.get("features") or []) + (((page.get("latest") or {}).get("items") or [])):
            if not isinstance(it, dict):
                continue
            if str(it.get("id") or "") != nid:
                continue
            title = str(it.get("title") or it.get("name") or "").strip()
            url = str(it.get("permalink") or "").strip()
            img = str(it.get("featuredImage") or it.get("coverImage") or "").strip()
            excerpt = str(it.get("excerpt") or "").strip()
            date = str(it.get("date") or it.get("timestamp") or "").strip()
            if not title or not url:
                return None
            if url.startswith("/"):
                url = "https://www.nba.com" + url
            item = {"id": nid, "title": title, "url": url, "image": img, "excerpt": excerpt, "date": date}
            return item
        return None
    except Exception:
        return None


def _extract_long_html(obj: object) -> str:
    best = ""
    stack: list[object] = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            stack.extend(cur.values())
            continue
        if isinstance(cur, list):
            stack.extend(cur)
            continue
        if isinstance(cur, str):
            if "<p" in cur and len(cur) > len(best):
                best = cur
    return best


def _html_to_text(value: str) -> str:
    s = value or ""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?i)</p\s*>", "\n\n", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)<[^>]+>", " ", s)
    s = _html.unescape(s)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s+\n", "\n\n", s)
    return s.strip()


def _lead_summary(text: str, max_sentences: int = 10) -> str:
    s = (text or "").strip()
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s)
    parts = re.split(r"(?<=[.!?])\s+", s)
    picked = [p.strip() for p in parts if p.strip()][:max_sentences]
    return " ".join(picked).strip()


def _nba_article_summary(url: str) -> str:
    try:
        import json

        res = requests.get(url, headers=NBA_CDN_HEADERS, timeout=25)
        res.raise_for_status()
        m = re.search(r'<script id=\"__NEXT_DATA__\" type=\"application/json\">(.*?)</script>', res.text, re.S)
        if not m:
            return ""
        data = json.loads(m.group(1))
        pp = ((data.get("props") or {}).get("pageProps") or {})
        html_blob = _extract_long_html(pp)
        if not html_blob:
            return ""
        text = _html_to_text(html_blob)
        return _lead_summary(text, max_sentences=10)
    except Exception:
        return ""


def get_news_summary(news_id: str) -> str:
    nid = (news_id or "").strip()
    if not nid:
        return ""

    cache_key = f"news_summary:{nid}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60)
    if isinstance(cached, str) and cached.strip():
        v = cached.strip()
        if len(v) <= 2000:
            sents = len([p for p in re.split(r"(?<=[.!?])\s+", v) if p.strip()])
            if sents >= 8:
                return v

    item = get_news_item(nid)
    if not item:
        return ""
    url = str(item.get("url") or "")
    if not url.startswith("https://www.nba.com/"):
        return ""

    summary = _nba_article_summary(url)
    if not summary:
        summary = str(item.get("excerpt") or "").strip()

    _cache_set(cache_key, summary)
    return summary


def get_previous_games(local_tz, max_days: int = 210, limit: int = 6) -> tuple[list[dict], str]:
    today_local = datetime.now(tz=local_tz).date()
    _dbg("D", "previous_games_start", {"today_local": today_local.isoformat(), "max_days": max_days, "limit": limit})

    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        return [], ""

    finals: list[tuple[datetime, str, dict]] = []
    for gd in game_dates:
        d = _parse_schedule_game_date(str(gd.get("gameDate") or ""))
        if not d:
            continue
        days_back = (today_local - d).days
        if days_back <= 0 or days_back > max_days:
            continue
        for g in gd.get("games") or []:
            if int(g.get("gameStatus") or 0) != 3:
                continue
            utc_dt = _parse_utc_dt(str(g.get("gameDateTimeUTC") or "")) or datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
            finals.append((utc_dt, d.isoformat(), g))

    if not finals:
        return [], ""

    finals.sort(key=lambda it: it[0], reverse=True)
    latest_date = finals[0][1]
    latest_games = [g for _, ds, g in finals if ds == latest_date]
    items = [_game_item_from_schedule_game(g, local_tz) for g in latest_games]
    items.sort(key=lambda it: (it.get("home_abbrev", ""), it.get("away_abbrev", "")))
    return items[:limit], latest_date


def get_previous_games_page(local_tz, cursor: str | None, limit: int = 12, max_days: int = 210) -> tuple[list[dict], str | None]:
    today_local = datetime.now(tz=local_tz).date()
    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        return [], None

    by_date: dict[str, list[dict]] = {}
    for gd in game_dates:
        for g in gd.get("games") or []:
            if int(g.get("gameStatus") or 0) != 3:
                continue
            utc_dt = _parse_utc_dt(str(g.get("gameDateTimeUTC") or ""))
            if not utc_dt:
                continue
            local_date = utc_dt.astimezone(local_tz).date()
            if local_date >= today_local:
                continue
            if (today_local - local_date).days > max_days:
                continue
            ds = local_date.isoformat()
            by_date.setdefault(ds, []).append(g)

    dates = sorted(by_date.keys(), reverse=True)
    if not dates:
        return [], None

    start = 0
    if cursor and cursor in dates:
        start = dates.index(cursor) + 1

    collected: list[dict] = []
    i = start
    while i < len(dates) and len(collected) < limit:
        ds = dates[i]
        games = by_date.get(ds) or []
        games.sort(key=lambda gg: str(gg.get("gameDateTimeUTC") or ""), reverse=True)
        for g in games:
            item = _game_item_from_schedule_game(g, local_tz)
            if item.get("local_date") == today_local.isoformat():
                continue
            collected.append(item)
        i += 1
        if len(collected) >= limit:
            break

    if not collected:
        return [], None

    if i >= len(dates):
        next_cursor = None
    else:
        next_cursor = dates[i - 1]
    return collected, next_cursor


def get_team_previous_games_page(team_id: int, local_tz, cursor: str | None, limit: int = 12, max_days: int = 420) -> tuple[list[dict], str | None]:
    today_local = datetime.now(tz=local_tz).date()
    try:
        data = _get_league_schedule()
        game_dates = (data.get("leagueSchedule") or {}).get("gameDates") or []
    except Exception:
        return [], None

    by_date: dict[str, list[dict]] = {}
    tid = int(team_id)
    for gd in game_dates:
        for g in gd.get("games") or []:
            if int(g.get("gameStatus") or 0) != 3:
                continue
            away = g.get("awayTeam") or {}
            home = g.get("homeTeam") or {}
            away_id = int(away.get("teamId") or 0)
            home_id = int(home.get("teamId") or 0)
            if away_id != tid and home_id != tid:
                continue
            utc_dt = _parse_utc_dt(str(g.get("gameDateTimeUTC") or ""))
            if not utc_dt:
                continue
            local_date = utc_dt.astimezone(local_tz).date()
            if local_date > today_local:
                continue
            if (today_local - local_date).days > max_days:
                continue
            ds = local_date.isoformat()
            by_date.setdefault(ds, []).append(g)

    dates = sorted(by_date.keys(), reverse=True)
    if not dates:
        return [], None

    start = 0
    if cursor and cursor in dates:
        start = dates.index(cursor) + 1

    collected: list[dict] = []
    i = start
    while i < len(dates) and len(collected) < limit:
        ds = dates[i]
        games = by_date.get(ds) or []
        games.sort(key=lambda gg: str(gg.get("gameDateTimeUTC") or ""), reverse=True)
        for g in games:
            collected.append(_game_item_from_schedule_game(g, local_tz))
        i += 1
        if len(collected) >= limit:
            break

    if not collected:
        return [], None

    if i >= len(dates):
        next_cursor = None
    else:
        next_cursor = dates[i - 1]
    return collected[:limit], next_cursor


def get_standings_rows() -> list[dict]:
    cached = _cache_get("standings", ttl_seconds=60 * 10)
    if cached:
        return cached  # type: ignore[return-value]

    season = _season_string(datetime.now())
    endpoint = leaguestandings.LeagueStandings(season=season)
    data = endpoint.get_dict()
    rs = data["resultSets"][0]
    headers = rs["headers"]
    rows = [dict(zip(headers, row)) for row in rs["rowSet"]]
    _cache_set("standings", rows)
    return rows


def get_teams_by_conference() -> dict:
    cached = _cache_get("teams_by_conference", ttl_seconds=60 * 10)
    if cached:
        return cached  # type: ignore[return-value]

    rows = get_standings_rows()
    abbrev_map = _team_abbrev_map()
    east: list[dict] = []
    west: list[dict] = []

    for r in rows:
        team_id = int(r["TeamID"])
        team_primary, team_secondary = _team_palette(team_id)
        pr, pg, pb = _hex_to_rgb(team_primary)
        sr, sg, sb = _hex_to_rgb(team_secondary)
        item = {
            "team_id": team_id,
            "name": f"{r['TeamCity']} {r['TeamName']}",
            "abbrev": abbrev_map.get(team_id, ""),
            "conference": r["Conference"],
            "division": r["Division"],
            "wins": int(r["WINS"]),
            "losses": int(r["LOSSES"]),
            "pct": float(r["WinPCT"]),
            "gb": r.get("ConferenceGamesBack", ""),
            "logo": _team_logo(team_id),
            "team_primary": team_primary,
            "team_secondary": team_secondary,
            "team_primary_rgb": f"{pr},{pg},{pb}",
            "team_secondary_rgb": f"{sr},{sg},{sb}",
        }

        if r["Conference"] == "East":
            east.append(item)
        else:
            west.append(item)

    east.sort(key=lambda t: (-t["pct"], -t["wins"]))
    west.sort(key=lambda t: (-t["pct"], -t["wins"]))

    result = {"eastern": east, "western": west}
    _cache_set("teams_by_conference", result)
    return result


def get_team_detail(team_id: int) -> dict:
    cache_key = f"team_detail:{team_id}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 10)
    if cached:
        return cached  # type: ignore[return-value]

    season = _season_string(datetime.now())
    endpoint = commonteamroster.CommonTeamRoster(team_id=team_id, season=season)
    data = endpoint.get_dict()

    roster_rs = next(rs for rs in data["resultSets"] if rs["name"] == "CommonTeamRoster")
    roster_headers = roster_rs["headers"]
    roster_rows = [dict(zip(roster_headers, row)) for row in roster_rs["rowSet"]]

    roster = []
    for p in roster_rows:
        player_id = int(p["PLAYER_ID"])
        num = str(p.get("NUM") or "").strip()
        if not num:
            jersey = _player_current_jersey_number(player_id)
            if jersey is not None and jersey >= 0:
                num = str(jersey)
        override = _player_team_override(player_id)
        if override and int(override.get("team_id") or 0) != team_id:
            continue
        roster.append(
            {
                "player_id": player_id,
                "name": p["PLAYER"],
                "number": num,
                "position": p.get("POSITION") or "",
                "image": _player_headshot(player_id),
            }
        )

    existing_ids = {int(p["player_id"]) for p in roster if p.get("player_id")}
    for override_player_id, override in _PLAYER_TEAM_OVERRIDES.items():
        if int(override.get("team_id") or 0) != team_id or override_player_id in existing_ids:
            continue
        try:
            player_override = get_player_detail(int(override_player_id))
        except Exception:
            player_override = {}
        roster.append(
            {
                "player_id": int(override_player_id),
                "name": str(player_override.get("name") or _player_name_by_id(int(override_player_id), "")),
                "number": str(player_override.get("number") or ""),
                "position": str(player_override.get("position") or ""),
                "image": _player_headshot(int(override_player_id)),
            }
        )

    standings = get_standings_rows()
    standing_row = next((r for r in standings if int(r["TeamID"]) == team_id), None)
    if not standing_row:
        raise KeyError("Team not found in standings")

    team = {
        "team_id": team_id,
        "name": f"{standing_row['TeamCity']} {standing_row['TeamName']}",
        "conference": "Eastern" if standing_row["Conference"] == "East" else "Western",
        "division": standing_row["Division"],
        "record": f"{standing_row['WINS']}-{standing_row['LOSSES']}",
        "logo": _team_logo(team_id),
        "roster": roster,
    }
    team_primary, team_secondary = _team_palette(team_id)
    pr, pg, pb = _hex_to_rgb(team_primary)
    sr, sg, sb = _hex_to_rgb(team_secondary)
    team["team_primary"] = team_primary
    team["team_secondary"] = team_secondary
    team["team_primary_rgb"] = f"{pr},{pg},{pb}"
    team["team_secondary_rgb"] = f"{sr},{sg},{sb}"

    _cache_set(cache_key, team)
    return team


def get_player_detail(player_id: int) -> dict:
    cache_key = f"player_detail:{player_id}:2k:{'1' if _nba2k_api_key() else '0'}"
    cached = _cache_get(cache_key, ttl_seconds=60 * 60)
    if cached:
        return cached  # type: ignore[return-value]

    endpoint = commonplayerinfo.CommonPlayerInfo(player_id=player_id)
    data = endpoint.get_dict()
    rs = data["resultSets"][0]
    headers = rs["headers"]
    row = dict(zip(headers, rs["rowSet"][0]))

    season = _season_string(datetime.now())
    career = playercareerstats.PlayerCareerStats(player_id=player_id).get_dict()["resultSets"]
    season_rs = next(r for r in career if r["name"] == "SeasonTotalsRegularSeason")
    career_rs = next(r for r in career if r["name"] == "CareerTotalsRegularSeason")
    playoffs_season_rs = next((r for r in career if r["name"] == "SeasonTotalsPostSeason"), None)
    playoffs_career_rs = next((r for r in career if r["name"] == "CareerTotalsPostSeason"), None)

    season_headers = season_rs["headers"]
    season_rows = [dict(zip(season_headers, r)) for r in season_rs["rowSet"]]
    season_row = next((r for r in season_rows if r.get("SEASON_ID") == season), (season_rows[-1] if season_rows else {}))

    career_headers = career_rs["headers"]
    career_row = dict(zip(career_headers, career_rs["rowSet"][0])) if career_rs["rowSet"] else {}

    playoffs_season_row: dict = {}
    if playoffs_season_rs and playoffs_season_rs.get("rowSet"):
        ps_headers = playoffs_season_rs["headers"]
        ps_rows = [dict(zip(ps_headers, r)) for r in playoffs_season_rs["rowSet"]]
        playoffs_season_row = next((r for r in ps_rows if r.get("SEASON_ID") == season), (ps_rows[-1] if ps_rows else {}))

    playoffs_career_row: dict = {}
    if playoffs_career_rs and playoffs_career_rs.get("rowSet"):
        pc_headers = playoffs_career_rs["headers"]
        playoffs_career_row = dict(zip(pc_headers, playoffs_career_rs["rowSet"][0]))

    draft_year = row.get("DRAFT_YEAR")
    draft_round = row.get("DRAFT_ROUND")
    draft_number = row.get("DRAFT_NUMBER")
    draft_parts: list[str] = [str(draft_year)] if draft_year else []
    if draft_round:
        draft_parts.append(f"R{draft_round}")
    if draft_number:
        draft_parts.append(f"P{draft_number}")
    draft = " ".join(draft_parts)

    player = {
        "player_id": player_id,
        "name": row["DISPLAY_FIRST_LAST"],
        "position": row.get("POSITION") or "",
        "number": row.get("JERSEY") or "",
        "team_id": int(row["TEAM_ID"]) if row.get("TEAM_ID") else None,
        "team_name": row.get("TEAM_NAME") or "",
        "image": _player_headshot(player_id),
        "height": row.get("HEIGHT") or "",
        "weight": row.get("WEIGHT") or "",
        "country": row.get("COUNTRY") or "",
        "birthdate": (row.get("BIRTHDATE") or "").split("T")[0],
        "school": row.get("SCHOOL") or "",
        "draft": draft,
        "from_year": row.get("FROM_YEAR") or "",
        "to_year": row.get("TO_YEAR") or "",
        "stats": {
            "season": season_row.get("SEASON_ID", ""),
            "season_per_game": _stat_items_from_totals(season_row, per_game=True),
            "season_totals": _stat_items_from_totals(season_row, per_game=False),
            "career_per_game": _stat_items_from_totals(career_row, per_game=True),
            "career_totals": _stat_items_from_totals(career_row, per_game=False),
            "playoffs_season_per_game": _stat_items_from_totals(playoffs_season_row, per_game=True) if playoffs_season_row else [],
            "playoffs_season_totals": _stat_items_from_totals(playoffs_season_row, per_game=False) if playoffs_season_row else [],
            "playoffs_career_per_game": _stat_items_from_totals(playoffs_career_row, per_game=True) if playoffs_career_row else [],
            "playoffs_career_totals": _stat_items_from_totals(playoffs_career_row, per_game=False) if playoffs_career_row else [],
        },
    }

    override = _player_team_override(player_id)
    if override:
        player["team_id"] = int(override.get("team_id") or 0) or None
        player["team_name"] = str(override.get("team_name") or player.get("team_name") or "")
        override_number = str(override.get("number") or "").strip()
        if override_number:
            player["number"] = override_number

    team_primary, team_secondary = _team_palette(player.get("team_id"))
    player["team_primary"] = team_primary
    player["team_secondary"] = team_secondary
    pr, pg, pb = _hex_to_rgb(team_primary)
    sr, sg, sb = _hex_to_rgb(team_secondary)
    player["team_primary_rgb"] = f"{pr},{pg},{pb}"
    player["team_secondary_rgb"] = f"{sr},{sg},{sb}"
    player["flag_url"] = _country_flag_url(str(player.get("country") or ""))
    api_2k = _nba2kapi_get_player(str(player.get("name") or ""))
    player["twoK"] = _nba2k_payload(api_2k) if isinstance(api_2k, dict) else None
    player["badges"] = [] if player.get("twoK") else (_build_2k_badges(season_row) if season_row else [])

    if int(player_id) == 201939:
        if isinstance(player.get("badges"), list):
            for b in player["badges"]:
                if isinstance(b, dict) and b.get("key") == "shooting":
                    b["rating"] = 99
                    b["tier"] = "HOF"

        two_k = player.get("twoK")
        if isinstance(two_k, dict):
            groups = two_k.get("groups")
            if isinstance(groups, list):
                for g in groups:
                    if not isinstance(g, dict) or g.get("name") != "Outside Scoring":
                        continue
                    items = g.get("items")
                    if not isinstance(items, list):
                        continue
                    for it in items:
                        if not isinstance(it, dict):
                            continue
                        if it.get("key") in {"threePointShot", "midRangeShot", "freeThrow"}:
                            it["value"] = 99

    _cache_set(cache_key, player)
    return player


@app.route('/')
def home():
    try:
        sb = get_scoreboard()
        games = sb.get("scoreboard", {}).get("games", [])
    except Exception:
        games = []

    local_tz = datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    today_local = datetime.now(tz=local_tz).date()

    today_games: list[dict] = []
    next_games: list[dict] = []
    previous_games: list[dict] = []
    previous_games_cursor: str | None = None

    for g in games:
        game_item = _game_item_from_scoreboard_game(g, local_tz)
        if game_item["local_date"] and game_item["local_date"] == today_local.isoformat():
            today_games.append(game_item)
        else:
            next_games.append(game_item)

    try:
        sched_today = get_schedule_games_for_date(today_local, local_tz)
    except Exception:
        sched_today = []

    if sched_today:
        by_id: dict[str, dict] = {}
        for it in sched_today:
            gid = str(it.get("game_id") or "")
            if gid:
                by_id[gid] = it
        for it in today_games:
            gid = str(it.get("game_id") or "")
            if gid:
                by_id[gid] = it
        today_games = list(by_id.values())
        today_games.sort(key=lambda it: (0 if int(it.get("status_num") or 0) == 2 else 1 if int(it.get("status_num") or 0) == 1 else 2, int(it.get("local_ts") or 0)))

    if not today_games:
        next_games = get_upcoming_schedule_games(local_tz, limit=5)

    try:
        previous_games, previous_games_cursor = get_previous_games_page(local_tz, cursor=None, limit=12, max_days=210)
    except Exception:
        previous_games, previous_games_cursor = [], None

    return render_template(
        "home.html",
        games=today_games,
        next_games=next_games[:5],
        previous_games=previous_games,
        previous_games_cursor=previous_games_cursor,
        no_games=(len(today_games) == 0),
        news=get_latest_news(limit=8),
    )


@app.route("/api/previous-games")
def api_previous_games():
    cursor = (request.args.get("cursor") or "").strip() or None
    try:
        limit = int(request.args.get("limit") or 12)
    except Exception:
        limit = 12
    limit = max(1, min(limit, 30))

    local_tz = datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    games, next_cursor = get_previous_games_page(local_tz, cursor=cursor, limit=limit, max_days=210)
    html = render_template("_game_cards.html", games=games)
    return jsonify({"html": html, "next_cursor": next_cursor})


@app.route('/news/<news_id>')
def news_detail(news_id: str):
    item = get_news_item(news_id)
    if not item:
        return render_template("news_detail.html", item=None, error="News story is not available right now."), 404
    url = str(item.get("url") or "")
    if not url.startswith("https://www.nba.com/"):
        return render_template("news_detail.html", item=None, error="News story is not available right now."), 404
    summary = get_news_summary(news_id)
    summary_paragraphs = [p.strip() for p in summary.split("\n\n") if p.strip()] if summary else []
    return render_template("news_detail.html", item=item, error="", summary=summary, summary_paragraphs=summary_paragraphs)


@app.route('/scores')
def scores():
    date_str = (request.args.get("date") or "").strip()
    local_tz = datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    if date_str:
        try:
            selected_date = datetime.fromisoformat(date_str).date()
        except Exception:
            selected_date = datetime.now(tz=local_tz).date()
    else:
        selected_date = datetime.now(tz=local_tz).date()

    today = datetime.now(tz=local_tz).date()
    recent_dates = get_recent_game_dates(local_tz, limit=10, max_days=120)

    if not date_str:
        try:
            sb = get_scoreboard_for_date(today)
            today_games = (sb.get("scoreboard") or {}).get("games") or []
        except Exception:
            today_games = []
        if not today_games and recent_dates:
            try:
                selected_date = datetime.fromisoformat(str(recent_dates[0].get("date") or "")).date()
            except Exception:
                selected_date = today

    try:
        sched_items = get_schedule_games_for_date(selected_date, local_tz)
    except Exception:
        sched_items = []

    try:
        sb = get_scoreboard_for_date(selected_date)
        games = sb.get("scoreboard", {}).get("games", [])
    except Exception:
        games = []
    sb_items = [_game_item_from_scoreboard_game(g, local_tz) for g in games]

    by_id: dict[str, dict] = {}
    for it in sched_items:
        gid = str(it.get("game_id") or "")
        if gid:
            by_id[gid] = it
    for it in sb_items:
        gid = str(it.get("game_id") or "")
        if gid:
            by_id[gid] = it

    game_items = list(by_id.values()) if by_id else (sb_items or sched_items)
    game_items.sort(key=lambda it: (0 if int(it.get("status_num") or 0) == 2 else 1 if int(it.get("status_num") or 0) == 1 else 2, int(it.get("local_ts") or 0)))
    return render_template("scores.html", games=game_items, date=selected_date.isoformat(), recent_dates=recent_dates)

@app.route('/teams')
def teams():
    teams = get_teams_by_conference()
    return render_template('teams.html', teams=teams)

@app.route('/game/<game_id>')
def game_detail(game_id: str):
    try:
        game = build_game_detail(game_id)
        error = ""
    except Exception:
        game = None
        error = "Box score is not available yet for this game."
    return render_template("game_detail.html", game=game, error=error, game_id=game_id)

@app.route('/team/<int:team_id>')
def team_detail(team_id: int):
    try:
        team = get_team_detail(team_id)
    except Exception:
        return "Team not found", 404
    return render_template('team_detail.html', team=team)

@app.route('/player/<int:player_id>')
def player_detail(player_id: int):
    try:
        player = get_player_detail(player_id)
    except Exception:
        return "Player not found", 404
    local_tz = datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    player_previous_games: list[dict] = []
    player_previous_games_cursor: str | None = None
    if player.get("team_id"):
        try:
            player_previous_games, player_previous_games_cursor = get_team_previous_games_page(
                int(player["team_id"]), local_tz, cursor=None, limit=3, max_days=420
            )
        except Exception:
            player_previous_games, player_previous_games_cursor = [], None
    if player.get("team_id"):
        try:
            team = get_team_detail(int(player["team_id"]))
        except Exception:
            team = {"team_id": player["team_id"], "name": player.get("team_name", ""), "id": player["team_id"]}
    else:
        team = {"team_id": None, "name": "", "id": None}
    return render_template(
        'player_detail.html',
        player=player,
        team=team,
        player_previous_games=player_previous_games,
        player_previous_games_cursor=player_previous_games_cursor,
    )


@app.route("/api/player/<int:player_id>/previous-games")
def api_player_previous_games(player_id: int):
    cursor = (request.args.get("cursor") or "").strip() or None
    try:
        limit = int(request.args.get("limit") or 12)
    except Exception:
        limit = 12
    limit = max(1, min(limit, 30))

    local_tz = datetime.now().astimezone().tzinfo or ZoneInfo("UTC")
    try:
        player = get_player_detail(player_id)
    except Exception:
        return jsonify({"html": "", "next_cursor": None})

    team_id = player.get("team_id")
    if not team_id:
        return jsonify({"html": "", "next_cursor": None})

    games, next_cursor = get_team_previous_games_page(int(team_id), local_tz, cursor=cursor, limit=limit, max_days=420)
    html = render_template("_game_cards.html", games=games)
    return jsonify({"html": html, "next_cursor": next_cursor})

@app.route('/standings')
def standings():
    teams = get_teams_by_conference()
    return render_template('standings.html', teams=teams)


@app.route("/games")
def games():
    items: list[dict[str, str]] = []
    for g in VIDEO_GAMES:
        if str(g.get("menu_only") or "").strip() == "1":
            continue
        slug = str(g.get("slug") or "").strip()
        if not slug:
            continue
        items.append(
            {
                "slug": slug,
                "href": f"/games/{slug}",
                "title_key": str(g.get("title_key") or "").strip(),
                "subtitle_key": str(g.get("subtitle_key") or "").strip(),
                "thumb": str(g.get("thumb") or "").strip(),
            }
        )
    return render_template("games.html", games=items)


@app.route("/games/<slug>")
def game_play(slug: str):
    s = (slug or "").strip()
    if s == "basketball-stars":
        return redirect("/games/basketball-legends-2022")
    if s == "basketball-legends":
        return redirect("/games/basketball-legends-2022")
    picked: dict[str, str] | None = None
    for g in VIDEO_GAMES:
        if str(g.get("slug") or "").strip() == s:
            picked = g
            break
    if not picked:
        return "Game not found", 404

    provider = str(picked.get("provider") or "").strip()
    iframe_src = str(picked.get("iframe_src") or "").strip()
    if provider == "gamedistribution":
        gid = str(picked.get("provider_id") or "").strip()
        if gid:
            iframe_src = f"https://html5.gamedistribution.com/{gid}/?gd_sdk_referrer_url={request.url_root.rstrip('/')}/games/{s}"

    if provider == "internal" and s == "nba-trivia":
        return render_template("trivia_menu.html")

    return render_template(
        "game_play.html",
        game={
            "slug": s,
            "title_key": str(picked.get("title_key") or "").strip(),
            "subtitle_key": str(picked.get("subtitle_key") or "").strip(),
            "iframe_src": iframe_src,
            "thumb": str(picked.get("thumb") or "").strip(),
        },
    )


@app.route("/games/nba-trivia/alphabet")
def trivia_alphabet():
    return render_template("trivia_alphabet.html")


@app.route("/games/nba-trivia/number")
def trivia_number():
    return render_template("trivia_number.html")


@app.route("/api/trivia/alphabet/check", methods=["POST"])
def api_trivia_alphabet_check():
    body = request.get_json(silent=True) or {}
    letter = str(body.get("letter") or "").strip().upper()
    guess = str(body.get("guess") or "").strip()
    if not (letter and len(letter) == 1 and "A" <= letter <= "Z"):
        return jsonify({"ok": False, "reason": "bad_letter"})
    p = _guess_to_player(guess)
    if not p:
        return jsonify({"ok": False, "reason": "not_found"})
    first = str(p.get("first_name") or "")
    last = str(p.get("last_name") or "")
    starts = (first.upper().startswith(letter)) or (last.upper().startswith(letter))
    return jsonify(
        {
            "ok": bool(starts),
            "reason": "" if starts else "wrong_letter",
            "player_id": int(p.get("id") or 0),
            "name": str(p.get("full_name") or "").strip(),
            "first_name": first,
            "last_name": last,
        }
    )


@app.route("/api/trivia/number/check", methods=["POST"])
def api_trivia_number_check():
    try:
        body = request.get_json(silent=True) or {}
        guess = str(body.get("guess") or "").strip()
        try:
            number = int(body.get("number"))
        except Exception:
            number = -1
        if number < 0 or number > 99:
            app.logger.info("trivia_number_fail bad_number guess=%r number=%r", guess, body.get("number"))
            return jsonify({"ok": False, "reason": "bad_number"})

        p = _guess_to_player(guess)
        if not p:
            app.logger.info("trivia_number_fail not_found guess=%r number=%s", guess, number)
            return jsonify({"ok": False, "reason": "not_found"})

        pid = int(p.get("id") or 0)
        name = str(p.get("full_name") or "").strip()
        nn = _norm_name(name)
        legends = _TRIVIA_LEGEND_NUMBERS.get(int(number)) or []
        legends_norm = {_norm_name(nm) for nm in legends}
        ok = nn in legends_norm
        used_fallback = False
        current_jersey: int | None = None

        if not ok and bool(p.get("is_active")) and pid:
            current_jersey = _player_current_jersey_number(pid)
            if isinstance(current_jersey, int) and current_jersey == int(number):
                ok = True
                used_fallback = True

        if not ok:
            app.logger.info(
                "trivia_number_fail wrong_number guess=%r number=%s player_id=%s player=%r expected=%r current_jersey=%r",
                guess,
                number,
                pid,
                name,
                legends,
                current_jersey,
            )
        elif used_fallback:
            app.logger.info(
                "trivia_number_ok fallback guess=%r number=%s player_id=%s player=%r current_jersey=%r",
                guess,
                number,
                pid,
                name,
                current_jersey,
            )

        return jsonify(
            {
                "ok": bool(ok),
                "reason": "" if ok else "wrong_number",
                "player_id": pid,
                "name": name,
                "number": number,
                "method": "current_jersey" if used_fallback else "curated",
            }
        )
    except Exception:
        app.logger.exception("trivia_number_error")
        return jsonify({"ok": False, "reason": "server_error"})

if __name__ == '__main__':
    port = int(os.getenv("PORT", "907"))
    debug = os.getenv("FLASK_DEBUG", "").strip().lower() in {"1", "true", "yes", "on"}
    app.run(debug=debug, host='0.0.0.0', port=port)
