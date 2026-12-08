"""Score position values and opponent-hand estimates on frozen validation trajectories."""

import argparse
import json
from pathlib import Path

import numpy as np
import torch
from clashai.model.net import PolicyNet
from crforge_env.adapters import EnemyCycle
from crforge_env.fields import Registry
from towerbench import runner, schedule

from .towerbench_learning import digest
from .towerbench_trial import IL, write


def load(path, expected):
    if digest(path) != expected:
        raise ValueError(f"Checkpoint differs: {path}")
    ckpt = torch.load(path, map_location="cpu", weights_only=True)
    model = PolicyNet.from_description(ckpt["description"]).eval()
    model.load_state_dict(ckpt["model"])
    return model


def predict(net, own):
    spec = net.spec
    header = torch.as_tensor(own[:spec.header_ints]).unsqueeze(0)
    n = min(int(header[0, spec.header["entity_count"][0]]), net.config.max_entities)
    width = max(n, 1)
    entities = torch.as_tensor(own[spec.header_ints:spec.header_ints+width*spec.entity_ints]).reshape(1,width,-1)
    out = net(header, entities, (torch.arange(width) < n).unsqueeze(0))
    return (float(out["value"].item()) + 1) / 2, set(out["hand_belief"][0].topk(4).indices.tolist())


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", type=Path, required=True)
    p.add_argument("--il", type=Path, required=True)
    p.add_argument("--pool", type=Path, default=Path("src/towerbench-eval/pool/decks.json"))
    p.add_argument("--tables", type=Path, default=Path("cache/game/tables/16.635.8"))
    p.add_argument("--install", type=Path, default=Path("src/crforge/env/build/install/env"))
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(1)
    choice = json.loads((args.run / "selection-before-test.json").read_text())
    chosen = choice["round"]
    parent = load(args.il, IL)
    candidate = load(args.run / f"r{chosen}.pt", choice["sha256"])
    pool = schedule.load_pool(args.pool)
    rows = [json.loads(line) for line in (args.run/f"validation-r{chosen}"/"games.jsonl").read_text().splitlines()]
    ticks = (600, 1800, 3000)  # 30, 90, 150 game seconds
    points = []
    with runner.make_vector(1, args.install, args.tables, True, ("-XX:ActiveProcessorCount=2", "-Xmx1800m")) as vector:
        schema = vector.schema
        cycle = EnemyCycle()
        cycle.bind(Registry.from_metadata(vector.metadata["fields"]))
        if cycle.hidden:
            raise ValueError("Cycle baseline must only see public plays")
        public_fields = cycle.view(vector.fields)
        for row in rows:
            seat = row["seats"].index("agent")
            left, right = [runner.deck_setup(vector, pool[i-1]) for i in row["decks"]]
            vector.reset([row["seed"]], [left[0]], [right[0]], [left[1]], [right[1]], [left[2]], [right[2]])
            actions = [dict(side) for side in row["actions"]]
            hashes = dict(row["state_hashes"])
            outcome = row["score_seat0"] if seat == 0 else 1 - row["score_seat0"]
            while not vector.dones[0]:
                tick = int(vector.infos[0, schema.info["tick"]])
                if tick in ticks:
                    if runner.obs_hash(vector, 0) != hashes[tick]:
                        raise RuntimeError("Snapshot differs from recorded validation state")
                    own = vector.observations[0, seat].copy()
                    p0, cards0 = predict(parent, own)
                    p1, cards1 = predict(candidate, own)
                    if cards0 != cards1:
                        raise RuntimeError("Frozen hand-estimation heads differ on identical input")
                    seen = {int(i) for i in own[list(schema.header["enemy_seen"])] if i >= 0}
                    deduced = {int(i) for i in cycle.observe(public_fields, seat)["hand"][0] if i >= 0}
                    # Other-seat labels are read only after both one-seat predictions are complete.
                    other = vector.observations[0, 1-seat]
                    truth = {int(i) for i in other[list(schema.header["hand_card"])] if i >= 0}
                    overlap = len(seen & truth)
                    points.append({"game":row["game"], "second":tick//20, "outcome":outcome,
                                   "parent_score":p0, "candidate_score":p1, "true_cards":len(truth),
                                   "hand_hits":len(cards1 & truth), "cycle_hits":len(deduced & truth),
                                   "network_hits_beyond_cycle":len((truth-deduced) & cards1),
                                   "visible_uniform_expected_hits": overlap*min(1, 4/max(1, len(seen)))})
                if tick >= ticks[-1]:
                    break
                vector.step(np.array([[side.get(tick, schema.wait) for side in actions]], dtype=np.int32))
    summary = []
    for tick in ticks:
        group = [s for s in points if s["second"] == tick//20]
        slots = sum(s["true_cards"] for s in group)
        if not group or not slots:
            continue
        metrics = {name:float(np.mean([(s[name+"_score"] - s["outcome"])**2 for s in group]))
                   for name in ("parent", "candidate")}
        summary.append({"second":tick//20, "positions":len(group), "value_score_mse":metrics,
                        "constant_half_mse":float(np.mean([(.5-s["outcome"])**2 for s in group])),
                        "true_hand_cards":slots, "top4_recall": sum(s["hand_hits"] for s in group)/slots,
                        "visible_cycle_recall":sum(s["cycle_hits"] for s in group)/slots,
                        "network_hits_beyond_cycle":sum(s["network_hits_beyond_cycle"] for s in group),
                        "visible_uniform_recall":sum(s["visible_uniform_expected_hits"] for s in group)/slots})
    write(args.out, {"validation_round":chosen, "games":len(rows), "summary":summary, "positions":points})
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
