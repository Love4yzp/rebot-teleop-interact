#!/usr/bin/env python3
"""Push a multi-arch OCI layout tarball to Harbor with optional `history` stripped.

Omitting the optional OCI config `history` array avoids Tengine HTTP 405 errors
on base-image build-step strings when pushing to sensecraft-missionpack.seeed.cn.

Credentials are read from SEEED_REGISTRY_USER + SEEED_REGISTRY_PASSWORD when
set (CI / GitHub Actions), falling back to ~/.docker/config.json locally.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_REGISTRY = "sensecraft-missionpack.seeed.cn"
DEFAULT_REPO = "solution/rebot-teleop-interact"


def get_basic_auth(registry: str) -> str:
    user = os.environ.get("SEEED_REGISTRY_USER", "").strip()
    password = os.environ.get("SEEED_REGISTRY_PASSWORD", "")
    if user and password:
        return base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")

    cfg_path = Path.home() / ".docker" / "config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        auths = cfg.get("auths", {})
        for key in (registry, f"https://{registry}", f"https://{registry}/v2/"):
            entry = auths.get(key)
            if entry and entry.get("auth"):
                return entry["auth"]

    raise RuntimeError(
        f"Missing credentials for {registry}: set SEEED_REGISTRY_USER and "
        "SEEED_REGISTRY_PASSWORD, or log in with `docker login`."
    )


def get_bearer_token(registry: str, repo: str) -> str:
    basic = get_basic_auth(registry)
    url = (
        f"https://{registry}/service/token"
        f"?service=harbor-registry&scope=repository:{repo}:push,pull"
    )
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {basic}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    token = data.get("token") or data.get("access_token")
    if not token:
        raise RuntimeError("No bearer token returned by Harbor")
    return token


def blob_exists(registry: str, repo: str, token: str, digest: str) -> bool:
    url = f"https://{registry}/v2/{repo}/blobs/{digest}"
    req = urllib.request.Request(
        url, method="HEAD", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def upload_blob(
    registry: str, repo: str, token: str, digest: str, data: bytes, label: str
) -> None:
    if blob_exists(registry, repo, token, digest):
        print(
            f"  [skip] {label} {digest[:19]} ({len(data)} B already present)",
            flush=True,
        )
        return

    init_url = f"https://{registry}/v2/{repo}/blobs/uploads/"
    req = urllib.request.Request(
        init_url,
        method="POST",
        data=b"",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        location = resp.headers["Location"]

    if location.startswith("/"):
        location = f"https://{registry}{location}"
    sep = "&" if "?" in location else "?"
    put_url = f"{location}{sep}digest={urllib.parse.quote(digest, safe='')}"

    put_req = urllib.request.Request(
        put_url,
        method="PUT",
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
        },
    )
    try:
        with urllib.request.urlopen(put_req, timeout=600) as resp:
            if resp.status not in (200, 201, 202):
                raise RuntimeError(f"Unexpected status {resp.status} uploading {label}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} uploading {label} ({digest}): {body}") from exc

    print(
        f"  [push] {label} {digest[:19]} ({len(data) / 1024 / 1024:.2f} MiB)",
        flush=True,
    )


def put_manifest(
    registry: str, repo: str, token: str, ref: str, media_type: str, payload: bytes
) -> str:
    url = f"https://{registry}/v2/{repo}/manifests/{ref}"
    req = urllib.request.Request(
        url,
        method="PUT",
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": media_type,
            "Content-Length": str(len(payload)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.headers.get("Docker-Content-Digest", "")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} putting manifest {ref}: {body}") from exc


def sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def read_blob(tf: tarfile.TarFile, digest: str) -> bytes:
    algo, hexhash = digest.split(":", 1)
    member = tf.getmember(f"blobs/{algo}/{hexhash}")
    fh = tf.extractfile(member)
    if fh is None:
        raise RuntimeError(f"Missing blob in OCI archive: {digest}")
    return fh.read()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tar", required=True, type=Path, help="Path to OCI layout tar")
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument(
        "--tag",
        action="append",
        required=True,
        dest="tags",
        help="Target image tag (may be passed multiple times)",
    )
    args = parser.parse_args()

    token = get_bearer_token(args.registry, args.repo)
    print(f"Authenticated to {args.registry}/{args.repo}.", flush=True)

    with tarfile.open(args.tar, "r") as tf:
        index_json = json.loads(tf.extractfile("index.json").read().decode("utf-8"))
        top_desc = index_json["manifests"][0]
        top_index = json.loads(read_blob(tf, top_desc["digest"]).decode("utf-8"))

        new_manifests = []
        for entry in top_index["manifests"]:
            plat = entry.get("platform", {})
            plat_str = f"{plat.get('os', '?')}/{plat.get('architecture', '?')}"
            print(f"\nProcessing {plat_str}...", flush=True)

            manifest = json.loads(read_blob(tf, entry["digest"]).decode("utf-8"))

            for idx, layer in enumerate(manifest["layers"], 1):
                layer_bytes = read_blob(tf, layer["digest"])
                upload_blob(
                    args.registry,
                    args.repo,
                    token,
                    layer["digest"],
                    layer_bytes,
                    f"{plat_str} layer {idx}/{len(manifest['layers'])}",
                )

            cfg = json.loads(read_blob(tf, manifest["config"]["digest"]).decode("utf-8"))
            removed = len(cfg.pop("history", []))
            clean_cfg = json.dumps(cfg, separators=(",", ":"), sort_keys=True).encode("utf-8")
            clean_cfg_digest = sha256_digest(clean_cfg)
            print(
                f"  [cfg]  stripped {removed} history entries -> {clean_cfg_digest[:19]} ({len(clean_cfg)} B)",
                flush=True,
            )
            upload_blob(
                args.registry,
                args.repo,
                token,
                clean_cfg_digest,
                clean_cfg,
                f"{plat_str} config",
            )

            manifest["config"]["digest"] = clean_cfg_digest
            manifest["config"]["size"] = len(clean_cfg)
            manifest_bytes = json.dumps(manifest, separators=(",", ":")).encode("utf-8")
            manifest_digest = sha256_digest(manifest_bytes)
            media_type = manifest.get("mediaType", entry["mediaType"])
            returned = put_manifest(
                args.registry, args.repo, token, manifest_digest, media_type, manifest_bytes
            )
            print(f"  [mfst] pushed {plat_str} -> {returned or manifest_digest}", flush=True)

            new_entry = dict(entry)
            new_entry["digest"] = manifest_digest
            new_entry["size"] = len(manifest_bytes)
            new_manifests.append(new_entry)

        new_index = dict(top_index)
        new_index["manifests"] = new_manifests
        index_bytes = json.dumps(new_index, separators=(",", ":")).encode("utf-8")
        index_mt = new_index.get("mediaType", "application/vnd.oci.image.index.v1+json")

        for tag in args.tags:
            returned = put_manifest(args.registry, args.repo, token, tag, index_mt, index_bytes)
            print(
                f"\n[DONE] Published {args.registry}/{args.repo}:{tag} -> {returned}",
                flush=True,
            )


if __name__ == "__main__":
    main()
