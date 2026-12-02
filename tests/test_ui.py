"""Tests for the desktop UI controller, account creation, and Tk layout."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import tkinter as tk
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import account_metadata
import accounts
import browser
import constants
import main
import rewards_state
import rewards_tasks
import run_lock
import ui
from selenium.common.exceptions import NoSuchElementException, TimeoutException, WebDriverException


class AddAccountTests(unittest.TestCase):
	def setUp(self):
		self.temp = tempfile.TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.root = Path(self.temp.name)
		self.dotenv_path = self.root / ".env"
		self.data_dir = self.root / "data-dir"
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			mock.patch.dict(os.environ, {"USER_DATA_DIR": str(self.data_dir)}, clear=True)
		)
		self.stack.enter_context(mock.patch.object(constants, "RUNS_DIR", str(self.root / "runs")))

	def test_add_first_account_creates_env_and_profile_dir(self):
		account = ui.add_account_to_env("alpha", dotenv_path=str(self.dotenv_path))

		self.assertEqual(account.name, "alpha")
		self.assertTrue(os.path.isdir(account.user_data_dir))
		self.assertEqual(os.environ["REWARDS_ACCOUNTS"], "alpha")
		self.assertIn("REWARDS_ACCOUNTS=alpha", self.dotenv_path.read_text(encoding="utf-8"))

	def test_add_account_with_email_saves_metadata(self):
		account = ui.add_account_to_env(
			"alpha",
			email="myuser@outlook.com",
			dotenv_path=str(self.dotenv_path),
		)
		self.assertEqual(account_metadata.AccountMetadataStore().get(account.name).email, "myuser@outlook.com")

	def test_add_account_rejects_invalid_email_without_modifying_env(self):
		with self.assertRaises(ValueError):
			ui.add_account_to_env("alpha", email="not-an-email", dotenv_path=str(self.dotenv_path))
		self.assertFalse(self.dotenv_path.exists())
		self.assertNotIn("REWARDS_ACCOUNTS", os.environ)

	def test_add_account_appends_and_preserves_existing_settings(self):
		self.dotenv_path.write_text(
			"QUERY_SOURCE=trends\nREWARDS_ACCOUNTS=one_,two_\n",
			encoding="utf-8",
		)
		os.environ["REWARDS_ACCOUNTS"] = "one_,two_"

		account = ui.add_account_to_env("three_", dotenv_path=str(self.dotenv_path))

		self.assertEqual(account.name, "three_")
		self.assertEqual(os.environ["REWARDS_ACCOUNTS"], "one_,two_,three_")
		text = self.dotenv_path.read_text(encoding="utf-8")
		self.assertIn("QUERY_SOURCE=trends", text)
		self.assertIn("REWARDS_ACCOUNTS=one_,two_,three_", text)

	def test_rejects_invalid_and_duplicate_names(self):
		os.environ["REWARDS_ACCOUNTS"] = "Personal"
		for bad in ("", "has space", "../escape", "trailing.", "personal", "PERSONAL"):
			with self.subTest(bad=bad):
				with self.assertRaises(ValueError):
					ui.add_account_to_env(bad, dotenv_path=str(self.dotenv_path))

	def test_delete_named_account_removes_dir_env_and_metadata(self):
		self.dotenv_path.write_text("QUERY_SOURCE=trends\nREWARDS_ACCOUNTS=one_,two_,three_\n", encoding="utf-8")
		os.environ["REWARDS_ACCOUNTS"] = "one_,two_,three_"
		for name in ("one_", "two_", "three_"):
			(self.data_dir / name / "Default").mkdir(parents=True)
		store = account_metadata.AccountMetadataStore()
		store.set_email("one_", "one@gmail.com")
		store.set_email("two_", "two@outlook.com")

		two = next(acc for acc in accounts.configured() if acc.name == "two_")
		ui.delete_account_from_env(two, dotenv_path=str(self.dotenv_path), metadata_store=store)

		self.assertFalse((self.data_dir / "two_").exists())
		self.assertTrue((self.data_dir / "one_").exists())
		self.assertTrue((self.data_dir / "three_").exists())
		self.assertEqual(os.environ["REWARDS_ACCOUNTS"], "one_,three_")
		env_text = self.dotenv_path.read_text(encoding="utf-8")
		self.assertIn("QUERY_SOURCE=trends", env_text)
		self.assertIn("REWARDS_ACCOUNTS=one_,three_", env_text)
		self.assertEqual(store.get("two_").email, "")
		self.assertEqual(store.get("one_").email, "one@gmail.com")

	def test_delete_last_named_account_clears_env_var(self):
		self.dotenv_path.write_text("REWARDS_ACCOUNTS=solo\n", encoding="utf-8")
		os.environ["REWARDS_ACCOUNTS"] = "solo"
		(self.data_dir / "solo").mkdir(parents=True)

		solo = accounts.configured()[0]
		ui.delete_account_from_env(solo, dotenv_path=str(self.dotenv_path))

		self.assertFalse((self.data_dir / "solo").exists())
		self.assertNotIn("REWARDS_ACCOUNTS", os.environ)
		self.assertIn("REWARDS_ACCOUNTS=", self.dotenv_path.read_text(encoding="utf-8"))

	def test_delete_default_account_preserves_root_data_dir(self):
		(self.data_dir / "Default").mkdir(parents=True)
		(self.data_dir / "other_profile").mkdir(parents=True)
		default_acc = accounts.get_default_account()

		ui.delete_account_from_env(default_acc, dotenv_path=str(self.dotenv_path))

		self.assertFalse((self.data_dir / "Default").exists())
		self.assertTrue(self.data_dir.exists())
		self.assertTrue((self.data_dir / "other_profile").exists())


class AccountManagerTests(unittest.TestCase):
	def setUp(self):
		self.temp = tempfile.TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.home = Path(self.temp.name)
		self.stack = ExitStack()
		self.addCleanup(self.stack.close)
		self.stack.enter_context(
			mock.patch.dict(
				os.environ,
				{
					"USER_DATA_DIR": str(self.home / "profiles"),
					"REWARDS_ACCOUNTS": "one,two,three",
					"REWARDS_HEADLESS": "true",
				},
				clear=True,
			)
		)
		self.stack.enter_context(mock.patch.object(constants, "RUNS_DIR", str(self.home / "runs")))
		for method in ("reset_virtual_desktop_state", "switch_back_after_launch", "cleanup_virtual_desktop"):
			self.stack.enter_context(mock.patch.object(main.desktop_utils, method))
		self.stack.enter_context(mock.patch.object(main.desktop_utils, "prepare_desktop_before_launch", return_value=True))
		self.edge_orig = browser.webdriver.Edge
		self.tasks_orig = main.rewards_tasks.RewardsTaskUtils
		self.addCleanup(setattr, browser.webdriver, "Edge", self.edge_orig)
		self.addCleanup(setattr, main.rewards_tasks, "RewardsTaskUtils", self.tasks_orig)

	def _drain_until_idle(self, manager: ui.AccountManager, timeout: float = 5.0) -> list[tuple]:
		events = []
		deadline = __import__("time").monotonic() + timeout
		while __import__("time").monotonic() < deadline:
			try:
				event = manager.events.get(timeout=0.05)
				events.append(event)
				if event[0] == "session_idle":
					return events
			except queue.Empty:
				pass
		raise AssertionError("Timed out waiting for session_idle")

	def test_start_all_launches_all_accounts_concurrently(self):
		configured = accounts.configured()
		launch_barrier = threading.Barrier(3, timeout=5)
		started = []
		lock = threading.Lock()

		class Driver:
			def __init__(self, options, service=None):
				flag = next(a for a in options.arguments if a.startswith("--user-data-dir="))
				name = os.path.basename(flag.split("=", 1)[1])
				with lock:
					started.append(name)
				launch_barrier.wait()

			def quit(self):
				pass

		class Tasks:
			def __init__(self, driver):
				pass

			def complete_all_tasks(self):
				pass

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		manager = ui.AccountManager()
		ok, _ = manager.start_accounts(configured)
		self.assertTrue(ok)
		events = self._drain_until_idle(manager)

		self.assertCountEqual(started, ["one", "two", "three"])
		done_names = [e[1] for e in events if e[0] == "account_status" and e[2] == "done"]
		self.assertCountEqual(done_names, ["one", "two", "three"])
		self.assertIsNone(run_lock.status())

	def test_individual_starts_can_run_concurrently_without_lock_conflict(self):
		configured = accounts.configured()
		barrier = threading.Barrier(2, timeout=5)

		class Driver:
			def __init__(self, options, service=None):
				barrier.wait()

			def quit(self):
				pass

		class Tasks:
			def __init__(self, driver):
				pass

			def complete_all_tasks(self):
				pass

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		manager = ui.AccountManager()
		ok1, _ = manager.start_accounts([configured[0]])
		ok2, _ = manager.start_accounts([configured[1]])
		ok_dup, _ = manager.start_accounts([configured[0]])

		self.assertTrue(ok1)
		self.assertTrue(ok2)
		self.assertFalse(ok_dup)

		events = self._drain_until_idle(manager)
		done_names = [e[1] for e in events if e[0] == "account_status" and e[2] == "done"]
		self.assertCountEqual(done_names, ["one", "two"])
		self.assertIsNone(run_lock.status())

	def test_blocks_when_external_run_lock_is_held(self):
		configured = accounts.configured()
		manager = ui.AccountManager()
		with run_lock.acquire("farmer"):
			ok, msg = manager.start_accounts([configured[0]])
		self.assertFalse(ok)
		self.assertIn("already active", msg)

	def test_sign_in_opens_non_headless_edge_to_rewards_url(self):
		configured = accounts.configured()
		seen = {}
		closed = threading.Event()

		class FakeDriver:
			def get(self, url):
				seen["url"] = url

			@property
			def title(self):
				if closed.is_set():
					raise RuntimeError("closed")
				closed.set()
				return "Rewards"

			def quit(self):
				seen["quit"] = True

		def fake_start(account, *, headless=None):
			seen["account"] = account.name
			seen["headless"] = headless
			return FakeDriver()

		manager = ui.AccountManager()
		with mock.patch.object(browser, "start_driver", side_effect=fake_start):
			ok, _ = manager.sign_in_account(configured[0])
			self.assertTrue(ok)
			events = []
			deadline = __import__("time").monotonic() + 5.0
			while __import__("time").monotonic() < deadline:
				try:
					ev = manager.events.get(timeout=0.05)
					events.append(ev)
					if ev[0] == "account_status" and ev[2] in ("idle", "failed"):
						break
				except queue.Empty:
					pass

		self.assertEqual(seen["account"], "one")
		self.assertFalse(seen["headless"])
		self.assertEqual(seen["url"], ui.SIGNIN_URL)
		self.assertTrue(seen.get("quit"))

	def test_start_accounts_records_available_and_today_earned_points(self):
		configured = accounts.configured()

		class Driver:
			def __init__(self, options, service=None):
				flag = next(a for a in options.arguments if a.startswith("--user-data-dir="))
				self.name = os.path.basename(flag.split("=", 1)[1])

			def set_page_load_timeout(self, value):
				pass

			def set_script_timeout(self, value):
				pass

			def execute_cdp_cmd(self, *args):
				return {}

			def quit(self):
				pass

		class Tasks:
			def __init__(self, driver):
				self.driver = driver
				self.elements = object()

			def complete_all_tasks(self):
				pass

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		# Simulate one account returning explicit earned_today and another falling back to balance delta.
		calls = {}
		lock = threading.Lock()

		def fake_read_points(driver, elements, timeout=15):
			with lock:
				count = calls.get(driver.name, 0) + 1
				calls[driver.name] = count
			if driver.name == "one":
				return (4000, 10) if count == 1 else (4150, 160)
			if driver.name == "two":
				return (1200, None) if count == 1 else (1290, None)
			return (500, 0)

		manager = ui.AccountManager()
		with mock.patch.object(rewards_state, "read_points", side_effect=fake_read_points):
			ok, _ = manager.start_accounts(configured)
			self.assertTrue(ok)
			events = self._drain_until_idle(manager)

		point_events = [e for e in events if e[0] == "account_points"]
		self.assertTrue(point_events)
		stored = manager.metadata.all()
		self.assertEqual(stored["one"].balance, 4150)
		self.assertEqual(stored["one"].earned_for_today(), 160)
		self.assertEqual(stored["two"].balance, 1290)
		self.assertEqual(stored["two"].earned_for_today(), 90)
		self.assertEqual(stored["three"].balance, 500)
		self.assertEqual(stored["three"].earned_for_today(), 0)

	def test_stop_account_stops_only_selected_account(self):
		configured = accounts.configured()[:2]
		one_started = threading.Event()
		one_stopped = threading.Event()
		two_allow_finish = threading.Event()

		class Driver:
			def __init__(self, options, service=None):
				flag = next(a for a in options.arguments if a.startswith("--user-data-dir="))
				self.name = os.path.basename(flag.split("=", 1)[1])

			def quit(self):
				if self.name == "one":
					one_stopped.set()

		class Tasks:
			def __init__(self, driver):
				self.driver = driver

			def complete_all_tasks(self):
				if self.driver.name == "one":
					one_started.set()
					one_stopped.wait(timeout=5)
					raise WebDriverException("browser closed")
				two_allow_finish.wait(timeout=5)

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		manager = ui.AccountManager(max_attempts=2, restart_delay=0.01)
		ok, _ = manager.start_accounts(configured)
		self.assertTrue(ok)
		self.assertTrue(one_started.wait(timeout=5))

		stopped_ok, _ = manager.stop_account("one")
		self.assertTrue(stopped_ok)
		self.assertTrue(one_stopped.wait(timeout=5))
		two_allow_finish.set()

		events = self._drain_until_idle(manager)
		final_statuses = {e[1]: e[2] for e in events if e[0] == "account_status" and e[2] in ("stopped", "done", "failed")}
		self.assertEqual(final_statuses["one"], "stopped")
		self.assertEqual(final_statuses["two"], "done")
		self.assertIsNone(run_lock.status())

	def test_stop_all_stops_all_running_accounts(self):
		configured = accounts.configured()
		all_started = threading.Barrier(3, timeout=5)
		quit_events = {name: threading.Event() for name in ("one", "two", "three")}

		class Driver:
			def __init__(self, options, service=None):
				flag = next(a for a in options.arguments if a.startswith("--user-data-dir="))
				self.name = os.path.basename(flag.split("=", 1)[1])

			def quit(self):
				quit_events[self.name].set()

		class Tasks:
			def __init__(self, driver):
				self.driver = driver

			def complete_all_tasks(self):
				all_started.wait()
				quit_events[self.driver.name].wait(timeout=5)
				raise WebDriverException("stopped")

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		manager = ui.AccountManager(max_attempts=2, restart_delay=0.01)
		ok, _ = manager.start_accounts(configured)
		self.assertTrue(ok)
		# Wait until all 3 accounts are inside complete_all_tasks.
		deadline = __import__("time").monotonic() + 5
		while __import__("time").monotonic() < deadline and not all_started.broken:
			if all_started.n_waiting == 0:
				break
			__import__("time").sleep(0.01)

		stop_ok, _ = manager.stop_all()
		self.assertTrue(stop_ok)
		events = self._drain_until_idle(manager)
		final_statuses = {e[1]: e[2] for e in events if e[0] == "account_status" and e[2] in ("stopped", "done", "failed")}
		self.assertEqual(final_statuses, {"one": "stopped", "two": "stopped", "three": "stopped"})
		self.assertIsNone(run_lock.status())

	def test_restarts_individual_account_on_connection_error_and_task_failure(self):
		configured = accounts.configured()[:2]
		attempts = {"one": 0, "two": 0}
		lock = threading.Lock()

		class Driver:
			def __init__(self, options, service=None):
				flag = next(a for a in options.arguments if a.startswith("--user-data-dir="))
				self.name = os.path.basename(flag.split("=", 1)[1])
				self.window_handles = ["main"]
				self.current_url = rewards_tasks.REWARDS_HOME_URL

			def quit(self):
				pass

		class Tasks(rewards_tasks.RewardsTaskUtils):
			def __init__(self, driver):
				self.driver = driver
				self.main_window = "main"
				self.progress = None
				self.tab_utils = mock.Mock()
				with lock:
					attempts[driver.name] += 1
					attempt = attempts[driver.name]
				# Account 'one' hits a connection error during setup on attempt 1, succeeds on attempt 2.
				if driver.name == "one" and attempt == 1:
					raise WebDriverException("net::ERR_INTERNET_DISCONNECTED")

			def complete_bing_daily_set(self):
				# Account 'two' hits a task-level [FAIL] exception on attempt 1, succeeds on attempt 2.
				if self.driver.name == "two" and attempts["two"] == 1:
					raise TimeoutException("timed out waiting for daily set")

			def complete_explore_on_bing_tasks(self):
				# Normal [SKIP] must NOT trigger a restart.
				raise NoSuchElementException("not in this variant")

			def complete_visual_search(self):
				pass

			def complete_misc_cards(self):
				pass

			def complete_quests(self):
				pass

			def complete_required_searches(self):
				pass

			def claim_bonus_points(self):
				pass

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = Tasks

		manager = ui.AccountManager(max_attempts=2, restart_delay=0.01)
		ok, _ = manager.start_accounts(configured)
		self.assertTrue(ok)
		events = self._drain_until_idle(manager)

		self.assertEqual(attempts, {"one": 2, "two": 2})
		restarting_names = [e[1] for e in events if e[0] == "account_status" and e[2] == "restarting"]
		self.assertCountEqual(restarting_names, ["one", "two"])
		final_statuses = {e[1]: e[2] for e in events if e[0] == "account_status" and e[2] in ("stopped", "done", "failed")}
		self.assertEqual(final_statuses, {"one": "done", "two": "done"})

	def test_marks_failed_after_exhausting_restarts(self):
		configured = [accounts.configured()[0]]
		attempts = 0

		class Driver:
			def __init__(self, options, service=None):
				pass

			def quit(self):
				pass

		def boom(_driver):
			nonlocal attempts
			attempts += 1
			raise WebDriverException("net::ERR_NAME_NOT_RESOLVED")

		browser.webdriver.Edge = Driver
		main.rewards_tasks.RewardsTaskUtils = boom

		manager = ui.AccountManager(restart_delay=0.01)
		self.assertEqual(manager.max_attempts, 2)
		ok, _ = manager.start_accounts(configured)
		self.assertTrue(ok)
		events = self._drain_until_idle(manager)

		self.assertEqual(attempts, 2)
		final = [e for e in events if e[0] == "account_status" and e[2] == "failed"]
		self.assertEqual(len(final), 1)
		self.assertIn("2 attempts", final[0][3])
		self.assertIsNone(run_lock.status())


class AccountMetadataStoreTests(unittest.TestCase):
	def setUp(self):
		self.temp = tempfile.TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.store = account_metadata.AccountMetadataStore(Path(self.temp.name) / "account-metadata.json")

	def test_set_and_edit_gmail_and_outlook_addresses(self):
		self.store.set_email("one_", "person@gmail.com")
		self.assertEqual(self.store.get("one_").email, "person@gmail.com")

		self.store.set_email("one_", "updated@outlook.com")
		self.assertEqual(self.store.get("one_").email, "updated@outlook.com")

		self.store.set_email("one_", "")
		self.assertEqual(self.store.get("one_").email, "")

		with self.assertRaises(ValueError):
			self.store.set_email("one_", "bad-address")

	def test_earned_today_resets_on_new_date(self):
		with mock.patch.object(account_metadata, "_today", return_value="2026-12-01"):
			self.store.record_points("one_", phase="after", balance=2500, earned_today=120)
		meta = self.store.get("one_")
		self.assertEqual(meta.balance, 2500)
		self.assertEqual(meta.earned_for_today("2026-12-01"), 120)
		self.assertEqual(meta.earned_for_today("2026-12-02"), 0)

	def test_concurrent_updates_preserve_all_accounts(self):
		names = [f"acc{i}" for i in range(6)]
		barrier = threading.Barrier(len(names), timeout=5)

		def worker(idx, name):
			barrier.wait()
			self.store.set_email(name, f"{name}@gmail.com")
			self.store.record_points(name, phase="after", balance=1000 + idx, earned_today=30 + idx)

		threads = [threading.Thread(target=worker, args=(idx, name)) for idx, name in enumerate(names)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()

		data = self.store.all()
		for idx, name in enumerate(names):
			self.assertEqual(data[name].email, f"{name}@gmail.com")
			self.assertEqual(data[name].balance, 1000 + idx)
			self.assertEqual(data[name].earned_for_today(), 30 + idx)

	def test_detect_profile_email_from_preferences_and_local_state(self):
		profile_a = Path(self.temp.name) / "a"
		(profile_a / "Default").mkdir(parents=True)
		(profile_a / "Default" / "Preferences").write_text(
			json.dumps({"account_info": [{"email": "pref@gmail.com"}]}),
			encoding="utf-8",
		)
		self.assertEqual(account_metadata.detect_profile_email(profile_a), "pref@gmail.com")

		profile_b = Path(self.temp.name) / "b"
		profile_b.mkdir(parents=True)
		(profile_b / "Local State").write_text(
			json.dumps({"profile": {"info_cache": {"Default": {"user_name": "cache@outlook.com"}}}}),
			encoding="utf-8",
		)
		self.assertEqual(account_metadata.detect_profile_email(profile_b), "cache@outlook.com")

		profile_c = Path(self.temp.name) / "c"
		self.assertEqual(account_metadata.detect_profile_email(profile_c), "")

	def test_resolve_email_syncs_detected_and_clears_pending_after_signin(self):
		profile = Path(self.temp.name) / "one_"
		(profile / "Default").mkdir(parents=True)
		(profile / "Default" / "Preferences").write_text(
			json.dumps({"account_info": [{"email": "old@gmail.com"}]}),
			encoding="utf-8",
		)

		self.assertEqual(self.store.resolve_email("one_", profile), ("old@gmail.com", False))

		# User changes email to a new address -> pending_signin stays True until Edge switches.
		self.store.set_email("one_", "new@outlook.com", pending_signin=True)
		self.assertEqual(self.store.resolve_email("one_", profile), ("new@outlook.com", True))

		# Edge signs into new@outlook.com -> pending_signin clears automatically.
		(profile / "Default" / "Preferences").write_text(
			json.dumps({"account_info": [{"email": "new@outlook.com"}]}),
			encoding="utf-8",
		)
		self.assertEqual(self.store.resolve_email("one_", profile), ("new@outlook.com", False))


class TkWidgetSmokeTests(unittest.TestCase):
	def test_ui_renders_account_cards_points_and_email_editor(self):
		with tempfile.TemporaryDirectory() as folder:
			runs_dir = Path(folder) / "runs"
			(Path(folder) / "one_" / "Default").mkdir(parents=True)
			(Path(folder) / "one_" / "Default" / "Preferences").write_text(
				json.dumps({"account_info": [{"email": "alice@gmail.com"}]}),
				encoding="utf-8",
			)
			with (
				mock.patch.dict(
					os.environ,
					{"USER_DATA_DIR": folder, "REWARDS_ACCOUNTS": "one_,two_"},
					clear=True,
				),
				mock.patch.object(constants, "RUNS_DIR", str(runs_dir)),
			):
				store = account_metadata.AccountMetadataStore()
				store.record_points("one_", phase="after", balance=4250, earned_today=150)

				try:
					root = tk.Tk()
				except tk.TclError as exc:
					self.skipTest(f"Tk display unavailable: {exc}")
				root.withdraw()
				app = ui.RewardsFarmerUI(root)
				self.addCleanup(app._on_close)
				root.update_idletasks()

				self.assertEqual(set(app._cards), {"one_", "two_"})
				self.assertEqual(app._start_all_btn.cget("text"), "Start All Accounts")
				self.assertEqual(app._stop_all_btn.cget("text"), "Stop All")
				self.assertEqual(str(app._stop_all_btn.cget("state")), "disabled")
				self.assertEqual(app._add_btn.cget("text"), "+ Add New Account")
				self.assertEqual(app._cards["one_"]["stop_btn"].cget("text"), "Stop")
				self.assertEqual(str(app._cards["one_"]["stop_btn"].cget("state")), "disabled")
				self.assertEqual(app._cards["one_"]["delete_btn"].cget("text"), "Delete")
				self.assertEqual(str(app._cards["one_"]["delete_btn"].cget("state")), "normal")
				self.assertEqual(app._cards["one_"]["points_var"].get(), "Available: 4,250 pts")
				self.assertEqual(app._cards["one_"]["today_var"].get(), "Today: +150 pts")
				self.assertEqual(app._cards["one_"]["email_var"].get(), "alice@gmail.com")
				self.assertEqual(app._cards["two_"]["points_var"].get(), "Available: --")
				self.assertEqual(app._cards["two_"]["today_var"].get(), "Today: --")
				self.assertEqual(app._cards["two_"]["email_var"].get(), "")

				# Keeping the same email does not prompt for sign-in.
				with mock.patch.object(ui.messagebox, "askyesno") as ask_same:
					app._on_save_email("one_")
				ask_same.assert_not_called()

				# Changing to a different email asks for sign-in and launches Edge sign-in when accepted.
				app._cards["one_"]["email_var"].set("new@outlook.com")
				with (
					mock.patch.object(ui.messagebox, "askyesno", return_value=True) as ask_change,
					mock.patch.object(app._manager, "sign_in_account", return_value=(True, "ok")) as sign_in,
				):
					app._on_save_email("one_")

				ask_change.assert_called_once()
				sign_in.assert_called_once()
				self.assertEqual(sign_in.call_args.kwargs["target_email"], "new@outlook.com")
				self.assertEqual(store.get("one_").email, "new@outlook.com")
				self.assertTrue(store.get("one_").pending_signin)
				self.assertEqual(app._cards["one_"]["email_feedback_var"].get(), "Sign-in needed")

				# Cancelling delete keeps the account and its profile folder.
				env_file = Path(folder) / ".env"
				env_file.write_text("REWARDS_ACCOUNTS=one_,two_\n", encoding="utf-8")
				with mock.patch.object(ui, "DOTENV_PATH", str(env_file)):
					with mock.patch.object(ui.messagebox, "askyesno", return_value=False) as ask_cancel:
						app._on_delete_single(app._cards["one_"]["account"])
					ask_cancel.assert_called_once()
					self.assertIn("one_", app._cards)
					self.assertTrue((Path(folder) / "one_").exists())

					# Confirming delete removes the card, profile folder, metadata, and .env entry.
					with mock.patch.object(ui.messagebox, "askyesno", return_value=True):
						app._on_delete_single(app._cards["one_"]["account"])

					self.assertEqual(set(app._cards), {"two_"})
					self.assertFalse((Path(folder) / "one_").exists())
					self.assertEqual(store.get("one_").email, "")
					self.assertEqual(os.environ.get("REWARDS_ACCOUNTS"), "two_")

					# Deleting a running account is blocked with a warning.
					with (
						mock.patch.object(app._manager, "active_names", return_value={"two_"}),
						mock.patch.object(ui.messagebox, "showwarning") as warn_running,
					):
						app._on_delete_single(app._cards["two_"]["account"])
					warn_running.assert_called_once()
					self.assertIn("two_", app._cards)

	def test_maximize_window_calls_zoomed_state(self):
		fake_root = mock.Mock()
		ui._maximize_window(fake_root)
		fake_root.state.assert_called_once_with("zoomed")


if __name__ == "__main__":
	unittest.main()
