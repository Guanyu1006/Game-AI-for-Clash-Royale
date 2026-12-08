"""Verify a Royale v1 export and recompute the sealed scorecard without starting a simulator."""
import argparse
from hashlib import file_digest
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def check(condition,message):
    if not condition:
        raise ValueError(message)


def verify(path,expected):
    with path.open("rb") as stream:
        actual=file_digest(stream,"sha256").hexdigest()
    check(actual==expected,f"Checksum mismatch: {path}")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,required=True)
    parser.add_argument("--bundle",type=Path)
    args=parser.parse_args()
    root=args.root
    result=read(root/"results.json")
    lock=read(root/"test-lock.json")
    evidence=read(root/"delivery/evidence.json")
    for name,item in evidence["checkpoints"].items():
        verify(root/"models"/(name+".pt"),item["sha256"])
    for name,sha in evidence["code"].items():
        verify(root/"source/arena_lab"/name,sha)
    for key,file in (("lily-il","lily-il.pt"),("lily-ppo","lily-ppo-verified.pt")):
        verify(root/"checkpoints"/file,lock["roster"][key]["sha256"])
    for key,model in lock["roster"].items():
        if key not in ("lily-il","lily-ppo"):
            check(evidence["checkpoints"][model["name"]]["sha256"]==model["sha256"],f"Invalid lock: {key}")
        rows=[json.loads(line) for path in (root/"test"/key).glob("*/games.jsonl")
              for line in path.read_text(encoding="utf-8").splitlines()]
        replay=read(root/"test"/key/"replay-check.json")
        ids={g["game"] for g in rows}
        check(len(rows)==len(ids)==len(replay)==result["audited"][key],f"Missing or duplicate games: {key}")
        check({g["game"] for g in replay}==ids and all(g["ok"] for g in replay),f"Replay audit failed: {key}")
        summary=result["results"][key]
        for rival,expected in summary["opponents"].items():
            scores=[]
            for g in rows:
                seat=g["seats"].index("agent")
                if g["seats"][1-seat]!=rival:
                    continue
                check(g["fault"] is None and not g["truncated"] and not any(g["illegal"]) and
                      not any(g["bot_errors"]),f"Invalid game: {g['game']}")
                scores.append(g["score_seat0"] if seat==0 else 1-g["score_seat0"])
            check(len(scores)==expected["games"] and scores.count(1)==expected["wins"] and
                  scores.count(.5)==expected["draws"] and scores.count(0)==expected["losses"],
                  f"Scorecard differs from the sealed games: {key} vs {rival}")
    verify(root/"delivery/single-seat.npz",read(root/"delivery/single-seat.json")["sha256"])
    if args.bundle:
        verify(args.bundle,read(root/"delivery/bundle.json")["sha256"])
    print(json.dumps({"sealed_models":len(lock["roster"]),"verified_scorecard_games":sum(result["audited"].values()),
                      "trained_checkpoints":len(evidence["checkpoints"]),"verified_source_files":len(evidence["code"]),
                      "bundle_verified":bool(args.bundle)},indent=2))


if __name__=="__main__":
    main()
