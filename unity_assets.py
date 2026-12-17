"""Place files produced on the iPad into an authorized Unity project, safely.

Rules
  - The project must be listed in IPAD_RELAY_UNITY_PROJECTS and contain ProjectSettings/.
  - The destination is a relative path under Assets/ (no '..', no absolute paths, no .meta).
  - An existing asset is never overwritten unless overwrite=True. Identical content is left
    untouched (no write, so Unity has nothing to reimport).
  - .meta files are never created, changed or deleted: an overwritten asset keeps its .meta,
    so its GUID and import settings stay; a new asset gets its .meta from Unity on import.
  - The file is written to <project>/Temp first, checked against the expected SHA-256, then
    moved into place in one step, so Unity never sees a partial file.
"""
import hashlib
import os
from pathlib import Path, PurePosixPath
import uuid

import unity_build

ALLOWED_SUFFIXES = {".raw", ".r16", ".r32", ".png", ".exr", ".bytes", ".json", ".txt", ".obj", ".asset", ".npy",
                    ".csv"}


class AssetError(ValueError):
    pass


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def resolve(project, asset_path):
    """Return (project_root, destination) after every check, or raise AssetError."""
    root = Path(project).resolve()
    allowed = unity_build.authorized_projects()
    if not allowed:
        raise AssetError("writing into Unity projects is disabled: set IPAD_RELAY_UNITY_PROJECTS")
    if not any(root == a or a in root.parents for a in allowed):
        raise AssetError("this project is not in IPAD_RELAY_UNITY_PROJECTS")
    if not (root / "ProjectSettings").is_dir() or not (root / "Assets").is_dir():
        raise AssetError("not a Unity project (needs Assets/ and ProjectSettings/)")
    rel = PurePosixPath(str(asset_path).replace("\\", "/"))
    if rel.is_absolute() or not rel.parts or rel.parts[0] != "Assets" or ".." in rel.parts or len(rel.parts) < 2:
        raise AssetError("asset_path must be a relative path inside Assets/, such as Assets/Generated/height.raw")
    if any(p.startswith(".") or p.endswith("~") for p in rel.parts):
        raise AssetError("hidden or ignored folders (names starting with '.' or ending with '~') are refused")
    if rel.suffix.lower() == ".meta":
        raise AssetError(".meta files are managed by Unity and are never written")
    if rel.suffix.lower() not in ALLOWED_SUFFIXES:
        raise AssetError(f"file type {rel.suffix or '(none)'} is not allowed; use one of {sorted(ALLOWED_SUFFIXES)}")
    dest = (root / Path(*rel.parts)).resolve()
    if root / "Assets" not in dest.parents:
        raise AssetError("asset_path resolves outside Assets/ (a link?)")
    return root, dest


def precheck(project, asset_path, sha, overwrite=False):
    """Decide before transferring anything: 'unchanged' (same SHA-256 already in place),
    'refuse' (different content and overwrite is False) or 'write'."""
    root, dest = resolve(project, asset_path)
    if not dest.exists():
        return "write"
    if dest.is_file() and _sha(dest) == sha:
        return "unchanged"
    return "write" if overwrite else "refuse"


def place(project, asset_path, write_temp, expected_sha=None, overwrite=False):
    """write_temp(path) must write the content to `path`. Returns what happened."""
    root, dest = resolve(project, asset_path)
    meta = dest.with_name(dest.name + ".meta")
    existed = dest.exists()
    if existed and not dest.is_file():
        raise AssetError("the destination exists and is not a file")
    temp_dir = root / "Temp" / "ipad-relay"
    temp_dir.mkdir(parents=True, exist_ok=True)
    tmp = temp_dir / f"{uuid.uuid4().hex}{dest.suffix}"
    try:
        write_temp(tmp)
        sha = _sha(tmp)
        if expected_sha and sha != expected_sha:
            raise AssetError("the received file does not match its SHA-256; nothing was written")
        if existed and _sha(dest) == sha:
            return {"asset": str(PurePosixPath(*dest.relative_to(root).parts)), "action": "unchanged",
                    "sha256": sha, "meta_preserved": meta.exists(), "note": "identical content; nothing to reimport"}
        if existed and not overwrite:
            raise AssetError("the asset exists with different content; pass overwrite=True to replace it "
                             "(its .meta and GUID are kept)")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(tmp, dest)
        return {"asset": str(PurePosixPath(*dest.relative_to(root).parts)),
                "action": "replaced" if existed else "created", "sha256": sha, "bytes": dest.stat().st_size,
                "meta_preserved": meta.exists() if existed else None,
                "note": None if existed else "Unity creates the .meta (and GUID) when it imports the new file"}
    finally:
        if tmp.exists():
            tmp.unlink()
