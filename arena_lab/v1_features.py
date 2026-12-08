"""Public single-seat tensors, event memory and deployable-card vocabulary."""
import numpy as np


UNIT_FIELDS = ("row", "side", "kind", "state", "x", "y", "hp", "max_hp", "shield",
               "dx", "dy", "deploy_ms", "attack_ms", "radius")
CARD_FIELDS = ("hand_card", "queue", "deck", "enemy_seen", "pending_card", "ability_champion")
SCALARS = {"tick": 6000, "elixir": 100000, "elixir_reserved": 100000, "overtime": 1,
           "crowns": 3, "crowns_enemy": 3, "play_open_in_ticks": 100, "pending_count": 4,
           "entity_count": 96, "entity_overflow": 20, "hand_cost": 10, "hand_pending": 1,
           "hand_form": 2, "deck_slot": 3, "deck_evolution": 4, "hand_refill_ms": 1000,
           "pending_x": 18000, "pending_y": 32000, "pending_ticks": 20, "ability_state": 4,
           "ability_cooldown_ms": 30000, "ability_charges": 3, "ability_command_ticks": 20,
           "last_run_refusal": 12, "last_ability_run_refusal": 12}
HISTORY = 8


def specification(vector, pool, train_ids):
    v = vector
    s = v.schema
    vocabulary = {name: i for i, name in enumerate(v.vocabulary)}
    decks = [pool[i-1]["crforge"]["cards"] for i in train_ids]
    # All published catalog identities are public rules. Frequencies and combinations use train only.
    card_ids = sorted({vocabulary[name] for d in pool for name in d["crforge"]["cards"]})
    return {"header": list(s.header_fields), "entity": list(s.entity_fields), "vocab": len(v.vocabulary),
            "vocab_hash": v.vocabulary_hash, "content_sha": v.content_sha, "card_ids": card_ids,
            "deck_prior": [[vocabulary[c] for c in deck] for deck in decks],
            "rows": s.rows, "cols": s.cols, "first_ability": s.first_ability, "actions": s.actions,
            "slots": s.hand_slots, "tile_units": s.tile_units, "delay": s.play_delay_ticks}


class Codec:
    def __init__(self, spec):
        self.s = spec
        self.h = {}
        for i, f in enumerate(spec["header"]):
            self.h.setdefault(f, []).append(i)
        self.uk = [spec["entity"].index(f) for f in UNIT_FIELDS]
        self.height = len(spec["header"])
        self.width = len(spec["entity"])
        self.card_columns = [i for f in CARD_FIELDS for i in self.h[f]]
        self.scalar_columns = [i for f in SCALARS for i in self.h[f]]
        self.scales = [v for f, v in SCALARS.items() for _ in self.h[f]]
        self.towers = [self.h[f"{side}_{name}_hp"][0] for side in ("own","enemy")
                       for name in ("king","left","right")]
        size = spec["vocab"]
        self.to_card = np.zeros(size+1, np.int16)
        for j, i in enumerate(spec["card_ids"]):
            self.to_card[i+1] = j+1

    def compact(self, observation):
        headers = observation[:, :self.height].copy()
        count = headers[:, self.h["entity_count"][0]]
        ents = observation[:, self.height:].reshape(len(headers), -1, self.width)
        units = ents[:, :max(1, int(count.max())), :][:, :, self.uk].clip(-32767, 32767).astype(np.int16)
        return headers, units

    def memory(self, headers, history):
        """Advance from the seat's visible in-flight queue, including only new, observed commands."""
        h = self.h
        tick = headers[:, h["tick"][0]]
        for j in range(len(h["pending_card"])):
            card = headers[:, h["pending_card"][j]]
            left = headers[:, h["pending_ticks"][j]]
            issued = tick + left - self.s["delay"] + 1
            chosen = np.flatnonzero((card >= 0) & (left > 0) & (issued > history[:, -1, 3]))
            if len(chosen):
                history[chosen, :-1] = history[chosen, 1:]
                history[chosen, -1] = np.stack((card[chosen]+1, headers[chosen, h["pending_x"][j]],
                                                headers[chosen, h["pending_y"][j]], issued[chosen]), 1)
        return history


def pad_units(parts):
    width = max(part.shape[1] for part in parts)
    return np.concatenate([np.pad(p, ((0,0),(0,width-p.shape[1]),(0,0))) for p in parts])
