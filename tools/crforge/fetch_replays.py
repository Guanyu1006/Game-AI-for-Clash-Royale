"""Download documented public replay releases and verify every file against the pinned inventory."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess


from .paths import CORPUS_ROOT as ROOT
MIRROR = "https://hf-mirror.com"


def matches(path, spec):
    if not path.is_file() or path.stat().st_size != spec["size"]:
        return False
    if "lfs" in spec:
        with path.open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest() == spec["lfs"]["sha256"]
    header = f'blob {spec["size"]}\0'.encode()
    return hashlib.sha1(header + path.read_bytes()).hexdigest() == spec["blobId"]


def fetch(source, revision, folder, spec):
    relative = PurePosixPath(spec["rfilename"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Unexpected upstream path {relative}")
    path = folder.joinpath(*relative.parts)
    if matches(path, spec):
        return relative.as_posix()
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    url = f"{MIRROR}/datasets/{source}/resolve/{revision}/{relative.as_posix()}"
    if not matches(partial, spec):
        curl = shutil.which("curl.exe") or shutil.which("curl")
        if curl is None:
            raise RuntimeError("curl is required")
        result = subprocess.run(
            [curl, "--fail", "--silent", "--show-error", "--location", "--connect-timeout", "9",
             "--max-time", "180", "--retry", "2", "--retry-delay", "2", "--output", str(partial), url],
            capture_output=True,
        )
        if result.returncode:
            raise RuntimeError(f"{relative} download failed with curl exit {result.returncode}")
    if not matches(partial, spec):
        raise ValueError(f"Hash or size mismatch: {relative}")
    partial.replace(path)
    return relative.as_posix()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("nov15", "original"))
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    inventory = ROOT / f"{args.source}-hf-metadata.json"
    if not inventory.is_file():
        inventory = Path(__file__).parent / "sources" / inventory.name
    manifest = json.loads(inventory.read_text(encoding="utf8"))
    if manifest["private"] or manifest["gated"]:
        raise ValueError("Expected a public, ungated source release")
    folder = ROOT / "raw" / args.source
    allowed = {"README.md", "README.zh-CN.md", "manifest.json", "SHA256SUMS", "compatibility.json", "LICENSE"}
    specs = [
        spec for spec in manifest["siblings"]
        if spec["rfilename"] in allowed or spec["rfilename"].startswith("replays/")
        or (args.source == "nov15" and spec["rfilename"].startswith("actions/"))
    ]
    specs.sort(key=lambda spec: (spec["rfilename"] not in allowed, not spec["rfilename"].startswith("replays/"),
                                 spec["rfilename"]))
    complete, errors = [], {}
    print(json.dumps({"source": manifest["id"], "revision": manifest["sha"], "files": len(specs),
                      "bytes": sum(spec["size"] for spec in specs)}), flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        jobs = {executor.submit(fetch, manifest["id"], manifest["sha"], folder, spec): spec for spec in specs}
        for job in as_completed(jobs):
            try:
                complete.append(job.result())
                if len(complete) == len(specs) or len(complete) % 8 == 0:
                    print(f"{len(complete)}/{len(specs)} verified", flush=True)
            except (ValueError, RuntimeError, OSError) as exc:
                errors[jobs[job]["rfilename"]] = str(exc)
                print(str(exc), flush=True)
    receipt = {"source": manifest["id"], "revision": manifest["sha"], "mirror": MIRROR,
               "verified": sorted(complete), "failed": errors}
    (folder / "download-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf8")
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
