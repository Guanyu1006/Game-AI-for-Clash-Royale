"""Executable compute prototype for the public-seat recurrent Royale base design."""
from dataclasses import dataclass
import numpy as np
import torch
from torch import nn
from torch.nn import functional as F


@dataclass(frozen=True)
class Size:
    width:int
    layers:int
    heads:int
    board:int


SIZES={"small":Size(192,4,3,48),"base":Size(384,6,6,64),"large":Size(512,8,8,96)}
UNIT_SCALE={"x":18000,"y":32000,"hp":5000,"max_hp":5000,"shield":1500,"dx":1000,"dy":1000,
            "target_x":18000,"target_y":32000,"deploy_ms":1500,"attack_ms":1500,"load_ms":1500,
            "speed_percent":100,"hit_speed_percent":100,"buff_count":4,"buff_ms_0":3000,"buff_ms_1":3000,
            "buff_ms_2":3000,"aim_x":18000,"aim_y":32000,"time_left_ms":3000,"radius":1500,"level":15}
HEADER_SCALE={"tick":6000,"elixir":100000,"elixir_reserved":100000,"crowns":3,"crowns_enemy":3,
              "section_left_ms":60000,"full_bar_ms":3000,"overtime":1,"play_open_in_ticks":100,
              "pending_count":4,"entity_count":96,"entity_overflow":16,"ability_state":4,"ability_cooldown_ms":30000,
              "ability_charges":3,"ability_command_ticks":20,"deck_slot":3,"deck_evolution":4,"deck_level":15,
              "enemy_seen_evolution":4,"enemy_seen_evolution_need":4,"last_run_refusal":12,"last_ability_run_refusal":12}
for side in ("own","enemy"):
    for tower in ("king","left","right"):
        for suffix in ("hp","max_hp"):
            HEADER_SCALE[f"{side}_{tower}_{suffix}"]=6000


def normalize(a,scales,signed=()):
    valid=a>=0
    if signed:
        valid[...,list(signed)]=True
    val=np.where(valid,a/np.asarray(scales,dtype=np.float32),0).clip(-8,8)
    return np.concatenate((val,valid.astype(np.float32)),axis=-1).astype(np.float32)


class Packer:
    def __init__(self,spec):
        self.s=spec
        self.h={}
        for i,k in enumerate(spec["header"]):
            self.h.setdefault(k,[]).append(i)
        self.e={k:i for i,k in enumerate(spec["entities"])}
        self.global_names=[k for k in HEADER_SCALE if k in self.h]
        self.global_cols=[i for k in self.global_names for i in self.h[k]]
        self.global_scales=[HEADER_SCALE[k] for k in self.global_names for _ in self.h[k]]
        self.deck_cols=[i for k in ("deck","queue","next_card","enemy_seen","ability_champion") for i in self.h[k]]

    def pack(self,h,u,mask):
        # The only inputs here are one seat's public header, visible entities and legal mask.
        ef=self.e
        n=u.shape[-2]
        count=h[...,self.h["entity_count"][0]]
        if (count>n).any():
            raise ValueError("Entity bucket would drop visible units")
        valid=np.arange(n)<count[...,None]
        ids=u[...,ef["id"]]
        targets=u[...,ef["target"]]
        links=(targets[...,None]==ids[...,None,:]) & valid[...,None,:] & (targets[...,None]>=0)
        pointer=np.where(links.any(-1),links.argmax(-1)+1,0)
        nums=normalize(u[...,[ef[k] for k in UNIT_SCALE]],list(UNIT_SCALE.values()),
                       tuple(list(UNIT_SCALE).index(k) for k in ("dx","dy")))
        flags=u[...,ef["flags"]]
        bits=(((flags.clip(min=0)[...,None]>>np.arange(12))&1).astype(np.float32))
        def cards(name):
            return (h[...,self.h[name]]+1).clip(0,self.s["vocab"])
        def fields(keys,scale):
            return normalize(np.stack([h[...,self.h[k]] for k in keys],axis=-1),scale)
        xy=u[...,[ef["x"],ef["y"]]]//self.s["tile_units"]
        cell=xy[...,0].clip(0,self.s["cols"]-1)+self.s["cols"]*xy[...,1].clip(0,self.s["rows"]-1)
        return {"global":normalize(h[...,self.global_cols],self.global_scales),
            "deck":(h[...,self.deck_cols]+1).clip(0,self.s["vocab"]),"hand":cards("hand_card"),
            "hand_num":fields(("hand_cost","hand_form","hand_pending"),[10,3,1]),
            "pending":cards("pending_card"),"pending_num":fields(("pending_ticks","pending_x","pending_y"),[20,18000,32000]),
            "event":cards("enemy_play_card"),"event_num":fields(("enemy_play_ticks","enemy_play_x","enemy_play_y","enemy_play_form",
                      "enemy_play_kind","enemy_play_flags","enemy_play_point_ticks"),[600,18000,32000,3,4,16,600]),
            "event_valid":h[...,self.h["enemy_play_kind"]]!=0,
            "unit":(u[...,ef["row"]]+1).clip(0,self.s["vocab"]),
            "buff":(u[...,[ef[k] for k in ("buff_0","buff_1","buff_2")]]+1).clip(0,self.s["vocab"]),
            "kind":(u[...,ef["kind"]]+1).clip(0,8),"side":(u[...,ef["side"]]+1).clip(0,3),
            "status":(u[...,ef["state"]]+1).clip(0,39),"unit_num":np.concatenate((nums,bits),axis=-1),
            "target":pointer,"has_target":targets>=0,"unit_valid":valid,"cell":cell,"legal":mask.astype(bool)}


class Block(nn.Module):
    def __init__(self,d,heads):
        super().__init__()
        self.heads=heads
        self.norm1=nn.LayerNorm(d)
        self.qkv=nn.Linear(d,3*d)
        self.project=nn.Linear(d,d)
        self.norm2=nn.LayerNorm(d)
        self.ff=nn.Sequential(nn.Linear(d,4*d),nn.GELU(approximate="tanh"),nn.Linear(4*d,d))

    def forward(self,x,valid):
        b,n,d=x.shape
        q,k,v=self.qkv(self.norm1(x)).reshape(b,n,3,self.heads,d//self.heads).permute(2,0,3,1,4).unbind()
        attn=F.scaled_dot_product_attention(q,k,v,attn_mask=valid[:,None,None,:])
        x=x+self.project(attn.transpose(1,2).reshape(b,n,d))
        return x+self.ff(self.norm2(x))


class BoardBlock(nn.Module):
    def __init__(self,c,dilation):
        super().__init__()
        self.net=nn.Sequential(nn.GroupNorm(8,c),nn.SiLU(),nn.Conv2d(c,c,3,padding=dilation,dilation=dilation),
                               nn.GroupNorm(8,c),nn.SiLU(),nn.Conv2d(c,c,3,padding=1))

    def forward(self,x):
        return x+self.net(x)


class BasePolicy(nn.Module):
    def __init__(self,spec,mechanics,size):
        super().__init__()
        self.s=spec
        p=Packer(spec)
        c=size.board; d=size.width
        self.c=c; self.d=d
        self.slots=spec["slots"]
        self.cells=spec["rows"]*spec["cols"]
        self.emb=nn.Embedding(spec["vocab"]+1,d,padding_idx=0)
        self.register_buffer("mechanics",torch.as_tensor(mechanics,dtype=torch.float32))
        self.mech=nn.Linear(mechanics.shape[1],d,bias=False)
        self.deck_proj=nn.Sequential(nn.Linear(d,32),nn.SiLU())
        self.global_proj=nn.Linear(2*len(p.global_cols)+32*len(p.deck_cols),d)
        self.hand_num=nn.Linear(6,d)
        self.pending_num=nn.Linear(6,d)
        self.event_num=nn.Linear(14,d)
        self.unit_num=nn.Linear(2*len(UNIT_SCALE)+12,d)
        self.kind=nn.Embedding(9,d); self.side=nn.Embedding(4,d); self.status=nn.Embedding(40,d)
        self.target=nn.Linear(d+1,d,bias=False)
        self.roles=nn.Embedding(1+4+4+8,d)
        self.blocks=nn.ModuleList(Block(d,size.heads) for _ in range(size.layers))
        self.norm=nn.LayerNorm(d)
        self.spatial=nn.Linear(d,c)
        y,x=torch.meshgrid(torch.linspace(-1,1,spec["rows"]),torch.linspace(-1,1,spec["cols"]),indexing="ij")
        self.register_buffer("coordinates",torch.stack((x,y))[None])
        self.board_in=nn.Conv2d(c+2,c,1)
        self.board=nn.Sequential(BoardBlock(c,1),BoardBlock(c,2))
        self.lstm=nn.LSTM(d,d,batch_first=True)
        self.ctx=nn.Sequential(nn.LayerNorm(2*d),nn.Linear(2*d,d),nn.SiLU())
        self.slot=nn.Sequential(nn.Linear(2*d,d),nn.SiLU())
        self.when=nn.Linear(d,1); self.card=nn.Linear(d,1)
        self.ability=nn.Linear(d,spec["actions"]-spec["first_ability"])
        self.tiles=nn.Linear(d,c); self.tile_q=nn.Linear(d,c)
        self.coarse=nn.Linear(d,8*6)
        self.value=nn.Linear(d,3); self.q_misc=nn.Linear(d,1+self.ability.out_features)
        self.belief=nn.Linear(d,len(spec["card_ids"])); self.response=nn.Linear(d,len(spec["card_ids"]))
        self.time=nn.Linear(d,5); self.damage=nn.Linear(d,6)
        self.belief_state=nn.Linear(d,d,bias=False)
        self.register_buffer("card_rows",torch.tensor(spec["card_ids"])+1)

    def card_embedding(self,ids):
        return self.emb(ids)+self.mech(self.mechanics[ids])

    def forward(self,batch,state=None):
        b,t=batch["global"].shape[:2]
        x={k:v.flatten(0,1) for k,v in batch.items()}
        deck=self.deck_proj(self.card_embedding(x["deck"])).flatten(1)
        summary=self.global_proj(torch.cat((x["global"],deck),-1))[:,None,:]
        hand=self.card_embedding(x["hand"])+self.hand_num(x["hand_num"])
        pending=self.card_embedding(x["pending"])+self.pending_num(x["pending_num"])
        event=self.card_embedding(x["event"])+self.event_num(x["event_num"])
        prefix=torch.cat((summary,hand,pending,event),1)+self.roles.weight
        unit_card = self.card_embedding(x["unit"]) if self.s.get("unit_mechanics") else self.emb(x["unit"])
        unit=unit_card+self.emb(x["buff"]).sum(2)+self.unit_num(x["unit_num"])
        unit=unit+self.kind(x["kind"])+self.side(x["side"])+self.status(x["status"])
        target=torch.cat((torch.zeros_like(unit[:,:1]),unit),1).gather(1,x["target"][:,:,None].expand_as(unit))
        unit=unit+self.target(torch.cat((target,x["has_target"][:,:,None].to(target.dtype)),-1))
        valid=torch.cat((torch.ones_like(x["hand"][:,:1],dtype=torch.bool),x["hand"]>0,x["pending"]>0,
                         x["event_valid"],x["unit_valid"]),1)
        encoded=torch.cat((prefix,unit),1)
        for block in self.blocks:
            encoded=block(encoded,valid)
        encoded=self.norm(encoded)
        pooled=encoded[:,0]
        recurrent,state=self.lstm(pooled.reshape(b,t,self.d),state)
        ctx=self.ctx(torch.cat((pooled,recurrent.reshape(-1,self.d)),1))
        belief=self.belief(ctx)
        prob=belief.float().sigmoid()
        expected=(prob/prob.sum(1,keepdim=True).clamp_min(1))@self.emb(self.card_rows).float()
        ctx=ctx+self.belief_state(expected)
        slots=self.slot(torch.cat((encoded[:,1:1+self.slots],ctx[:,None].expand(-1,self.slots,-1)),-1))
        features=self.spatial(encoded[:,prefix.size(1):])*x["unit_valid"][:,:,None]
        grid=features.new_zeros(b*t,self.c,self.cells)
        grid.scatter_add_(2,x["cell"].long()[:,None,:].expand(-1,self.c,-1),features.transpose(1,2))
        grid=grid.reshape(b*t,self.c,self.s["rows"],self.s["cols"])
        board=self.board(self.board_in(torch.cat((grid,self.coordinates.expand(b*t,-1,-1,-1)) ,1))).flatten(2)
        coarse=F.interpolate(self.coarse(slots).reshape(-1,1,8,6),size=(self.s["rows"],self.s["cols"]),
                             mode="bilinear",align_corners=False).reshape(b*t,self.slots,-1)
        loc=(self.tiles(slots)@board)/(self.c**.5)+coarse
        legal=x["legal"]
        avail=legal[:,1:self.s["first_ability"]].reshape_as(loc)
        type_ok=torch.cat((avail.any(2),legal[:,self.s["first_ability"]:]),1)
        kinds=torch.cat((self.card(slots).squeeze(-1),self.ability(ctx)),1).float().masked_fill(~type_ok,-1e4).log_softmax(1)
        play=self.when(ctx).float().masked_fill(~type_ok.any(1,keepdim=True),-1e4)
        slot_log=kinds[:,:self.slots,None]+loc.float().masked_fill(~avail,-1e4).log_softmax(2)
        logp=torch.cat((F.logsigmoid(-play),F.logsigmoid(play)+torch.cat((slot_log.flatten(1),kinds[:,self.slots:]),1)),1)
        q=(self.tile_q(slots)@board)/(self.c**.5)
        other=self.q_misc(ctx)
        return {"logp":logp.masked_fill(~legal,-1e4),"value":self.value(ctx),"hand":belief,
                "response":self.response(ctx),"time":self.time(ctx),"damage":self.damage(ctx),
                "q":torch.cat((other[:,:1],q.flatten(1),other[:,1:]),1)},state
