"""Finish the frozen capacity study on two disjoint four-card groups."""
import argparse
from collections import deque
from pathlib import Path
import fcntl
import os
import time

from .base_v2_corpus import gpu_devices
from .base_v2_pipeline import child, summarize
from .base_v2_window import children, option, process, same_process, spawn, stop_training
from .v1_run import digest, freeze, read, write


def train_status(out, arm):
    p = out / "runs" / arm / "status.json"
    return read(p) if p.exists() else {}


def diagnostic_fixtures(out):
    """Use saved weights for near-equal updates and the late learning curve."""
    oracle = out / "development-protocol.json"
    diag = out / "diagnostics/epoch-controls-401"
    diag.mkdir(parents=True, exist_ok=True)
    freeze(diag / "development-protocol.json", read(oracle))
    conditions = {}
    matched = [(size, games, epoch) for size in ("small", "base") for games, epoch in ((5000, 4), (20000, 1))]
    late = [("small", 20000, 3), ("base", 20000, 3), ("base", 20000, 6)]
    for size, games, epoch in (*matched, *late):
        name = f"{size}-{games}-epoch-{epoch}"
        source = out / "runs" / f"{size}-{games}-401" / f"epoch-{epoch:02d}.pt"
        target = diag / "runs" / name / "best.pt"
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            os.link(source, target)
        report = read(source.with_suffix(".json"))
        if digest(target) != report["sha256"]:
            raise ValueError(f"Wrong diagnostic checkpoint: {target}")
        conditions[name] = {"source": str(source), "sha256": report["sha256"], "updates": report["updates"]}
    freeze(diag / "conditions.json", conditions)
    return [(diag, name) for name in conditions]


def training_job(out, arm, cards, cores):
    name, size, games, seed = arm
    directory = out / "runs" / name
    env = dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(c["uuid"] for c in cards), ROYALE_DEVICE="cuda")
    command = ["taskset", "-c", ",".join(map(str, cores)),
               *child("torch.distributed.run", "--standalone", "--nproc_per_node=4", "-m", "arena_lab.base_v2_train",
                      "--corpus", out, "--out", directory, "--size", size, "--games", games, "--seed", seed,
                      "--epochs", 6, "--cap-mib", 4400)]
    return spawn(command, env, directory / "train.log")


def development_job(folder, name, cores):
    env = dict(os.environ, CUDA_VISIBLE_DEVICES="", ROYALE_DEVICE="cpu")
    command = child("arena_lab.base_v2_pipeline", "dev-cpu", "--out", folder, "--arm", name,
                    "--parts", 12, "--cpu-cores", ",".join(map(str, cores)))
    return spawn(command, env, folder / "runs" / name / "cpu-dev.log")


def complete_development(folder, arm):
    return (folder / "runs" / arm / "development.json").exists()


class RunningDevelopment:
    def __init__(self, ref, folder, arm):
        self.ref, self.folder, self.arm = ref, folder, arm
        self.returncode = None

    def poll(self):
        if same_process(self.ref) is None:
            self.returncode = int(not complete_development(self.folder, self.arm))
        return self.returncode


def active_development(out, pid, diagnostic_root):
    ref = process(pid) if pid else None
    if ref is None:
        return None
    folder = Path(option(ref, "--out") or ".")
    arm = option(ref, "--arm")
    if ("arena_lab.base_v2_pipeline" not in ref.args or "dev-cpu" not in ref.args or
            folder not in (out, diagnostic_root) or not arm or Path(arm).name != arm):
        raise ValueError("Only this study's active CPU evaluation can be handed off")
    return folder, arm, RunningDevelopment(ref, folder, arm)


def run(out, adopt_cpu=None):
    p = out / "pipeline-status.json"
    if p.exists() and process(read(p)["orchestrator_pid"]):
        raise RuntimeError("The previous coordinator is still active")
    protocol = read(out / "training-protocol.json")
    arms = protocol["arms"]
    needed = {arm[0] for arm in arms}
    plan = [["base-20000-647", "base-20000-983"],
            ["small-20000-647", "small-20000-983", "base-5000-983", "small-5000-983"]]
    missing = {arm[0] for arm in arms if train_status(out, arm[0]).get("stage") != "complete"}
    if not missing <= {n for names in plan for n in names} or not {n for names in plan for n in names} <= needed:
        raise ValueError("Unexpected incomplete arms in the frozen study")
    assigned = ("0,1,2,3", "4,5,6,7")
    cores = sorted(os.sched_getaffinity(0))
    if len(cores) < 80:
        raise RuntimeError("Insufficient separate CPU cores on this node")
    eval_cores = cores[16:64]
    ranks_cores = (cores[:16], cores[64:80])
    diagnostics = diagnostic_fixtures(out)
    freeze(out / "eight-card-protocol.json", {"lanes": [{"gpus": g.split(","), "arms": names} for g, names in zip(assigned, plan)],
           "main_protocol_sha256": digest(out / "training-protocol.json"), "diagnostics": [n for _, n in diagnostics],
           "evaluation": {"device": "cpu", "workers": 12, "fixtures_per_arm": 512}})
    my_pid = os.getpid()
    (out / "pipeline.pid").write_text(f"{my_pid}\n", encoding="utf8")
    by_name = {arm[0]: arm for arm in arms}
    pending = [deque(n for n in names if n in missing) for names in plan]
    active = {}
    last_ranks = {}
    eval_job = active_development(out, adopt_cpu, diagnostics[0][0])
    failed = []
    evaluated = {(eval_job[0], eval_job[1])} if eval_job else set()
    started = time.time()

    def report(stage):
        row = {"stage": stage, "orchestrator_pid": my_pid, "ts": time.time(), "started": started,
               "lanes": [{"gpus": g.split(","), "active_arm": active[i][0] if i in active else None,
                          "launcher_pid": active[i][1].pid if i in active else None,
                          "queued": list(pending[i])} for i, g in enumerate(assigned)],
               "cpu_development_arm": eval_job[1] if eval_job else None,
               "cpu_development_root": str(eval_job[0]) if eval_job else None, "errors": failed}
        write(out / "eight-card-status.json", row)
        write(p, row)

    try:
        while True:
            for i, (name, job) in list(active.items()):
                launch = process(job.pid)
                if launch:
                    run_dir = str(out / "runs" / name)
                    for rank in children(launch):
                        if "arena_lab.base_v2_train" in rank.args and option(rank, "--out") == run_dir:
                            last_ranks[i][rank.pid] = rank
                code = job.poll()
                if code is None:
                    continue
                active.pop(i)
                last_ranks.pop(i)
                if code or train_status(out, name).get("stage") != "complete":
                    failed.append({"training": name, "exit_code": code})
            for i, visible in enumerate(assigned):
                if i in active or not pending[i]:
                    continue
                cards = gpu_devices(visible)
                if len({c["uuid"] for c in cards}) != 4:
                    raise ValueError("Expected four separate devices per learner")
                if min(c["free_mib"] for c in cards) < 5000:
                    continue
                arm = pending[i].popleft()
                active[i] = arm, training_job(out, by_name[arm], cards, ranks_cores[i])
                last_ranks[i] = {}
            if eval_job and eval_job[2].poll() is not None:
                where, name, job = eval_job
                if job.returncode or not complete_development(where, name):
                    failed.append({"development": str(where / "runs" / name), "exit_code": job.returncode})
                eval_job = None
            todo = diagnostics + [(out, name) for name in (a[0] for a in arms)
                                  if train_status(out, name).get("stage") == "complete"]
            if not eval_job:
                for where, name in todo:
                    if (where, name) in evaluated or complete_development(where, name):
                        continue
                    eval_job = where, name, development_job(where, name, eval_cores)
                    evaluated.add((where, name))
                    break
            idle = not active and not any(pending) and not eval_job
            if idle:
                if all(complete_development(out, arm[0]) for arm in arms):
                    summarize(out, arms, [])
                report("complete_with_errors" if failed else "complete")
                return
            report("parallel_study")
            time.sleep(10)
    finally:
        for i, (_, job) in active.items():
            launch = process(job.pid)
            if launch:
                stop_training(launch, list(last_ranks[i].values()))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--adopt-cpu", type=int, help="Keep an already running CPU development job during the handoff")
    args = p.parse_args()
    if args.out.resolve().parent != Path.cwd() / "outputs":
        raise ValueError("Expected an experiment under this project's outputs directory")
    with (args.out / ".eight-card.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run(args.out, args.adopt_cpu)


if __name__ == "__main__":
    main()
