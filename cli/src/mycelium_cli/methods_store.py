"""Local cache, activation, credential lifecycle, and sync for approved methods.

All heavy stdlib modules (``datetime``, ``hashlib``, ``shutil``, ``subprocess``,
``tarfile``, ``tempfile``, ``urllib``) and ``httpx`` are imported inside the
functions that use them so importing this module on a hook's fast path stays
cheap (``cli/tests/test_hook_loads.py``).

Trusted kit boundary & residual OS limitation:
    Personal methods release archives are unpacked only into immutable
    directories under ``<state>/methods/releases/<manifest_sha256>/`` and are
    refused if any member uses absolute paths, traversal segments, links,
    special files, or any prefix in :data:`RESERVED_BOOTSTRAP_PREFIXES`.
    Because the kit verifier and any personal methods release execute under the
    same OS user account, they share filesystem authority: these checks stop a
    methods archive from directly overwriting kit bootstrap, credentials, or
    host hook configuration paths, but cannot isolate a compromised executable
    running as the same OS user.
"""

from __future__ import annotations

import enum
import json
import os
import time
from collections.abc import Callable, Mapping
from typing import Any, Final, NamedTuple

from mycelium_cli.paths import _dir as _xdg_dir
from mycelium_cli.paths import state_file

#: Exact same 7 prefixes enforced server-side in ``mycelium_core.services.agent_setup``.
RESERVED_BOOTSTRAP_PREFIXES: Final[tuple[str, ...]] = (
    ".claude/",
    ".codex/",
    ".gemini/",
    ".config/mycelium/",
    ".local/state/mycelium/",
    "mycelium_cli/",
    "agent_harness_adapters/",
)

RESIDUAL_OS_LIMITATION: Final[str] = (
    "The kit verifier and any personal methods release execute under the same "
    "OS user account and therefore share filesystem authority. Path reservations "
    "prevent a methods archive from directly overwriting kit bootstrap or host "
    "configuration paths, but cannot isolate a compromised executable running "
    "as the same OS user."
)

#: Credential expiry warning window (days before ``expires_at``).
EXPIRY_WARNING_DAYS: Final[int] = 14

#: Minimum interval between background hub checks.
REFRESH_INTERVAL_S: Final[float] = 300.0

#: Explicit offline/cache policy by active state status:
#: - ``verified`` (online or transient network error): prose allowed, scripts allowed.
#: - ``unverified`` (401 unauthorized): prose allowed with warning, scripts refused.
#: - ``withdrawn`` / ``stopped`` / ``none``: prose refused, scripts refused.
OFFLINE_POLICY: Final[Mapping[str, dict[str, bool]]] = {
    "verified": {"prose": True, "scripts": True},
    "unverified": {"prose": True, "scripts": False},
    "withdrawn": {"prose": False, "scripts": False},
    "stopped": {"prose": False, "scripts": False},
    "none": {"prose": False, "scripts": False},
}

_MANIFEST_NAME: Final[str] = "manifest.json"
_BUNDLE_NAME: Final[str] = "bundle.json"
_RELEASE_NAME: Final[str] = "release.json"
_ROUTING_NAME: Final[str] = "routing.json"
_SYNC_STATE_NAME: Final[str] = "sync_state.json"
_HEALTH_NAME: Final[str] = "health.json"
_ACTIVE_NAME: Final[str] = "active.json"
_CREDENTIAL_NAME: Final[str] = "methods_credential.json"
_RECONNECT_CMD: Final[str] = "mycelium auth login"
_MAX_UNPACK_BYTES: Final[int] = 64 * 1024 * 1024
_MAX_UNPACK_FILES: Final[int] = 2000


class StoreError(ValueError):
    """Base error for invalid or refused methods releases."""


class BootstrapBoundaryError(StoreError):
    """A release archive tried to write outside its isolated cache or into kit paths."""


class SchemaMismatchError(StoreError):
    """A release bundle uses a schema version or format this engine cannot evaluate."""


class RebuildMismatchError(StoreError):
    """A release bundle rebuilt locally did not match the downloaded bundle bytes."""


class SyncOutcome(enum.StrEnum):
    UNCHANGED = "unchanged"
    UPDATED = "updated"
    NO_ACTIVE_RELEASE = "no_active_release"
    WITHDRAWN = "withdrawn"
    STOPPED = "stopped"
    UNAUTHORIZED = "unauthorized"
    NETWORK_ERROR = "network_error"
    MALFORMED_RESPONSE = "malformed_response"


class ActiveRelease(NamedTuple):
    status: str
    release_sha256: str | None
    version: str | None = None
    unverified_since: str | None = None
    reason: str | None = None
    updated_at: float = 0.0

    @property
    def allows_prose(self) -> bool:
        if not self.release_sha256:
            return False
        policy = OFFLINE_POLICY.get(self.status)
        return bool(policy and policy["prose"])

    @property
    def allows_scripts(self) -> bool:
        if not self.release_sha256:
            return False
        policy = OFFLINE_POLICY.get(self.status)
        return bool(policy and policy["scripts"])

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "release_sha256": self.release_sha256,
            "version": self.version,
            "unverified_since": self.unverified_since,
            "reason": self.reason,
            "updated_at": self.updated_at,
        }


class SyncResult(NamedTuple):
    outcome: SyncOutcome
    release_sha256: str | None = None
    detail: str | None = None


def methods_root() -> str:
    return state_file("methods")


def releases_dir() -> str:
    return os.path.join(methods_root(), "releases")


def ledgers_dir() -> str:
    return os.path.join(methods_root(), "ledgers")


def active_path() -> str:
    return os.path.join(methods_root(), _ACTIVE_NAME)


def health_path() -> str:
    return os.path.join(methods_root(), _HEALTH_NAME)


def sync_state_path() -> str:
    return os.path.join(methods_root(), _SYNC_STATE_NAME)


def credential_path() -> str:
    return os.path.join(
        _xdg_dir("MYCELIUM_CONFIG_DIR", "XDG_CONFIG_HOME", ".config"),
        _CREDENTIAL_NAME,
    )


def release_dir(sha256: str) -> str:
    return os.path.join(releases_dir(), sha256)


def _atomic_write_json(path: str, data: Mapping[str, Any], *, mode: int = 0o600) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    payload = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, path)


def _read_json_dict(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _iso_now(now_ts: float | None = None) -> str:
    import datetime as dt

    ts = time.time() if now_ts is None else now_ts
    return dt.datetime.fromtimestamp(ts, tz=dt.UTC).isoformat()


def _normalize_member_path(name: str) -> str:
    if name.startswith("./"):
        name = name[2:]
    if not name or name.startswith("/") or name.startswith("\\") or "\\" in name:
        raise BootstrapBoundaryError(f"invalid archive path: {name!r}")
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise BootstrapBoundaryError(f"invalid archive path segment: {name!r}")
    return name


def is_reserved_bootstrap_path(path: str) -> bool:
    lower = path.lower()
    return any(
        lower.startswith(prefix) or lower == prefix.rstrip("/")
        for prefix in RESERVED_BOOTSTRAP_PREFIXES
    )


def _manifest_files_map(parsed: Mapping[str, Any]) -> dict[str, dict[str, Any]] | None:
    """Normalize ``manifest["files"]`` (server list or legacy dict) to ``{path: entry}``."""
    raw = parsed.get("files")
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, list):
        out: dict[str, dict[str, Any]] = {}
        for item in raw:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                return None
            out[item["path"]] = item
        return out
    return None


def _check_manifest_sha(manifest_bytes: bytes, expected_sha256: str) -> dict[str, Any]:
    import hashlib

    actual = hashlib.sha256(manifest_bytes).hexdigest()
    if expected_sha256 and actual != expected_sha256:
        raise StoreError(f"manifest sha256 mismatch: expected {expected_sha256}, got {actual}")
    try:
        parsed = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise StoreError(f"malformed manifest.json: {exc}") from exc
    if not isinstance(parsed, dict) or _manifest_files_map(parsed) is None:
        raise StoreError("manifest.json must be an object with a valid 'files' list or map")
    return parsed


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def safe_unpack_release(
    archive_bytes: bytes, expected_manifest_sha256: str, dest_dir: str
) -> dict[str, Any]:
    """Validate and atomically unpack a tar.gz release archive into ``dest_dir``.

    Refuses absolute paths, traversal segments, symlinks/hardlinks/devices,
    reserved bootstrap prefixes (case-insensitively), missing or non-first
    ``manifest.json``, manifest digest mismatch, and per-file SHA-256 mismatch.
    """
    import io
    import shutil
    import tarfile
    import tempfile

    extracted: dict[str, tuple[bytes, int]] = {}
    total_bytes = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            members = tar.getmembers()
            if not members:
                raise StoreError("release archive is empty")
            if len(members) > _MAX_UNPACK_FILES:
                raise StoreError(f"release archive has too many files ({len(members)})")
            first_name = _normalize_member_path(members[0].name)
            if first_name != _MANIFEST_NAME:
                raise StoreError(f"manifest.json must be first in archive, got {first_name!r}")
            for member in members:
                if member.issym() or member.islnk() or not member.isfile():
                    raise BootstrapBoundaryError(f"disallowed archive member type: {member.name!r}")
                rel = _normalize_member_path(member.name)
                if is_reserved_bootstrap_path(rel):
                    raise BootstrapBoundaryError(
                        f"release targets reserved kit bootstrap path: {rel!r}"
                    )
                if rel in extracted:
                    raise StoreError(f"duplicate archive member: {rel!r}")
                fh = tar.extractfile(member)
                if fh is None:
                    raise StoreError(f"unreadable archive member: {rel!r}")
                data = fh.read(_MAX_UNPACK_BYTES + 1)
                total_bytes += len(data)
                if total_bytes > _MAX_UNPACK_BYTES:
                    raise StoreError("release archive exceeds unpack byte limit")
                mode = 0o755 if (member.mode & 0o111) else 0o644
                extracted[rel] = (data, mode)
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise StoreError(f"invalid release archive: {exc}") from exc

    manifest_bytes, _ = extracted[_MANIFEST_NAME]
    manifest = _check_manifest_sha(manifest_bytes, expected_manifest_sha256)
    manifest_files = _manifest_files_map(manifest)
    if manifest_files is None:
        raise StoreError("manifest.json must contain a valid 'files' list or map")
    archive_payload_paths = {p for p in extracted if p != _MANIFEST_NAME}
    expected_paths: set[str] = set()
    for raw_path, entry in manifest_files.items():
        rel = _normalize_member_path(str(raw_path))
        if is_reserved_bootstrap_path(rel):
            raise BootstrapBoundaryError(f"manifest targets reserved kit bootstrap path: {rel!r}")
        if not isinstance(entry, dict) or "sha256" not in entry:
            raise StoreError(f"manifest entry missing sha256 for {rel!r}")
        if rel not in extracted:
            raise StoreError(f"manifest references missing file {rel!r}")
        data, _ = extracted[rel]
        actual = _sha256_hex(data)
        if actual != entry["sha256"]:
            raise StoreError(f"sha256 mismatch for {rel!r}: expected {entry['sha256']}, {actual}")
        expected_paths.add(rel)
    extra = archive_payload_paths - expected_paths
    if extra:
        raise StoreError(f"archive contains unlisted files: {sorted(extra)}")

    parent = os.path.dirname(dest_dir)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".stage-", dir=parent)
    try:
        for rel, (data, mode) in extracted.items():
            target = os.path.join(staging, rel)
            os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            try:
                os.write(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
        if os.path.exists(dest_dir):
            backup = tempfile.mkdtemp(prefix=".old-", dir=parent)
            os.rmdir(backup)
            os.replace(dest_dir, backup)
            try:
                os.replace(staging, dest_dir)
            except BaseException:
                os.replace(backup, dest_dir)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            os.replace(staging, dest_dir)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return manifest


def _load_bundle_data(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise SchemaMismatchError(f"cannot read bundle.json: {exc}") from exc
    if not isinstance(data, dict):
        raise SchemaMismatchError("bundle.json must be a JSON object")
    return data


def _validate_bundle_schema(bundle_path: str) -> dict[str, Any]:
    from agent_harness_adapters.evaluator import Bundle, BundleError

    data = _load_bundle_data(bundle_path)
    try:
        Bundle(data)
    except BundleError as exc:
        raise SchemaMismatchError(str(exc)) from exc
    return data


def _verify_local_rebuild(
    unpacked_dir: str,
    manifest: Mapping[str, Any],
    *,
    rebuild_fn: Callable[[str], bytes] | None = None,
) -> None:
    bundle_path = os.path.join(unpacked_dir, _BUNDLE_NAME)
    if not os.path.isfile(bundle_path):
        raise SchemaMismatchError("release archive lacks bundle.json")
    with open(bundle_path, "rb") as fh:
        downloaded = fh.read()

    if rebuild_fn is not None:
        try:
            rebuilt = rebuild_fn(unpacked_dir)
        except Exception as exc:
            raise RebuildMismatchError(
                f"local rebuild failed: {type(exc).__name__}: {exc}"
            ) from exc
        if rebuilt != downloaded:
            raise RebuildMismatchError("rebuilt bundle.json differs from downloaded bundle.json")
        return

    release_meta = _read_json_dict(os.path.join(unpacked_dir, _RELEASE_NAME))
    script_rel = None
    if isinstance(release_meta, dict):
        raw = release_meta.get("rebuild_script")
        if isinstance(raw, str) and raw.strip():
            script_rel = raw.strip()
    if script_rel is None:
        return

    import subprocess
    import sys
    import tempfile

    rel = _normalize_member_path(script_rel)
    if is_reserved_bootstrap_path(rel):
        raise BootstrapBoundaryError(f"rebuild script targets reserved kit path: {rel!r}")
    script_path = os.path.realpath(os.path.join(unpacked_dir, rel))
    root_real = os.path.realpath(unpacked_dir)
    if not script_path.startswith(root_real + os.sep) or not os.path.isfile(script_path):
        raise RebuildMismatchError(f"rebuild script missing or outside release: {rel!r}")
    with tempfile.TemporaryDirectory(prefix="mycelium-rebuild-") as tmp:
        out_path = os.path.join(tmp, _BUNDLE_NAME)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": tmp,
            "RELEASE_DIR": unpacked_dir,
            "OUTPUT_PATH": out_path,
        }
        cmd = (
            [sys.executable, "-P", script_path, out_path]
            if script_path.endswith(".py")
            else [
                script_path,
                out_path,
            ]
        )
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                cwd=unpacked_dir,
                env=env,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RebuildMismatchError(f"rebuild script failed to run: {exc}") from exc
        if proc.returncode != 0:
            raise RebuildMismatchError(f"rebuild script exited {proc.returncode}")
        if os.path.isfile(out_path):
            with open(out_path, "rb") as fh:
                rebuilt = fh.read()
        else:
            rebuilt = proc.stdout
    if rebuilt != downloaded:
        raise RebuildMismatchError("rebuilt bundle.json differs from downloaded bundle.json")


def read_active() -> ActiveRelease:
    raw = _read_json_dict(active_path())
    if raw is None:
        return ActiveRelease(status="none", release_sha256=None)
    sha = raw.get("release_sha256")
    return ActiveRelease(
        status=str(raw.get("status") or "none"),
        release_sha256=str(sha) if isinstance(sha, str) and sha else None,
        version=str(raw["version"]) if isinstance(raw.get("version"), str) else None,
        unverified_since=(
            str(raw["unverified_since"]) if isinstance(raw.get("unverified_since"), str) else None
        ),
        reason=str(raw["reason"]) if isinstance(raw.get("reason"), str) else None,
        updated_at=float(raw.get("updated_at") or 0.0),
    )


def write_active(active: ActiveRelease) -> None:
    _atomic_write_json(active_path(), active.as_dict())


def load_active_bundle() -> tuple[ActiveRelease, dict[str, Any] | None, dict[str, Any] | None]:
    """Return ``(active, bundle_data, routing_data)`` without touching the network."""
    active = read_active()
    if not active.allows_prose or not active.release_sha256:
        return active, None, None
    root = release_dir(active.release_sha256)
    bundle_file = os.path.join(root, _BUNDLE_NAME)
    if not os.path.isfile(bundle_file):
        record_health_fault("cache_missing", f"active release {active.release_sha256[:12]} missing")
        return active, None, None
    try:
        bundle_data = _validate_bundle_schema(bundle_file)
    except SchemaMismatchError as exc:
        record_health_fault("schema_mismatch", str(exc))
        return active, None, None
    routing = _read_json_dict(os.path.join(root, _ROUTING_NAME))
    return active, bundle_data, routing


def activate_release(
    archive_bytes: bytes,
    expected_manifest_sha256: str,
    *,
    rebuild_fn: Callable[[str], bytes] | None = None,
) -> ActiveRelease:
    """Validate, unpack, rebuild-check, and atomically activate a release archive.

    If validation, schema check, or local rebuild verification fails, records a
    health fault, cleans up staging data, and leaves the previous active release
    untouched.
    """
    import hashlib
    import shutil
    import tempfile

    os.makedirs(releases_dir(), mode=0o700, exist_ok=True)
    probe_dir = tempfile.mkdtemp(prefix=".verify-", dir=releases_dir())
    try:
        manifest = safe_unpack_release(archive_bytes, expected_manifest_sha256, probe_dir)
        actual_sha = (
            expected_manifest_sha256
            or hashlib.sha256(
                open(os.path.join(probe_dir, _MANIFEST_NAME), "rb").read()
            ).hexdigest()
        )
        _validate_bundle_schema(os.path.join(probe_dir, _BUNDLE_NAME))
        _verify_local_rebuild(probe_dir, manifest, rebuild_fn=rebuild_fn)
        final_dir = release_dir(actual_sha)
        if os.path.exists(final_dir):
            shutil.rmtree(probe_dir, ignore_errors=True)
        else:
            os.replace(probe_dir, final_dir)
    except BootstrapBoundaryError as exc:
        shutil.rmtree(probe_dir, ignore_errors=True)
        record_health_fault("bootstrap_boundary", str(exc))
        raise
    except SchemaMismatchError as exc:
        shutil.rmtree(probe_dir, ignore_errors=True)
        record_health_fault("schema_mismatch", str(exc))
        raise
    except RebuildMismatchError as exc:
        shutil.rmtree(probe_dir, ignore_errors=True)
        record_health_fault("rebuild_mismatch", str(exc))
        raise
    except StoreError as exc:
        shutil.rmtree(probe_dir, ignore_errors=True)
        record_health_fault("release_invalid", str(exc))
        raise

    version = manifest.get("version")
    active = ActiveRelease(
        status="verified",
        release_sha256=actual_sha,
        version=str(version) if isinstance(version, str) else None,
        unverified_since=None,
        reason=None,
        updated_at=time.time(),
    )
    write_active(active)
    for kind in ("schema_mismatch", "rebuild_mismatch", "release_invalid", "cache_missing"):
        clear_health_fault(kind)
    return active


def discard_active(reason: str) -> ActiveRelease:
    """Discard cached release bytes and mark active state ``withdrawn`` or ``stopped``."""
    import shutil

    status = reason if reason in ("withdrawn", "stopped", "none") else "withdrawn"
    active = ActiveRelease(
        status=status,
        release_sha256=None,
        version=None,
        unverified_since=None,
        reason=reason,
        updated_at=time.time(),
    )
    write_active(active)
    root = releases_dir()
    if os.path.isdir(root):
        shutil.rmtree(root, ignore_errors=True)
    return active


def mark_unverified(reason: str, *, now_ts: float | None = None) -> ActiveRelease:
    """Mark cached release unverified after HTTP 401; prose stays, scripts stop."""
    current = read_active()
    since = current.unverified_since or _iso_now(now_ts)
    updated = ActiveRelease(
        status="unverified",
        release_sha256=current.release_sha256,
        version=current.version,
        unverified_since=since,
        reason=reason,
        updated_at=time.time() if now_ts is None else now_ts,
    )
    write_active(updated)
    return updated


def unverified_notice(active: ActiveRelease) -> str | None:
    if active.status != "unverified":
        return None
    since = active.unverified_since or "an unknown time"
    return (
        f"Methods unverified since {since} (hub rejected credential; "
        f"cached prose only, release scripts disabled). Reconnect: {_RECONNECT_CMD}"
    )


def read_health() -> dict[str, Any]:
    raw = _read_json_dict(health_path())
    if raw is None:
        return {"faults": {}}
    faults = raw.get("faults")
    return {"faults": faults if isinstance(faults, dict) else {}}


def record_health_fault(kind: str, detail: str, *, now_ts: float | None = None) -> None:
    data = read_health()
    faults = dict(data["faults"])
    faults[kind] = {"detail": detail[:400], "at": _iso_now(now_ts)}
    _atomic_write_json(health_path(), {"faults": faults})


def clear_health_fault(kind: str) -> None:
    path = health_path()
    if not os.path.isfile(path):
        return
    data = read_health()
    faults = dict(data["faults"])
    if kind in faults:
        del faults[kind]
        _atomic_write_json(path, {"faults": faults})


def read_credential() -> dict[str, Any] | None:
    return _read_json_dict(credential_path())


def write_credential(
    *,
    secret: str,
    base_url: str,
    machine_id: str,
    machine: str,
    expires_at: str,
) -> None:
    _atomic_write_json(
        credential_path(),
        {
            "secret": secret,
            "base_url": base_url.rstrip("/"),
            "machine_id": machine_id,
            "machine": machine,
            "expires_at": expires_at,
        },
        mode=0o600,
    )


def credential_expiry_warning(
    cred: Mapping[str, Any] | None, *, now_ts: float | None = None
) -> str | None:
    """Warn when ``now >= expires_at - 14 days``; ``None`` strictly before that."""
    if not cred:
        return None
    raw_exp = cred.get("expires_at")
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return None
    import datetime as dt

    try:
        parsed = dt.datetime.fromisoformat(raw_exp.replace("Z", "+00:00"))
    except ValueError:
        return f"Methods credential expiry date could not be parsed. Reconnect: {_RECONNECT_CMD}"
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    now = dt.datetime.fromtimestamp(time.time() if now_ts is None else now_ts, tz=dt.UTC)
    remaining = parsed - now
    window = dt.timedelta(days=EXPIRY_WARNING_DAYS)
    if remaining <= dt.timedelta(0):
        return f"Methods credential expired at {parsed.isoformat()}. Reconnect: {_RECONNECT_CMD}"
    if remaining <= window:
        days = max(0, remaining.days)
        return (
            f"Methods credential expires in {days} day(s) ({parsed.isoformat()}). "
            f"Reconnect: {_RECONNECT_CMD}"
        )
    return None


def refresh_due(*, now_ts: float | None = None) -> bool:
    if read_credential() is None:
        return False
    state = _read_json_dict(sync_state_path()) or {}
    last = float(state.get("last_checked_at") or 0.0)
    now = time.time() if now_ts is None else now_ts
    return (now - last) >= REFRESH_INTERVAL_S


def _record_sync_attempt(outcome: SyncOutcome, *, now_ts: float | None = None) -> None:
    _atomic_write_json(
        sync_state_path(),
        {
            "last_checked_at": time.time() if now_ts is None else now_ts,
            "last_outcome": outcome.value,
        },
    )


def _extract_etag_sha(header_value: str | None) -> str | None:
    if not header_value:
        return None
    cleaned = header_value.strip().strip('"')
    if len(cleaned) == 64 and all(c in "0123456789abcdef" for c in cleaned.lower()):
        return cleaned.lower()
    return None


def sync_from_hub(
    *,
    client: Any | None = None,
    timeout_s: float = 5.0,
    rebuild_fn: Callable[[str], bytes] | None = None,
    now_ts: float | None = None,
) -> SyncResult:
    """Poll the hub for the person's active methods release and reconcile cache."""
    cred = read_credential()
    if cred is None:
        return SyncResult(SyncOutcome.NO_ACTIVE_RELEASE, detail="no machine credential configured")
    base_url = str(cred.get("base_url") or "").rstrip("/")
    secret = str(cred.get("secret") or "")
    if not base_url or not secret:
        return SyncResult(SyncOutcome.MALFORMED_RESPONSE, detail="incomplete machine credential")

    import httpx

    headers = {"Authorization": f"Bearer {secret}"}
    current = read_active()
    if current.release_sha256 and current.status in ("verified", "unverified"):
        headers["If-None-Match"] = f'"{current.release_sha256}"'

    owns_client = client is None
    http: Any = httpx.Client(base_url=base_url, timeout=timeout_s) if owns_client else client
    try:
        try:
            resp = http.get("/methods/manifest", headers=headers)
        except Exception as exc:  # network failure, DNS, timeout, TLS
            _record_sync_attempt(SyncOutcome.NETWORK_ERROR, now_ts=now_ts)
            return SyncResult(SyncOutcome.NETWORK_ERROR, current.release_sha256, type(exc).__name__)

        if resp.status_code == 401:
            updated = mark_unverified("http_401", now_ts=now_ts)
            record_health_fault("credential_unverified", "hub returned HTTP 401", now_ts=now_ts)
            _record_sync_attempt(SyncOutcome.UNAUTHORIZED, now_ts=now_ts)
            return SyncResult(
                SyncOutcome.UNAUTHORIZED, updated.release_sha256, "hub rejected credential (401)"
            )

        if resp.status_code == 404:
            reason = ""
            try:
                body = resp.json()
                if isinstance(body, dict):
                    params = body.get("params")
                    if isinstance(params, dict):
                        reason = str(params.get("reason") or "")
            except ValueError:
                reason = ""
            if reason == "withdrawn":
                discard_active("withdrawn")
                clear_health_fault("credential_unverified")
                _record_sync_attempt(SyncOutcome.WITHDRAWN, now_ts=now_ts)
                return SyncResult(SyncOutcome.WITHDRAWN, None, "release withdrawn")
            if reason == "stopped":
                discard_active("stopped")
                clear_health_fault("credential_unverified")
                _record_sync_attempt(SyncOutcome.STOPPED, now_ts=now_ts)
                return SyncResult(SyncOutcome.STOPPED, None, "release stopped")
            discard_active("none")
            clear_health_fault("credential_unverified")
            _record_sync_attempt(SyncOutcome.NO_ACTIVE_RELEASE, now_ts=now_ts)
            return SyncResult(SyncOutcome.NO_ACTIVE_RELEASE, None, reason or "never_activated")

        if resp.status_code == 304:
            if current.release_sha256 and current.status != "verified":
                write_active(
                    ActiveRelease(
                        status="verified",
                        release_sha256=current.release_sha256,
                        version=current.version,
                        unverified_since=None,
                        reason=None,
                        updated_at=time.time() if now_ts is None else now_ts,
                    )
                )
            clear_health_fault("credential_unverified")
            _record_sync_attempt(SyncOutcome.UNCHANGED, now_ts=now_ts)
            return SyncResult(SyncOutcome.UNCHANGED, current.release_sha256)

        if resp.status_code != 200:
            _record_sync_attempt(SyncOutcome.MALFORMED_RESPONSE, now_ts=now_ts)
            return SyncResult(
                SyncOutcome.MALFORMED_RESPONSE,
                current.release_sha256,
                f"unexpected status {resp.status_code}",
            )

        manifest_sha = _extract_etag_sha(resp.headers.get("ETag")) or _sha256_hex(resp.content)
        try:
            manifest_obj = json.loads(resp.content.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            _record_sync_attempt(SyncOutcome.MALFORMED_RESPONSE, now_ts=now_ts)
            return SyncResult(
                SyncOutcome.MALFORMED_RESPONSE,
                current.release_sha256,
                "malformed manifest JSON",
            )
        if not isinstance(manifest_obj, dict) or _manifest_files_map(manifest_obj) is None:
            _record_sync_attempt(SyncOutcome.MALFORMED_RESPONSE, now_ts=now_ts)
            return SyncResult(
                SyncOutcome.MALFORMED_RESPONSE,
                current.release_sha256,
                "manifest lacks valid files list or map",
            )
        if manifest_sha == current.release_sha256 and current.status == "verified":
            clear_health_fault("credential_unverified")
            _record_sync_attempt(SyncOutcome.UNCHANGED, now_ts=now_ts)
            return SyncResult(SyncOutcome.UNCHANGED, current.release_sha256)

        try:
            arch = http.get("/methods/archive", headers={"Authorization": f"Bearer {secret}"})
        except Exception as exc:
            _record_sync_attempt(SyncOutcome.NETWORK_ERROR, now_ts=now_ts)
            return SyncResult(SyncOutcome.NETWORK_ERROR, current.release_sha256, type(exc).__name__)
        if arch.status_code != 200:
            _record_sync_attempt(SyncOutcome.MALFORMED_RESPONSE, now_ts=now_ts)
            return SyncResult(
                SyncOutcome.MALFORMED_RESPONSE,
                current.release_sha256,
                f"archive fetch returned {arch.status_code}",
            )
        try:
            active = activate_release(arch.content, manifest_sha, rebuild_fn=rebuild_fn)
        except StoreError as exc:
            _record_sync_attempt(SyncOutcome.MALFORMED_RESPONSE, now_ts=now_ts)
            return SyncResult(SyncOutcome.MALFORMED_RESPONSE, current.release_sha256, str(exc))
        clear_health_fault("credential_unverified")
        _record_sync_attempt(SyncOutcome.UPDATED, now_ts=now_ts)
        return SyncResult(SyncOutcome.UPDATED, active.release_sha256)
    finally:
        if owns_client:
            http.close()


__all__ = [
    "EXPIRY_WARNING_DAYS",
    "OFFLINE_POLICY",
    "REFRESH_INTERVAL_S",
    "RESERVED_BOOTSTRAP_PREFIXES",
    "RESIDUAL_OS_LIMITATION",
    "ActiveRelease",
    "BootstrapBoundaryError",
    "RebuildMismatchError",
    "SchemaMismatchError",
    "StoreError",
    "SyncOutcome",
    "SyncResult",
    "activate_release",
    "active_path",
    "clear_health_fault",
    "credential_expiry_warning",
    "credential_path",
    "discard_active",
    "health_path",
    "is_reserved_bootstrap_path",
    "ledgers_dir",
    "load_active_bundle",
    "mark_unverified",
    "methods_root",
    "read_active",
    "read_credential",
    "read_health",
    "record_health_fault",
    "refresh_due",
    "release_dir",
    "releases_dir",
    "safe_unpack_release",
    "sync_from_hub",
    "sync_state_path",
    "unverified_notice",
    "write_active",
    "write_credential",
]
