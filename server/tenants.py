"""Multi-tenant groups for the bodycam gateway.

ESP ingest stays on device tokens. Dashboard users log in and only see
devices/data that belong to their group(s).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_GROUP_ID = "default"
PBKDF2_ITERS = 120_000


@dataclass
class Group:
    id: str
    name: str
    created_at: float = field(default_factory=time.time)


@dataclass
class User:
    id: str
    username: str
    password_hash: str
    role: str = "operator"  # operator | admin | superadmin
    group_ids: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    active: bool = True


@dataclass
class DeviceBinding:
    device_id: str
    group_id: str
    label: str = ""
    created_at: float = field(default_factory=time.time)


class TenantStore:
    def __init__(self, data_dir: Path, secret: str):
        self.data_dir = Path(data_dir)
        self.root = self.data_dir / "tenants"
        self.root.mkdir(parents=True, exist_ok=True)
        self.secret = (secret or "change-me-tenant-secret").encode("utf-8")
        self._lock = threading.RLock()
        self.groups: dict[str, Group] = {}
        self.users: dict[str, User] = {}
        self.devices: dict[str, DeviceBinding] = {}
        self._load()

    def _path(self, name: str) -> Path:
        return self.root / name

    def _atomic_write(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    def _load(self) -> None:
        with self._lock:
            gpath = self._path("groups.json")
            upath = self._path("users.json")
            dpath = self._path("devices.json")
            if gpath.exists():
                raw = json.loads(gpath.read_text(encoding="utf-8") or "[]")
                self.groups = {g["id"]: Group(**g) for g in raw if g.get("id")}
            if upath.exists():
                raw = json.loads(upath.read_text(encoding="utf-8") or "[]")
                users = {}
                for u in raw:
                    if not u.get("id") or not u.get("username"):
                        continue
                    users[u["username"].lower()] = User(
                        id=u["id"],
                        username=u["username"],
                        password_hash=u["password_hash"],
                        role=u.get("role") or "operator",
                        group_ids=list(u.get("group_ids") or []),
                        created_at=float(u.get("created_at") or time.time()),
                        active=bool(u.get("active", True)),
                    )
                self.users = users
            if dpath.exists():
                raw = json.loads(dpath.read_text(encoding="utf-8") or "[]")
                self.devices = {
                    d["device_id"]: DeviceBinding(
                        device_id=d["device_id"],
                        group_id=d.get("group_id") or DEFAULT_GROUP_ID,
                        label=d.get("label") or "",
                        created_at=float(d.get("created_at") or time.time()),
                    )
                    for d in raw
                    if d.get("device_id")
                }

    def save(self) -> None:
        with self._lock:
            self._atomic_write(
                self._path("groups.json"),
                [asdict(g) for g in sorted(self.groups.values(), key=lambda x: x.id)],
            )
            self._atomic_write(
                self._path("users.json"),
                [asdict(u) for u in sorted(self.users.values(), key=lambda x: x.username.lower())],
            )
            self._atomic_write(
                self._path("devices.json"),
                [asdict(d) for d in sorted(self.devices.values(), key=lambda x: x.device_id)],
            )

    @staticmethod
    def hash_password(password: str, salt: str | None = None) -> str:
        salt = salt or secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            PBKDF2_ITERS,
        ).hex()
        return f"pbkdf2_sha256${PBKDF2_ITERS}${salt}${digest}"

    @classmethod
    def verify_password(cls, password: str, password_hash: str) -> bool:
        try:
            algo, iters_s, salt, digest = password_hash.split("$", 3)
            if algo != "pbkdf2_sha256":
                return False
            iters = int(iters_s)
            check = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                iters,
            ).hex()
            return hmac.compare_digest(check, digest)
        except Exception:
            return False

    def bootstrap(
        self,
        admin_user: str = "admin",
        admin_password: str = "admin123",
        seed_devices: list[str] | None = None,
    ) -> None:
        with self._lock:
            changed = False
            if DEFAULT_GROUP_ID not in self.groups:
                self.groups[DEFAULT_GROUP_ID] = Group(
                    id=DEFAULT_GROUP_ID,
                    name="Default Group",
                )
                changed = True
            uname = (admin_user or "admin").strip().lower() or "admin"
            if uname not in self.users:
                self.users[uname] = User(
                    id=secrets.token_hex(8),
                    username=uname,
                    password_hash=self.hash_password(admin_password or "admin123"),
                    role="superadmin",
                    group_ids=[DEFAULT_GROUP_ID],
                )
                changed = True
                print(f"[tenant] bootstrap superadmin user={uname}", flush=True)
            for device_id in seed_devices or []:
                did = (device_id or "").strip()
                if not did:
                    continue
                if did not in self.devices:
                    self.devices[did] = DeviceBinding(
                        device_id=did,
                        group_id=DEFAULT_GROUP_ID,
                        label=did,
                    )
                    changed = True
            if changed:
                self.save()

    def ensure_device(self, device_id: str, group_id: str | None = None) -> DeviceBinding:
        device_id = (device_id or "").strip()
        if not device_id:
            raise ValueError("device_id required")
        with self._lock:
            existing = self.devices.get(device_id)
            if existing:
                return existing
            gid = (group_id or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID
            if gid not in self.groups:
                self.groups[gid] = Group(id=gid, name=gid)
            binding = DeviceBinding(device_id=device_id, group_id=gid, label=device_id)
            self.devices[device_id] = binding
            self.save()
            return binding

    def set_device_group(self, device_id: str, group_id: str, label: str | None = None) -> DeviceBinding:
        device_id = (device_id or "").strip()
        group_id = (group_id or "").strip()
        if not device_id or not group_id:
            raise ValueError("device_id and group_id required")
        with self._lock:
            if group_id not in self.groups:
                raise KeyError("group not found")
            binding = self.devices.get(device_id) or DeviceBinding(
                device_id=device_id,
                group_id=group_id,
                label=label or device_id,
            )
            binding.group_id = group_id
            if label is not None:
                binding.label = label
            self.devices[device_id] = binding
            self.save()
            return binding

    def create_group(self, group_id: str, name: str) -> Group:
        group_id = (group_id or "").strip().lower().replace(" ", "-")
        name = (name or group_id).strip() or group_id
        if not group_id:
            raise ValueError("group_id required")
        with self._lock:
            if group_id in self.groups:
                raise ValueError("group already exists")
            group = Group(id=group_id, name=name)
            self.groups[group_id] = group
            self.save()
            return group

    def create_user(
        self,
        username: str,
        password: str,
        role: str,
        group_ids: list[str],
    ) -> User:
        username = (username or "").strip().lower()
        role = (role or "operator").strip().lower()
        if role not in ("operator", "admin", "superadmin"):
            raise ValueError("invalid role")
        if not username or not password:
            raise ValueError("username/password required")
        with self._lock:
            if username in self.users:
                raise ValueError("user already exists")
            for gid in group_ids:
                if gid not in self.groups:
                    raise KeyError(f"group not found: {gid}")
            user = User(
                id=secrets.token_hex(8),
                username=username,
                password_hash=self.hash_password(password),
                role=role,
                group_ids=list(dict.fromkeys(group_ids)),
            )
            self.users[username] = user
            self.save()
            return user

    @staticmethod
    def _gen_password(n: int = 10) -> str:
        alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        return "".join(secrets.choice(alphabet) for _ in range(max(6, n)))

    def _next_bodycam_ids(self, count: int) -> list[str]:
        """Allocate bodycam-XX ids not already locked to another tenant group."""
        count = max(0, int(count))
        out: list[str] = []
        # Prefer ids that do not exist yet.
        n = 1
        while len(out) < count and n <= 200:
            did = f"bodycam-{n:02d}"
            if did not in self.devices:
                out.append(did)
            n += 1
        # Then reuse units still on the default group.
        n = 1
        while len(out) < count and n <= 200:
            did = f"bodycam-{n:02d}"
            binding = self.devices.get(did)
            if binding and binding.group_id == DEFAULT_GROUP_ID and did not in out:
                out.append(did)
            n += 1
        if len(out) < count:
            raise ValueError("not enough free bodycam slots (bodycam-01..200)")
        return out

    def provision_group(
        self,
        group_id: str,
        name: str,
        user_count: int = 1,
        device_count: int = 0,
        device_ids: list[str] | None = None,
        username_prefix: str | None = None,
    ) -> dict[str, Any]:
        """Create a group + N dashboard users + assign bodycam device slots.

        Bodycam ESP still uses the shared BODYCAM_TOKEN. Only device_id differs.
        """
        group = self.create_group(group_id, name)
        prefix = (username_prefix or group.id).strip().lower().replace(" ", "")
        user_count = max(0, min(50, int(user_count or 0)))
        created_users: list[dict[str, str]] = []
        for i in range(1, user_count + 1):
            base = f"{prefix}{i}" if user_count > 1 else prefix
            username = base
            n = 2
            while username in self.users:
                username = f"{base}{n}"
                n += 1
            password = self._gen_password()
            user = self.create_user(username, password, "operator", [group.id])
            created_users.append(
                {
                    "username": user.username,
                    "password": password,
                    "role": user.role,
                }
            )

        assigned: list[dict[str, Any]] = []
        ids = [str(d).strip() for d in (device_ids or []) if str(d).strip()]
        if not ids and device_count:
            with self._lock:
                ids = self._next_bodycam_ids(int(device_count))
        for did in ids:
            binding = self.set_device_group(did, group.id, did)
            assigned.append(asdict(binding))

        return {
            "group": asdict(group),
            "users": created_users,
            "devices": assigned,
            "note": (
                "ESP bodycam tetap pakai BODYCAM_TOKEN bersama di firmware. "
                "Yang membedakan unit hanya Device ID; grup hanya mengatur siapa yang melihat di dashboard."
            ),
        }

    def list_users_for_actor(self, actor: User) -> list[dict]:
        with self._lock:
            users = list(self.users.values())
        out = []
        for u in sorted(users, key=lambda x: x.username.lower()):
            if actor.role == "superadmin" or set(u.group_ids) & set(actor.group_ids):
                out.append(self.public_user(u))
        return out

    def authenticate(self, username: str, password: str) -> User | None:
        username = (username or "").strip().lower()
        with self._lock:
            user = self.users.get(username)
            if not user or not user.active:
                return None
            if not self.verify_password(password, user.password_hash):
                return None
            return user

    def issue_token(self, user: User, ttl_sec: int = 12 * 3600) -> str:
        payload = {
            "uid": user.id,
            "u": user.username,
            "r": user.role,
            "g": list(user.group_ids),
            "exp": int(time.time()) + int(ttl_sec),
            "n": secrets.token_hex(8),
        }
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        import base64

        body_b64 = base64.urlsafe_b64encode(body).decode("ascii").rstrip("=")
        sig = hmac.new(self.secret, body_b64.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body_b64}.{sig}"

    def parse_token(self, token: str) -> dict[str, Any] | None:
        import base64

        token = (token or "").strip()
        if not token or "." not in token:
            return None
        body_b64, sig = token.rsplit(".", 1)
        expect = hmac.new(self.secret, body_b64.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expect, sig):
            return None
        pad = "=" * (-len(body_b64) % 4)
        try:
            payload = json.loads(base64.urlsafe_b64decode(body_b64 + pad).decode("utf-8"))
        except Exception:
            return None
        if int(payload.get("exp") or 0) < time.time():
            return None
        return payload

    def user_from_token(self, token: str) -> User | None:
        payload = self.parse_token(token)
        if not payload:
            return None
        username = str(payload.get("u") or "").lower()
        with self._lock:
            user = self.users.get(username)
            if not user or not user.active:
                return None
            # Prefer live group membership over stale token claims.
            return user

    def group_ids_for_user(self, user: User) -> set[str]:
        if user.role == "superadmin":
            with self._lock:
                return set(self.groups.keys())
        return set(user.group_ids or [])

    def device_group(self, device_id: str) -> str:
        with self._lock:
            binding = self.devices.get(device_id)
            if binding:
                return binding.group_id
        return DEFAULT_GROUP_ID

    def can_access_device(self, user: User, device_id: str) -> bool:
        if not device_id:
            return False
        if user.role == "superadmin":
            return True
        return self.device_group(device_id) in self.group_ids_for_user(user)

    def filter_device_ids(self, user: User, device_ids: list[str]) -> list[str]:
        allowed = self.group_ids_for_user(user)
        if user.role == "superadmin":
            return list(device_ids)
        out = []
        for did in device_ids:
            if self.device_group(did) in allowed:
                out.append(did)
        return out

    def list_groups_for_user(self, user: User) -> list[dict]:
        allowed = self.group_ids_for_user(user)
        with self._lock:
            groups = [
                asdict(g)
                for g in sorted(self.groups.values(), key=lambda x: x.name.lower())
                if g.id in allowed
            ]
        return groups

    def list_devices_for_user(self, user: User) -> list[dict]:
        allowed = self.group_ids_for_user(user)
        with self._lock:
            items = []
            for binding in sorted(self.devices.values(), key=lambda x: x.device_id):
                if user.role == "superadmin" or binding.group_id in allowed:
                    items.append(asdict(binding))
            return items

    def public_user(self, user: User) -> dict:
        return {
            "id": user.id,
            "username": user.username,
            "role": user.role,
            "group_ids": list(self.group_ids_for_user(user))
            if user.role == "superadmin"
            else list(user.group_ids),
        }
