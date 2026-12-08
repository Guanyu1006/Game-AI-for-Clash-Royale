"""Count pool entries, actual independent fixtures, deployed cards and decision contexts."""
from collections import Counter, defaultdict
from itertools import combinations

import numpy as np
from towerbench import runner, schedule

from .v1_challenge import WIN_CONDITIONS
from .v1_data import sources
from .v1_features import Codec
from .v1_run import INSTALL, JVM, POOL, ROOT, TABLES, digest, read, records, write


def extent(counts):
    a=np.asarray(list(counts),dtype=int)
    return {"min":int(a.min()),"median":float(np.median(a)),"max":int(a.max()),
            "zero":int((a==0).sum()),"at_most_two":int((a<=2).sum())}


def audit():
    pool={r["id"]:r for r in schedule.load_pool(POOL)}
    splits=read(ROOT/"protocol.json")["splits"]
    sets={i:frozenset(s.split(" (")[0] for s in d["cards"]) for i,d in pool.items()}
    core={i:tuple(sorted(sets[i].intersection(WIN_CONDITIONS))) for i in pool}
    allcards=set.union(set(),*sets.values())
    def table(ids):
        return {"cards":set.union(set(),*(sets[i] for i in ids)),
                "forms":{c for i in ids for c in pool[i]["cards"]},
                "pairs":{p for i in ids for p in combinations(sorted(sets[i]),2)},
                "cores":{core[i] for i in ids if core[i]},"towers":{pool[i]["tower"] for i in ids}}
    paths,_=sources("train")
    extra,_=sources("extra")
    demos=[g for p in paths+extra for g in records(p)]
    online=[g for p in sorted((ROOT/"league").glob("round-*/roll-*/games.jsonl")) for g in records(p)]
    baseline_graph={}
    for label,games in (("expert",demos),("league",online),("expert_plus_league",demos+online)):
        edges={tuple(sorted(g["decks"])) for g in games}
        exposure=Counter(d for g in games for d in g["decks"])
        encounters=defaultdict(set)
        for g in games:
            for seat in (0,1):
                encounters[g["decks"][seat]].add((g["seed"],tuple(sorted(g["decks"]))))
        nonmirror=sum(left!=right for left,right in edges)
        ids=sorted(exposure)
        if not set(ids).issubset(splits["train"]):
            raise ValueError("Unexpected evaluation deck among training games")
        baseline_graph[label]={"games":len(games),"unique_seed_pairs":len({(r["seed"],tuple(sorted(r["decks"]))) for r in games}),
             "ids":ids,"deck_ids":len(ids),"pairs":len(edges),"nonmirror_pairs":nonmirror,"mirror_pairs":len(edges)-nonmirror,
             "possible_nonmirror":len(splits["train"])*(len(splits["train"])-1)//2,
             "possible_with_mirror":len(splits["train"])*(len(splits["train"])+1)//2,
             "independent_fixtures_per_deck":extent(len(encounters[i]) for i in splits["train"]),
             "seat_appearances_per_deck":extent(exposure[i] for i in splits["train"]),
             "coverage_per_deck":{str(i):[exposure[i],len(encounters[i])] for i in splits["train"]}}
    candidates=baseline_graph["expert"]["ids"]
    decksets={k:table(ids) for k,ids in {"catalog":list(pool),"train":splits["train"],"expert":candidates,
              "validation":splits["validation"],"test":splits["test"]}.items()}
    counts={k:{t:len(s) for t,s in v.items()} for k,v in decksets.items()}
    gaps={}
    for split in ("catalog","validation","test"):
        unseen={t:sorted(v-decksets["expert"][t]) for t,v in decksets[split].items()}
        gaps[split]={"absent_counts":{t:len(z) for t,z in unseen.items()},
                     "absent_cards":unseen["cards"],"absent_forms":unseen["forms"],"absent_cores":unseen["cores"]}
    neighbors={}
    for split in ("validation","test"):
        neighbors[split]=dict(sorted(Counter(max(len(sets[i]&sets[j]) for j in candidates) for i in splits[split]).items()))
    four=read(ROOT/"core"/"protocol.json")["offensive_cores"]
    catalog={row:label for d in pool.values() for row,label in
             zip(d["crforge"]["cards"],[c.split(" (")[0] for c in d["cards"]])}
    with runner.make_vector(1,INSTALL,TABLES,False,JVM) as v:
        mapped={j:catalog[name] for j,name in enumerate(v.vocabulary) if name in catalog}
    spec=read(ROOT/"data/train/0/spec.json")
    c=Codec(spec)
    counts_played=Counter()
    game_count=defaultdict(set)
    own_cards=defaultdict(set)
    contexts=Counter()
    game_lookup={g["game"]:g for g in demos}
    for part in ("train","extra"):
        for f in sorted((ROOT/"data"/part).glob("*/*.npz")):
            ids=read(f.with_suffix(".json"))["games"]
            with np.load(f) as z:
                act=z["act"]
                keep=(act>0)&(act<spec["first_ability"])
                h=z["header"][keep]
                slot=(act[keep]-1)//(spec["rows"]*spec["cols"])
                card=h[np.arange(len(h)),np.asarray(c.h["hand_card"])[slot]]
                for a,e,s in zip(card,z["env"][keep],z["seat"][keep]):
                    name=mapped[int(a)]
                    key=ids[int(e)]
                    counts_played[name]+=1
                    game_count[name].add((game_lookup[key]["seed"],tuple(sorted(game_lookup[key]["decks"]))))
                    own_cards[key,int(s)].add(name)
                crowns=np.sign(h[:,c.h["crowns"][0]]-h[:,c.h["crowns_enemy"][0]])
                for crown,ot in zip(crowns,h[:,c.h["overtime"][0]]):
                    contexts[("behind","tied","ahead")[int(crown)+1]+("/overtime" if ot else "/regulation")]+=1
    actual_pairs={p for xs in own_cards.values() for p in combinations(sorted(xs),2)}
    frequencies={s:{"deployments":counts_played[s],"independent_fixtures":len(game_count[s])}
                 for s in sorted(allcards)}
    cards_in_decks=decksets["expert"]["cards"]
    result={"pool_sha":digest(POOL),"catalog_ids":len(pool),"splits":{k:len(v) for k,v in splits.items()},
            "identity":"TowerBench entry id; nonmirror deck pair is unordered, seed-pair collapses swapped games",
            "graph":baseline_graph,"set_counts":counts,"missing_from_expert_decks":gaps,
            "maximum_base_cards_shared_with_one_expert_deck":neighbors,"challenge":four,
            "deployed":{"counts":frequencies,"total":sum(counts_played.values()),"unique":len(counts_played),
                 "under_20":[s for s in sorted(allcards) if counts_played[s]<20],
                 "never_despite_in_expert_deck":sorted(cards_in_decks-counts_played.keys()),
                 "per_card_deployments":extent(counts_played[s] for s in allcards),
                 "pairs_played_together_in_same_seat_and_game":len(actual_pairs),"contexts_by_deployments":contexts}}
    write(ROOT/"diagnostics"/"coverage.json",result)
    print(counts, {k:(v["deck_ids"],v["pairs"]) for k,v in baseline_graph.items()}, flush=True)
