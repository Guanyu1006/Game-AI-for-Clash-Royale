"""Launch and monitor bounded workers inside the current school project."""
import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("ROYALE_V1_RUN", "outputs/royale-v1-20261207"))
JOBS = ROOT / "jobs"


def write(path, data):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def gpu_inventory():
    raw = subprocess.check_output(["nvidia-smi", "--query-gpu=index,memory.free,utilization.gpu,memory.total",
                                   "--format=csv,noheader,nounits"], text=True)
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    return [tuple(map(int, line.split(","))) for line in raw.splitlines()
            if not visible or line.split(",")[0].strip() in visible.split(",")]


def run_slot(args, folder, device, cap, cores):
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=device, ROYALE_MEMORY_FRACTION=str(cap),
               ROYALE_DEVICE="cuda" if device else "cpu", ROYALE_THREADS="2")
    cmd = ["bash", "candidate/arena_lab/run_towerbench.sh", "v1", *args]
    os.sched_setaffinity(0, cores)
    start = time.time()
    identity = {"pid": os.getpid(), "gpu": device, "cap": cap, "cores": cores,
                "args": args, "time_started": start}
    write(folder / "status.json", identity)
    code = 1
    try:
        code = subprocess.call(cmd, env=env)
    finally:
        write(folder / "status.json", dict(identity, exit_code=code, seconds=time.time()-start))
    return code


def active():
    out = {}
    for path in sorted(JOBS.glob("*/status.json")):
        row = json.loads(path.read_text())
        try:
            process_state=Path(f"/proc/{row['pid']}/stat").read_text().split(") ")[1].split()[0]
        except FileNotFoundError:
            process_state="Z"
        row["live"] = "exit_code" not in row and process_state!="Z"
        out[path.parent.name] = row
    return out


def stop_owned(tag,stage,reason):
    """Only stop this experiment's matching session and its verified project-local children."""
    log=ROOT/"jobs"/(tag+f"-handoff-{time.time_ns()}.json")
    path=ROOT/"extra-transition.json"
    if stage=="extra" and path.exists():
        print(path.read_text()[:140])
        return
    owned = {}
    proc_root = Path("/proc")
    for job, row in active().items():
        if not job.startswith(tag+"-") or row["args"][:1]!=[stage] or not row["live"]:
            continue
        leader = row["pid"]
        if os.getpgid(leader)!=leader or os.getsid(leader)!=leader:
            raise RuntimeError(f"Unexpected process group {leader}")
        members = []
        for item in proc_root.iterdir():
            if not item.name.isdigit():
                continue
            try:
                pid = int(item.name)
                if os.getpgid(pid) != leader or (item/"stat").read_text().split(") ")[1][0]=="Z":
                    continue
                if item.stat().st_uid!=os.getuid() or (item/"cwd").resolve()!=Path.cwd():
                    raise RuntimeError(f"Unexpected owner/directory for group {leader}")
                argv = (item/"cmdline").read_bytes().replace(b"\0",b" ")
                if not any(s in argv for s in (b"v1_jobs.py worker", ("arena_lab.v1_run "+stage).encode(),
                                               ("run_towerbench.sh v1 "+stage).encode())):
                    raise RuntimeError(f"Unexpected executable in group {leader}")
                members.append(pid)
            except (FileNotFoundError,ProcessLookupError):
                continue
        owned[leader] = members
    for leader in owned:
        os.killpg(leader,signal.SIGTERM)
    deadline = time.monotonic()+12
    def living(pid):
        try:
            st = Path(f"/proc/{pid}/stat").read_text().split(") ")[1].split()
            return st[0]!="Z" and int(st[2]) in owned
        except FileNotFoundError:
            return False
    remaining = [pid for group in owned.values() for pid in group]
    while any(living(pid) for pid in remaining) and time.monotonic()<deadline:
        time.sleep(.2)
    for pid in remaining:
        if living(pid):
            os.kill(pid,signal.SIGKILL)
    write(log,{"stage":stage,"owned_groups":owned,"reason":reason})
    if stage!="extra":
        print("Released search workers",list(owned))
        return
    completed = [json.loads(line)["game"] for f in sorted((ROOT/"extra").glob("*/games.jsonl"))
                 for line in f.read_text().splitlines() if line]
    if len(completed)!=len(set(completed)):
        raise ValueError("Duplicated completed GPU fixture")
    write(path,{"completed":sorted(completed),"gpu_process_groups":owned,
                "reason":"measured CPU batch inference faster on shared GPUs; preserve all completed games"})
    print("GPU games retained",len(completed))


def main():
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=("launch", "worker", "status", "transition-experts","handoff-search"))
    p.add_argument("--tag")
    p.add_argument("--parts", type=int, default=1)
    p.add_argument("--cpu", action="store_true")
    p.add_argument("--cap-mib", type=int, default=2600)
    p.add_argument("--arguments", nargs="+")
    p.add_argument("--device", default="")
    p.add_argument("--cap", type=float, default=0)
    p.add_argument("--cores", nargs="+", type=int)
    args = p.parse_args()
    JOBS.mkdir(parents=True, exist_ok=True)
    if args.command=="transition-experts":
        return stop_owned("experts","extra","measured CPU teacher throughput exceeds shared GPU throughput")
    if args.command=="handoff-search":
        if args.tag!="search-guided":
            raise ValueError("Only this experiment's guided-search workers are eligible")
        return stop_owned(args.tag,"plan","migrate unfinished search to GPUs with spare compute")
    if args.command == "status":
        for tag, row in active().items():
            print(tag, "running" if row["live"] else row.get("exit_code", "interrupted"), row["gpu"], row.get("seconds", ""))
        return
    if args.command == "worker":
        raise SystemExit(run_slot(args.arguments, JOBS / args.tag, args.device, args.cap, args.cores))
    with (JOBS / ".launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = active()
        used = {r["gpu"] for r in existing.values() if r["live"]}
        reserved = {c for r in existing.values() if r["live"] for c in r["cores"]}
        allowed = sorted(os.sched_getaffinity(0))
        preferred = [c for c in allowed if c not in reserved]
        cores = preferred + [c for c in allowed if c in reserved]
        cards = [] if args.cpu else sorted((g for g in gpu_inventory() if g[1] >= args.cap_mib+650),
                                          key=lambda g: (str(g[0]) in used, g[2]//10, -g[1]))
        if not args.cpu and len(cards) < args.parts:
            raise RuntimeError(f"Need {args.parts} workers with {args.cap_mib}+650 MiB free, found {cards}")
        for i in range(args.parts):
            tag = f"{args.tag}-{i}" if args.parts > 1 else args.tag
            prev = existing.get(tag)
            if prev and (prev["live"] or prev.get("exit_code") == 0):
                print(tag, "already running or complete")
                continue
            folder = JOBS / tag
            folder.mkdir(exist_ok=True)
            device, cap = ("", 0) if args.cpu else (str(cards[i][0]), args.cap_mib/cards[i][3])
            own = cores[4*i:4*i+4] or cores[:2]
            expanded = [str(i) if a == "@i" else str(args.parts) if a == "@n" else a for a in args.arguments]
            cmd = [sys.executable, __file__, "worker", "--tag", tag, "--device", device,
                   "--cap", str(cap), "--cores", *map(str, own), "--arguments", *expanded]
            with (folder / "run.log").open("a") as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        start_new_session=True)
            write(folder / "dispatch.json", {"pid": proc.pid, "gpu": device, "args": expanded, "cores": own})
            print(tag, proc.pid, device or "cpu", own, flush=True)


if __name__ == "__main__":
    main()
