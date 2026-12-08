"""Materialize the priority roster with its complete, verified source payloads."""

from collections import defaultdict, Counter
import hashlib
import json

import pyarrow as pa
import pyarrow.parquet as pq

from .index_human import ROOT, SCHEMA, base_card, deck_key


def run():
    index = ROOT / "human-priority-12000.parquet"
    data = pq.read_table(index).to_pylist()
    if len(data) != 12_000 or len({entry["match_signature"] for entry in data}) != len(data):
        raise ValueError("The priority roster is incomplete or repeats a match")
    held_path = ROOT / "frozen-decks.json"
    if not held_path.is_file():
        held_path = ROOT / "human" / held_path.name
    frozen = json.loads(held_path.read_text(encoding="utf8"))
    heldout = {deck_key(row["cards"]) for row in frozen["evaluation_base_decks"]}
    grouped = defaultdict(list)
    for row in data:
        grouped[row["file"]].append(row)

    destination = ROOT / "human-priority-payloads.parquet"
    temp = destination.with_suffix(".tmp")
    schema = SCHEMA.append(pa.field("payload_json", pa.large_string()))
    stats = Counter()
    with pq.ParquetWriter(temp, schema, compression="zstd") as out:
        for name, group in sorted(grouped.items()):
            source = pq.read_table(ROOT / name, columns=["replay_tag", "payload_json"])
            wanted = source.take([entry["row"] for entry in group]).to_pylist()
            for entry, original in zip(group, wanted, strict=True):
                raw = json.loads(original["payload_json"])
                if entry["replay_tag"] != original["replay_tag"] or entry["events"] != len(raw["events"]):
                    raise ValueError("The selected index points to a different payload")
                decks = [deck_key(c["card_key"] for c in raw["battle"][side]["players"][0]["deck"])
                         for side in ("team", "opponent")]
                if any(deck in heldout for deck in decks):
                    raise ValueError("The selected match contains a reserved deck")
                entry["payload_json"] = original["payload_json"]
                stats[entry["priority_cohort"]] += 1
            out.write_table(pa.Table.from_pylist(group, schema=schema))
    temp.replace(destination)
    with destination.open("rb") as file:
        sha = hashlib.file_digest(file, "sha256").hexdigest()
    action_files = sorted((ROOT / "raw/nov15/actions").glob("*.parquet"))
    source_actions = sum(pq.ParquetFile(path).metadata.num_rows for path in action_files)
    released = json.loads((ROOT / "raw/nov15/manifest.json").read_text(encoding="utf8"))
    if source_actions != released["actions"] or len(action_files) != 32:
        raise ValueError("The action-table totals do not match the release")
    card_catalog = {
        base_card(card) for entry in data for side in ("team", "opponent") for card in entry[f"{side}_deck"]
    }
    receipt = {
        "path": destination.name, "sha256": sha, "bytes": destination.stat().st_size,
        "matches": len(data), "groups": dict(stats), "payload_rows_verified": len(data),
        "priority_source_action_events": sum(entry["events"] for entry in data),
        "covered_cards": sorted(card_catalog), "frozen_eval_deck_overlaps": 0,
        "nov15_action_files": len(action_files), "nov15_action_rows": source_actions,
    }
    (ROOT / "human-payloads-receipt.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    print(json.dumps({k:v for k,v in receipt.items() if k != "covered_cards"}), flush=True)


if __name__ == "__main__":
    run()
