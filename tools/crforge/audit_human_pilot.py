"""Score the reconstruction pilot against the untouched human replay evidence."""

from collections import Counter
import json
from pathlib import Path

from crforge_env import label_replays
import pyarrow.parquet as pq


from .paths import CORPUS_ROOT as ROOT
PILOT = ROOT / "pilot-run"
CONVERTED = PILOT / "converted-192"
INSTALL = Path("src/crforge/env/build/install/env")
TABLES = Path("cache/game/tables/16.635.8")
JVM_ARGS = ("-XX:ActiveProcessorCount=8", "-Xmx2200m")


def run():
    folder = PILOT / "datasets/IL_Replay_1115/replays"
    source = pq.read_table(folder / "part-000000.parquet").to_pylist()
    indexed = {row["replay_tag"]: row for row in source}
    records = [json.loads(line) for line in (CONVERTED / "summary.jsonl").read_text().splitlines()]
    if len(records) != len(indexed) or {row["tag"] for row in records} != set(indexed):
        raise ValueError("Incomplete or duplicate human pilot outcomes")

    totals = Counter()
    strict = []
    details = {}
    for row in records:
        tag = row["tag"]
        original = indexed[tag]
        payload = json.loads(original["payload_json"])
        towers = [payload["battle"][side]["players"][0].get("source_final_tower_hp")
                  for side in ("team", "opponent")]
        hp_known = all(tower and {"king", "princess0", "princess1"} <= tower.keys() for tower in towers)
        fault_free = not row["problem"] and row["fault"] == "none" and row["not_modelled"] == 0
        exact_commands = (fault_free and row["deal_ok"] and row["on_time"] == original["event_count"]
                          and row["late"] == row["dropped"] == 0 and row["exact_points"] == row["plays"])
        same_result = fault_free and row["result_match"] and row["crowns_match"]
        exact_hp = fault_free and hp_known and row["towers_exact"]
        totals.update(converted=int(not row["problem"]), fault_free=int(fault_free), winner_match=int(fault_free and row["result_match"]),
                      crowns_and_winner=int(same_result), all_tower_hp_exact=int(exact_hp), all_commands_on_time_at_point=int(exact_commands),
                      no_dropped_and_result=int(same_result and row["dropped"] == 0))
        if exact_commands and same_result and exact_hp:
            strict.append(tag)
        details[tag] = {"league": original["ranked_league"], "challenge_wins": original["challenge_wins_after"],
                        "result_match": same_result, "exact_final_hp": bool(exact_hp), "all_commands_verified": exact_commands,
                        "engine_end_tick": row["end_tick"], "original_relative_duration": row["recorded_s"]}
    paths = [CONVERTED / "docs" / (tag + ".json") for tag in sorted(strict)]
    label_totals, readable, clean = {}, 0, 0
    if paths:
        target = PILOT / "candidate-labels-5tick"
        target.mkdir(parents=True, exist_ok=True)
        labels = label_replays(paths, INSTALL, TABLES, threads=8, decision_ticks=5, check=False,
                               out_dir=target, jvm_args=JVM_ARGS)
        label_totals = labels.totals()
        for row in labels.summaries:
            tag = Path(row["source"]).stem
            counts = row["counts"]
            readable += counts["refusal"] is None
            usable = (counts["refusal"] is None and counts["commands"] == counts["labelled"]
                      and not any(counts[k] for k in ("label_masked", "collisions", "inexpressible", "rows_unpromised")))
            details[tag]["all_5tick_labels_available"] = usable
            clean += usable
    report = {"submitted": len(source), "source_actions": sum(row["event_count"] for row in source),
              "metrics": dict(totals), "strict_candidates": len(strict), "strict_match_tags": sorted(strict),
              "readable_5tick_labels": readable, "complete_legal_5tick_label_sets": clean,
              "label_totals": label_totals, "details": details,
              "meaning": "Replays inferred by the public converter. Terminal agreement does not observe the original intermediate state or the original RNG seed."}
    (PILOT / "human-pilot-results.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf8")
    print(json.dumps({k:v for k,v in report.items() if k not in ("strict_match_tags","details")}), flush=True)


if __name__ == "__main__":
    run()
