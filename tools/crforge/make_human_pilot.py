"""Freeze a small, varied pilot with verbatim replay and action table rows."""

from collections import Counter, defaultdict, deque
import json

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from .index_human import ROOT


def run():
    roster = pq.read_table(ROOT / "human-priority-12000.parquet").to_pylist()
    buckets = defaultdict(deque)
    for row in sorted(roster, key=lambda row: row["match_signature"]):
        cohort = row["priority_cohort"]
        scene = (bool(row["buildings_30_60"]), bool(row["spells_30_60"]), bool(row["overtime_plays"]))
        buckets[(cohort, scene)].append(row)
    expected = {"grand_challenge_10_to_12": 24, "ultimate_champion": 168}
    chosen = []
    for cohort, count in expected.items():
        groups = [queue for (tier, scene), queue in sorted(buckets.items()) if tier == cohort]
        picked = 0
        while picked < count:
            more = [queue for queue in groups if queue]
            if not more:
                raise ValueError("No further distinct pilot matches")
            for queue in more[:count - picked]:
                chosen.append(queue.popleft())
                picked += 1

    pointer = defaultdict(list)
    for row in chosen:
        pointer[row["file"]].append(row)
    replays = []
    for file, rows in sorted(pointer.items()):
        table = pq.read_table(ROOT / file).take([r["row"] for r in rows])
        if table["replay_tag"].to_pylist() != [r["replay_tag"] for r in rows]:
            raise ValueError("Pilot references no longer point at the expected replays")
        replays.append(table)
    tags = pa.array([row["replay_tag"] for row in chosen])
    actions = []
    for path in sorted((ROOT / "raw/nov15/actions").glob("*.parquet")):
        part = pq.read_table(path, filters=[("replay_tag", "in", tags.to_pylist())])
        if part.num_rows:
            actions.append(part)
    events = pa.concat_tables(actions).sort_by([("replay_tag", "ascending"), ("source_index", "ascending")])
    actions_per_replay = Counter(events["replay_tag"].to_pylist())
    if actions_per_replay != Counter({row["replay_tag"]: row["events"] for row in chosen}):
        raise ValueError("Pilot action and replay counts do not match")
    output = ROOT / "pilot-input"
    for label, table in (("actions", events), ("replays", pa.concat_tables(replays))):
        folder = output / label
        folder.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, folder / "part-000000.parquet", compression="zstd")
    manifest = {"size": len(chosen), "actions": events.num_rows, "cohorts": expected,
                "style_signals": dict(Counter(s for row in chosen for s in row["styles"])),
                "source_revision": "90273c9116825a50c9f4bea0b643368cb77bff56",
                "match_tags": sorted(actions_per_replay)}
    (output / "pilot-source.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "match_tags"}))


if __name__ == "__main__":
    run()
