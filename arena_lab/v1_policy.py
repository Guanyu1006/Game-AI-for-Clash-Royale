"""Single-seat recurrent spatial policy, opponent belief, and action-value heads."""
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F
from .v1_features import Codec, HISTORY


def checksum(path):
    import hashlib
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream,"sha256").hexdigest()


def mlp(inputs, hidden, outputs):
    return nn.Sequential(nn.Linear(inputs, hidden), nn.LayerNorm(hidden), nn.SiLU(), nn.Linear(hidden, outputs))


class RoyalePolicy(nn.Module):
    def __init__(self, spec, mode="joint"):
        super().__init__()
        if mode not in ("joint", "factor"):
            raise ValueError(mode)
        self.spec, self.mode = spec, mode
        self.calibration = {"value_gain":1.0, "hand_gain":1.0}
        codec = self.codec = Codec(spec)
        self.slots, self.rows, self.cols = spec["slots"], spec["rows"], spec["cols"]
        self.cells = self.rows*self.cols
        self.abilities = spec["actions"]-spec["first_ability"]
        self.num_cards = len(spec["card_ids"])+1
        self.emb = nn.Embedding(spec["vocab"]+1, 20, padding_idx=0)
        self.side = nn.Embedding(3, 20)
        self.kind = nn.Embedding(6, 20)
        self.status = nn.Embedding(24, 20)
        self.unit_numbers = nn.Linear(9, 20)
        self.register_buffer("scale", torch.tensor(codec.scales, dtype=torch.float32))
        self.register_buffer("lookup", torch.as_tensor(codec.to_card, dtype=torch.long))
        self.register_buffer("card_ids", torch.tensor([0]+[1+c for c in spec["card_ids"]]))
        deck = torch.zeros(len(spec["deck_prior"]), self.num_cards)
        for i, cards in enumerate(spec["deck_prior"]):
            deck[i,self.lookup[torch.tensor(cards)+1]] = 1
        self.register_buffer("decks", deck)
        y,x = torch.meshgrid(torch.linspace(-1,1,self.rows), torch.linspace(-1,1,self.cols), indexing="ij")
        self.register_buffer("coords", torch.stack((x,y,x.abs(),y.abs()))[None])
        self.position = nn.Parameter(torch.zeros(1,12,self.rows,self.cols))
        nn.init.normal_(self.position,std=0.10)
        self.board = nn.Sequential(nn.Conv2d(36,32,3,padding=1), nn.GroupNorm(4,32), nn.SiLU(),
                                   nn.Conv2d(32,32,3,padding=3,dilation=3), nn.GroupNorm(4,32), nn.SiLU())
        self.memory = nn.GRU(25,48,batch_first=True)
        self.state = mlp(len(codec.card_columns)*20+len(codec.scales)+12+32*12+48,192,128)
        self.hand_head = nn.Linear(128,self.num_cards)
        self.next_head = nn.Linear(128,self.num_cards)
        self.when = nn.Linear(128,4)
        self.region = nn.Linear(128,12)
        self.context = mlp(128+40,160,128)
        self.slot = mlp(128+20,96,64)
        self.gate = nn.Linear(128,1)
        self.ability = nn.Linear(128,self.abilities)
        self.slot_type = nn.Linear(64,1)
        self.query = nn.Linear(64,32)
        self.tile = nn.Conv2d(32,32,1)
        self.template = nn.Linear(64,6*8)
        self.value = nn.Linear(128,1)
        self.q_query = nn.Linear(64,32)
        self.q_other = nn.Linear(128,1+self.abilities)
        self.q_bias = nn.Linear(64,1)
        self.q_tile = nn.Conv2d(32,32,1)
        nn.init.constant_(self.gate.bias,3.8)

    def prior(self, h):
        fields = self.codec.h
        seen = self.lookup[h[:,fields["enemy_seen"]].long()+1]
        revealed = F.one_hot(seen,self.num_cards).amax(1).float()
        revealed[:,0] = 0
        eligible = (revealed @ self.decks.T >= revealed.sum(1,keepdim=True)-0.01).float()
        active = torch.where(eligible.sum(1,keepdim=True)>0, eligible, torch.ones_like(eligible))
        freq = (active @ self.decks)/active.sum(1,keepdim=True)
        queue_id = h[:,fields["enemy_play_card"][:4]].long()+1
        played = h[:,fields["enemy_play_kind"][:4]] != 0
        queue = F.one_hot(self.lookup[queue_id],self.num_cards).amax(1).bool()
        settled = ((queue_id>0) | ~played).all(1,keepdim=True)
        prob = (freq*0.5).clamp(.012,.9)
        prob = torch.where(settled & revealed.bool() & ~queue, .96, prob)
        prob = torch.where(queue, .025, prob)
        prob[:,0] = .001
        return torch.logit(prob)

    def event_memory(self, h, mem):
        f = self.codec.h
        tick = h[:,f["tick"]]
        own_id = mem[:,:,0].long()
        enemy_id = h[:,f["enemy_play_card"]].long()+1
        card = torch.cat((own_id,enemy_id),1)
        own = torch.ones_like(own_id)
        enemy = torch.zeros_like(enemy_id)
        age = torch.cat((tick-mem[:,:,3]+1,h[:,f["enemy_play_ticks"]]),1).float().clamp(min=0)
        x = torch.cat((mem[:,:,1],h[:,f["enemy_play_x"]]),1).float()
        y = torch.cat((mem[:,:,2],h[:,f["enemy_play_y"]]),1).float()
        valid = torch.cat((own_id>0,h[:,f["enemy_play_kind"]]!=0),1)
        numeric = torch.stack((torch.cat((own,enemy),1).float(),x/18000,y/32000,
                               torch.log1p(age)/8,(x>=0).float()),-1)
        inp = torch.cat((self.emb(card),numeric),-1)*valid.unsqueeze(-1)
        order = age.masked_fill(~valid,1e6).argsort(dim=1,descending=True,stable=True)
        _, last = self.memory(inp.gather(1,order[:,:,None].expand_as(inp)))
        return last[0]

    def battlefield(self, h, u):
        ids = u[:,:,:4].long()
        f = u.float()
        hp, maximum = f[:,:,6],f[:,:,7]
        numeric = torch.stack((hp/5000, maximum/5000, torch.where((hp>=0)&(maximum>0),hp/maximum.clamp_min(1),-1),
                               f[:,:,8]/1000,f[:,:,9]/1000,f[:,:,10]/1000,f[:,:,11]/3000,
                               f[:,:,12]/3000,f[:,:,13]/1000),-1).clamp(-2,6)
        token = self.emb((ids[:,:,0]+1).clamp_min(0)) + self.side(ids[:,:,1].clamp(0,2))
        token = token+self.kind(ids[:,:,2].clamp(0,5))+self.status((ids[:,:,3]+1).clamp(0,23))+self.unit_numbers(numeric)
        xy = u[:,:,4:6].long()//self.spec["tile_units"]
        pos = xy[:,:,0].clamp(0,self.cols-1)+self.cols*xy[:,:,1].clamp(0,self.rows-1)
        valid = torch.arange(u.size(1),device=u.device)[None,:] < h[:,self.codec.h["entity_count"]]
        token = token*valid.unsqueeze(-1)
        board = token.new_zeros(len(u),20,self.cells)
        board.scatter_add_(2,pos[:,None,:].expand(-1,20,-1),token.transpose(1,2))
        return self.board(torch.cat((board.reshape(len(u),20,self.rows,self.cols).asinh(),
                                     self.coords.expand(len(u),-1,-1,-1),self.position.expand(len(u),-1,-1,-1)),1))

    def forward(self, header, units, memory, mask, belief=True):
        c, b = self.codec,len(header)
        h = header.long()
        card = self.emb(h[:,c.card_columns]+1)
        hp, maximum = h[:,c.towers], h[:,[i+1 for i in c.towers]]
        known = (hp>=0)&(maximum>0)
        numeric = (h[:,c.scalar_columns]/self.scale).clamp(-2,6)
        board = self.battlefield(h,units)
        state = self.state(torch.cat((card.flatten(1), numeric, hp.clamp_min(0)/maximum.clamp_min(1),known.float(),
                                      F.adaptive_avg_pool2d(board,(4,3)).flatten(1),self.event_memory(h,memory)),1))
        prior = self.prior(h)
        hand = prior+self.calibration["hand_gain"]*self.hand_head(state)
        nxt = self.next_head(state)
        vocab = self.emb(self.card_ids)
        probs = hand.sigmoid()
        clues = torch.cat((probs @ vocab/probs.sum(1,keepdim=True).clamp_min(1),nxt.softmax(1) @ vocab),1)
        ctx = self.context(torch.cat((state,clues if belief else torch.zeros_like(clues)),1))
        slots = self.slot(torch.cat((ctx[:,None,:].expand(-1,self.slots,-1),card[:,:self.slots]),2))
        legal = mask[:,1:self.spec["first_ability"]].reshape(b,self.slots,self.cells)
        template = F.interpolate(self.template(slots).reshape(b*self.slots,1,8,6),(self.rows,self.cols),
                                 mode="bilinear",align_corners=False).reshape(b,self.slots,self.cells)
        q_tile = (torch.bmm(self.q_query(slots),self.q_tile(board).flatten(2))/6+self.q_bias(slots)).tanh()
        q_other = self.q_other(ctx).tanh()
        position = torch.bmm(self.query(slots),self.tile(board).flatten(2))/6 + template
        if self.mode == "joint":
            position = position + q_tile
        position = position.masked_fill(~legal,-1e4)
        slot_scores = self.slot_type(slots).squeeze(-1)
        if self.mode == "joint":
            slot_scores = slot_scores+position.logsumexp(2)-legal.sum(2).clamp_min(1).log()
        types = torch.cat((self.gate(ctx),slot_scores,self.ability(ctx)),1)
        if self.mode == "joint":
            types = types+torch.cat((q_other[:,:1],torch.zeros_like(slot_scores),q_other[:,1:]),1)
        legal_types = torch.cat((mask[:,:1],legal.any(2),mask[:,self.spec["first_ability"]:]),1)
        types = types.masked_fill(~legal_types,-1e4)
        type_log = types.log_softmax(1)
        flat = torch.cat((type_log[:,:1],(type_log[:,1:1+self.slots,None]+position.log_softmax(2)).flatten(1),
                          type_log[:,1+self.slots:]),1).masked_fill(~mask,-1e4)
        return {"logp":flat, "q":torch.cat((q_other[:,:1],q_tile.flatten(1),q_other[:,1:]),1),
                "value":self.calibration["value_gain"]*self.value(ctx).flatten().tanh(), "hand":hand, "prior":prior,
                "next":nxt, "when":self.when(state), "region":self.region(state), "types":type_log}


def load_model(path, device):
    ck = torch.load(path,map_location="cpu",weights_only=True)
    model = RoyalePolicy(ck["spec"],ck["mode"])
    model.load_state_dict(ck["model"])
    model.calibration.update(ck.get("calibration",{}))
    return model.to(device).eval()


def inputs(model, h, units, mem, mask, device):
    width = max(1,int(h[:,model.codec.h["entity_count"][0]].max()))
    return [torch.as_tensor(np.ascontiguousarray(x),device=device) for x in (h,units[:,:width],mem,mask)]


def draw(logp, uniforms):
    probs = logp.float().softmax(1).detach().cpu().numpy().astype(np.float64)
    cumulative = probs.cumsum(1)
    return ((np.asarray(uniforms)[:,None]*cumulative[:,-1:]) >= cumulative).sum(1).clip(max=probs.shape[1]-1)


class RoyaleBot:
    needs_fields=False
    max_batch=None

    def __init__(self, checkpoint, sha256, device="cpu", belief=True, trace_dir=None):
        if checksum(checkpoint) != sha256:
            raise ValueError("Weight checksum mismatch")
        if device=="auto":
            device="cuda" if torch.cuda.is_available() else "cpu"
        self.net = load_model(checkpoint,device)
        self.device, self.sha, self.belief = device,sha256,belief
        self.rngs = {}
        self.trace_dir = Path(trace_dir) if trace_dir else None
        self.traces = {}

    def bind(self, vector, registry=None):
        s = self.net.spec
        if (vector.vocabulary_hash != s["vocab_hash"] or vector.content_sha != s["content_sha"]
                or list(vector.schema.header_fields)!=s["header"] or list(vector.schema.entity_fields)!=s["entity"]):
            raise ValueError("Engine content, vocabulary or observation schema differs")
        self.vec = vector
        self.mem = np.zeros((vector.count,2,HISTORY,4),np.int16)

    def begin(self, env, seat, game):
        self.rngs[env,seat] = game.rng
        self.mem[env,seat] = 0
        if self.trace_dir:
            self.traces[env,seat] = (game.game,[])

    def end(self, env, seat):
        self.rngs.pop((env,seat),None)
        if self.trace_dir:
            import hashlib
            from .v1_features import pad_units
            self.trace_dir.mkdir(parents=True,exist_ok=True)
            game,rows = self.traces.pop((env,seat))
            name = hashlib.sha256(f"{game}/{seat}".encode()).hexdigest()
            packed = {k:pad_units([r[k] for r in rows]) if k=="units" else np.concatenate([r[k] for r in rows])
                      for k in rows[0]}
            temp = self.trace_dir/(name+".partial.npz")
            np.savez_compressed(temp,**packed)
            temp.replace(self.trace_dir/(name+".npz"))

    @torch.inference_mode()
    def act(self, envs, seats):
        c = self.net.codec
        h,u = c.compact(self.vec.observations[envs,seats])
        m = self.mem[envs,seats] = c.memory(h,self.mem[envs,seats])
        mask = self.vec.masks[envs,seats].astype(bool)
        out,extra = self.decision(envs,seats,h,u,m,mask)
        actions = draw(out["logp"],[self.rngs[e,s].random() for e,s in zip(envs,seats)])
        if not mask[np.arange(len(actions)),actions].all():
            raise ValueError("Sampled illegal action")
        if self.trace_dir:
            lp = out["logp"][torch.arange(len(actions),device=self.device),torch.as_tensor(actions,device=self.device)].cpu().numpy()
            val = out["value"].cpu().numpy()
            for i,(env,seat) in enumerate(zip(envs,seats)):
                a = slice(i,i+1)
                width = max(1,int(h[i,c.h["entity_count"][0]]))
                self.traces[env,seat][1].append({"header":h[a].copy(),"units":u[a,:width].copy(),
                        "memory":m[a].copy(),"mask":np.packbits(mask[a],axis=1),"act":actions[a].astype(np.int16),
                        "old_logp":lp[a].astype(np.float32),"old_value":val[a].astype(np.float32),
                        **{k:v[a].copy() for k,v in extra.items()}})
        return actions.astype(np.int32)

    def decision(self,envs,seats,h,u,m,mask):
        return self.net(*inputs(self.net,h,u,m,mask,self.device),belief=self.belief),{}

    def describe(self):
        return {"kind":"Royale v1", "sha256":self.sha, "mode":self.net.mode, "belief":self.belief}

    def game_stats(self,env,seat):
        return None


def offline():
    import argparse
    import json
    p=argparse.ArgumentParser(description="Infer with the independent v1 policy on a single-seat replay snapshot.")
    p.add_argument("--checkpoint",type=Path,required=True)
    p.add_argument("--snapshot",type=Path,required=True)
    args=p.parse_args()
    torch.set_num_threads(1)
    model=load_model(args.checkpoint,"cpu")
    with np.load(args.snapshot,allow_pickle=False) as z, torch.inference_mode():
        if checksum(args.checkpoint)!=str(z["independent_sha256"].item()):
            raise ValueError("Snapshot and checkpoint do not match")
        h,u=model.codec.compact(z["observation"][None])
        allowed=z["mask"][None].astype(bool)
        out=model(*inputs(model,h,u,z["memory"][None],allowed,"cpu"))
        prob=out["logp"].exp().numpy()[0]
        err=float(np.abs(prob-z["expected_probabilities"]).max())
        if err>2e-5 or np.any(prob[~allowed[0]]):
            raise RuntimeError(f"Snapshot prediction mismatch: {err}")
        best=np.argsort(-prob)[:5]
        print(json.dumps({"tick":int(h[0,model.codec.h["tick"][0]]),"predicted_score":float((out["value"][0]+1)/2),
                          "wait_probability":float(prob[0]),"top_legal_actions":[[int(a),float(prob[a])] for a in best if allowed[0,a]],
                          "max_reference_error":err},indent=2))


if __name__=="__main__":
    offline()
