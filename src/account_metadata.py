"""Per-account UI metadata: Microsoft email address, available points, and today's earnings."""

from dataclasses import asdict, dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import threading

import constants
from file_replace import read_file, replace_file

logger = logging.getLogger(__name__)
FILENAME = "account-metadata.json"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_lock = threading.Lock()


def _today() -> str:
	return datetime.now().astimezone().date().isoformat()


def is_valid_email(value: str) -> bool:
	"""Return True for blank (clear) or a basic email address."""
	cleaned = (value or "").strip()
	return not cleaned or bool(EMAIL_PATTERN.fullmatch(cleaned))


def detect_profile_email(user_data_dir: str | Path, profile_name: str = "Default") -> str:
	"""Read the currently signed-in Microsoft account email from an Edge profile."""
	base = Path(user_data_dir)
	prefs_path = base / profile_name / "Preferences"
	try:
		prefs = json.loads(read_file(prefs_path))
		account_info = prefs.get("account_info")
		if isinstance(account_info, list):
			for entry in account_info:
				if isinstance(entry, dict):
					email = entry.get("email")
					if isinstance(email, str) and EMAIL_PATTERN.fullmatch(email.strip()):
						return email.strip()
	except (OSError, ValueError, TypeError):
		pass

	local_state_path = base / "Local State"
	try:
		local_state = json.loads(read_file(local_state_path))
		info_cache = (local_state.get("profile") or {}).get("info_cache") or {}
		profile_info = info_cache.get(profile_name)
		if isinstance(profile_info, dict):
			user_name = profile_info.get("user_name")
			if isinstance(user_name, str) and EMAIL_PATTERN.fullmatch(user_name.strip()):
				return user_name.strip()
	except (OSError, ValueError, TypeError):
		pass

	return ""


@dataclass(frozen=True)
class AccountMetadata:
	email: str = ""
	balance: int | None = None
	earned_today: int | None = None
	earned_date: str | None = None
	pending_signin: bool = False

	def earned_for_today(self, today: str | None = None) -> int | None:
		day = today or _today()
		if self.earned_date == day:
			return self.earned_today
		if self.earned_date is not None:
			return 0
		return None


class AccountMetadataStore:
	"""Thread-safe JSON store under RUNS_DIR for per-account UI metadata."""

	def __init__(self, path: str | Path | None = None):
		self._path = Path(path) if path is not None else None

	def _file_path(self) -> Path:
		return self._path if self._path is not None else Path(constants.RUNS_DIR) / FILENAME

	def _load_locked(self) -> dict[str, AccountMetadata]:
		path = self._file_path()
		try:
			payload = json.loads(read_file(path))
		except (OSError, ValueError, TypeError):
			return {}
		if not isinstance(payload, dict) or payload.get("v") != 1 or not isinstance(payload.get("accounts"), dict):
			return {}

		result: dict[str, AccountMetadata] = {}
		for name, raw in payload["accounts"].items():
			if not isinstance(name, str) or not isinstance(raw, dict):
				continue
			email = raw.get("email") if isinstance(raw.get("email"), str) else ""
			balance = raw.get("balance") if type(raw.get("balance")) is int else None
			earned_today = raw.get("earned_today") if type(raw.get("earned_today")) is int else None
			earned_date = raw.get("earned_date") if isinstance(raw.get("earned_date"), str) else None
			pending_signin = bool(raw.get("pending_signin"))
			result[name] = AccountMetadata(
				email=email,
				balance=balance,
				earned_today=earned_today,
				earned_date=earned_date,
				pending_signin=pending_signin,
			)
		return result

	def _save_locked(self, data: dict[str, AccountMetadata]) -> None:
		path = self._file_path()
		path.parent.mkdir(parents=True, exist_ok=True)
		payload = {"v": 1, "accounts": {name: asdict(meta) for name, meta in sorted(data.items())}}
		encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
		temp = None
		try:
			with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
				temp = stream.name
				stream.write(encoded)
				stream.flush()
				os.fsync(stream.fileno())
			replace_file(temp, path)
		finally:
			if temp is not None:
				try:
					Path(temp).unlink(missing_ok=True)
				except OSError:
					pass

	def get(self, account_name: str) -> AccountMetadata:
		with _lock:
			return self._load_locked().get(account_name, AccountMetadata())

	def all(self) -> dict[str, AccountMetadata]:
		with _lock:
			return self._load_locked()

	def set_email(self, account_name: str, email: str, *, pending_signin: bool = False) -> AccountMetadata:
		cleaned = (email or "").strip()
		if not is_valid_email(cleaned):
			raise ValueError("Enter a valid email address (for example, name@gmail.com or name@outlook.com).")
		with _lock:
			data = self._load_locked()
			current = data.get(account_name, AccountMetadata())
			updated = AccountMetadata(
				email=cleaned,
				balance=current.balance,
				earned_today=current.earned_today,
				earned_date=current.earned_date,
				pending_signin=bool(cleaned and pending_signin),
			)
			data[account_name] = updated
			self._save_locked(data)
			return updated

	def resolve_email(self, account_name: str, user_data_dir: str | Path, profile_name: str = "Default") -> tuple[str, bool]:
		"""Return (display_email, pending_signin) preferring the live Edge profile email."""
		detected = detect_profile_email(user_data_dir, profile_name)
		with _lock:
			data = self._load_locked()
			current = data.get(account_name, AccountMetadata())
			if current.pending_signin and current.email:
				if detected and detected.lower() == current.email.lower():
					updated = AccountMetadata(
						email=detected,
						balance=current.balance,
						earned_today=current.earned_today,
						earned_date=current.earned_date,
						pending_signin=False,
					)
					data[account_name] = updated
					self._save_locked(data)
					return detected, False
				return current.email, True
			if detected:
				if detected != current.email:
					updated = AccountMetadata(
						email=detected,
						balance=current.balance,
						earned_today=current.earned_today,
						earned_date=current.earned_date,
						pending_signin=False,
					)
					data[account_name] = updated
					self._save_locked(data)
				return detected, False
			return current.email, False

	def record_points(
		self,
		account_name: str,
		*,
		phase: str,
		balance: int | None,
		earned_today: int | None,
		before_balance: int | None = None,
	) -> AccountMetadata:
		today = _today()
		with _lock:
			data = self._load_locked()
			current = data.get(account_name, AccountMetadata())
			new_balance = balance if balance is not None else current.balance

			if earned_today is not None:
				new_earned = earned_today
				new_date = today
			elif phase == "after" and before_balance is not None and balance is not None:
				delta = max(0, balance - before_balance)
				base = current.earned_today if (current.earned_date == today and current.earned_today is not None) else 0
				new_earned = base + delta
				new_date = today
			elif current.earned_date == today:
				new_earned = current.earned_today
				new_date = current.earned_date
			else:
				new_earned = 0 if new_balance is not None else current.earned_today
				new_date = today if new_balance is not None else current.earned_date

			updated = AccountMetadata(
				email=current.email,
				balance=new_balance,
				earned_today=new_earned,
				earned_date=new_date,
				pending_signin=current.pending_signin,
			)
			data[account_name] = updated
			self._save_locked(data)
			return updated

	def delete(self, account_name: str) -> bool:
		"""Remove persisted metadata for `account_name`. Returns True if an entry existed."""
		with _lock:
			data = self._load_locked()
			removed = data.pop(account_name, None)
			if removed is None:
				return False
			self._save_locked(data)
			return True
