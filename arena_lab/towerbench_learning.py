"""Fine-tune Lily's action and value heads from complete crforge sparring games."""
from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
import torch
from torch.nn import functional as F
from towerbench.bots.clashai_net import ClashAINet


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def trace_path(directory, game):
    return Path(directory) / (hashlib.sha256(game.encode()).hexdigest() + ".npz")


class RecordingPolicy(ClashAINet):
    """Use the published sampler unchanged and save its own seat's training features."""

    def __init__(self, trace_dir, **kwargs):
        super().__init__(**kwargs)
        self.trace_dir = Path(trace_dir)
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.games = {}
        self.net.register_forward_hook(self.capture)

    def capture(self, module, inputs, output):
        self.features = {key: output[key].detach().cpu().numpy()
                         for key in ("match", "hand", "type_logits", "value")}

    def begin(self, env, seat, game):
        super().begin(env, seat, game)
        self.games[(env, seat)] = (game.game, {k: [] for k in
            ("match", "hand", "type_logits", "value", "mask", "action")})

    def act(self, envs, seats):
        actions = super().act(envs, seats)
        spec = self.net.spec
        masks = spec.type_mask(torch.as_tensor(self.vector.masks[envs, seats], dtype=torch.bool)).numpy()
        kinds, _ = spec.decode(torch.from_numpy(actions).long())
        for i, key in enumerate(zip(envs.tolist(), seats.tolist())):
            data = self.games[key][1]
            for name, array in self.features.items():
                dtype = np.float16 if name in ("match", "hand") else np.float32
                data[name].append(np.array(array[i], dtype=dtype, copy=True))
            data["mask"].append(masks[i].copy())
            data["action"].append(int(kinds[i]))
        return actions

    def end(self, env, seat):
        game, data = self.games.pop((env, seat))
        path = trace_path(self.trace_dir, game)
        temp = path.with_suffix(".partial")
        with temp.open("wb") as f:
            np.savez(f, **{k: np.asarray(v) for k, v in data.items()})
        temp.replace(path)
        super().end(env, seat)


def valid_game(record):
    return (record["result"] in ("seat0", "seat1", "draw") and not record["fault"]
            and not record["truncated"] and not any(record["bot_errors"])
            and not any(record["illegal"]))


def train_heads(initial, records, trace_dir, target, seed, device):
    from clashai.model.net import PolicyNet

    torch.manual_seed(seed)
    saved = torch.load(initial, map_location="cpu", weights_only=True)
    net = PolicyNet.from_description(saved["description"]).to(device).eval()
    net.load_state_dict(saved["model"])
    net.requires_grad_(False)
    heads = (net.wait_head, net.slot_head, net.value_head)
    for head in heads:
        head.requires_grad_(True)
    parameters = [p for head in heads for p in head.parameters()]
    optimizer = torch.optim.AdamW(parameters, lr=0.00012, weight_decay=0.001)
    batches = []
    used = []
    for r in records:
        # A forfeited decision becomes WAIT. Exclude its game from on-policy supervision.
        if not valid_game(r) or any(r["late"]):
            continue
        seat = r["seats"].index("agent")
        z = float(r["score_seat0"])
        outcome = (2 * z - 1) * (1 if seat == 0 else -1)
        with np.load(trace_path(trace_dir, r["game"]), allow_pickle=False) as f:
            data = {k: f[k] for k in f.files}
        length = len(data["action"])
        if length != r["decisions"][seat] + 1:
            raise ValueError("Incomplete seat trace: " + r["game"])
        # Terminal win, draw or loss. One discount step represents 0.25 game seconds.
        data["target"] = (outcome * 0.9995 ** np.arange(length-1, -1, -1)).astype(np.float32)
        batches.append(data)
        used.append(r["game"])
    if len(used) < 4:
        raise RuntimeError(f"Only {len(used)} clean complete training games")
    values = {k: torch.from_numpy(np.concatenate([b[k] for b in batches])).to(device)
              for k in batches[0]}
    n = len(values["action"])
    old = values["type_logits"].masked_fill(~values["mask"], -1e9).log_softmax(-1)
    actions = values["action"].long()
    if not values["mask"].gather(1, actions[:, None]).all():
        raise ValueError("Recorded action was not open")
    old_selected = old.gather(1, actions[:, None]).squeeze(1)
    advantages = values["target"] - values["value"].reshape(-1)
    gen = torch.Generator().manual_seed(seed)
    epoch_losses = []
    for _ in range(3):
        losses = []
        for ids in torch.randperm(n, generator=gen).split(512):
            ids = ids.to(device)
            match, hand = values["match"][ids].float(), values["hand"][ids].float()
            logits = torch.cat((net.wait_head(match), net.slot_head(hand).squeeze(-1),
                                values["type_logits"][ids, 1+net.spec.hand_slots:]), 1)
            logp = logits.masked_fill(~values["mask"][ids], -1e9).log_softmax(-1)
            chosen = logp.gather(1, actions[ids, None]).squeeze(1)
            ratio = (chosen - old_selected[ids]).exp()
            adv = advantages[ids]
            actor = -torch.minimum(ratio * adv, ratio.clamp(0.85, 1.15) * adv).mean()
            value = net.value_head(match).squeeze(1).tanh()
            critic = F.mse_loss(value, values["target"][ids])
            kl = (old[ids].exp() * (old[ids] - logp)).sum(1).mean()
            loss = actor + 0.3 * critic + 0.08 * kl
            if not torch.isfinite(loss):
                raise ValueError("Nonfinite policy update")
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(parameters, 0.5)
            optimizer.step()
            losses.append([float(x.detach()) for x in (actor, critic, kl)])
        epoch_losses.append(np.mean(losses, axis=0).tolist())
    target = Path(target)
    temp = target.with_suffix(".partial")
    updated = {k: v.detach().cpu() for k, v in net.state_dict().items()}
    changed = [k for k, v in updated.items() if not torch.equal(v, saved["model"][k])]
    if not changed or any(not k.startswith(("wait_head.", "slot_head.", "value_head.")) for k in changed):
        raise RuntimeError("Unexpected checkpoint update")
    torch.save({"description": saved["description"], "model": updated, "step": int(saved.get("step") or 0)+n,
                "source_sha256": digest(initial)}, temp)
    temp.replace(target)
    return {"source_sha256": digest(initial), "checkpoint_sha256": digest(target), "games": used,
            "decisions": n, "changed_tensors": changed, "trainable_parameters": sum(p.numel() for p in parameters),
            "epoch_losses_actor_value_kl": epoch_losses, "seed": seed}
