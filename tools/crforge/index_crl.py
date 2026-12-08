"""Index publicly listed CRL 2026 match results, deck lists, and broadcast timestamps."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import unescape
import json
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from urllib.robotparser import RobotFileParser


from .paths import CORPUS_ROOT as ROOT
SITE = "https://istlesports.com"
AGENT = "RoyaleLab replay index (non-commercial research)"
TOUR = re.compile(r"^/clashroyale/match/crl-2026-(world-finals|last-chance-qualifier|lcq|s[1-5]|season-[1-5])[-/]")
TAG = re.compile(r"<[^>]+>")
RATE_LOCK = threading.Lock()
NEXT_REQUEST = 0.0


def get(path):
    global NEXT_REQUEST
    with RATE_LOCK:
        time.sleep(max(0, NEXT_REQUEST - time.monotonic()))
        NEXT_REQUEST = time.monotonic() + 0.52
    try:
        with urlopen(Request(SITE + path, headers={"User-Agent": AGENT}), timeout=12) as response:
            return response.read().decode("utf8")
    except OSError:
        curl = shutil.which("curl.exe") or shutil.which("curl")
        if not curl:
            raise
        result = subprocess.run([curl, "-fsSL", "--max-time", "15", "--user-agent", AGENT, SITE + path], capture_output=True)
        if result.returncode:
            raise OSError(f"The public match page returned curl exit {result.returncode}")
        return result.stdout.decode("utf8")


def plain(text):
    return " ".join(unescape(TAG.sub(" ", text)).split())


def series(path, markup):
    title = plain(re.search(r"<title>(.*?)</title>", markup, re.S).group(1))
    pair = re.fullmatch(r"(.+?)\s+(\d+)\s*[–—-]\s*(\d+)\s+(.+)", title.split(" · ")[0])
    if not pair:
        raise ValueError("Can't validate series score")
    players = [pair[1], pair[4]]
    score = [int(pair[2]), int(pair[3])]
    group = TOUR.match(path)[1]
    if group == "lcq":
        group = "last-chance-qualifier"
    table = re.search(r'<table\s+class="gt"[^>]*>.*?<tbody>(.*?)</tbody>', markup, re.S)
    if not table:
        raise ValueError("Missing game-level table")
    coverage = []
    decks_start = markup.find("<h2>Decks played</h2>")
    if decks_start >= 0:
        decks_html = markup[decks_start:markup.index("</section>", decks_start)]
        for chunk in decks_html.split('<div class="mv-sd-row">')[1:]:
            cards = [unescape(card) for card in re.findall(r'<span class="mv-ch" title="([^"]+)"', chunk)]
            coverage.append([cards[:8], cards[8:16]] if len(cards) == 16 else [None, None])
    games = []
    for index, line in enumerate(re.findall(r"<tr[^>]*>(.*?)</tr>", table[1], re.S), 1):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", line, re.S)
        if len(cells) != 4 or plain(cells[0]) != f"Game {index}":
            raise ValueError("Game numbering or columns differ")
        winner = plain(cells[1])
        if winner not in players:
            raise ValueError(f"Unexpected winner {winner}")
        towers = re.split(r"\s*[·•]\s*", plain(cells[2]))
        link = re.search(r'href="([^"]+)"', cells[3])
        video = unescape(link[1]) if link else None
        url = urlsplit(video) if video else None
        if url and url.hostname not in ("youtu.be", "www.youtube.com", "youtube.com", "www.twitch.tv", "twitch.tv"):
            video = None
            url = None
        seconds = parse_qs(url.query).get("t", [""])[0].rstrip("s") if url else ""
        games.append({"game": index, "winner": winner, "towers": towers if len(towers) == 2 else [None, None],
                      "decks": coverage[index - 1] if index <= len(coverage) else [None, None],
                      "broadcast_url": video, "start_seconds": int(seconds) if seconds.isdecimal() else None})
    if [sum(game["winner"] == p for game in games) for p in players] != score:
        raise ValueError("Per-game winners disagree with the series score")
    return {"event": group, "series_url": SITE + path, "players": players, "score": score, "games": games}


def run():
    robots = RobotFileParser(f"{SITE}/robots.txt")
    try:
        robots.parse(get("/robots.txt").splitlines())
    except OSError as error:
        raise RuntimeError("Could not verify access to the public match index") from error
    markup = get("/clashroyale/live/")
    paths = sorted({unescape(url) for url in re.findall(r'href="(/clashroyale/match/[^"#?]*)"', markup)
                    if TOUR.match(url)})
    if not paths:
        raise RuntimeError("No CRL 2026 matches were discovered")
    ROOT.mkdir(parents=True, exist_ok=True)
    dest = ROOT / "crl-2026-index.json"
    prior = json.loads(dest.read_text(encoding="utf8")) if dest.is_file() else {}
    records = [row for row in prior.get("series", []) if urlsplit(row["series_url"]).path in paths]
    checked = {urlsplit(row["series_url"]).path for row in records}
    rejects = {path: why for path, why in prior.get("rejected", {}).items() if why == "Missing game-level table"}
    candidates = set(paths) - checked - rejects.keys()
    eligible = [path for path in sorted(candidates) if robots.can_fetch(AGENT, SITE + path)]
    rejects.update({path: "robots.txt" for path in candidates - set(eligible)})
    print(f"Found {len(paths)} listed series", flush=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = {pool.submit(get, path): path for path in eligible}
        for job in as_completed(jobs):
            path = jobs[job]
            try:
                records.append(series(path, job.result()))
            except (OSError, ValueError, AttributeError) as exc:
                rejects[path] = str(exc)
    records.sort(key=lambda row: row["series_url"])
    games = [game for row in records for game in row["games"]]
    result = {
        "source": f"{SITE}/clashroyale/live/",
        "source_credit": "ISTL Esports / Liquipedia (CC BY-SA 3.0). Broadcast links point to Clash Royale Esports.",
        "source_license_url": "https://creativecommons.org/licenses/by-sa/3.0/",
        "scope": "Game results, decks, tower troops and video timestamps",
        "official_event": "https://event.supercell.com/clashroyale/en/live",
        "series_count": len(records), "game_count": len(games),
        "per_event": dict(Counter(row["event"] for row in records)),
        "players": sorted({p for row in records for p in row["players"]}),
        "games_with_two_decks": sum(all(game["decks"]) for game in games),
        "games_with_video_timestamp": sum(game["start_seconds"] is not None for game in games),
        "rejected": rejects, "series": records,
    }
    dest.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("series", "players", "rejected")}, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    run()
