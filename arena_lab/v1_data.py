"""Replay both seats, verify the recorded public states, then attach future-only targets."""
import collections
import os
from pathlib import Path

import numpy as np
from towerbench import runner, schedule

from .v1_features import Codec, HISTORY, pad_units, specification
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, freeze, read, records, valid_game, write


def sources(part):
    if part == "extra":
        return sorted((ROOT / "extra").glob("*/games.jsonl")) + sorted((ROOT / "extra-cpu").glob("*/games.jsonl")), "train"
    if part in ("train", "validation"):
        return sorted((Path("outputs/spatial-v1") / part).glob("*/games.jsonl")), part
    raise ValueError(part)


def reset_batch(v, records_, pool):
    sides = [[runner.deck_setup(v, pool[r["decks"][seat]-1]) for r in records_] for seat in (0,1)]
    v.reset([r["seed"] for r in records_], *[[s[f] for s in sides[seat]] for f in range(3) for seat in (0,1)])


def response_targets(ticks, end, events, spec):
    result = np.full((len(ticks), 3), -1, np.int16)
    result[end-ticks >= 100, 0] = 3
    if events:
        et, cards, regions = np.array(events).T
        nxt = np.searchsorted(et, ticks)
        idx = np.flatnonzero(nxt < len(et))
        delta = et[nxt[idx]]-ticks[idx]
        result[idx, 0] = np.searchsorted([10,40,100], delta)
        result[idx, 1] = cards[nxt[idx]]
        result[idx, 2] = regions[nxt[idx]]
    return result


def extract(part, shard="0", parts="1"):
    paths, split = sources(part)
    plan = read(ROOT / "protocol.json")
    pool = schedule.load_pool(POOL)
    games = sorted([r for path in paths for r in records(path)], key=lambda r: r["game"])
    if part == "extra" and len(games) != len(plan["schedules"]["extra"]):
        raise ValueError("Extra teacher schedule incomplete")
    if not games or len({r["game"] for r in games}) != len(games):
        raise ValueError("Empty or duplicated data source")
    selected = [r for i,r in enumerate(games) if i % int(parts) == int(shard)]
    if not all(valid_game(r) and set(r["decks"]).issubset(plan["splits"][split]) for r in selected):
        raise ValueError("Invalid game or split contamination")
    folder = ROOT / "data" / part / str(shard)
    folder.mkdir(parents=True, exist_ok=True)
    freeze(folder / "inputs.json", {"games": [r["game"] for r in selected], "seeds": [r["seed"] for r in selected]})
    n = min(10, len(selected))
    manifests = []
    with runner.make_vector(n, INSTALL, TABLES, False, JVM) as v:
        spec = specification(v, pool, plan["splits"]["train"])
        freeze(folder / "spec.json", spec)
        codec = Codec(spec)
        for wave in range(0, len(selected), n):
            real = selected[wave:wave+n]
            block = folder / f"wave-{wave:04d}.npz"
            receipt = block.with_suffix(".json")
            if block.exists() and receipt.exists():
                manifests.append(read(receipt))
                continue
            padded = real + [real[-1]] * (n-len(real))
            reset_batch(v, padded, pool)
            live = np.arange(n) < len(real)
            commands = [[dict(side) for side in r["actions"]] for r in padded]
            hashes = [dict(r["state_hashes"]) for r in padded]
            randoms = [np.random.default_rng([r["seed"], s, 481+i%2]) for i,r in enumerate(padded) for s in (0,1)]
            memory = np.zeros((n,2,HISTORY,4), np.int16)
            chunks = collections.defaultdict(list)
            events = collections.defaultdict(list)
            counts = np.zeros(2, np.int64)
            keep = plan["wait_keep"]
            while live.any():
                idx = np.flatnonzero(live)
                ticks = v.infos[:, v.schema.info["tick"]].copy()
                acts = np.zeros((n,2), np.int32)
                for e in idx:
                    tick = int(ticks[e])
                    if tick in hashes[e] and runner.obs_hash(v,e) != hashes[e][tick]:
                        raise ValueError(f"Replay drift {padded[e]['game']} at {tick}")
                    acts[e] = [side.get(tick,0) for side in commands[e]]
                ee = np.repeat(idx,2)
                ss = np.tile([0,1],len(idx))
                headers = v.observations[ee,ss,:codec.height]
                memory[ee,ss] = codec.memory(headers, memory[ee,ss])
                actions = acts[ee,ss]
                counts += [int((actions == 0).sum()), int((actions != 0).sum())]
                for k in np.flatnonzero((actions>0) & (actions<spec["first_ability"])):
                    slot, tile = divmod(int(actions[k])-1, spec["rows"]*spec["cols"])
                    card = codec.to_card[1+int(headers[k,codec.h["hand_card"][slot]])]
                    y,x = divmod(tile,spec["cols"])
                    # Opposite seat coordinates are rotated by 180 degrees.
                    region = (spec["rows"]-1-y)*4//spec["rows"]*3 + (spec["cols"]-1-x)*3//spec["cols"]
                    events[int(ee[k]),int(ss[k])].append((ticks[ee[k]],card,region))
                draw = np.array([randoms[e*2+s].random() for e,s in zip(ee,ss)])
                take = (actions != 0) | (draw < keep)
                es, seats = ee[take], ss[take]
                if len(es):
                    header, units = codec.compact(v.observations[es,seats])
                    rival = v.observations[es,1-seats,:codec.height]
                    labels = codec.to_card[(rival[:,codec.h["hand_card"]]+1).clip(min=0)]
                    sample = {"header":header, "units":units, "memory":memory[es,seats].copy(),
                              "mask":np.packbits(v.masks[es,seats].astype(bool),axis=1),
                              "act":acts[es,seats].astype(np.int16), "hand":labels,
                              "tick":ticks[es].astype(np.int16), "env":es.astype(np.int16), "seat":seats.astype(np.int8)}
                    for key,val in sample.items():
                        chunks[key].append(val)
                v.step(acts)
                for e in idx[v.dones[idx].astype(bool)]:
                    end = int(v.infos[e,v.schema.info["tick"]])
                    if end != padded[e]["end_tick"] or runner.obs_hash(v,e) != hashes[e].get(end):
                        raise ValueError(f"Terminal replay differs: {padded[e]['game']}")
                    live[e] = False
            out = {k:pad_units(val) if k=="units" else np.concatenate(val) for k,val in chunks.items()}
            out["next"] = np.zeros((len(out["act"]),3),np.int16)
            for e,r in enumerate(real):
                for s in (0,1):
                    idx = (out["env"]==e) & (out["seat"]==s)
                    out["next"][idx] = response_targets(out["tick"][idx], r["end_tick"], events[e,1-s], spec)
            scores = np.array([r["score_seat0"]*2-1 for r in padded], np.float32)
            out["value"] = (scores[out["env"]]*(1-2*out["seat"])).astype(np.float32)
            temp = block.with_suffix(".partial.npz")
            np.savez_compressed(temp, **out)
            os.replace(temp,block)
            stats = {"games":[r["game"] for r in real],"rows":len(out["act"]),"wait":int(counts[0]),
                     "plays":int(counts[1]),"verified":len(real)}
            write(receipt,stats)
            manifests.append(stats)
            print(part,shard,wave,stats["rows"],flush=True)
    write(folder / "complete.json", {"blocks":len(manifests),"rows":sum(s["rows"] for s in manifests),
                                    "verified":sum(s["verified"] for s in manifests)})
