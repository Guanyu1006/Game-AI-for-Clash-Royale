"""Audit pinned human replays, deduplicate whole matches, and prioritize diverse expert cohorts."""

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from functools import lru_cache
import hashlib
import json
import re

import pyarrow as pa
import pyarrow.parquet as pq


from .paths import CORPUS_ROOT as ROOT
SEATS = ("team", "opponent")
BUILDINGS = set("bomb-tower cannon elixir-collector furnace goblin-cage goblin-drill goblin-hut inferno-tower mortar tesla tombstone x-bow".split())
SPELLS = set("arrows barbarian-barrel earthquake fireball freeze giant-snowball goblin-barrel goblin-curse graveyard lightning poison rage rocket royal-delivery the-log tornado vines void zap".split())
STYLE_CARDS = {
    "hog_cycle": {"hog-rider"}, "royal_hogs": {"royal-hogs"}, "royal_giant": {"royal-giant"},
    "graveyard": {"graveyard"}, "bait": {"goblin-barrel", "skeleton-barrel"}, "lava": {"lava-hound"},
    "golem": {"golem", "elixir-golem"}, "bridge_pressure": {"battle-ram", "ram-rider", "bandit", "boss-bandit"},
    "siege": {"x-bow", "mortar"}, "miner_control": {"miner"}, "balloon": {"balloon"}, "drill": {"goblin-drill"},
    "giant": {"giant", "goblin-giant", "royal-giant", "minion-giant", "electro-giant"},
    "split_lane": {"royal-recruits", "three-musketeers"},
}
SCHEMA = pa.schema([
    ("source", pa.string()), ("file", pa.string()), ("row", pa.int32()), ("replay_tag", pa.string()),
    ("match_signature", pa.string()), ("mode", pa.string()), ("league", pa.string()),
    ("challenge_wins_after", pa.int16()), ("result", pa.string()), ("duration", pa.float32()),
    ("events", pa.int16()), ("team_plays", pa.int16()), ("opponent_plays", pa.int16()),
    ("abilities", pa.int16()), ("bad_placements", pa.int16()), ("engaged_by_30", pa.bool_()),
    ("plays_30_60", pa.int16()), ("buildings_30_60", pa.int16()), ("spells_30_60", pa.int16()),
    ("replies_within_2s_30_60", pa.int16()), ("overtime_plays", pa.int16()),
    ("team_deck", pa.list_(pa.string())), ("opponent_deck", pa.list_(pa.string())),
    ("team_tower", pa.string()), ("opponent_tower", pa.string()), ("styles", pa.list_(pa.string())),
    ("heldout_deck", pa.bool_()), ("priority_cohort", pa.string()),
])


@lru_cache(maxsize=512)
def base_card(name):
    name = name.lower().split(" (", 1)[0].replace(".", "").replace("’", "").replace("'", "")
    return re.sub(r"-(?:ev[0-9]+|hero|evolution)$", "", re.sub(r"[^a-z0-9]+", "-", name).strip("-"))


def deck_key(deck):
    return tuple(sorted(base_card(card) for card in deck))


def indexed(row, label, file, line, excluded):
    payload = json.loads(row["payload_json"])
    events = payload["events"]
    tag = row["replay_tag"]
    if payload["source"]["replay_tag"] != tag or len(events) != row["event_count"]:
        raise ValueError("source_count_or_id")
    battle = payload["battle"]
    players = [battle[side]["players"] for side in SEATS]
    if any(len(side) != 1 for side in players):
        raise ValueError("outside_1v1")
    players = [side[0] for side in players]
    decks = [sorted(c["card_key"] for c in p["deck"]) for p in players]
    base = [deck_key(deck) for deck in decks]
    towers = [p.get("tower_card", {}).get("card_key") for p in players]
    if any(len(deck) != 8 or len(set(deck)) != 8 or not all(deck) for deck in base) or not all(towers):
        raise ValueError("incomplete_deck_or_tower")

    plays = [0, 0]
    first = [None, None]
    signatures = [[], []]
    placements_bad = abilities = midgame = buildings = spells = replies = overtime = 0
    prev_seat, prev_tick = None, -1
    play_pairs = []
    for event in events:
        side, tick, kind = event["side"], event["replay_tick_20hz"], event["kind"]
        if side not in SEATS or not isinstance(tick, int) or tick < 0:
            raise ValueError("invalid_side_or_tick")
        seat = SEATS.index(side)
        if kind == "activate_ability":
            signatures[seat].append((tick, "!ability"))
            abilities += 1
            continue
        if kind != "play_card" or not event.get("card_key"):
            raise ValueError("unknown_play_kind_or_card")
        key = base_card(event["card_key"])
        signatures[seat].append((tick, key))
        plays[seat] += 1
        first[seat] = tick if first[seat] is None else min(first[seat], tick)
        coord = (event.get("coordinates") or {}).get("native_world_units") or {}
        x, y = coord.get("x"), coord.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)) or not (0 <= x < 18000 and 0 <= y < 32000):
            placements_bad += 1
        if 600 <= tick < 1200:
            midgame += 1
            buildings += key in BUILDINGS
            spells += key in SPELLS
        overtime += tick >= 3600
        if 560 <= tick < 1200:
            play_pairs.append((tick, seat))
    for tick, seat in sorted(play_pairs):
        replies += 600 <= tick and prev_seat is not None and seat != prev_seat and 0 < tick - prev_tick <= 40
        prev_seat, prev_tick = seat, tick

    if not all(plays):
        raise ValueError("missing_playing_side")
    crowns = [row["team_crowns"], row["opponent_crowns"]]
    if any(c not in range(4) for c in crowns):
        raise ValueError("invalid_crown_count")
    sides = sorted((decks[i], towers[i], crowns[i], sorted(signatures[i])) for i in range(2))
    sig = hashlib.blake2b(json.dumps(sides, separators=(",", ":")).encode(), digest_size=20).hexdigest()
    league, challenge = row.get("ranked_league"), row.get("challenge_wins_after")
    group = "ultimate_champion" if league == "Ultimate Champion" else None
    if isinstance(challenge, int) and 10 <= challenge <= 12:
        group = "grand_challenge_10_to_12"
    engaged = all(t is not None and t < 600 for t in first)
    duration = ((payload.get("replay") or {}).get("duration") or {}).get("timeline_seconds")
    held = any(key in excluded for key in base)
    styles = sorted(style for style, cards in STYLE_CARDS.items() if any(cards.intersection(deck) for deck in base))
    priority = group if duration and duration > 15 and min(plays) >= 5 and not placements_bad and not held else None
    return {
        "source": label, "file": file, "row": line, "replay_tag": tag, "match_signature": sig,
        "mode": row["game_mode"], "league": league, "challenge_wins_after": challenge,
        "result": row["result"], "duration": duration, "events": len(events),
        "team_plays": plays[0], "opponent_plays": plays[1], "abilities": abilities,
        "bad_placements": placements_bad, "engaged_by_30": engaged, "plays_30_60": midgame,
        "buildings_30_60": buildings, "spells_30_60": spells, "replies_within_2s_30_60": replies,
        "overtime_plays": overtime, "team_deck": decks[0], "opponent_deck": decks[1],
        "team_tower": towers[0], "opponent_tower": towers[1], "styles": styles,
        "heldout_deck": held, "priority_cohort": priority,
    }


def shard_scan(task):
    label, path, excluded = task
    folder = ROOT / "index-parts" / label
    destination = folder / path.name
    temp = destination.with_suffix(".part")
    stats = Counter()
    offset = 0
    file = path.relative_to(ROOT).as_posix()
    with pq.ParquetWriter(temp, SCHEMA, compression="zstd") as output:
        for batch in pq.ParquetFile(path).iter_batches(batch_size=256):
            indexed_batch = []
            for line, row in enumerate(batch.to_pylist(), offset):
                stats["rows"] += 1
                stats["source_events"] += row["event_count"]
                try:
                    indexed_batch.append(indexed(row, label, file, line, excluded))
                except (KeyError, TypeError, ValueError, AttributeError) as error:
                    why = str(error)
                    stats["drop_" + why if re.fullmatch("[a-z0-9_]+", why) else "drop_bad_payload"] += 1
            output.write_table(pa.Table.from_pylist(indexed_batch, schema=SCHEMA))
            offset += batch.num_rows
    temp.replace(destination)
    return label, destination, stats


def select(rows, limit):
    # Stable, reproducible ordering and a cap on common complete deck combinations.
    by_match, by_deck = Counter(), Counter()
    selected = []
    priority = (
        sorted((row for row in rows if row["priority_cohort"] == "grand_challenge_10_to_12"),
               key=lambda row: row["match_signature"]),
        sorted((row for row in rows if row["priority_cohort"] == "ultimate_champion"
                and row["engaged_by_30"] and row["plays_30_60"]),
               key=lambda row: row["match_signature"]),
        sorted(rows, key=lambda row: row["match_signature"]),
    )
    targets = (min(750, limit // 8), (limit * 3) // 4, limit)
    used = set()
    for candidates, target in zip(priority, targets):
        for row in candidates:
            if len(selected) >= target:
                break
            uid = row["match_signature"]
            if uid in used:
                continue
            decks = (tuple(row["team_deck"] + [row["team_tower"]]), tuple(row["opponent_deck"] + [row["opponent_tower"]]))
            match = tuple(sorted(decks))
            if by_match[match] >= 2 or any(by_deck[d] >= 64 for d in decks):
                continue
            used.add(uid)
            selected.append(row)
            by_match[match] += 1
            by_deck.update(decks)
    return selected


def coverage(rows):
    decks, matchups, cards, styles, towers, groups, scenes = set(), set(), set(), Counter(), set(), Counter(), Counter()
    total = 0
    for row in rows:
        total += 1
        a, b = (tuple(row[f"{seat}_deck"] + [row[f"{seat}_tower"]]) for seat in SEATS)
        decks.update((a, b))
        cards.update(base_card(c) for c in (*row["team_deck"], *row["opponent_deck"]))
        towers.update((row["team_tower"], row["opponent_tower"]))
        matchups.add(tuple(sorted((a, b))))
        styles.update(row["styles"])
        groups[row["priority_cohort"] or row["league"] or row["mode"]] += 1
        scenes.update({key: int(bool(row[key])) for key in ("engaged_by_30", "plays_30_60", "buildings_30_60", "spells_30_60",
                                                              "replies_within_2s_30_60", "overtime_plays", "heldout_deck")})
    return {"games": total, "complete_decks": len(decks), "complete_deck_matchups": len(matchups),
            "base_cards": len(cards), "tower_troops": sorted(towers), "style_signals": dict(styles),
            "group_counts": dict(groups), "scenes": dict(scenes)}


def run(workers, count):
    held_path = ROOT / "frozen-decks.json"
    if not held_path.is_file():
        held_path = ROOT / "human" / held_path.name
    old = json.loads(held_path.read_text(encoding="utf8"))
    withheld = frozenset(deck_key(row["cards"]) for row in old["evaluation_base_decks"])
    source_stats = {"nov15": Counter(), "original": Counter()}
    tasks = []
    for label in source_stats:
        folder = ROOT / "raw" / label
        receipt = json.loads((folder / "download-receipt.json").read_text(encoding="utf8"))
        if receipt["failed"]:
            raise ValueError("Upstream acquisition is incomplete")
        (ROOT / "index-parts" / label).mkdir(parents=True, exist_ok=True)
        tasks += [(label, folder / file, withheld) for file in receipt["verified"] if file.startswith("replays/")]
    parts = []
    with ProcessPoolExecutor(max_workers=workers) as pool:
        for label, path, counts in pool.map(shard_scan, tasks, chunksize=1):
            parts.append((label, path))
            source_stats[label].update(counts)
            if len(parts) % 8 == 0 or len(parts) == len(tasks):
                print(f"{len(parts)}/{len(tasks)} replay shards audited", flush=True)
    keys, tags = {}, set()
    shortlist = []
    final_temp = ROOT / "human-replay-index.tmp"
    with pq.ParquetWriter(final_temp, SCHEMA, compression="zstd") as final:
        for label, part in parts:
            for batch in pq.ParquetFile(part).iter_batches(batch_size=1024):
                kept = []
                for row in batch.to_pylist():
                    tag, sig = (label, row["replay_tag"]), row["match_signature"]
                    if tag in tags or sig in keys:
                        why = "duplicate_cross_release" if sig in keys and keys[sig] != label else "duplicate_within_release"
                        source_stats[label][why] += 1
                        continue
                    tags.add(tag)
                    keys[sig] = label
                    kept.append(row)
                    source_stats[label]["unique_indexed"] += 1
                    source_stats[label]["indexed_events"] += row["events"]
                    if row["priority_cohort"]:
                        shortlist.append(row)
                final.write_table(pa.Table.from_pylist(kept, schema=SCHEMA))
    index = ROOT / "human-replay-index.parquet"
    final_temp.replace(index)
    priority = select(shortlist, count)
    pq.write_table(pa.Table.from_pylist(priority, schema=SCHEMA), ROOT / f"human-priority-{count}.parquet", compression="zstd")
    rows = (row for batch in pq.ParquetFile(index).iter_batches(batch_size=4096) for row in batch.to_pylist())
    report = {
        "sources": {label: dict(counts) for label, counts in source_stats.items()},
        "all_indexed": coverage(rows),
        "rank_verified_candidate_pool": coverage(shortlist),
        "priority_selection": coverage(priority),
        "frozen_eval_base_decks_distinct": len(withheld),
        "dedup_rule": "whole match: side-swap invariant eight cards/forms, tower, crowns and ordered 20 Hz card/ability calls",
        "scene_rule": "observed commands. Quick replies are opposite-seat plays 1–40 ticks apart; purpose and success remain unlabelled.",
        "deck_count_rule": "unordered eight card identities with forms and tower troop; card levels are still in raw payload",
        "index_rule": "file and zero-based replay-table row point to the full source payload",
    }
    (ROOT / "human-audit.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
    print(json.dumps(report, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--priority-count", type=int, default=12_000)
    args = p.parse_args()
    run(args.workers, args.priority_count)
