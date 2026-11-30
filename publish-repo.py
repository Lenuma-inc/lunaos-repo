#!/usr/bin/env python3
"""Publish verified repository files without replacing unchanged packages."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time


SAFE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._+@:%-]*")


def repository_files(root: Path, repo: str) -> dict[str, str]:
    if not SAFE_NAME.fullmatch(repo):
        raise ValueError("Unsafe repository name")
    hashes = {}
    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        if not SAFE_NAME.fullmatch(path.name) or path.resolve().parent != root.resolve():
            raise ValueError(f"Unsafe repository file: {path.name}")
        with path.open("rb") as stream:
            hashes[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
    for suffix in ("db", "files"):
        if f"{repo}.{suffix}.sig" not in hashes:
            raise ValueError(f"Missing database signature: {repo}.{suffix}.sig")
    indexed = database_packages(root / f"{repo}.db")
    if database_packages(root / f"{repo}.files") != indexed:
        raise ValueError("Package and file databases do not match")
    for name, digest in indexed.items():
        if hashes.get(name) != digest or name + ".sig" not in hashes:
            raise ValueError(f"Missing or mismatched package/signature: {name}")
    packages = {name for name in hashes if name.endswith(".pkg.tar.zst")}
    if not indexed or set(indexed) != packages:
        raise ValueError("Repository database does not match the package set")
    for name in hashes:
        for suffix in (".sig", ".buildbot.json"):
            if name.endswith(".pkg.tar.zst" + suffix) and name[:-len(suffix)] not in indexed:
                raise ValueError(f"Orphaned package file: {name}")
    return hashes


def database_packages(path: Path) -> dict[str, str]:
    packages = {}
    with tarfile.open(path) as archive:
        for entry in archive.getmembers():
            if not entry.name.endswith("/desc") or not entry.isfile():
                continue
            stream = archive.extractfile(entry)
            if stream is None:
                raise ValueError("Unreadable database entry")
            fields = stream.read().decode().splitlines()
            try:
                name = fields[fields.index("%FILENAME%") + 1]
                digest = fields[fields.index("%SHA256SUM%") + 1]
            except (ValueError, IndexError) as exc:
                raise ValueError("Incomplete repository database entry") from exc
            if (not name.endswith(".pkg.tar.zst") or not SAFE_NAME.fullmatch(name) or
                    not re.fullmatch(r"[a-f0-9]{64}", digest) or name in packages):
                raise ValueError("Invalid repository database package")
            packages[name] = digest
    return packages


def release_assets(repository: str, release_id: int) -> dict[str, dict]:
    result = subprocess.run(["gh", "api", "--paginate", "--jq", ".[] | [.id, .name, .digest] | @tsv",
                             f"repos/{repository}/releases/{release_id}/assets"],
                            check=True, text=True, capture_output=True)
    assets = {}
    for line in result.stdout.splitlines():
        asset_id, name, digest = line.split("\t")
        if not SAFE_NAME.fullmatch(name):
            raise ValueError("Unsafe release asset name")
        assets[name] = {"id": int(asset_id), "digest": digest}
    return assets


def delete_release_asset(repository: str, asset_id: int) -> None:
    for attempt in range(3):
        try:
            subprocess.run(["gh", "api", "--method", "DELETE",
                            f"repos/{repository}/releases/assets/{asset_id}"], check=True)
            return
        except subprocess.CalledProcessError:
            if attempt == 2:
                raise
            time.sleep(attempt + 1)


def publish_release(root: Path, repo: str, hashes: dict[str, str], metadata: set[str]) -> None:
    repository = os.environ["GH_REPO"]
    endpoint = f"repos/{repository}/releases/tags/{repo}"
    result = subprocess.run(["gh", "api", endpoint], text=True, capture_output=True)
    if result.returncode:
        if "HTTP 404" not in result.stderr:
            raise RuntimeError("Could not read the release; refusing to replace it")
        subprocess.run(["gh", "release", "create", repo, "--title", "LunaOS package repository",
                        "--notes", "Updated package repository"], check=True)
        result = subprocess.run(["gh", "api", endpoint], check=True, text=True, capture_output=True)
    release_id = json.loads(result.stdout)["id"]
    assets = release_assets(repository, release_id)
    changed = {name for name, digest in hashes.items()
               if assets.get(name, {}).get("digest") != "sha256:" + digest}
    for names, required in ((changed - metadata, hashes.keys() - metadata),
                            (changed & metadata, hashes.keys())):
        if names:
            subprocess.run(["gh", "release", "upload", repo, "--clobber",
                            *(str(root / name) for name in sorted(names))], check=True)
        current = release_assets(repository, release_id)
        for name in required:
            if current.get(name, {}).get("digest") != "sha256:" + hashes[name]:
                raise RuntimeError(f"Release verification failed: {name}")
    for name, asset in assets.items():
        if name not in hashes:
            delete_release_asset(repository, asset["id"])
    print(f"[OK] Release: {len(changed)} changed files uploaded")


def publish_s3(root: Path, repo: str, hashes: dict[str, str], metadata: set[str]) -> None:
    bucket = os.environ["AWS_BUCKET_NAME"]
    endpoint = os.environ["AWS_ENDPOINT_URL"]
    if not endpoint.startswith("https://") or endpoint == "https://":
        raise ValueError("AWS_ENDPOINT_URL must use HTTPS")
    region = os.environ.get("AWS_REGION")
    if not region:
        match = re.match(r"^https://s3\.([a-z0-9-]+)\.[a-z0-9.-]+(?::[0-9]+)?(?:/|$)", endpoint)
        if not match:
            raise ValueError("Cannot infer region from AWS_ENDPOINT_URL; set AWS_REGION")
        region = match[1]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", bucket):
        raise ValueError("Unsafe S3 bucket name")
    prefix = "lunaos-repo/"
    target = f"s3://{bucket}/{prefix}"
    catalog = f"{repo}.sha256.json"
    with tempfile.TemporaryDirectory(prefix="lunaos-publish-") as temp:
        staging = Path(temp)
        config = staging / "aws.conf"
        config.write_text("[default]\ns3 =\n    addressing_style = path\n")
        env = dict(os.environ, AWS_CONFIG_FILE=str(config), AWS_PAGER="",
                   AWS_REQUEST_CHECKSUM_CALCULATION="when_required",
                   AWS_RESPONSE_CHECKSUM_VALIDATION="when_required")

        def aws(*args):
            return subprocess.run(["aws", "--endpoint-url", endpoint,
                                   "--region", region, *args], env=env, text=True, check=True,
                                  stdout=subprocess.PIPE).stdout

        def list_remote():
            result = json.loads(aws("s3api", "list-objects-v2", "--bucket", bucket,
                                    "--prefix", prefix, "--delimiter", "/", "--output", "json"))
            return {key[len(prefix):] for item in (result.get("Contents") or [])
                    if (key := item["Key"]).startswith(prefix) and key != prefix
                    and "/" not in key[len(prefix):]}

        present = list_remote()
        old_hashes = {}
        if catalog in present:
            previous = staging / "previous.json"
            aws("s3", "cp", target + catalog, str(previous), "--only-show-errors")
            try:
                old_hashes = json.loads(previous.read_text())
                if not isinstance(old_hashes, dict):
                    raise ValueError("Expected a hash mapping")
            except ValueError:
                print("[WARN] Invalid upload catalog; uploading all files")
                old_hashes = {}
        changed = {name for name, digest in hashes.items() if old_hashes.get(name) != digest or name not in present}
        for phase, required in (("packages", hashes.keys() - metadata), ("databases", hashes.keys())):
            selected = changed & (metadata if phase == "databases" else hashes.keys() - metadata)
            if selected:
                sizes = {name: (root / name).stat().st_size for name in sorted(selected)}
                total_bytes = sum(sizes.values())
                uploaded_bytes = 0
                print(f"[INFO] S3 {repo}: uploading {len(sizes)} {phase} files", flush=True)
                started = time.monotonic()

                def upload(name):
                    print(f"[INFO] S3 {repo}: uploading {name}", flush=True)
                    aws("s3", "cp", str((root / name).resolve()), target + name, "--only-show-errors")
                    return name

                with ThreadPoolExecutor(max_workers=1 if phase == "databases" else 4) as pool:
                    uploads = [pool.submit(upload, name) for name in sizes]
                    for done, future in enumerate(as_completed(uploads), 1):
                        name = future.result()
                        uploaded_bytes += sizes[name]
                        elapsed = max(time.monotonic() - started, 0.001)
                        rate = uploaded_bytes / elapsed
                        eta = int((total_bytes - uploaded_bytes) / rate + 0.5) if rate else 0
                        print(f"[OK] S3 {repo}: uploaded {name} ({done}/{len(sizes)}, "
                              f"{rate / 1048576:.2f} MiB/s avg, "
                              f"ETA {eta // 3600:02d}:{eta // 60 % 60:02d}:{eta % 60:02d})", flush=True)
            present = list_remote()
            if missing := required - present:
                raise RuntimeError("S3 verification failed: " + ", ".join(sorted(missing)))
        obsolete = sorted(name for name in present - hashes.keys() - {catalog} if not name.startswith("."))
        if any(not SAFE_NAME.fullmatch(name) for name in obsolete):
            raise ValueError("Unsafe remote filename; refusing cleanup")
        for name in obsolete:
            aws("s3", "rm", target + name, "--only-show-errors")
        local_catalog = staging / catalog
        local_catalog.write_text(json.dumps(hashes, sort_keys=True) + "\n")
        aws("s3", "cp", str(local_catalog), target + catalog, "--only-show-errors")
        print(f"[OK] S3: {len(changed)} changed files uploaded")


def main() -> None:
    root = Path(os.environ["PKGDEST"])
    repo = os.environ["repo"]
    hashes = repository_files(root, repo)
    metadata = {f"{repo}.{suffix}" for suffix in ("db", "db.sig", "db.tar.gz", "db.tar.gz.sig",
                                                 "files", "files.sig", "files.tar.gz", "files.tar.gz.sig")}
    if sys.argv[1:] == ["release"]:
        publish_release(root, repo, hashes, metadata)
    elif sys.argv[1:] == ["s3"]:
        publish_s3(root, repo, hashes, metadata)
    else:
        raise ValueError("Expected release or s3")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"[ERROR] Publication command failed with exit code {exc.returncode}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, RuntimeError, KeyError, tarfile.TarError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)
