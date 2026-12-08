"""Check a saved league trial without its bots, optionally replaying every match in crforge."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--pool", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, help="also verify the delivered checkpoint bytes")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--install", type=Path, default=Path("src/crforge/env/build/install/env"))
    parser.add_argument("--tables", type=Path, default=Path("cache/game/tables/16.635.8"))
    args = parser.parse_args()
    plan = read(args.run / "protocol.json")
    result = read(args.run / "results.json")
    lock = read(args.run / "selection-before-test.json")
    require(sha(args.pool) == plan["pool_sha256"], "Deck pool changed")
    for name, expected in plan["source_sha256"].items():
        require(sha(Path(__file__).with_name(name)) == expected, f"Frozen source differs: {name}")
    require((lock["round"], lock["sha256"]) == (result["selected_round"], result["sha256"]),
            "Selected checkpoint differs between validation and test")
    if args.checkpoint:
        require(sha(args.checkpoint) == lock["sha256"], "Delivered checkpoint differs")
    pool = read(args.pool)
    if isinstance(pool, dict):
        pool = pool["decks"]
    partitions = {i: split for split, ids in plan["splits"].items() for i in ids}
    require(len(partitions) == len(pool) == sum(map(len, plan["splits"].values())), "Split overlaps")
    where = {}
    for row in pool:
        deck = row["crforge"]
        key = (tuple(sorted(zip(deck["cards"], deck["forms"]))), deck["tower"])
        split = partitions[row["id"]]
        require(where.setdefault(key, split) == split, "Equivalent decks cross splits")

    phases = {"r1": ("r1", "train"), "r2": ("r2", "train"),
              "validation-r1": ("validation", "validation"), "validation-r2": ("validation", "validation"),
              "test-parent": ("test", "test"), "test-candidate": ("test", "test")}
    stats, matches = {}, []
    for phase, (fixture_id, split) in phases.items():
        scheduled = {g["game"]: g for g in plan["fixtures"][fixture_id]}
        lines = (args.run / phase / "games.jsonl").read_text(encoding="utf-8").splitlines()
        rows = [json.loads(line) for line in lines if line.strip()]
        require(len(rows) == len(scheduled) and {r["game"] for r in rows} == scheduled.keys(),
                f"Missing or duplicate games: {phase}")
        pairs, outcomes = defaultdict(list), defaultdict(Counter)
        counts = Counter(games=len(rows), valid=0, decisions=0, late=0, non_wait=0)
        clean = {}
        for row in rows:
            fixture = scheduled[row["game"]]
            require(all(row[k] == fixture[k] for k in ("matchup", "decks", "seats", "seed")),
                    f"Fixture mismatch in {phase}/{row['game']}")
            require(all(partitions[i] == split for i in row["decks"]), f"Wrong deck split: {phase}")
            require(row["deadline_ms"] == (None if split == "train" else 250), "Wrong decision deadline")
            pairs[row["matchup"]].append(row)
            seat = row["seats"].index("agent")
            opponent = row["seats"][1 - seat]
            n = row["decisions"][seat]
            counts.update(decisions=n, late=row["late"][seat], non_wait=len(row["actions"][seat]))
            valid = (row["result"] in ("seat0", "seat1", "draw") and not row["fault"] and
                     not row["truncated"] and not any(row["illegal"]) and not any(row["bot_errors"]))
            if valid:
                counts["valid"] += 1
                outcome = "draws" if row["result"] == "draw" else (
                    "wins" if row["result"] == f"seat{seat}" else "losses")
                outcomes[opponent][outcome] += 1
                if not any(row["late"]):
                    clean[row["game"]] = n + 1  # each game's untimed first decision is trained too
            matches.append((phase, row))
        for pair in pairs.values():
            require(len(pair) == 2 and pair[0]["seats"] == pair[1]["seats"][::-1] and
                    pair[0]["seed"] == pair[1]["seed"] and pair[0]["decks"] == pair[1]["decks"],
                    f"Invalid seat swap: {phase}")
        if split == "train":
            receipt = read(args.run / f"{phase}-train.json")
            require(set(receipt["games"]) == clean.keys() and receipt["decisions"] == sum(clean.values()),
                    f"Training receipt differs: {phase}")
        if split == "test":
            published = result[phase.removeprefix("test-")]
            for rival, tally in outcomes.items():
                require(all(tally[k] == published[rival][k] for k in ("wins", "draws", "losses")),
                        f"Score differs: {phase}/{rival}")
        stats[phase] = {**counts, "matchups": len(pairs)}

    audit = {"checkpoint_sha256": lock["sha256"], "checked_checkpoint_bytes": bool(args.checkpoint),
             "split_sizes": {k: len(v) for k, v in plan["splits"].items()}, "phases": stats}
    if args.replay:
        from towerbench import replay

        checks = replay.check([r for _, r in matches], pool, args.install, args.tables,
                              jvm_args=("-XX:ActiveProcessorCount=2", "-Xmx1800m"))
        require(len(checks) == len(matches), "Incomplete replay")
        audit["replays"] = [{"phase": phase, **check} for (phase, _), check in zip(matches, checks)]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    temp = args.out.with_suffix(".partial")
    temp.write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(args.out)
    passed = sum(r["ok"] for r in audit["replays"]) if args.replay else None
    print(json.dumps({"games": len(matches), "phases": stats, "replays_ok": passed}))
    require(not args.replay or passed == len(matches), "A replay differs; details were saved")


if __name__ == "__main__":
    main()
