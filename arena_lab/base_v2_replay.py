"""Rebuild the base corpus into complete, variable-length seat trajectories."""
import argparse
from collections import Counter
import json
from pathlib import Path

import numpy as np
from towerbench import runner, schedule

from tools.royale_base_capture import mechanics

from .base_v2_corpus import games_written
from .v1_data import reset_batch
from .v1_run import INSTALL, JVM, POOL, TABLES, digest, freeze, read


def save_npz(path, **columns):
    temp = path.with_suffix(".partial.npz")
    np.savez_compressed(temp, **columns)
    temp.replace(path)


def vector_spec(vector, pool):
    v = vector
    s = v.schema
    vocab = {row: i for i, row in enumerate(v.vocabulary)}
    ids = sorted({vocab[c] for d in pool for c in d["crforge"]["cards"]})
    values, fields = mechanics(v.vocabulary, "rules-v2")
    max_entities = (v.observations.shape[-1] - len(s.header_fields)) // len(s.entity_fields)
    spec = {"header": list(s.header_fields), "entities": list(s.entity_fields), "vocab": len(vocab),
            "max_entities": max_entities, "actions": s.actions, "rows": s.rows, "cols": s.cols,
            "slots": s.hand_slots, "first_ability": s.first_ability, "tile_units": s.tile_units,
            "mechanic_fields": list(fields), "mechanics_revision": "rules-v2", "unit_mechanics": True,
            "vocab_hash": v.vocabulary_hash, "content_hash": v.content_sha, "card_ids": ids,
            "decision_ticks": 5, "command_delay_ticks": s.play_delay_ticks}
    return spec, values


def replay_wave(vector, games, pool, spec):
    v = vector
    original = games
    games = games + [games[-1]] * (v.count - len(games))
    reset_batch(v, games, pool)
    ticks_col = v.schema.info["tick"]
    width = len(spec["header"])
    index = {k: [i for i, f in enumerate(spec["header"]) if k == f] for k in
             ("entity_count", "entity_overflow", "hand_card", "last_run_refusal", "last_ability_run_refusal")}
    commands = [[dict(a) for a in g["actions"]] for g in games]
    hashes = [dict(g["state_hashes"]) for g in games]
    live = np.arange(v.count) < len(original)
    traces = [[[], []] for _ in original]
    counts = [[Counter(), Counter()] for _ in original]
    nonwait = np.zeros((len(original), 2), dtype=np.int32)
    if any(g["pins"] != runner.pins(v) for g in original):
        raise ValueError("Replay engine pins differ from the generation pins")
    while live.any():
        headers = v.observations[..., :width]
        cells = v.observations[..., width:].reshape(v.count, 2, -1, len(spec["entities"]))
        ids = np.flatnonzero(live)
        ticks = v.infos[:, ticks_col].copy()
        actions = np.zeros((v.count, 2), np.int32)
        for i in ids:
            tick = int(ticks[i])
            if tick in hashes[i] and runner.obs_hash(v, i) != hashes[i][tick]:
                raise ValueError(f"{games[i]['game']}: replay state differs at {tick}")
            if not traces[i][0] and tick != 0:
                raise ValueError("A trajectory does not start at the initial decision")
            for seat in (0, 1):
                a = commands[i][seat].get(tick, v.schema.wait)
                if not v.masks[i, seat, a]:
                    raise ValueError(f"{games[i]['game']}: illegal recorded action at {tick}")
                actions[i, seat] = a
                nonwait[i, seat] += int(a != v.schema.wait)
                h = headers[i, seat]
                count = int(h[index["entity_count"][0]])
                if not 0 <= count <= cells.shape[-2]:
                    raise ValueError("Engine entity count does not match the recorded observation")
                packed = np.packbits(v.masks[i, seat])
                traces[i][seat].append((h.copy(), cells[i, seat, :count].copy(), packed, a,
                                        headers[i, 1 - seat, index["hand_card"]].copy()))
                counts[i][seat]["engine_entity_overflow_steps"] += int(h[index["entity_overflow"][0]] > 0)
        v.step(actions)
        headers = v.observations[..., :width]
        for i in ids:
            for seat in (0, 1):
                h = headers[i, seat]
                counts[i][seat]["deployment_refusals"] += int(h[index["last_run_refusal"][0]] > 0)
                counts[i][seat]["ability_refusals"] += int(h[index["last_ability_run_refusal"][0]] > 0)
                if v.infos[i, v.schema.info[f"illegal_{seat}"]]:
                    raise ValueError(f"{games[i]['game']}: engine refused an issued command as illegal")
            if not v.dones[i]:
                continue
            end = int(v.infos[i, ticks_col])
            if end != games[i]["end_tick"] or runner.obs_hash(v, i) != hashes[i].get(end) or v.fault(i):
                raise ValueError(f"{games[i]['game']}: replay differed at terminal")
            if list(nonwait[i]) != [len(a) for a in commands[i]]:
                raise ValueError(f"{games[i]['game']}: command sequence incomplete")
            live[i] = False
    return traces, counts


def capture(out, shard, envs):
    plan = read(out / "corpus-protocol.json")
    pool = schedule.load_pool(POOL)
    if digest(POOL) != plan["pool_sha256"]:
        raise ValueError("Deck pool changed")
    in_dir = out / "matches" / f"{shard:02d}"
    accepted = read(in_dir / "accepted.json")["pairs"]
    records = games_written(in_dir / "games.jsonl")
    rows = [{"record": records[game], "split": p["split"], "ordinal": p["ordinal"], "stratum": p["stratum"]}
            for p in accepted for game in p["games"]]
    if not rows:
        raise ValueError(f"No accepted paired data for shard {shard}")
    folder = out / "cache" / f"{shard:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    n = min(envs, len(rows))
    merged = []
    with runner.make_vector(n, INSTALL, TABLES, False, JVM) as v:
        spec, values = vector_spec(v, pool)
        freeze(folder / "spec.json", spec)
        if not (folder / "mechanics.npz").exists():
            save_npz(folder / "mechanics.npz", values=values)
        for i in range(0, len(rows), n):
            batch = rows[i:i + n]
            receipt = folder / f"wave-{i:04d}.json"
            names = [r["record"]["game"] for r in batch]
            if receipt.exists():
                old = read(receipt)
                if old["games"] != names or not all((out / r["path"]).exists() for r in old["tracks"]):
                    raise ValueError(f"Stored replay differs: {receipt}")
                merged.extend(old["tracks"])
                continue
            traces, counts = replay_wave(v, [r["record"] for r in batch], pool, spec)
            entries = []
            for j, row in enumerate(batch):
                g = row["record"]
                for seat in (0, 1):
                    hh, units, mask, actions, hidden = zip(*traces[j][seat])
                    result = g["score_seat0"] if seat == 0 else 1 - g["score_seat0"]
                    path = folder / f"seat-{i + j:04d}-{seat}.npz"
                    save_npz(path, header=np.stack(hh), units=np.concatenate(units),
                             offsets=np.asarray([0, *np.cumsum([len(u) for u in units])], np.int32), mask=np.stack(mask),
                             action=np.asarray(actions, np.int16), target_opp_hand=np.stack(hidden), outcome=result,
                             original=g["game"], seed=g["seed"], seat=seat)
                    entries.append({"path": path.relative_to(out).as_posix(), "game": g["game"], "seat": seat,
                                    "split": row["split"], "ordinal": row["ordinal"], "stratum": row["stratum"],
                                    "decks": g["decks"], "teacher": g["seats"][seat], "positions": len(hh),
                                    "score": result, "actions": int(np.count_nonzero(actions)),
                                    "sha256": digest(path), **counts[j][seat]})
            freeze(receipt, {"games": names, "tracks": entries})
            merged.extend(entries)
            if i % (n * 5) == 0:
                print(f"replay shard {shard} {len(merged) // 2}/{len(rows)} games", flush=True)
    freeze(folder / "complete.json", {"tracks": merged})


def finalize(out):
    plan = read(out / "corpus-protocol.json")
    folders = [out / "cache" / f"{i:02d}" for i in range(plan["workers"])]
    spec, mechanics_sha = read(folders[0] / "spec.json"), digest(folders[0] / "mechanics.npz")
    tracks = []
    for path in folders:
        if read(path / "spec.json") != spec or digest(path / "mechanics.npz") != mechanics_sha:
            raise ValueError(f"Cache spec changed in {path}")
        tracks.extend(read(path / "complete.json")["tracks"])
    rows = sorted(tracks, key=lambda r: (r["split"], r["ordinal"], r["game"], r["seat"]))
    groups = Counter((r["split"], r["ordinal"], r["game"]) for r in rows)
    games = Counter(split for split, _, _ in groups)
    prefix_games = sum(split == "train" and ordinal < plan["prefix_games"] // 2 for split, ordinal, _ in groups)
    if set(groups.values()) != {2} or games != {"train": plan["games"], "validation": plan["validation_games"]} or prefix_games != plan["prefix_games"]:
        raise ValueError("Corpus split is incomplete")
    quality = {}
    for r in rows:
        if not set(r["decks"]) <= set(plan["splits"][r["split"]]):
            raise ValueError("A replay crosses the frozen deck split")
        q = quality.setdefault(r["split"], {}).setdefault(r["teacher"], Counter())
        q.update(seats=1, positions=r["positions"], actions=r["actions"],
                 wins=int(r["score"] == 1), draws=int(r["score"] == .5),
                 deployment_refusals=r["deployment_refusals"], ability_refusals=r["ability_refusals"],
                 engine_entity_overflow_steps=r["engine_entity_overflow_steps"])
    freeze(out / "cache/index.json", {"protocol_sha256": digest(out / "corpus-protocol.json"), "spec": spec,
           "mechanics": folders[0].relative_to(out).as_posix() + "/mechanics.npz", "mechanics_sha256": mechanics_sha,
           "verified_games": dict(games), "prefix_games": prefix_games, "quality": quality, "tracks": rows})
    print(json.dumps({"verified_games": dict(games), "quality": quality}, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stage", choices=("shard", "finalize"))
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--envs", type=int, default=12)
    a = p.parse_args()
    if a.stage == "finalize":
        finalize(a.out)
    else:
        capture(a.out, a.shard, a.envs)


if __name__ == "__main__":
    main()
