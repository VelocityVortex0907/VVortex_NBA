from __future__ import annotations

import json
import os
import re
import sys
import time
import html as _html

import requests
from nba_api.stats.static import teams as static_teams
from nba_api.stats.endpoints import commonteamroster


NBA_CDN_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Referer": "https://www.nba.com/",
}


_QID_CACHE: dict[int, str] = {}


def _wikidata_qid_for_player_id(player_id: int) -> str:
    try:
        pid = int(player_id or 0)
    except Exception:
        pid = 0
    if not pid:
        return ""
    cached = _QID_CACHE.get(pid)
    if cached is not None:
        return cached
    try:
        query = f'SELECT ?item WHERE {{ ?item wdt:P3647 "{pid}" . }} LIMIT 1'
        res = requests.get(
            "https://query.wikidata.org/sparql",
            params={"format": "json", "query": query},
            headers={
                "Accept": "application/sparql-results+json",
                "User-Agent": NBA_CDN_HEADERS["User-Agent"],
            },
            timeout=10,
        )
        if res.status_code != 200:
            _QID_CACHE[pid] = ""
            return ""
        data = res.json()
        bindings = (((data.get("results") or {}).get("bindings")) or [])
        item = (((bindings[0] if bindings else {}).get("item")) or {}).get("value")
        qid = str(item or "").rstrip("/").split("/")[-1]
        _QID_CACHE[pid] = qid
        return qid
    except Exception:
        return ""


def _wikidata_label_from_qid(qid: str, lang_code: str) -> str:
    qid = (qid or "").strip()
    if not qid or lang_code not in {"zh-hans", "zh-hant"}:
        return ""
    ent = requests.get(
        "https://www.wikidata.org/w/api.php",
        headers={"User-Agent": NBA_CDN_HEADERS["User-Agent"]},
        params={"action": "wbgetentities", "format": "json", "ids": qid, "props": "labels|sitelinks", "languages": f"{lang_code}|zh"},
        timeout=10,
    ).json()
    entity = ((ent.get("entities") or {}).get(qid) or {})
    labels = (entity.get("labels") or {})
    label = str(((labels.get(lang_code) or {}).get("value") or "")).strip()
    if not label:
        label = str(((labels.get("zh") or {}).get("value") or "")).strip()
        if label:
            label = _zh_wiki_variant_title(label, lang_code)
    if not label:
        sitelinks = entity.get("sitelinks") or {}
        zh_title = str((((sitelinks.get("zhwiki") or {}).get("title")) or "")).strip()
        if zh_title:
            label = _zh_wiki_variant_title(zh_title, lang_code)
    return label


def _wikidata_label(english_name: str, lang_code: str, player_id: int | None = None) -> str:
    name = (english_name or "").strip()
    if not name or lang_code not in {"zh-hans", "zh-hant"}:
        return ""
    try:
        pid = int(player_id or 0)
    except Exception:
        pid = 0
    if pid:
        qid = _wikidata_qid_for_player_id(pid)
        if qid:
            label = _wikidata_label_from_qid(qid, lang_code)
            if label:
                return label
    search = requests.get(
        "https://www.wikidata.org/w/api.php",
        headers={"User-Agent": NBA_CDN_HEADERS["User-Agent"]},
        params={"action": "wbsearchentities", "format": "json", "language": "en", "search": name, "limit": 5},
        timeout=10,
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
        return ""
    return _wikidata_label_from_qid(qid, lang_code)


def _zh_wiki_variant_title(title: str, variant: str) -> str:
    raw = (title or "").strip()
    v = (variant or "").strip().lower()
    if not raw or v not in {"zh-hans", "zh-hant"}:
        return raw
    try:
        res = requests.get(
            "https://zh.wikipedia.org/w/api.php",
            headers={"User-Agent": NBA_CDN_HEADERS["User-Agent"]},
            params={
                "action": "parse",
                "format": "json",
                "page": raw,
                "prop": "displaytitle",
                "variant": v,
            },
            timeout=10,
        )
        if res.status_code != 200:
            return raw
        obj = res.json()
        display = str(((obj.get("parse") or {}).get("displaytitle") or "")).strip()
        text = _html.unescape(re.sub(r"<[^>]+>", "", display)).strip()
        return text or raw
    except Exception:
        return raw


def _player_names_path(code: str) -> str:
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, "i18n", f"player_names_{code}.json")


def _load_existing(path: str) -> dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        return {str(k): str(v) for k, v in (obj or {}).items()}
    except Exception:
        return {}


def _save(path: str, obj: dict[str, str]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)


def main() -> int:
    code = (sys.argv[1] if len(sys.argv) > 1 else "zh-Hans").strip()
    if code not in {"zh-Hans", "zh-Hant"}:
        print("Usage: python3 tools/build_player_names.py [zh-Hans|zh-Hant] [team_id(optional)] [max_new(optional)] [delay_seconds(optional)]")
        return 2
    lang_code = "zh-hans" if code == "zh-Hans" else "zh-hant"

    team_filter = None
    if len(sys.argv) > 2 and (sys.argv[2] or "").strip():
        try:
            team_filter = int(sys.argv[2])
        except Exception:
            team_filter = None

    max_new = 0
    if len(sys.argv) > 3 and (sys.argv[3] or "").strip():
        try:
            max_new = max(0, int(sys.argv[3]))
        except Exception:
            max_new = 0

    delay = 0.6
    if len(sys.argv) > 4 and (sys.argv[4] or "").strip():
        try:
            delay = max(0.0, float(sys.argv[4]))
        except Exception:
            delay = 0.6

    out_path = _player_names_path(code)
    mapping = _load_existing(out_path)

    teams = static_teams.get_teams()
    team_ids = sorted({int(t["id"]) for t in teams})

    total = 0
    added = 0
    print(f"building: lang={code} output={out_path} teams={len(team_ids)}")
    for tid in team_ids:
        if team_filter and tid != team_filter:
            continue
        data = commonteamroster.CommonTeamRoster(team_id=tid).get_dict()
        rs = next(rs for rs in data["resultSets"] if rs["name"] == "CommonTeamRoster")
        headers = rs["headers"]
        rows = [dict(zip(headers, r)) for r in rs["rowSet"]]
        for r in rows:
            pid = str(int(r["PLAYER_ID"]))
            name = str(r.get("PLAYER") or "").strip()
            total += 1
            if pid in mapping and mapping[pid]:
                continue
            if not name:
                continue
            try:
                label = _wikidata_label(name, lang_code, int(pid))
            except Exception:
                label = ""
            if label:
                mapping[pid] = label
                added += 1
                if added % 20 == 0:
                    _save(out_path, mapping)
                    print(f"progress: total={total} saved={len(mapping)} newly_added={added}")
            if max_new and added >= max_new:
                _save(out_path, mapping)
                print(f"done: total={total} saved={len(mapping)} newly_added={added} -> {out_path}")
                return 0
            time.sleep(delay)
        _save(out_path, mapping)
        print(f"team_done: team_id={tid} total={total} saved={len(mapping)} newly_added={added}")

    _save(out_path, mapping)
    print(f"done: total={total} saved={len(mapping)} newly_added={added} -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
