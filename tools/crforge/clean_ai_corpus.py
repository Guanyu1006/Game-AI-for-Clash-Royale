"""Build a base v2 index from matches with no failed command or entity overflow."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path

from .paths import CORPUS_ROOT


def clean_index(source):
    data = source.read_bytes()
    manifest = json.loads(data)
    groups = defaultdict(list)
    for row in manifest["tracks"]:
        groups[row["split"], row["game"]].append(row)

    flags = ("deployment_refusals", "ability_refusals", "engine_entity_overflow_steps")
    selected = defaultdict(list)
    for (split, game), rows in groups.items():
        if len(rows) != 2 or {row["seat"] for row in rows} != {0, 1}:
            raise ValueError(f"Missing or duplicate seat for {game}")
        if not any(row[flag] for row in rows for flag in flags):
            selected[split].append(rows)

    tracks, quality = [], {}
    for split in ("train", "validation"):
        clean = sorted(selected[split], key=lambda seats: (seats[0]["ordinal"], seats[0]["game"]))
        # The existing trainer reads a budget expressed as an even number of whole games.
        chosen = clean[:len(clean) - len(clean) % 2] if split == "train" else clean
        if not chosen:
            raise ValueError(f"No eligible whole games in {split}")
        rows = [dict(row, source_ordinal=row["ordinal"], ordinal=i // 2)
                for i, seats in enumerate(chosen) for row in sorted(seats, key=lambda item: item["seat"])]
        tracks.extend(rows)
        quality[split] = {
            "games": len(chosen), "unused_clean_games": len(clean) - len(chosen),
            "decks": len({deck for row in rows for deck in row["decks"]}),
            "matchups": len({tuple(sorted(row["decks"])) for row in rows}),
            "positions": sum(row["positions"] for row in rows),
            "actions": sum(row["actions"] for row in rows),
            "seats_by_teacher": dict(Counter(row["teacher"] for row in rows)),
        }
    return dict(manifest, tracks=tracks, prefix_games=quality["train"]["games"], quality=quality,
                verified_games={split: row["games"] for split, row in quality.items()},
                source_index_sha256=hashlib.sha256(data).hexdigest(),
                quality_filter="No delayed deployment refusal, ability refusal or entity overflow in either seat")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=CORPUS_ROOT / "ai-novel")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = clean_index(args.corpus / "cache/index.json")
    with args.out.open("x", encoding="utf8") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")
    print(json.dumps(result["quality"]))


if __name__ == "__main__":
    main()
