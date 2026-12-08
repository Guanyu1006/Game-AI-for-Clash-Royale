"""Train the independent base policy on verified complete seat trajectories."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import heapq
import json
import os
from pathlib import Path
import time

import numpy as np
import torch
import torch.distributed as dist
from torch.nn import functional as F

from .base_v2_profile_model import BasePolicy, Packer, SIZES


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_json(path, data):
    temp = path.with_suffix(".partial")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def atomic_torch(path, data):
    temp = path.with_suffix(".partial")
    torch.save(data, temp)
    temp.replace(path)


def sha256(path):
    from hashlib import file_digest

    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


class Corpus:
    def __init__(self, root, index):
        self.root = root
        m = read(index)
        self.spec = m["spec"]
        self.tracks = m["tracks"]
        self.prefix_games = m["prefix_games"]
        self.games = m["verified_games"]
        self.fingerprint = sha256(index)
        self.pack = Packer(self.spec)
        mech = root / m["mechanics"]
        if sha256(mech) != m["mechanics_sha256"]:
            raise ValueError("Mechanics differ from the verified corpus")
        with np.load(mech, allow_pickle=False) as z:
            self.mechanics = z["values"]
        self.pairs = {(r["game"], r["seat"]): i for i, r in enumerate(self.tracks)}
        if len(self.pairs) != len(self.tracks):
            raise ValueError("Duplicate trajectory")
        self.card_map = np.full(self.spec["vocab"] + 1, -1, np.int64)
        self.card_map[1 + np.asarray(self.spec["card_ids"])] = np.arange(len(self.spec["card_ids"]))
        self.hp = [self.pack.h[f"{s}_{t}_hp"][0] for s in ("own", "enemy") for t in ("king", "left", "right")]

    def selection(self, games):
        if games not in (self.prefix_games, self.games["train"]):
            raise ValueError("Train on a frozen game count or its nested prefix")
        train = [i for i, r in enumerate(self.tracks) if r["split"] == "train" and r["ordinal"] < games // 2]
        val = [i for i, r in enumerate(self.tracks) if r["split"] == "validation"]
        if len(train) != games * 2 or len(val) != self.games["validation"] * 2 or not val:
            raise ValueError("Incomplete train or validation trajectories")
        return train, val

    def card_labels(self, rows):
        valid = (rows >= 0) & (rows < self.spec["vocab"])
        return self.card_map[np.where(valid, rows + 1, 0)]

    def trajectory(self, i):
        meta = self.tracks[i]
        path = self.root / meta["path"]
        if sha256(path) != meta["sha256"]:
            raise ValueError(f"Trajectory checksum changed: {path}")
        with np.load(path, allow_pickle=False) as z:
            header, units, offsets, mask, a, hand = (z[k] for k in ("header", "units", "offsets", "mask",
                                                                  "action", "target_opp_hand"))
            if str(z["original"]) != meta["game"] or int(z["seat"]) != meta["seat"] or len(a) != meta["positions"]:
                raise ValueError("Wrong seat trajectory")
            result = int(round(2 * float(z["outcome"])))
        if len(offsets) != len(a) + 1 or offsets[-1] != len(units) or not np.array_equal(
                np.diff(offsets), header[:, self.pack.h["entity_count"][0]]):
            raise ValueError("Missing entities in a recorded trajectory")
        other = self.pairs[meta["game"], 1 - meta["seat"]]
        with np.load(self.root / self.tracks[other]["path"], allow_pickle=False) as z:
            oa, oh = z["action"], z["header"]
        if len(oa) != len(a) or not np.array_equal(header[:, self.pack.h["tick"]], oh[:, self.pack.h["tick"]]):
            raise ValueError("Opponent replay has a different decision clock")
        t = np.arange(len(a))
        first_ability = self.spec["first_ability"]
        cell_count = self.spec["rows"] * self.spec["cols"]
        opp_play = np.flatnonzero((oa > 0) & (oa < first_ability))
        nxt = np.searchsorted(opp_play, t)
        response = np.full(len(a), -1, np.int64)
        keep = nxt < len(opp_play)
        at = opp_play[nxt[keep]]
        hand_slots = np.asarray(self.pack.h["hand_card"])
        response[keep] = self.card_labels(oh[at, hand_slots[(oa[at] - 1) // cell_count]])
        own_play = np.flatnonzero(a)
        nxt = np.searchsorted(own_play, t)
        keep = nxt < len(own_play)
        timing = np.where(t + 8 < len(a), 4, -1)
        timing[keep] = np.searchsorted([0, 1, 3, 7], own_play[nxt[keep]] - t[keep])
        health = header[:, self.hp].reshape(len(a), 2, 3)
        hp = health.clip(min=0).sum(2) / 24000.0
        known = (health >= 0).all(2)
        damage = np.zeros((len(a), 6), np.float32)
        damage_ok = np.zeros_like(damage, dtype=bool)
        for col, horizon in enumerate((4, 12, 24)):
            if len(a) > horizon:
                damage[:-horizon, 2 * col:2 * col + 2] = hp[horizon:] - hp[:-horizon]
                damage_ok[:-horizon, 2 * col:2 * col + 2] = known[horizon:] & known[:-horizon]
        return (header, units, offsets, mask), {"action": a, "hand": self.card_labels(hand), "response": response,
                "time": timing, "damage": damage, "damage_ok": damage_ok, "value": np.full(len(a), result, np.int64)}


def lane_schedule(tracks, selected, seed, epoch, rank, world, batch, steps):
    order = np.random.default_rng([seed, epoch]).permutation(selected)
    lanes = [[] for _ in range(world * batch)]
    lengths = [(0, i) for i in range(len(lanes))]
    for i in order:
        length, lane = heapq.heappop(lengths)
        n = tracks[i]["positions"]
        lanes[lane].extend((i, start, min(steps, n - start)) for start in range(0, n, steps))
        heapq.heappush(lengths, (length + (n + steps - 1) // steps, lane))
    count = max(n for n, _ in lengths)
    schedule = np.zeros((count, batch, 3), np.int32)
    schedule[:, :, 0] = -1
    for j, lane in enumerate(lanes[rank * batch:(rank + 1) * batch]):
        if lane:
            schedule[:len(lane), j] = lane
    return schedule


class Streams:
    def __init__(self, data, batch, steps):
        self.data, self.steps = data, steps
        self.indices = np.full(batch, -1)
        self.tracks = [None] * batch

    def materialize(self, plan):
        widths = []
        for lane, (i, start, count) in enumerate(plan):
            if i != self.indices[lane]:
                self.indices[lane] = i
                self.tracks[lane] = self.data.trajectory(i) if count else None
            if count:
                offsets = self.tracks[lane][0][2]
                widths.append(int(np.diff(offsets[start:start + count + 1]).max()))
            else:
                widths.append(0)
        # Dense battles keep every entity; split those lanes to bound the quadratic attention cost.
        of_size = np.asarray(widths)
        normal = np.flatnonzero(of_size <= 64).tolist()
        dense = np.flatnonzero(of_size > 64).tolist()
        for lanes in ([normal] if normal else []) + [[j] for j in dense]:
            width = max(of_size[j] for j in lanes)
            maximum = self.data.spec["max_entities"]
            bucket = next(n for n in sorted({16, 32, 64, 96, 128, maximum}) if n >= width)
            yield lanes, *self.pack(lanes, plan, bucket)

    def pack(self, lanes, plan, bucket):
        s, t = self.data.spec, self.steps
        shape = len(lanes), t
        h = np.full((*shape, len(s["header"])), -1, np.int32)
        h[..., self.data.pack.h["entity_count"][0]] = 0
        u = np.zeros((*shape, bucket, len(s["entities"])), np.int32)
        m = np.zeros((*shape, s["actions"]), bool)
        m[..., 0] = True
        y = {"action": np.zeros(shape, np.int64), "value": np.zeros(shape, np.int64),
             "hand": np.full((*shape, s["slots"]), -1, np.int64), "time": np.full(shape, -1, np.int64),
             "response": np.full(shape, -1, np.int64), "damage": np.zeros((*shape, 6), np.float32),
             "damage_ok": np.zeros((*shape, 6), bool), "valid": np.zeros(shape, bool)}
        for row, lane in enumerate(lanes):
            _, start, count = plan[lane]
            if not count:
                continue
            (header, units, offsets, mask), labels = self.tracks[lane]
            take = slice(start, start + count)
            h[row, :count] = header[take]
            m[row, :count] = np.unpackbits(mask[take], axis=-1, count=s["actions"])
            for t1, t0 in enumerate(range(start, start + count)):
                lo, hi = offsets[t0:t0 + 2]
                u[row, t1, :hi - lo] = units[lo:hi]
            for k, values in labels.items():
                y[k][row, :count] = values[take]
            y["valid"][row, :count] = True
        if not np.all(np.take_along_axis(m, y["action"][..., None], axis=-1)):
            raise ValueError("Training action lies outside the recorded legal mask")
        return self.data.pack.pack(h, u, m), y


LOSS_NAMES = ("joint", "conditional", "result", "hand", "response", "time", "damage", "action_value")
STAT_NAMES = (*LOSS_NAMES, "gate", "card", "tile", "play_probability", "play_brier", "observed_play", "tile_exact")


def counts(y, first_ability):
    a, v = y["action"], y["valid"]
    positions = int(v.sum())
    plays = int(((a > 0) & v).sum())
    return np.asarray([positions, plays, positions, ((y["hand"] >= 0).all(-1) & v).sum(),
                       ((y["response"] >= 0) & v).sum(), ((y["time"] >= 0) & v).sum(),
                       (y["damage_ok"] & v[..., None]).sum(), positions, positions, plays,
                       ((a > 0) & (a < first_ability) & v).sum(), positions, positions, positions,
                       ((a > 0) & (a < first_ability) & v).sum()], dtype=np.float32)


def numerators(out, y, spec):
    y = {k: v.flatten(0, 1) for k, v in y.items()}
    a, v = y["action"], y["valid"]
    first = spec["first_ability"]
    grid = spec["rows"] * spec["cols"]
    lp = out["logp"].float()
    event = lp[:, 1:].logsumexp(1)
    pick = -lp.gather(1, a[:, None]).flatten()
    played = (a != 0) & v
    placed = played & (a < first)
    gate = -torch.where(a == 0, lp[:, 0], event)
    slot = ((a - 1).clamp_min(0) // grid).clamp_max(spec["slots"] - 1)
    tiles = lp[:, 1:first].reshape(len(lp), spec["slots"], grid)
    chosen = tiles[torch.arange(len(lp), device=lp.device), slot]
    tile_log = chosen.logsumexp(1)
    conditional = pick - gate
    tile = pick + tile_log
    card = torch.where(placed, event - tile_log, conditional)
    hand = F.one_hot(y["hand"].clamp_min(0), out["hand"].size(1)).amax(1).float()
    hand_loss = F.binary_cross_entropy_with_logits(out["hand"].float(), hand, reduction="none").mean(1)
    response = F.cross_entropy(out["response"].float(), y["response"].clamp_min(0), reduction="none")
    timing = F.cross_entropy(out["time"].float(), y["time"].clamp_min(0), reduction="none")
    damage = (out["damage"].float() - y["damage"]).square()
    result = F.cross_entropy(out["value"].float(), y["value"], reduction="none")
    q = out["q"].gather(1, a[:, None]).flatten().float()
    q_loss = F.smooth_l1_loss(q, y["value"].float() - 1, reduction="none")
    p = event.exp()
    return torch.stack(((pick * v).sum(), (conditional * played).sum(), (result * v).sum(),
                        (hand_loss * (y["hand"] >= 0).all(1) * v).sum(), (response * (y["response"] >= 0) * v).sum(),
                        (timing * (y["time"] >= 0) * v).sum(), (damage * y["damage_ok"] * v[:, None]).sum(),
                        (q_loss * v).sum(), (gate * v).sum(), (card * played).sum(), (tile * placed).sum(),
                        (p * v).sum(), ((p - played.float()).square() * v).sum(), played.sum(),
                        ((chosen.argmax(1) == ((a - 1) % grid)) & placed).sum()))


def all_sum(tensor, world):
    if world > 1:
        dist.all_reduce(tensor)
    return tensor


def host_tensor(value):
    return torch.from_numpy(np.ascontiguousarray(value))


def transfer(columns, device, overlap=False):
    return {k: (v if torch.is_tensor(v) else host_tensor(v)).to(device, non_blocking=overlap)
            for k, v in columns.items()}


def prepare_batch(streams, plan, pin=False):
    groups = list(streams.materialize(plan))
    den = sum(counts(y, streams.data.spec["first_ability"]) for _, _, y in groups)
    if pin:
        def pinned(columns):
            return {k: host_tensor(x).pin_memory() for k, x in columns.items()}

        groups = [(lanes, pinned(x), pinned(y)) for lanes, x, y in groups]
        den = host_tensor(den).pin_memory()
    return groups, den


def sequence_batches(streams, schedule, start, end, mode, device):
    if start >= end:
        return
    if mode == "off":
        for row in schedule[start:end]:
            yield row, None
        return

    # The worker owns Streams. Preparing the next step cannot change the current step or its recurrent state.
    def set_device():
        if mode == "pinned":
            torch.cuda.set_device(device)

    with ThreadPoolExecutor(max_workers=1, initializer=set_device) as pool:
        job = pool.submit(prepare_batch, streams, schedule[start], mode == "pinned")
        for i in range(start, end):
            batch = job.result()
            if i + 1 < end:
                job = pool.submit(prepare_batch, streams, schedule[i + 1], mode == "pinned")
            yield schedule[i], batch


def batch_pass(net, streams, plan, state, device, world, weights=None, *, prepared=None):
    from contextlib import nullcontext

    groups, den = prepare_batch(streams, plan) if prepared is None else prepared
    spec = streams.data.spec
    overlap = device.type == "cuda" and prepared is not None
    den = den.to(device, non_blocking=overlap) if torch.is_tensor(den) else torch.as_tensor(den, device=device)
    scale = None if weights is None else world * weights / all_sum(den.clone(), world)[:len(weights)].clamp_min(1)
    num = torch.zeros_like(den)
    reset = torch.as_tensor((plan[:, 1] == 0) | (plan[:, 0] < 0), device=device)[None, :, None]
    state = tuple(x.masked_fill(reset, 0) for x in state)
    next_state = tuple(torch.empty_like(x) for x in state)
    for j, (lanes, x, y) in enumerate(groups):
        suppress = weights is not None and world > 1 and j + 1 < len(groups)
        with (net.no_sync() if suppress else nullcontext()):
            if overlap:
                y = transfer(y, device, overlap=True)
            with torch.autocast("cuda", dtype=torch.bfloat16, enabled=device.type == "cuda"):
                index = torch.tensor(lanes, device=device)
                out, carry = net(transfer(x, device, overlap), tuple(v.index_select(1, index) for v in state))
            part = numerators(out, y if overlap else transfer(y, device), spec)
            if scale is not None:
                (part[:len(scale)] * scale).sum().backward()
            num += part.detach()
            for copy, v in zip(next_state, carry):
                copy.index_copy_(1, index, v.detach().to(copy.dtype))
    return next_state, torch.stack((num, den))


def metrics(stats):
    nums, den = stats.cpu().numpy().astype(float)
    return {k: float(nums[i] / den[i]) if den[i] else None for i, k in enumerate(STAT_NAMES)} | {"positions": int(den[0])}


def run(args):
    rank, local, world = (int(os.getenv(k, d)) for k, d in (("RANK", "0"), ("LOCAL_RANK", "0"), ("WORLD_SIZE", "1")))
    device = torch.device("cpu") if args.cpu else torch.device("cuda", local)
    if args.prefetch == "pinned" and args.cpu:
        raise ValueError("Pinned transfer mode requires CUDA")
    if not args.cpu:
        torch.cuda.set_device(device)
        free, total = torch.cuda.mem_get_info(device)
        if free < (args.cap_mib + 600) * 2**20:
            raise RuntimeError(f"Rank {rank} has only {free // 2**20} MiB free")
        torch.cuda.set_per_process_memory_fraction(args.cap_mib * 2**20 / total, device)
        torch.set_float32_matmul_precision("high")
    if world > 1:
        dist.init_process_group("gloo" if args.cpu else "nccl", timeout=timedelta(minutes=4))
    torch.set_num_threads(args.threads)
    torch.manual_seed(args.seed)
    corpus = Corpus(args.corpus, args.index or args.corpus / "cache/index.json")
    train, val = corpus.selection(args.games)
    size = SIZES[args.size]
    config = {"corpus": corpus.fingerprint, "size": args.size, "games": args.games, "seed": args.seed,
              "epochs": args.epochs, "batch": args.batch, "steps": args.steps, "world_size": world,
              "lr": args.lr, "warmup": args.warmup, "target_updates": args.target_updates, "cpu": args.cpu}
    directory = args.out
    directory.mkdir(parents=True, exist_ok=True)
    last = directory / "last.pt"
    model = BasePolicy(corpus.spec, corpus.mechanics, size).to(device)
    net = torch.nn.parallel.DistributedDataParallel(model, device_ids=None if args.cpu else [local],
                                                     broadcast_buffers=False) if world > 1 else model
    opt = torch.optim.AdamW(model.parameters(), lr=args.lr, fused=not args.cpu)
    zero_state = lambda: tuple(torch.zeros((1, args.batch, size.width), device=device) for _ in range(2))
    state = zero_state()
    running = torch.zeros((2, len(STAT_NAMES)), dtype=torch.float64, device=device)
    weights = torch.tensor([1., .5, .25, .12, .08, .08, .1, .05], device=device)
    epoch, step, updates, positions = 0, 0, 0, 0
    best = float("inf")
    if last.exists():
        saved = torch.load(last, weights_only=True, map_location="cpu")
        if saved["config"] != config:
            raise ValueError("The resume settings or corpus changed")
        model.load_state_dict(saved["model"])
        opt.load_state_dict(saved["optimizer"])
        epoch, step, updates, positions, best = (saved[k] for k in ("epoch", "step", "updates", "positions", "best"))
        state = tuple(x.to(device) for x in saved["ranks"][rank]["state"])
        running = saved["ranks"][rank]["stats"].to(device)
    if rank == 0:
        atomic_json(directory / "config.json", config)
        print(json.dumps({"state": "training", **config, "parameters": sum(p.numel() for p in model.parameters()),
                          "resumed_updates": updates, "prefetch": args.prefetch}), flush=True)
    started = time.monotonic()

    def save(progress):
        def gather(x):
            if world == 1:
                return [x.cpu()]
            out = [torch.empty_like(x) for _ in range(world)]
            dist.all_gather(out, x)
            return [v.cpu() for v in out] if rank == 0 else []

        hidden, cell = (gather(x.contiguous()) for x in state)
        stats = gather(running.contiguous())
        if rank == 0:
            full = {"config": config, "model": model.state_dict(), "optimizer": opt.state_dict(), "epoch": epoch,
                    "step": step, "updates": updates, "positions": positions, "best": best,
                    "ranks": [{"state": (hidden[r], cell[r]), "stats": stats[r]} for r in range(world)]}
            atomic_torch(last, full)
            atomic_json(directory / "status.json", {"stage": progress, "epoch": epoch, "step": step, "updates": updates,
                                                  "positions": positions, "elapsed_s": time.monotonic() - started})

    def pause_due():
        if not args.pause_at:
            return False
        flag = torch.tensor(int(rank == 0 and time.time() >= args.pause_at), device=device)
        if world > 1:
            dist.broadcast(flag, src=0)
        return bool(flag.item())

    try:
        if args.stop_after and updates >= args.stop_after:
            return
        while (updates < args.target_updates if args.target_updates else epoch < args.epochs):
            if pause_due():
                save("paused")
                return
            plan = lane_schedule(corpus.tracks, train, args.seed, epoch, rank, world, args.batch, args.steps)
            streams = Streams(corpus, args.batch, args.steps)
            model.train()
            interval = time.monotonic()
            interval_updates = updates
            interval_stats = running.clone()
            limits = [len(plan)] + [step + max(0, n - updates) for n in (args.target_updates, args.stop_after) if n]
            for row, prepared in sequence_batches(streams, plan, step, min(limits), args.prefetch, device):
                opt.zero_grad(set_to_none=True)
                for group in opt.param_groups:
                    group["lr"] = args.lr * min(1., (updates + 1) / max(1, args.warmup))
                state, stat = batch_pass(net, streams, row, state, device, world, weights, prepared=prepared)
                norm = torch.nn.utils.clip_grad_norm_(model.parameters(), 1., error_if_nonfinite=True)
                opt.step()
                running += stat
                step += 1
                updates += 1
                stopping = bool(args.stop_after and updates >= args.stop_after)
                stopping = stopping or (updates % 50 == 0 and pause_due())
                due_save = stopping or updates == 1 or updates % args.save_every == 0
                if due_save or updates % args.log_every == 0:
                    delta = all_sum((running - interval_stats).clone(), world)
                    block = metrics(delta)
                    positions += block["positions"]
                    if rank == 0:
                        seconds = time.monotonic() - interval
                        print(json.dumps({"epoch": epoch + 1, "step": step, "steps": len(plan), "updates": updates,
                              "seconds": seconds, "updates_in_interval": updates - interval_updates,
                              "positions_per_second": block["positions"] / max(seconds, 1e-6),
                              "grad_norm": norm.item(), **block}), flush=True)
                    interval, interval_updates, interval_stats = time.monotonic(), updates, running.clone()
                if due_save:
                    save("paused" if stopping else "training")
                if stopping:
                    return
            remainder = all_sum((running - interval_stats).clone(), world)
            positions += int(remainder[1, 0].item())
            training = metrics(all_sum(running.clone(), world))
            model.eval()
            valid = lane_schedule(corpus.tracks, val, 515415, 0, rank, world, args.batch, args.steps)
            streams = Streams(corpus, args.batch, args.steps)
            validation = torch.zeros_like(running)
            held_state = zero_state()
            with torch.no_grad():
                for row, prepared in sequence_batches(streams, valid, 0, len(valid), args.prefetch, device):
                    held_state, stat = batch_pass(model, streams, row, held_state, device, world, prepared=prepared)
                    validation += stat
            held = metrics(all_sum(validation, world))
            if held["positions"] != sum(corpus.tracks[i]["positions"] for i in val):
                raise ValueError("Validation did not cover every natural decision position")
            if rank == 0:
                weights_only = {"model": model.state_dict(), "spec": corpus.spec, "size": args.size,
                                "config": config, "epoch": epoch + 1, "validation": held}
                path = directory / f"epoch-{epoch + 1:02d}.pt"
                atomic_torch(path, weights_only)
                if held["joint"] < best:
                    atomic_torch(directory / "best.pt", weights_only)
                atomic_json(path.with_suffix(".json"), {"training": training, "validation": held,
                                                         "updates": updates, "sha256": sha256(path)})
                print(json.dumps({"epoch_finished": epoch + 1, "validation": held, "training": training}), flush=True)
            best = min(best, held["joint"])
            epoch, step = epoch + 1, 0
            running.zero_()
            state = zero_state()
            finished = updates >= args.target_updates if args.target_updates else epoch >= args.epochs
            save("complete" if finished else "training")
            if finished:
                break
    finally:
        if world > 1:
            dist.destroy_process_group()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--corpus", type=Path, required=True)
    p.add_argument("--index", type=Path)
    p.add_argument("--size", choices=tuple(SIZES), default="base")
    p.add_argument("--games", type=int, required=True)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--epochs", type=int, default=6)
    p.add_argument("--steps", type=int, default=24)
    p.add_argument("--batch", type=int, default=8)
    p.add_argument("--lr", type=float, default=1e-4)
    p.add_argument("--warmup", type=int, default=200)
    p.add_argument("--cap-mib", type=int, default=4400)
    p.add_argument("--threads", type=int, default=3)
    p.add_argument("--log-every", type=int, default=100)
    p.add_argument("--save-every", type=int, default=500)
    p.add_argument("--stop-after", type=int, default=0)
    p.add_argument("--pause-at", type=float, default=0, help="Unix time at which all ranks save a resumable checkpoint")
    p.add_argument("--target-updates", type=int, default=0)
    p.add_argument("--prefetch", choices=("off", "cpu", "pinned"), default=os.environ.get("ROYALE_BASE_PREFETCH", "off"))
    p.add_argument("--cpu", action="store_true")
    run(p.parse_args())


if __name__ == "__main__":
    main()
