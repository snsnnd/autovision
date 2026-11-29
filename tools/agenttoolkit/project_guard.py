# -*- coding: utf-8 -*-
"""project_guard.py - holder check + fingerprinted backups for MVP/PCP files.

Core safety rules (AGENTS.md): MVP saves memory state over disk files, so
before ANY modification of Project/*.xml or VirPCP/*.pcp:
  1. check-holders  -> all holder programs must be closed
  2. backup         -> copy target files away with a manifest of fingerprints
  3. ... modify ...
  4. verify         -> confirm files are byte-identical to the manifest

Usage:
  python project_guard.py check
  python project_guard.py backup --root D:/vision_work \
      --dest /tmp/opencode/bak_20260924 \
      --files bin_win64/Project/test.xml VirPCP/flash0.pcp
  python project_guard.py verify --root D:/vision_work --manifest /tmp/opencode/bak_20260924/manifest.json
"""
import argparse
import hashlib
import json
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

HOLDERS = ["MVPlatform", "MVP_QApp", "MVP_Console", "MVP_ParaTuning", "PCPlatform", "VirQt"]


def holder_count():
    cmd = "@(Get-Process " + ",".join(HOLDERS) + " -ErrorAction SilentlyContinue).Count"
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, check=True)
    return int((r.stdout or "0").strip() or 0)


def holder_names():
    # @(Get-Process ...).ProcessName succeeds (empty list) even when nothing is
    # running; a bare pipeline sets $? = false and powershell.exe exits 1.
    cmd = "@(Get-Process " + ",".join(HOLDERS) + " -ErrorAction SilentlyContinue).ProcessName"
    r = subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd],
                       capture_output=True, text=True, check=True)
    return [n for n in r.stdout.split() if n]


def assert_no_holders():
    names = holder_names()
    if names:
        raise SystemExit("ERROR: holder program(s) still running: %s\n"
                         "Close them (or ask the user) before writing project files." % ", ".join(sorted(set(names))))


def fingerprint(path):
    path = Path(path)
    raw = path.read_bytes()
    return {"sha256": hashlib.sha256(raw).hexdigest(),
            "md5": hashlib.md5(raw).hexdigest(),
            "size": len(raw),
            "mtime_ns": path.stat().st_mtime_ns}


def backup(root, files, dest):
    assert_no_holders()
    root, dest = Path(root), Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for rel in files:
        src = Path(root) / rel
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists():
            # 备份只增不改：同一目录里已有同名备份时拒绝覆盖，避免丢掉更早的状态
            raise SystemExit("备份目标已存在，拒绝覆盖: %s" % out)
        shutil.copy2(src, out)
        assert out.read_bytes() == src.read_bytes()
        manifest[rel] = fingerprint(src)
    (dest / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                        encoding="utf-8")
    print("BACKUP=" + str(dest))
    return manifest


def verify(root, manifest_path):
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    bad = [rel for rel, want in manifest.items() if fingerprint(Path(root) / rel) != want]
    if bad:
        raise SystemExit("CHANGED since manifest: " + "; ".join(bad))
    print("OK: all %d file(s) unchanged" % len(manifest))


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="list running holder processes")
    b = sub.add_parser("backup", help="backup files with fingerprint manifest")
    b.add_argument("--root", required=True, help="project root, e.g. D:/vision_work")
    b.add_argument("--dest", required=True, help="backup destination directory")
    b.add_argument("--files", nargs="+", required=True, help="paths relative to --root")
    v = sub.add_parser("verify", help="verify files still match a manifest")
    v.add_argument("--root", required=True)
    v.add_argument("--manifest", required=True)
    a = p.parse_args()
    if a.cmd == "check":
        print("holders:", holder_count(), holder_names())
    elif a.cmd == "backup":
        backup(a.root, a.files, a.dest)
    else:
        verify(a.root, a.manifest)


if __name__ == "__main__":
    main()
