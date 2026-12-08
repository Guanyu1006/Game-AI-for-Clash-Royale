"""Run a saved independent base policy in the pinned TowerBench runner."""
import numpy as np
import torch

from .base_v2_profile_model import BasePolicy, Packer, SIZES
from .base_v2_train import sha256
from .v1_policy import draw


class BaseBot:
    max_batch = 4

    def __init__(self, checkpoint, sha, device):
        from pathlib import Path

        path = Path(checkpoint)
        if sha256(path) != sha:
            raise ValueError("Wrong base checkpoint checksum")
        self.sha, self.device = sha, torch.device(device)
        torch.set_num_threads(1)
        saved = torch.load(path, map_location="cpu", weights_only=True)
        self.spec = saved["spec"]
        self.pack = Packer(self.spec)
        self.model = BasePolicy(self.spec, saved["model"]["mechanics"].numpy(), SIZES[saved["size"]]).to(self.device).eval()
        self.model.load_state_dict(saved["model"])
        self.rng = {}

    def bind(self, vector, registry=None):
        self.vec = vector
        s = self.spec
        if (vector.vocabulary_hash != s["vocab_hash"] or vector.content_sha != s["content_hash"] or
                list(vector.schema.header_fields) != s["header"] or list(vector.schema.entity_fields) != s["entities"] or
                vector.schema.play_delay_ticks != s["command_delay_ticks"]):
            raise ValueError("Base model and runner observation schemas differ")
        self.state = tuple(torch.zeros((1, vector.count * 2, self.model.d), device=self.device) for _ in range(2))

    def begin(self, env, seat, game):
        self.rng[env, seat] = game.rng
        for state in self.state:
            state[:, env * 2 + seat] = 0

    def end(self, env, seat):
        self.rng.pop((env, seat), None)

    @torch.inference_mode()
    def act(self, envs, seats):
        obs = self.vec.observations[envs, seats]
        masks = self.vec.masks[envs, seats].astype(bool)
        width = len(self.spec["header"])
        cols = len(self.spec["entities"])
        h = obs[:, None, :width]
        n = max(1, int(h[..., self.pack.h["entity_count"][0]].max()))
        u = obs[:, None, width:width + n * cols].reshape(len(obs), 1, n, cols)
        packed = self.pack.pack(h, u, masks[:, None])
        x = {k: torch.from_numpy(v).to(self.device) for k, v in packed.items()}
        ids = torch.tensor(envs * 2 + seats, device=self.device)
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=self.device.type == "cuda"):
            out, updated = self.model(x, tuple(v.index_select(1, ids) for v in self.state))
        for target, v in zip(self.state, updated):
            target.index_copy_(1, ids, v.to(target.dtype))
        actions = draw(out["logp"], [self.rng[e, s].random() for e, s in zip(envs, seats)])
        if not masks[np.arange(len(actions)), actions].all():
            raise ValueError("Base bot sampled an illegal action")
        return actions.astype(np.int32)

    def describe(self):
        return {"kind": "independent Royale base v2", "sha256": self.sha}

    def game_stats(self, env, seat):
        return None
