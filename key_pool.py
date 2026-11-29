import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from rate_limiter import SlidingWindowRateLimiter

logger = logging.getLogger("TornQuestBot.KeyPool")


SAFE_DEFAULT_MAX_RPM = 35
SAFE_MIN_RPM = 5
SAFE_MAX_RPM = 50  # Hard safety ceiling: leaves >=50 req/min headroom under Torn's 100 req/min limit


@dataclass
class KeyEntry:
    discord_id: int
    torn_name: str
    torn_id: int
    api_key: str
    active: bool = True
    max_rpm: int = SAFE_DEFAULT_MAX_RPM
    calls_made: int = 0
    paused_reason: Optional[str] = None
    added_at: float = field(default_factory=time.time)
    limiter: SlidingWindowRateLimiter = field(init=False, repr=False)

    def __post_init__(self) -> None:
        clamped = max(SAFE_MIN_RPM, min(SAFE_MAX_RPM, int(self.max_rpm)))
        self.max_rpm = clamped
        self.limiter = SlidingWindowRateLimiter(
            max_calls=clamped,
            period_seconds=60.0,
            smooth_spacing=True,
        )

    def to_dict(self) -> dict:
        return {
            "discord_id": self.discord_id,
            "torn_name": self.torn_name,
            "torn_id": self.torn_id,
            "api_key": self.api_key,
            "active": self.active,
            "max_rpm": self.max_rpm,
            "calls_made": self.calls_made,
            "paused_reason": self.paused_reason,
            "added_at": self.added_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "KeyEntry":
        return cls(
            discord_id=int(data["discord_id"]),
            torn_name=str(data.get("torn_name", "Unknown")),
            torn_id=int(data.get("torn_id", 0)),
            api_key=str(data["api_key"]),
            active=bool(data.get("active", True)),
            max_rpm=int(data.get("max_rpm", SAFE_DEFAULT_MAX_RPM)),
            calls_made=int(data.get("calls_made", 0)),
            paused_reason=data.get("paused_reason"),
            added_at=float(data.get("added_at", time.time())),
        )


class KeyPool:
    """
    Manages team member Torn API keys with per-user activation toggles,
    strict per-key rate-limit ceilings, and load-balanced round-robin selection.
    """

    def __init__(
        self,
        storage_path: Optional[Path] = None,
        encryption_key: Optional[str] = None,
    ):
        self.storage_path = storage_path
        self._entries: dict[int, KeyEntry] = {}
        self._rr_cursor: int = 0
        self._lock = asyncio.Lock()
        self._fernet = self._init_fernet(encryption_key)
        if self.storage_path and self.storage_path.exists():
            self._load()

    def _init_fernet(self, explicit_key: Optional[str]) -> Optional[Fernet]:
        """Resolve Fernet cipher from explicit arg, KEY_POOL_ENCRYPTION_KEY env, or 0600 keyfile."""
        raw_key = (explicit_key or os.getenv("KEY_POOL_ENCRYPTION_KEY", "")).strip()
        if raw_key:
            return Fernet(raw_key.encode("utf-8"))
        if not self.storage_path:
            return None
        key_file = self.storage_path.parent / ".key_pool.key"
        if key_file.exists():
            key_bytes = key_file.read_text(encoding="utf-8").strip().encode("utf-8")
            return Fernet(key_bytes)
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        generated = Fernet.generate_key()
        tmp_key = key_file.with_suffix(".key.tmp")
        tmp_key.write_bytes(generated)
        try:
            os.chmod(tmp_key, 0o600)
        except OSError:
            pass
        os.replace(tmp_key, key_file)
        logger.info(
            "Generated local key-pool encryption key at %s (set KEY_POOL_ENCRYPTION_KEY in .env to manage explicitly).",
            key_file,
        )
        return Fernet(generated)

    def set_key(
        self,
        discord_id: int,
        torn_name: str,
        torn_id: int,
        api_key: str,
        max_rpm: int = SAFE_DEFAULT_MAX_RPM,
    ) -> KeyEntry:
        entry = KeyEntry(
            discord_id=discord_id,
            torn_name=torn_name,
            torn_id=torn_id,
            api_key=api_key,
            active=True,
            max_rpm=max_rpm,
        )
        self._entries[discord_id] = entry
        self._save()
        return entry

    def pause_key(self, discord_id: int, reason: Optional[str] = "Paused by user") -> Optional[KeyEntry]:
        entry = self._entries.get(discord_id)
        if not entry:
            return None
        entry.active = False
        entry.paused_reason = reason
        self._save()
        return entry

    def resume_key(self, discord_id: int) -> Optional[KeyEntry]:
        entry = self._entries.get(discord_id)
        if not entry:
            return None
        entry.active = True
        entry.paused_reason = None
        self._save()
        return entry

    def remove_key(self, discord_id: int) -> bool:
        if discord_id not in self._entries:
            return False
        del self._entries[discord_id]
        self._save()
        return True

    def get_entry(self, discord_id: int) -> Optional[KeyEntry]:
        return self._entries.get(discord_id)

    def list_entries(self) -> list[KeyEntry]:
        return list(self._entries.values())

    def active_entries(self) -> list[KeyEntry]:
        return [e for e in self._entries.values() if e.active]

    def active_count(self) -> int:
        return sum(1 for e in self._entries.values() if e.active)

    def total_rpm_capacity(self) -> int:
        return sum(e.limiter.max_calls for e in self._entries.values() if e.active)

    async def acquire_next_key(self) -> Optional[KeyEntry]:
        """
        Select an active key, preferring the key with the most remaining calls
        in its current 60s window (breaking ties via round-robin), then wait for
        its rate-limiter slot.
        """
        async with self._lock:
            active = self.active_entries()
            if not active:
                return None

            n = len(active)
            ordered = [active[(self._rr_cursor + i) % n] for i in range(n)]
            chosen = max(ordered, key=lambda e: e.limiter.remaining_calls())
            self._rr_cursor = (active.index(chosen) + 1) % n

        await chosen.limiter.acquire()
        if not chosen.active:
            return None
        chosen.calls_made += 1
        return chosen

    def _load(self) -> None:
        if not self.storage_path or not self.storage_path.exists():
            return
        try:
            raw = json.loads(self.storage_path.read_text(encoding="utf-8"))
            migrated_from_plaintext = False
            if raw.get("encrypted") is True and "ciphertext" in raw:
                if not self._fernet:
                    logger.error("Encrypted key pool found at %s but no encryption key is available.", self.storage_path)
                    return
                decrypted = self._fernet.decrypt(raw["ciphertext"].encode("utf-8"))
                payload = json.loads(decrypted.decode("utf-8"))
            else:
                payload = raw
                migrated_from_plaintext = True

            for item in payload.get("keys", []):
                entry = KeyEntry.from_dict(item)
                self._entries[entry.discord_id] = entry

            if migrated_from_plaintext and self._fernet:
                self._save()
                logger.info("Migrated legacy plaintext key pool at %s to encrypted storage.", self.storage_path)
        except (InvalidToken, ValueError, KeyError, OSError) as exc:
            logger.error("Failed to load key pool from %s: %s", self.storage_path, exc)

    def _save(self) -> None:
        if not self.storage_path:
            return
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"keys": [e.to_dict() for e in self._entries.values()]}
        if self._fernet:
            token = self._fernet.encrypt(json.dumps(payload).encode("utf-8")).decode("utf-8")
            envelope = {"version": 2, "encrypted": True, "ciphertext": token}
            serialized = json.dumps(envelope, indent=2)
        else:
            serialized = json.dumps(payload, indent=2)

        tmp_path = self.storage_path.with_suffix(self.storage_path.suffix + ".tmp")
        tmp_path.write_text(serialized, encoding="utf-8")
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, self.storage_path)
