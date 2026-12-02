"""Desktop UI for running Microsoft Rewards accounts individually or all at once."""

from dataclasses import asdict
import logging
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import dotenv

import accounts
import account_metadata
import browser
from constants import DOTENV_PATH
import desktop_utils
import log_utils
import main as farmer_main
import queries
import run_lock
import run_record

logger = logging.getLogger(__name__)

SIGNIN_URL = "https://rewards.bing.com/"
POLL_INTERVAL_MS = 100
MAX_LOG_LINES = 1500
DEFAULT_MAX_ATTEMPTS = 2
DEFAULT_RESTART_DELAY = 5.0


def _configured_account_names() -> list[str]:
	raw = os.environ.get(accounts.ACCOUNTS_ENV_VAR, "").strip()
	if not raw:
		return []
	return [part.strip() for part in raw.split(",") if part.strip()]


def add_account_to_env(
	name: str,
	*,
	email: str = "",
	dotenv_path: str | None = None,
	metadata_store: account_metadata.AccountMetadataStore | None = None,
) -> accounts.Account:
	"""Validate `name` (and optional `email`), persist to `.env`, and create its profile directory."""
	cleaned = (name or "").strip()
	if not accounts.directory_name_is_valid(cleaned):
		raise ValueError(
			"Invalid account name. Use letters, digits, dot, dash, or underscore, "
			"with no spaces and no trailing dot."
		)

	cleaned_email = (email or "").strip()
	if not account_metadata.is_valid_email(cleaned_email):
		raise ValueError("Enter a valid email address (for example, name@gmail.com or name@outlook.com).")

	existing = _configured_account_names()
	if any(item.lower() == cleaned.lower() for item in existing):
		raise ValueError(f"Account '{cleaned}' already exists.")

	updated_names = [*existing, cleaned]
	env_file = Path(dotenv_path or DOTENV_PATH)
	env_file.parent.mkdir(parents=True, exist_ok=True)
	if not env_file.exists():
		env_file.write_text("", encoding="utf-8")

	dotenv.set_key(
		str(env_file),
		accounts.ACCOUNTS_ENV_VAR,
		",".join(updated_names),
		quote_mode="never",
	)
	os.environ[accounts.ACCOUNTS_ENV_VAR] = ",".join(updated_names)

	account = next(acc for acc in accounts.configured() if acc.name == cleaned)
	os.makedirs(account.user_data_dir, exist_ok=True)
	if cleaned_email:
		detected = account_metadata.detect_profile_email(account.user_data_dir, account.profile_name)
		needs_signin = not detected or detected.lower() != cleaned_email.lower()
		(metadata_store or account_metadata.AccountMetadataStore()).set_email(
			account.name,
			cleaned_email,
			pending_signin=needs_signin,
		)
	return account


def delete_account_from_env(
	account: accounts.Account,
	*,
	dotenv_path: str | None = None,
	metadata_store: account_metadata.AccountMetadataStore | None = None,
) -> None:
	"""Delete an individual profile directory, remove it from `.env`, and clear its metadata."""
	root = os.path.realpath(os.environ.get(accounts.DATA_DIR_ENV_VAR, accounts.DEFAULT_ROOT_DATA_DIR))
	resolved = os.path.realpath(account.user_data_dir)

	if account.is_default or resolved == root:
		target_dir = Path(resolved) / account.profile_name
		if target_dir.exists():
			shutil.rmtree(target_dir)
	else:
		if os.path.commonpath([root, resolved]) != root:
			raise ValueError(f"Profile directory for '{account.name}' resolves outside USER_DATA_DIR.")
		if Path(resolved).exists():
			shutil.rmtree(resolved)

	existing = _configured_account_names()
	updated_names = [item for item in existing if item.lower() != account.name.lower()]
	env_file = Path(dotenv_path or DOTENV_PATH)
	if env_file.exists():
		dotenv.set_key(
			str(env_file),
			accounts.ACCOUNTS_ENV_VAR,
			",".join(updated_names),
			quote_mode="never",
		)
	if updated_names:
		os.environ[accounts.ACCOUNTS_ENV_VAR] = ",".join(updated_names)
	else:
		os.environ.pop(accounts.ACCOUNTS_ENV_VAR, None)

	(metadata_store or account_metadata.AccountMetadataStore()).delete(account.name)


class _UILogHandler(logging.Handler):
	"""Forward formatted log records onto the UI queue without blocking workers."""

	def __init__(self, event_queue: queue.Queue, formatter: logging.Formatter):
		super().__init__(logging.INFO)
		self._queue = event_queue
		self.setFormatter(formatter)

	def emit(self, record: logging.LogRecord) -> None:
		try:
			self._queue.put(("log", record.levelname, self.format(record)))
		except Exception:
			pass


class AccountManager:
	"""Coordinates concurrent farming runs, single-account starts, and sign-in."""

	def __init__(
		self,
		event_queue: queue.Queue | None = None,
		metadata_store: account_metadata.AccountMetadataStore | None = None,
		*,
		max_attempts: int = DEFAULT_MAX_ATTEMPTS,
		restart_delay: float = DEFAULT_RESTART_DELAY,
	):
		self.events: queue.Queue = event_queue if event_queue is not None else queue.Queue()
		self.metadata = metadata_store or account_metadata.AccountMetadataStore()
		self.max_attempts = max(1, max_attempts)
		self.restart_delay = max(0.0, restart_delay)
		self._lock = threading.Lock()
		self._farming_accounts: set[str] = set()
		self._signin_accounts: set[str] = set()
		self._account_stops: dict[str, threading.Event] = {}
		self._signin_drivers: dict[str, object] = {}
		self._active_threads: list[threading.Thread] = []
		self._run_lock: run_lock.RunLock | None = None
		self._stop_event = threading.Event()
		self._desktop_managed = False
		self._session_started = 0
		self._session_failed = 0
		self._session_total = 0

	def active_names(self) -> set[str]:
		with self._lock:
			return self._farming_accounts | self._signin_accounts

	def is_busy(self) -> bool:
		with self._lock:
			return bool(self._farming_accounts or self._signin_accounts)

	def start_accounts(
		self,
		target_accounts: list[accounts.Account],
		*,
		plan: farmer_main.RunPlan | None = None,
	) -> tuple[bool, str]:
		"""Start one or more accounts concurrently. Returns (started, message)."""
		farmer_main._plan = plan or farmer_main.RunPlan()
		farmer_main._plan = farmer_main.dataclasses.replace(
			farmer_main._plan,
			read_state=(
				farmer_main._plan.read_state
				or farmer_main._plan.only_if_open
				or farmer_main._plan.check_only
			),
		)

		with self._lock:
			busy = self._farming_accounts | self._signin_accounts
			to_start = [acc for acc in target_accounts if acc.name not in busy]
			if not to_start:
				return False, "Selected account(s) are already running."

			fresh_session = self._run_lock is None
			if fresh_session:
				run_id = run_record.new_run_id()
				acquired = run_lock.acquire("ui", run_id)
				if acquired is None:
					info = run_lock.status()
					owner = info.owner if info else "unknown"
					since = info.since if info else "unknown"
					return (
						False,
						f"Another rewards-farmer run is already active (started {since} by {owner}).",
					)
				self._run_lock = acquired
				self._session_started = 0
				self._session_failed = 0
				self._session_total = 0
				run_record.open_run(
					"ui",
					[acc.name for acc in to_start],
					asdict(farmer_main._plan),
					run_id=run_id,
				)

			use_batch_desktop = not self._farming_accounts and len(to_start) > 1
			if use_batch_desktop:
				desktop_utils.reset_virtual_desktop_state()
				if not desktop_utils.prepare_desktop_before_launch():
					if fresh_session:
						run_record.close_run("failed", 1, "Virtual desktop preparation failed")
						self._run_lock.release()
						self._run_lock = None
					return False, "Could not prepare Windows Virtual Desktop before launching."
				self._desktop_managed = True
			elif fresh_session:
				desktop_utils.reset_virtual_desktop_state()
				self._desktop_managed = False

			self._stop_event.clear()
			launch_tracker = farmer_main._LaunchTracker(len(to_start)) if use_batch_desktop else None
			account_stops: dict[str, threading.Event] = {}
			for acc in to_start:
				acc_stop = threading.Event()
				self._account_stops[acc.name] = acc_stop
				account_stops[acc.name] = acc_stop
				self._farming_accounts.add(acc.name)
				self._session_total += 1
				self.events.put(("account_status", acc.name, "running", "Opening Edge..."))

			if use_batch_desktop and launch_tracker is not None:
				waiter = threading.Thread(
					target=self._wait_and_switch_desktop,
					args=(launch_tracker,),
					name="ui-desktop-switch",
					daemon=True,
				)
				self._active_threads.append(waiter)
				waiter.start()

			for acc in to_start:
				worker = threading.Thread(
					target=self._run_worker,
					args=(acc, launch_tracker, account_stops[acc.name]),
					name=f"ui-account-{acc.name}",
					daemon=True,
				)
				self._active_threads.append(worker)
				worker.start()

		if len(to_start) > 1:
			return True, f"Started {len(to_start)} accounts at once."
		return True, f"Started {to_start[0].name}."

	def _wait_and_switch_desktop(self, launch_tracker: farmer_main._LaunchTracker) -> None:
		while not launch_tracker.all_launched.wait(timeout=0.2):
			if self._stop_event.is_set():
				return
		try:
			desktop_utils.switch_back_after_launch()
		except Exception as exc:
			logger.warning("Could not switch back from virtual desktop: %s", exc)

	def _run_worker(
		self,
		account: accounts.Account,
		launch_tracker: farmer_main._LaunchTracker | None,
		account_stop: threading.Event,
	) -> None:
		status = "failed"
		detail = "Failed (see log)"
		before_balance: int | None = None

		def on_points(phase: str, balance: int | None, earned_today: int | None) -> None:
			nonlocal before_balance
			if phase == "before" and balance is not None:
				before_balance = balance
			updated = self.metadata.record_points(
				account.name,
				phase=phase,
				balance=balance,
				earned_today=earned_today,
				before_balance=before_balance,
			)
			self.events.put(("account_points", account.name, updated.balance, updated.earned_for_today()))

		try:
			attempt = 1
			while True:
				attempt_task_failure = False

				def on_task_failure(_task_id: str, _reason: str | None) -> None:
					nonlocal attempt_task_failure
					attempt_task_failure = True

				ok = farmer_main._run_account_entry(
					account,
					multi_account=True,
					launch_tracker=launch_tracker if attempt == 1 else None,
					stop_event=account_stop,
					points_callback=on_points,
					on_task_failure=on_task_failure,
				)

				if account_stop.is_set() or self._stop_event.is_set():
					status, detail = "stopped", "Stopped by user"
					break

				had_error = (not ok) or attempt_task_failure
				if not had_error:
					status, detail = "done", "Completed"
					break

				if attempt >= self.max_attempts:
					status, detail = "failed", f"Failed after {attempt} attempt{'s' if attempt != 1 else ''} (see log)"
					break

				next_attempt = attempt + 1
				delay = self.restart_delay * attempt
				logger.warning(
					"[RETRY] %s: issue during reward claim or connection; restarting in %.1fs (attempt %s/%s)",
					account.name,
					delay,
					next_attempt,
					self.max_attempts,
				)
				self.events.put((
					"account_status",
					account.name,
					"restarting",
					f"Issue detected — restarting in {delay:.0f}s (attempt {next_attempt}/{self.max_attempts})...",
				))
				if account_stop.wait(timeout=delay) or self._stop_event.is_set():
					status, detail = "stopped", "Stopped by user"
					break
				attempt = next_attempt
				self.events.put((
					"account_status",
					account.name,
					"running",
					f"Restarting Edge (attempt {attempt}/{self.max_attempts})...",
				))
		finally:
			self.events.put(("account_status", account.name, status, detail))
			with self._lock:
				if status == "done":
					self._session_started += 1
				elif status == "failed":
					self._session_failed += 1
				self._farming_accounts.discard(account.name)
				if self._account_stops.get(account.name) is account_stop:
					self._account_stops.pop(account.name, None)
				if not self._farming_accounts:
					self._finish_session_locked()

	def stop_account(self, account_name: str) -> tuple[bool, str]:
		"""Stop a single running or signing-in account."""
		with self._lock:
			acc_stop = self._account_stops.get(account_name)
			active = account_name in self._farming_accounts or account_name in self._signin_accounts
			signin_driver = self._signin_drivers.get(account_name)
		if not active or acc_stop is None:
			return False, f"Account '{account_name}' is not running."

		acc_stop.set()
		self.events.put(("account_status", account_name, "stopping", "Stopping..."))
		farmer_main.stop_account(account_name)
		if signin_driver is not None:
			try:
				signin_driver.quit()
			except Exception:
				pass
		logger.info("Stop requested for account '%s'.", account_name)
		return True, f"Stopping {account_name}."

	def stop_all(self) -> tuple[bool, str]:
		"""Stop all currently running or signing-in accounts."""
		with self._lock:
			names = list(self._farming_accounts | self._signin_accounts)
			stops = list(self._account_stops.values())
			signin_drivers = list(self._signin_drivers.values())
		if not names:
			return False, "No accounts are currently running."

		self._stop_event.set()
		for stop_ev in stops:
			stop_ev.set()
		for name in names:
			self.events.put(("account_status", name, "stopping", "Stopping..."))
			farmer_main.stop_account(name)
		for driver in signin_drivers:
			try:
				driver.quit()
			except Exception:
				pass
		logger.info("Stop all requested for %s account(s).", len(names))
		return True, f"Stopping {len(names)} account(s)."

	def _finish_session_locked(self) -> None:
		try:
			if self._desktop_managed:
				desktop_utils.cleanup_virtual_desktop()
				self._desktop_managed = False
		except Exception as exc:
			logger.warning("Virtual desktop cleanup failed: %s", exc)

		recorder = run_record.current()
		stats = recorder.stats if recorder is not None else {}
		if self._stop_event.is_set():
			result, code = "stopped", 130
		elif self._session_started == 0:
			result, code = "failed", 1
		elif any(stats.get(k) for k in ("task_fail", "browser_failed", "account_error")) or self._session_failed > 0:
			result, code = "partial", 0
		else:
			result, code = "ok", 0

		try:
			run_record.close_run(result, code)
		finally:
			if self._run_lock is not None:
				self._run_lock.release()
				self._run_lock = None
		self.events.put(("session_idle", self._session_started, self._session_total))

	def sign_in_account(self, account: accounts.Account, *, target_email: str = "") -> tuple[bool, str]:
		"""Open a non-headless Edge window on rewards.bing.com for manual sign-in."""
		with self._lock:
			if account.name in self._farming_accounts or account.name in self._signin_accounts:
				return False, f"Account '{account.name}' is currently busy."
			acc_stop = threading.Event()
			self._account_stops[account.name] = acc_stop
			self._signin_accounts.add(account.name)
			prompt_msg = f"Sign in as {target_email} in Edge, then close window..." if target_email else "Sign in via Edge, then close window..."
			self.events.put(("account_status", account.name, "signin", prompt_msg))

		worker = threading.Thread(
			target=self._signin_worker,
			args=(account, target_email.strip(), acc_stop),
			name=f"ui-signin-{account.name}",
			daemon=True,
		)
		with self._lock:
			self._active_threads.append(worker)
		worker.start()
		return True, f"Opened Edge for '{account.name}' sign-in."

	def _signin_worker(
		self,
		account: accounts.Account,
		target_email: str = "",
		account_stop: threading.Event | None = None,
	) -> None:
		driver = None
		status = "idle"
		detail = "Sign-in closed — Ready"
		stopped = lambda: (account_stop is not None and account_stop.is_set()) or self._stop_event.is_set()
		try:
			driver = browser.start_driver(account, headless=False)
			if driver is None:
				status = "stopped" if stopped() else "failed"
				detail = "Stopped by user" if stopped() else "Could not launch Edge for sign-in"
				return
			with self._lock:
				self._signin_drivers[account.name] = driver
			with farmer_main._active_drivers_lock:
				farmer_main._active_drivers.add(driver)
			driver.get(SIGNIN_URL)
			logger.info("Opened Edge for '%s' sign-in. Close that browser window when done.", account.name)
			while not stopped():
				try:
					_ = driver.title
					time.sleep(0.5)
				except Exception:
					break
		except Exception as exc:
			if stopped():
				status, detail = "stopped", "Stopped by user"
			else:
				status = "failed"
				detail = f"Sign-in error: {log_utils.exception_summary(exc)}"
				logger.error("Sign-in error for %s: %s", account.name, detail)
		finally:
			if driver is not None:
				with self._lock:
					if self._signin_drivers.get(account.name) is driver:
						self._signin_drivers.pop(account.name, None)
				with farmer_main._active_drivers_lock:
					farmer_main._active_drivers.discard(driver)
				try:
					driver.quit()
				except Exception:
					pass
			detected = account_metadata.detect_profile_email(account.user_data_dir, account.profile_name)
			if stopped():
				status, detail = "stopped", "Stopped by user"
			elif status != "failed":
				if target_email:
					if detected and detected.lower() == target_email.lower():
						self.metadata.set_email(account.name, detected, pending_signin=False)
						detail = f"Signed in as {detected}"
					elif detected:
						detail = f"Edge profile still shows {detected} — sign in as {target_email} when ready"
					else:
						detail = f"Sign-in closed — please sign in as {target_email}"
				elif detected:
					self.metadata.set_email(account.name, detected, pending_signin=False)
					detail = f"Signed in as {detected}"
			resolved_email, pending = self.metadata.resolve_email(account.name, account.user_data_dir, account.profile_name)
			with self._lock:
				self._signin_accounts.discard(account.name)
				if account_stop is not None and self._account_stops.get(account.name) is account_stop:
					self._account_stops.pop(account.name, None)
			self.events.put(("account_email", account.name, resolved_email, pending))
			self.events.put(("account_status", account.name, status, detail))

	def shutdown(self) -> None:
		"""Signal active workers to stop and close open drivers."""
		self.stop_all()
		with farmer_main._active_drivers_lock:
			drivers = list(farmer_main._active_drivers)
		for driver in drivers:
			try:
				driver.quit()
			except Exception:
				pass
		with self._lock:
			threads = list(self._active_threads)
		for thread in threads:
			thread.join(timeout=2.0)


class _AddAccountDialog(tk.Toplevel):
	"""Modal dialog for adding a new Rewards account profile."""

	def __init__(self, parent: tk.Misc, on_added):
		super().__init__(parent)
		self.title("Add New Account")
		self.resizable(False, False)
		self.transient(parent)
		self.grab_set()
		self.configure(bg="#F5F7FA")
		self._on_added = on_added

		container = tk.Frame(self, bg="#F5F7FA", padx=20, pady=18)
		container.pack(fill="both", expand=True)

		tk.Label(
			container,
			text="Add New Account",
			font=("Segoe UI", 13, "bold"),
			bg="#F5F7FA",
			fg="#111827",
		).pack(anchor="w")

		tk.Label(
			container,
			text="Creates an isolated Microsoft Edge profile under USER_DATA_DIR.",
			font=("Segoe UI", 9),
			bg="#F5F7FA",
			fg="#4B5563",
		).pack(anchor="w", pady=(2, 12))

		tk.Label(
			container,
			text="Account name",
			font=("Segoe UI", 10, "bold"),
			bg="#F5F7FA",
			fg="#1F2937",
		).pack(anchor="w")

		self._name_var = tk.StringVar()
		self._entry = ttk.Entry(container, textvariable=self._name_var, width=36, font=("Segoe UI", 10))
		self._entry.pack(fill="x", pady=(4, 4))

		tk.Label(
			container,
			text="Allowed: letters, digits, dot, dash, underscore (no spaces or trailing dot).",
			font=("Segoe UI", 8),
			bg="#F5F7FA",
			fg="#6B7280",
		).pack(anchor="w")

		tk.Label(
			container,
			text="Microsoft account (Gmail / Outlook, optional)",
			font=("Segoe UI", 10, "bold"),
			bg="#F5F7FA",
			fg="#1F2937",
		).pack(anchor="w", pady=(10, 0))

		self._email_var = tk.StringVar()
		ttk.Entry(container, textvariable=self._email_var, width=36, font=("Segoe UI", 10)).pack(fill="x", pady=(4, 2))

		tk.Label(
			container,
			text="Address signed into this Edge profile (can be edited anytime).",
			font=("Segoe UI", 8),
			bg="#F5F7FA",
			fg="#6B7280",
		).pack(anchor="w")

		self._signin_var = tk.BooleanVar(value=True)
		ttk.Checkbutton(
			container,
			text="Open Microsoft Edge to sign in right away",
			variable=self._signin_var,
		).pack(anchor="w", pady=(10, 4))

		self._error_var = tk.StringVar()
		tk.Label(
			container,
			textvariable=self._error_var,
			font=("Segoe UI", 9),
			bg="#F5F7FA",
			fg="#DC2626",
			wraplength=320,
			justify="left",
		).pack(anchor="w", pady=(4, 8))

		actions = tk.Frame(container, bg="#F5F7FA")
		actions.pack(fill="x", pady=(6, 0))

		ttk.Button(actions, text="Cancel", command=self.destroy).pack(side="right", padx=(8, 0))
		self._submit_btn = ttk.Button(actions, text="Add Account", command=self._submit)
		self._submit_btn.pack(side="right")

		self.bind("<Return>", lambda _event: self._submit())
		self.bind("<Escape>", lambda _event: self.destroy())
		self._entry.focus_set()

		self.update_idletasks()
		px = parent.winfo_rootx() + max(0, (parent.winfo_width() - self.winfo_width()) // 2)
		py = parent.winfo_rooty() + max(0, (parent.winfo_height() - self.winfo_height()) // 2)
		self.geometry(f"+{px}+{py}")

	def _submit(self) -> None:
		try:
			account = add_account_to_env(self._name_var.get(), email=self._email_var.get())
		except ValueError as exc:
			self._error_var.set(str(exc))
			return
		except OSError as exc:
			self._error_var.set(f"Could not save account: {exc}")
			return

		open_signin = self._signin_var.get()
		self.destroy()
		self._on_added(account, open_signin)


class RewardsFarmerUI:
	"""Main desktop window with Start All, per-account Start sections, and Add Account."""

	STATUS_COLORS = {
		"idle": ("#E5E7EB", "#374151", "Idle"),
		"running": ("#DBEAFE", "#1D4ED8", "Running"),
		"restarting": ("#FFEDD5", "#C2410C", "Restarting"),
		"stopping": ("#F3F4F6", "#4B5563", "Stopping"),
		"stopped": ("#F3F4F6", "#4B5563", "Stopped"),
		"signin": ("#FEF3C7", "#B45309", "Signing in"),
		"done": ("#DCFCE7", "#15803D", "Completed"),
		"failed": ("#FEE2E2", "#B91C1C", "Failed"),
	}

	def __init__(self, root: tk.Tk):
		self.root = root
		self.root.title("Rewards Farmer")
		self.root.geometry("900x740")
		self.root.minsize(740, 560)
		self.root.configure(bg="#F1F5F9")
		if self.root.state() != "withdrawn":
			_maximize_window(self.root)

		self._manager = AccountManager()
		self._cards: dict[str, dict] = {}
		self._accounts: list[accounts.Account] = []
		self._log_handler: _UILogHandler | None = None

		self._configure_styles()
		self._build_layout()
		self._attach_log_handler()
		self.refresh_accounts()

		self.root.protocol("WM_DELETE_WINDOW", self._on_close)
		self.root.after(POLL_INTERVAL_MS, self._poll_events)

	def _configure_styles(self) -> None:
		style = ttk.Style(self.root)
		if "vista" in style.theme_names():
			style.theme_use("vista")
		elif "clam" in style.theme_names():
			style.theme_use("clam")

	def _build_layout(self) -> None:
		# Header
		header = tk.Frame(self.root, bg="#FFFFFF", padx=20, pady=14, highlightthickness=1, highlightbackground="#E2E8F0")
		header.pack(fill="x")

		title_box = tk.Frame(header, bg="#FFFFFF")
		title_box.pack(side="left", fill="x", expand=True)

		tk.Label(
			title_box,
			text="Rewards Farmer",
			font=("Segoe UI", 16, "bold"),
			bg="#FFFFFF",
			fg="#0F172A",
		).pack(anchor="w")

		self._subtitle_var = tk.StringVar()
		tk.Label(
			title_box,
			textvariable=self._subtitle_var,
			font=("Segoe UI", 9),
			bg="#FFFFFF",
			fg="#64748B",
		).pack(anchor="w", pady=(2, 0))

		btn_box = tk.Frame(header, bg="#FFFFFF")
		btn_box.pack(side="right")

		self._add_btn = tk.Button(
			btn_box,
			text="+ Add New Account",
			command=self._open_add_dialog,
			font=("Segoe UI", 10, "bold"),
			bg="#E2E8F0",
			fg="#0F172A",
			activebackground="#CBD5E1",
			activeforeground="#0F172A",
			relief="flat",
			padx=14,
			pady=8,
			cursor="hand2",
		)
		self._add_btn.pack(side="left", padx=(0, 10))

		self._start_all_btn = tk.Button(
			btn_box,
			text="Start All Accounts",
			command=self._on_start_all,
			font=("Segoe UI", 10, "bold"),
			bg="#0067C0",
			fg="#FFFFFF",
			activebackground="#00529B",
			activeforeground="#FFFFFF",
			disabledforeground="#E2E8F0",
			relief="flat",
			padx=16,
			pady=8,
			cursor="hand2",
		)
		self._start_all_btn.pack(side="left", padx=(0, 10))

		self._stop_all_btn = tk.Button(
			btn_box,
			text="Stop All",
			command=self._on_stop_all,
			font=("Segoe UI", 10, "bold"),
			bg="#DC2626",
			fg="#FFFFFF",
			activebackground="#B91C1C",
			activeforeground="#FFFFFF",
			disabledforeground="#E2E8F0",
			relief="flat",
			padx=16,
			pady=8,
			cursor="hand2",
		)
		self._stop_all_btn.pack(side="left")

		# Accounts section header
		section_bar = tk.Frame(self.root, bg="#F1F5F9", padx=20, pady=10)
		section_bar.pack(fill="x")

		tk.Label(
			section_bar,
			text="Accounts",
			font=("Segoe UI", 11, "bold"),
			bg="#F1F5F9",
			fg="#1E293B",
		).pack(side="left")

		self._summary_var = tk.StringVar(value="")
		tk.Label(
			section_bar,
			textvariable=self._summary_var,
			font=("Segoe UI", 9),
			bg="#F1F5F9",
			fg="#64748B",
		).pack(side="right")

		# Scrollable accounts list
		list_wrapper = tk.Frame(self.root, bg="#F1F5F9", padx=20)
		list_wrapper.pack(fill="both", expand=True)

		self._canvas = tk.Canvas(list_wrapper, bg="#F1F5F9", highlightthickness=0)
		scrollbar = ttk.Scrollbar(list_wrapper, orient="vertical", command=self._canvas.yview)
		self._cards_frame = tk.Frame(self._canvas, bg="#F1F5F9")

		self._cards_window = self._canvas.create_window((0, 0), window=self._cards_frame, anchor="nw")
		self._canvas.configure(yscrollcommand=scrollbar.set)

		self._canvas.pack(side="left", fill="both", expand=True)
		scrollbar.pack(side="right", fill="y")

		self._cards_frame.bind(
			"<Configure>",
			lambda _e: self._canvas.configure(scrollregion=self._canvas.bbox("all")),
		)
		self._canvas.bind(
			"<Configure>",
			lambda event: self._canvas.itemconfigure(self._cards_window, width=event.width),
		)
		self._canvas.bind("<Enter>", lambda _e: self._bind_mousewheel(True))
		self._canvas.bind("<Leave>", lambda _e: self._bind_mousewheel(False))

		# Activity Log section
		log_header = tk.Frame(self.root, bg="#F1F5F9", padx=20)
		log_header.pack(fill="x", pady=(10, 4))

		tk.Label(
			log_header,
			text="Activity Log",
			font=("Segoe UI", 10, "bold"),
			bg="#F1F5F9",
			fg="#1E293B",
		).pack(side="left")

		ttk.Button(log_header, text="Clear Log", command=self._clear_log).pack(side="right")

		log_container = tk.Frame(self.root, bg="#0F172A", padx=2, pady=2)
		log_container.pack(fill="x", padx=20, pady=(0, 14))

		self._log_text = tk.Text(
			log_container,
			height=10,
			bg="#0F172A",
			fg="#E2E8F0",
			font=("Consolas", 9),
			relief="flat",
			state="disabled",
			wrap="word",
			padx=10,
			pady=8,
		)
		log_scroll = ttk.Scrollbar(log_container, orient="vertical", command=self._log_text.yview)
		self._log_text.configure(yscrollcommand=log_scroll.set)
		self._log_text.pack(side="left", fill="both", expand=True)
		log_scroll.pack(side="right", fill="y")

		self._log_text.tag_configure("WARNING", foreground="#FBBF24")
		self._log_text.tag_configure("ERROR", foreground="#F87171")
		self._log_text.tag_configure("CRITICAL", foreground="#EF4444")

	def _bind_mousewheel(self, bind: bool) -> None:
		if bind:
			self._canvas.bind_all("<MouseWheel>", self._on_mousewheel)
		else:
			self._canvas.unbind_all("<MouseWheel>")

	def _on_mousewheel(self, event) -> None:
		self._canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

	def _attach_log_handler(self) -> None:
		formatter = log_utils._AccountPrefixFormatter(log_utils.LOG_FORMAT, datefmt=log_utils.DATE_FORMAT)
		handler = _UILogHandler(self._manager.events, formatter)
		logging.getLogger().addHandler(handler)
		self._log_handler = handler

	@staticmethod
	def _format_points(balance: int | None, earned_today: int | None) -> tuple[str, str]:
		avail_text = f"Available: {balance:,} pts" if balance is not None else "Available: --"
		if earned_today is not None:
			today_text = f"Today: +{earned_today:,} pts"
		else:
			today_text = "Today: --"
		return avail_text, today_text

	def refresh_accounts(self) -> None:
		for child in self._cards_frame.winfo_children():
			child.destroy()
		self._cards.clear()

		try:
			self._accounts = accounts.configured()
		except ValueError as exc:
			messagebox.showerror("Configuration Error", str(exc), parent=self.root)
			self._accounts = []

		root_dir = os.environ.get(accounts.DATA_DIR_ENV_VAR, accounts.DEFAULT_ROOT_DATA_DIR)
		mode = "Headless" if browser.headless_enabled() else "Visible Edge"
		self._subtitle_var.set(f"Profiles: {root_dir}  •  Queries: {queries.selected_source()}  •  {mode}")

		all_meta = self._manager.metadata.all()
		for account in self._accounts:
			meta = all_meta.get(account.name, account_metadata.AccountMetadata())
			resolved_email, pending_signin = self._manager.metadata.resolve_email(
				account.name,
				account.user_data_dir,
				account.profile_name,
			)
			self._create_account_card(account, meta, resolved_email, pending_signin)

		self._update_controls()

	def _create_account_card(
		self,
		account: accounts.Account,
		meta: account_metadata.AccountMetadata,
		resolved_email: str,
		pending_signin: bool,
	) -> None:
		card = tk.Frame(
			self._cards_frame,
			bg="#FFFFFF",
			padx=16,
			pady=12,
			highlightthickness=1,
			highlightbackground="#CBD5E1",
		)
		card.pack(fill="x", pady=(0, 10))

		left = tk.Frame(card, bg="#FFFFFF")
		left.pack(side="left", fill="x", expand=True)

		top_row = tk.Frame(left, bg="#FFFFFF")
		top_row.pack(fill="x")

		tk.Label(
			top_row,
			text=account.name,
			font=("Segoe UI", 12, "bold"),
			bg="#FFFFFF",
			fg="#0F172A",
		).pack(side="left")

		badge_bg, badge_fg, badge_text = self.STATUS_COLORS["idle"]
		badge = tk.Label(
			top_row,
			text=badge_text,
			font=("Segoe UI", 8, "bold"),
			bg=badge_bg,
			fg=badge_fg,
			padx=8,
			pady=2,
		)
		badge.pack(side="left", padx=(10, 0))

		avail_text, today_text = self._format_points(meta.balance, meta.earned_for_today())
		points_var = tk.StringVar(value=avail_text)
		today_var = tk.StringVar(value=today_text)

		today_pill = tk.Label(
			top_row,
			textvariable=today_var,
			font=("Segoe UI", 9, "bold"),
			bg="#ECFDF5",
			fg="#047857",
			padx=8,
			pady=2,
		)
		today_pill.pack(side="right")

		points_pill = tk.Label(
			top_row,
			textvariable=points_var,
			font=("Segoe UI", 9, "bold"),
			bg="#EFF6FF",
			fg="#1D4ED8",
			padx=8,
			pady=2,
		)
		points_pill.pack(side="right", padx=(0, 8))

		detail_var = tk.StringVar(value=f"Profile: {account.user_data_dir}")
		tk.Label(
			left,
			textvariable=detail_var,
			font=("Segoe UI", 9),
			bg="#FFFFFF",
			fg="#64748B",
			anchor="w",
		).pack(fill="x", pady=(4, 0))

		email_row = tk.Frame(left, bg="#FFFFFF")
		email_row.pack(fill="x", pady=(8, 0))

		tk.Label(
			email_row,
			text="Microsoft Account:",
			font=("Segoe UI", 9, "bold"),
			bg="#FFFFFF",
			fg="#334155",
		).pack(side="left")

		email_var = tk.StringVar(value=resolved_email)
		email_entry = ttk.Entry(email_row, textvariable=email_var, width=32, font=("Segoe UI", 9))
		email_entry.pack(side="left", padx=(8, 6), fill="x", expand=True)

		email_feedback_var = tk.StringVar(value="Sign-in needed" if pending_signin else "")
		email_feedback = tk.Label(
			email_row,
			textvariable=email_feedback_var,
			font=("Segoe UI", 8),
			bg="#FFFFFF",
			fg="#B45309" if pending_signin else "#15803D",
		)

		save_btn = tk.Button(
			email_row,
			text="Change",
			command=lambda name=account.name: self._on_save_email(name),
			font=("Segoe UI", 8, "bold"),
			bg="#E2E8F0",
			fg="#0F172A",
			activebackground="#CBD5E1",
			activeforeground="#0F172A",
			relief="flat",
			padx=10,
			pady=3,
			cursor="hand2",
		)
		save_btn.pack(side="left")
		email_feedback.pack(side="left", padx=(6, 0))

		email_entry.bind("<Return>", lambda _event, name=account.name: self._on_save_email(name))
		email_var.trace_add("write", lambda *_args, name=account.name: self._on_email_edited(name))

		right = tk.Frame(card, bg="#FFFFFF")
		right.pack(side="right", padx=(14, 0), anchor="n")

		start_btn = tk.Button(
			right,
			text="Start",
			command=lambda acc=account: self._on_start_single(acc),
			font=("Segoe UI", 10, "bold"),
			bg="#0F766E",
			fg="#FFFFFF",
			activebackground="#115E59",
			activeforeground="#FFFFFF",
			disabledforeground="#E2E8F0",
			relief="flat",
			padx=16,
			pady=6,
			cursor="hand2",
		)
		start_btn.pack(side="left", padx=(0, 8))

		stop_btn = tk.Button(
			right,
			text="Stop",
			command=lambda name=account.name: self._on_stop_single(name),
			font=("Segoe UI", 10, "bold"),
			bg="#DC2626",
			fg="#FFFFFF",
			activebackground="#B91C1C",
			activeforeground="#FFFFFF",
			disabledforeground="#E2E8F0",
			relief="flat",
			padx=14,
			pady=6,
			cursor="hand2",
		)
		stop_btn.pack(side="left", padx=(0, 8))

		delete_btn = tk.Button(
			right,
			text="Delete",
			command=lambda acc=account: self._on_delete_single(acc),
			font=("Segoe UI", 10, "bold"),
			bg="#FEE2E2",
			fg="#B91C1C",
			activebackground="#FECACA",
			activeforeground="#991B1B",
			disabledforeground="#94A3B8",
			relief="flat",
			padx=12,
			pady=6,
			cursor="hand2",
		)
		delete_btn.pack(side="left")

		self._cards[account.name] = {
			"account": account,
			"badge": badge,
			"detail_var": detail_var,
			"points_var": points_var,
			"today_var": today_var,
			"balance": meta.balance,
			"earned_today": meta.earned_for_today(),
			"email_var": email_var,
			"saved_email": resolved_email,
			"pending_signin": pending_signin,
			"email_feedback": email_feedback,
			"email_feedback_var": email_feedback_var,
			"start_btn": start_btn,
			"stop_btn": stop_btn,
			"delete_btn": delete_btn,
			"status": "idle",
		}

	def _on_email_edited(self, name: str) -> None:
		card = self._cards.get(name)
		if card is None:
			return
		current = card["email_var"].get().strip()
		if current != card["saved_email"]:
			card["email_feedback"].configure(fg="#B45309")
			card["email_feedback_var"].set("Unsaved")
		elif card.get("pending_signin"):
			card["email_feedback"].configure(fg="#B45309")
			card["email_feedback_var"].set("Sign-in needed")
		else:
			card["email_feedback_var"].set("")

	def _set_card_email(self, name: str, email: str, pending_signin: bool) -> None:
		card = self._cards.get(name)
		if card is None:
			return
		card["saved_email"] = email
		card["pending_signin"] = pending_signin
		if card["email_var"].get() != email:
			card["email_var"].set(email)
		if pending_signin:
			card["email_feedback"].configure(fg="#B45309")
			card["email_feedback_var"].set("Sign-in needed")
		else:
			card["email_feedback"].configure(fg="#15803D")
			card["email_feedback_var"].set("")

	def _on_save_email(self, name: str) -> None:
		card = self._cards.get(name)
		if card is None:
			return
		account = card["account"]
		previous_email = card["saved_email"]
		new_email = card["email_var"].get().strip()

		if not account_metadata.is_valid_email(new_email):
			card["email_feedback"].configure(fg="#DC2626")
			card["email_feedback_var"].set("Invalid email")
			messagebox.showwarning(
				"Invalid Email",
				"Enter a valid email address (for example, name@gmail.com or name@outlook.com).",
				parent=self.root,
			)
			return

		detected = account_metadata.detect_profile_email(account.user_data_dir, account.profile_name)
		changed_to_new = bool(new_email) and new_email.lower() != previous_email.lower()
		needs_signin = bool(new_email) and (not detected or detected.lower() != new_email.lower())

		try:
			updated = self._manager.metadata.set_email(name, new_email, pending_signin=needs_signin)
		except ValueError as exc:
			card["email_feedback"].configure(fg="#DC2626")
			card["email_feedback_var"].set("Invalid email")
			messagebox.showwarning("Invalid Email", str(exc), parent=self.root)
			return
		except OSError as exc:
			card["email_feedback"].configure(fg="#DC2626")
			card["email_feedback_var"].set("Save failed")
			messagebox.showerror("Save Failed", str(exc), parent=self.root)
			return

		card["saved_email"] = updated.email
		card["pending_signin"] = updated.pending_signin
		if card["email_var"].get() != updated.email:
			card["email_var"].set(updated.email)

		if not updated.email:
			card["email_feedback"].configure(fg="#15803D")
			card["email_feedback_var"].set("Cleared")
			return

		if changed_to_new and updated.pending_signin:
			card["email_feedback"].configure(fg="#B45309")
			card["email_feedback_var"].set("Sign-in needed")
			ask_signin = messagebox.askyesno(
				"Sign In Required",
				f"Microsoft account for '{name}' was changed to '{updated.email}'.\n\n"
				f"Open Microsoft Edge to sign in to '{updated.email}' now?",
				parent=self.root,
			)
			if ask_signin:
				ok, msg = self._manager.sign_in_account(account, target_email=updated.email)
				if not ok:
					messagebox.showwarning("Sign-in", msg, parent=self.root)
				self._update_controls()
		elif updated.pending_signin:
			card["email_feedback"].configure(fg="#B45309")
			card["email_feedback_var"].set("Sign-in needed")
		else:
			card["email_feedback"].configure(fg="#15803D")
			card["email_feedback_var"].set("Saved")

	def _set_card_points(self, name: str, balance: int | None, earned_today: int | None) -> None:
		card = self._cards.get(name)
		if card is None:
			return
		card["balance"] = balance
		card["earned_today"] = earned_today
		avail_text, today_text = self._format_points(balance, earned_today)
		card["points_var"].set(avail_text)
		card["today_var"].set(today_text)
		self._update_controls()

	def _set_card_status(self, name: str, status: str, detail: str) -> None:
		card = self._cards.get(name)
		if card is None:
			return
		bg, fg, label = self.STATUS_COLORS.get(status, self.STATUS_COLORS["idle"])
		card["status"] = status
		card["badge"].configure(text=label, bg=bg, fg=fg)
		card["detail_var"].set(detail)
		self._update_controls()

	def _update_controls(self) -> None:
		active = self._manager.active_names()
		total = len(self._accounts)
		idle_count = sum(1 for acc in self._accounts if acc.name not in active)

		for name, card in self._cards.items():
			if name in active:
				label = "Restarting..." if card["status"] == "restarting" else "Running..."
				card["start_btn"].configure(state="disabled", text=label, bg="#94A3B8")
				card["stop_btn"].configure(state="normal", bg="#DC2626")
				card["delete_btn"].configure(state="disabled", bg="#E2E8F0", fg="#94A3B8")
			else:
				card["start_btn"].configure(state="normal", text="Start", bg="#0F766E")
				card["stop_btn"].configure(state="disabled", bg="#94A3B8")
				card["delete_btn"].configure(state="normal", bg="#FEE2E2", fg="#B91C1C")

		if total == 0 or idle_count == 0:
			self._start_all_btn.configure(state="disabled", bg="#94A3B8")
		else:
			self._start_all_btn.configure(state="normal", bg="#0067C0")

		if active:
			self._stop_all_btn.configure(state="normal", bg="#DC2626")
		else:
			self._stop_all_btn.configure(state="disabled", bg="#94A3B8")

		known_balances = [card["balance"] for card in self._cards.values() if card["balance"] is not None]
		known_today = [card["earned_today"] for card in self._cards.values() if card["earned_today"] is not None]
		parts = [f"{total} account{'s' if total != 1 else ''}", f"{len(active)} running"]
		if known_balances:
			parts.append(f"Total: {sum(known_balances):,} pts")
		if known_today:
			parts.append(f"Today: +{sum(known_today):,} pts")
		self._summary_var.set("  •  ".join(parts))

	def _on_start_all(self) -> None:
		if not self._accounts:
			return
		started, message = self._manager.start_accounts(self._accounts)
		if not started:
			messagebox.showwarning("Cannot Start", message, parent=self.root)
		self._update_controls()

	def _on_stop_all(self) -> None:
		stopped, message = self._manager.stop_all()
		if not stopped:
			messagebox.showinfo("Stop All", message, parent=self.root)
		self._update_controls()

	def _on_start_single(self, account: accounts.Account) -> None:
		card = self._cards.get(account.name)
		if card and card.get("pending_signin"):
			target = card["saved_email"]
			choice = messagebox.askyesnocancel(
				"Sign In Required",
				f"Account '{account.name}' was changed to '{target}' and has not signed in yet.\n\n"
				"Open Microsoft Edge to sign in first?\n"
				"(Yes = Sign in now, No = Start claiming anyway)",
				parent=self.root,
			)
			if choice is None:
				return
			if choice:
				ok, msg = self._manager.sign_in_account(account, target_email=target)
				if not ok:
					messagebox.showwarning("Sign-in", msg, parent=self.root)
				self._update_controls()
				return
		started, message = self._manager.start_accounts([account])
		if not started:
			messagebox.showwarning("Cannot Start", message, parent=self.root)
		self._update_controls()

	def _on_stop_single(self, name: str) -> None:
		stopped, message = self._manager.stop_account(name)
		if not stopped:
			messagebox.showinfo("Stop", message, parent=self.root)
		self._update_controls()

	def _refresh_preserving_statuses(self) -> None:
		existing_statuses = {
			name: (card["status"], card["detail_var"].get())
			for name, card in self._cards.items()
		}
		self.refresh_accounts()
		for name, (status, detail) in existing_statuses.items():
			if name in self._cards:
				self._set_card_status(name, status, detail)

	def _on_delete_single(self, account: accounts.Account) -> None:
		if account.name in self._manager.active_names():
			messagebox.showwarning(
				"Account Running",
				f"Stop '{account.name}' before deleting its profile.",
				parent=self.root,
			)
			return

		card = self._cards.get(account.name)
		email = card["saved_email"] if card else ""
		label = f"{account.name} ({email})" if email else account.name
		target_path = (
			str(Path(account.user_data_dir) / account.profile_name)
			if account.is_default
			else account.user_data_dir
		)
		confirm = messagebox.askyesno(
			"Delete Profile",
			f"Delete profile '{label}'?\n\n"
			f"This will remove it from REWARDS_ACCOUNTS, clear its saved metadata, "
			f"and permanently delete the Edge profile folder:\n{target_path}",
			icon="warning",
			parent=self.root,
		)
		if not confirm:
			return
		if account.name in self._manager.active_names():
			messagebox.showwarning(
				"Account Running",
				f"Stop '{account.name}' before deleting its profile.",
				parent=self.root,
			)
			return

		try:
			delete_account_from_env(account, metadata_store=self._manager.metadata)
		except (OSError, ValueError) as exc:
			messagebox.showerror(
				"Delete Failed",
				f"Could not delete profile '{account.name}': {exc}",
				parent=self.root,
			)
			return

		self._refresh_preserving_statuses()
		self._append_log("INFO", f"Deleted profile '{account.name}' ({target_path})")

	def _open_add_dialog(self) -> None:
		_AddAccountDialog(self.root, self._handle_account_added)

	def _handle_account_added(self, account: accounts.Account, open_signin: bool) -> None:
		self._refresh_preserving_statuses()

		self._append_log("INFO", f"Added account '{account.name}' ({account.user_data_dir})")
		target_email = self._cards[account.name]["saved_email"] if account.name in self._cards else ""
		if open_signin:
			ok, msg = self._manager.sign_in_account(account, target_email=target_email)
			if not ok:
				messagebox.showwarning("Sign-in", msg, parent=self.root)
			self._update_controls()

	def _append_log(self, level: str, text: str) -> None:
		self._log_text.configure(state="normal")
		tag = level if level in ("WARNING", "ERROR", "CRITICAL") else ""
		if tag:
			self._log_text.insert("end", text + "\n", tag)
		else:
			self._log_text.insert("end", text + "\n")

		line_count = int(self._log_text.index("end-1c").split(".")[0])
		if line_count > MAX_LOG_LINES:
			self._log_text.delete("1.0", f"{line_count - MAX_LOG_LINES + 1}.0")

		self._log_text.see("end")
		self._log_text.configure(state="disabled")

	def _clear_log(self) -> None:
		self._log_text.configure(state="normal")
		self._log_text.delete("1.0", "end")
		self._log_text.configure(state="disabled")

	def _poll_events(self) -> None:
		try:
			while True:
				event = self._manager.events.get_nowait()
				kind = event[0]
				if kind == "log":
					self._append_log(event[1], event[2])
				elif kind == "account_status":
					self._set_card_status(event[1], event[2], event[3])
				elif kind == "account_email":
					self._set_card_email(event[1], event[2], event[3])
				elif kind == "account_points":
					self._set_card_points(event[1], event[2], event[3])
				elif kind == "session_idle":
					self._update_controls()
		except queue.Empty:
			pass
		self.root.after(POLL_INTERVAL_MS, self._poll_events)

	def _on_close(self) -> None:
		if self._manager.is_busy():
			confirm = messagebox.askyesno(
				"Exit Rewards Farmer",
				"One or more accounts are currently running.\nStop active browsers and exit?",
				parent=self.root,
			)
			if not confirm:
				return
		self._manager.shutdown()
		if self._log_handler is not None:
			logging.getLogger().removeHandler(self._log_handler)
			self._log_handler.close()
		self.root.destroy()


def _maximize_window(root: tk.Misc) -> None:
	try:
		root.state("zoomed")
		return
	except tk.TclError:
		pass
	try:
		root.attributes("-zoomed", True)
	except tk.TclError:
		pass


def _enable_windows_dpi_awareness() -> None:
	if sys.platform != "win32":
		return
	try:
		import ctypes
		ctypes.windll.shcore.SetProcessDpiAwareness(1)
	except Exception:
		pass


def launch_ui() -> int:
	if os.path.isfile(DOTENV_PATH):
		dotenv.load_dotenv(DOTENV_PATH)
	log_utils.setup_logging()
	_enable_windows_dpi_awareness()

	root = tk.Tk()
	RewardsFarmerUI(root)
	_maximize_window(root)
	root.mainloop()
	return 0


if __name__ == "__main__":
	sys.exit(launch_ui())
