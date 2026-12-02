from constants import DOTENV_PATH
import argparse
import concurrent.futures
import dataclasses
from dataclasses import dataclass
import logging
import os
import sys
import threading
import time
import dotenv
import log_utils
import accounts
import browser
import desktop_utils
import rewards_tasks
import rewards_state
import element_selectors
import run_record
import run_lock

logger = logging.getLogger(__name__)

DEFAULT_MIN_POINTS = 15
WHOLE_PAGE_CODES = ("signed_out", "terms_of_use", "page_blank")


@dataclass(frozen=True)
class RunPlan:
	read_state: bool = False
	only_if_open: bool = False
	check_only: bool = False
	min_points: int = DEFAULT_MIN_POINTS
	run_if_unreadable: bool = False


_plan = RunPlan()
_thread_state = threading.local()
_active_drivers_lock = threading.Lock()
_active_drivers: set = set()
_account_drivers: dict[str, object] = {}


def stop_account(account_name: str) -> None:
	"""Quit the active WebDriver for `account_name`, if one is open."""
	with _active_drivers_lock:
		driver = _account_drivers.get(account_name)
	if driver is not None:
		try:
			driver.quit()
		except Exception:
			pass


class _LaunchTracker:
	"""Tracks when all concurrent account workers have finished launching Edge."""

	def __init__(self, count: int):
		self._remaining = count
		self._lock = threading.Lock()
		self._done_threads: set[int] = set()
		self.all_launched = threading.Event()

	def mark_done(self) -> None:
		ident = threading.get_ident()
		with self._lock:
			if ident in self._done_threads:
				return
			self._done_threads.add(ident)
			self._remaining -= 1
			if self._remaining <= 0:
				self.all_launched.set()


def _set_thread_state(*, started: bool | None = None, ran: bool | None = None, launch_tracker: _LaunchTracker | None = None, clear_tracker: bool = False, stop_event: threading.Event | None = None, clear_stop: bool = False, points_callback=None, clear_points_callback: bool = False) -> None:
	if started is not None:
		_thread_state.started = started
	if ran is not None:
		_thread_state.ran = ran
	if clear_tracker:
		_thread_state.launch_tracker = None
	elif launch_tracker is not None:
		_thread_state.launch_tracker = launch_tracker
	if clear_stop:
		_thread_state.stop_event = None
	elif stop_event is not None:
		_thread_state.stop_event = stop_event
	if clear_points_callback:
		_thread_state.points_callback = None
	elif points_callback is not None:
		_thread_state.points_callback = points_callback


def _get_thread_state() -> tuple[bool, bool]:
	return bool(getattr(_thread_state, "started", False)), bool(getattr(_thread_state, "ran", False))


def _mark_launch_done() -> None:
	tracker = getattr(_thread_state, "launch_tracker", None)
	if tracker is not None:
		tracker.mark_done()


def _stop_requested() -> bool:
	event = getattr(_thread_state, "stop_event", None)
	return event is not None and event.is_set()


def _emit_points(phase: str, balance: int | None, earned_today: int | None) -> None:
	callback = getattr(_thread_state, "points_callback", None)
	if callback is not None:
		try:
			callback(phase, balance, earned_today)
		except Exception:
			pass


def decision_state(state: rewards_state.RewardsState) -> rewards_state.RewardsState:
	if state.unreadable is None or state.unreadable in WHOLE_PAGE_CODES:
		return state
	sections = [code for code in state.unreadable.split(",") if code != "balance"]
	return dataclasses.replace(state, unreadable=",".join(sections) or None)


def decide(state, plan) -> tuple[bool, str]:
	worth = rewards_state.worth_running(decision_state(state), plan.min_points)
	if worth is None:
		return (True, "unreadable_run_anyway") if plan.run_if_unreadable else (False, "unreadable")
	if worth:
		return True, ("enough_open" if state.open_points >= plan.min_points else "quest_unlocked")
	return False, ("below_threshold" if state.open_points > 0 else "nothing_open")


def _decision_log(account, state, reason):
	if reason == "quest_unlocked":
		logger.info("%s: a quest step is unlocked, running", account.name)
	elif reason in ("enough_open", "unreadable_run_anyway"):
		logger.info("%s: about %s points open, running", account.name, state.open_points)
	elif reason == "below_threshold":
		logger.info("%s: only %s points open, under the threshold of %s, not running", account.name, state.open_points, _plan.min_points)
	elif reason == "nothing_open":
		logger.info("%s: nothing open, not running", account.name)
	else:
		logger.info("%s: the Rewards page could not be read (%s), not running", account.name, state.unreadable)


def run_account(account: accounts.Account) -> bool:
	"""Work one account. Returns whether the browser started."""
	began = time.monotonic()
	_set_thread_state(started=False, ran=False)
	managed_desktop = getattr(_thread_state, "launch_tracker", None) is not None
	run_record.emit("account_start", account=account.name, profile=account.user_data_dir)
	def ended(error_code=None):
		started_flag, ran_flag = _get_thread_state()
		if error_code == "browser_failed":
			run_record.emit("browser_failed", account=account.name)
		run_record.emit("account_end", account=account.name, started=started_flag, ran_tasks=ran_flag,
			error_code=error_code, duration_ms=round((time.monotonic() - began) * 1000))
	try:
		if not managed_desktop and not desktop_utils.prepare_desktop_before_launch():
			ended("browser_failed")
			return False
		driver = browser.start_driver(account)
	finally:
		if managed_desktop:
			_mark_launch_done()
		else:
			desktop_utils.switch_back_after_launch()

	if driver is None:
		ended("browser_failed")
		return False

	if _stop_requested():
		try:
			driver.quit()
		except Exception:
			pass
		ended("stopped")
		return False

	_set_thread_state(started=True)
	with _active_drivers_lock:
		_active_drivers.add(driver)
		_account_drivers[account.name] = driver
	try:
		only = None
		points_cb = getattr(_thread_state, "points_callback", None)
		if _plan.read_state:
			driver.set_page_load_timeout(60)
			driver.set_script_timeout(30)
			elements = element_selectors.ElementSelectionUtils(driver)
			state = rewards_state.read_state(driver, elements)
			run_record.emit("state", phase="before", **dataclasses.asdict(state))
			_emit_points("before", state.balance, state.earned_today)
			if _plan.check_only:
				ended()
				return True
			if _plan.only_if_open:
				should_run, reason = decide(state, _plan)
				run_record.emit("decision", should_run=should_run, reason=reason, open_points=state.open_points, min_points=_plan.min_points)
				_decision_log(account, state, reason)
				if not should_run:
					ended()
					return True
				if reason == "quest_unlocked":
					only = {"quests"}
		elif points_cb is not None:
			try:
				driver.set_page_load_timeout(60)
				driver.set_script_timeout(30)
				elements = element_selectors.ElementSelectionUtils(driver)
				before_balance, before_earned = rewards_state.read_points(driver, elements)
			except Exception:
				before_balance, before_earned = None, None
			_emit_points("before", before_balance, before_earned)
		if _stop_requested():
			ended("stopped")
			return False
		rewards = rewards_tasks.RewardsTaskUtils(driver)
		_set_thread_state(ran=True)
		if only is None:
			rewards.complete_all_tasks()
		else:
			rewards.complete_all_tasks(only=only)
		if _stop_requested():
			ended("stopped")
			return False
		if _plan.read_state:
			driver.execute_cdp_cmd("Network.setExtraHTTPHeaders", {"headers": {}})
			state = rewards_state.read_state(driver, rewards.elements)
			run_record.emit("state", phase="after", **dataclasses.asdict(state))
			_emit_points("after", state.balance, state.earned_today)
		elif points_cb is not None:
			try:
				driver.execute_cdp_cmd("Network.setExtraHTTPHeaders", {"headers": {}})
				after_balance, after_earned = rewards_state.read_points(driver, rewards.elements)
			except Exception:
				after_balance, after_earned = None, None
			_emit_points("after", after_balance, after_earned)
		ended()
	except KeyboardInterrupt:
		ended()
		raise
	finally:
		with _active_drivers_lock:
			_active_drivers.discard(driver)
			if _account_drivers.get(account.name) is driver:
				_account_drivers.pop(account.name, None)
		try:
			driver.quit()
		except Exception as exc:
			# quit() raises when the browser is already gone. Letting it out
			# here would replace whatever actually went wrong with the tidy-up's
			# own error, and the process it is meant to end is dead anyway.
			if not _stop_requested():
				logger.warning(
					"%s: the driver did not shut down cleanly: %s",
					account.name,
					log_utils.exception_summary(exc),
				)

	return True


def _run_account_entry(account: accounts.Account, *, multi_account: bool = False, launch_tracker: _LaunchTracker | None = None, stop_event: threading.Event | None = None, points_callback=None, on_task_failure=None) -> bool:
	if multi_account:
		logger.info("=== account: %s ===", account.name)
	_set_thread_state(
		started=False,
		ran=False,
		launch_tracker=launch_tracker,
		clear_tracker=launch_tracker is None,
		stop_event=stop_event,
		clear_stop=stop_event is None,
		points_callback=points_callback,
		clear_points_callback=points_callback is None,
	)
	began = time.monotonic()
	# One account must not be able to end the batch. complete_all_tasks
	# already contains a task that fails, and run_account names the profile
	# that is already open, but everything else - a driver that will not
	# start for some other reason, the browser dying mid-run, a page that
	# never loads - reached here and took the remaining accounts with it.
	# KeyboardInterrupt is deliberately not caught: Ctrl-C means stop.
	with (
		run_record.account_context(account.name),
		log_utils.account_context(account.name if multi_account else None),
		browser.per_account_driver_log(multi_account),
		rewards_tasks.execution_hooks(should_stop=_stop_requested, on_task_failure=on_task_failure),
	):
		try:
			return bool(run_account(account))
		except Exception as exc:
			logger.error(
				"[FAIL] %s: %s: %s",
				account.name,
				type(exc).__name__,
				log_utils.exception_summary(exc),
				exc_info=logger.isEnabledFor(logging.DEBUG),
			)
			started_flag, ran_flag = _get_thread_state()
			run_record.emit("account_end", started=started_flag, ran_tasks=ran_flag, error_code="error",
				detail=f"{type(exc).__name__}: {log_utils.exception_summary(exc)}", duration_ms=round((time.monotonic() - began) * 1000))
			return False
		finally:
			if launch_tracker is not None:
				launch_tracker.mark_done()
			_set_thread_state(clear_tracker=True, clear_stop=True, clear_points_callback=True)


def _run_accounts_concurrently(configured: list[accounts.Account]) -> int:
	logger.info("Starting %s accounts concurrently: %s", len(configured), ", ".join(a.name for a in configured))
	if not desktop_utils.prepare_desktop_before_launch():
		for account in configured:
			with run_record.account_context(account.name):
				run_record.emit("account_start", account=account.name, profile=account.user_data_dir)
				run_record.emit("browser_failed", account=account.name)
				run_record.emit("account_end", account=account.name, started=False, ran_tasks=False, error_code="browser_failed", duration_ms=0)
		return 0

	launch_tracker = _LaunchTracker(len(configured))
	stop_event = threading.Event()
	switched_back = False
	executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(configured), thread_name_prefix="account")
	futures = [
		executor.submit(_run_account_entry, account, multi_account=True, launch_tracker=launch_tracker, stop_event=stop_event)
		for account in configured
	]
	try:
		pending = set(futures)
		while pending:
			if not switched_back and launch_tracker.all_launched.is_set():
				switched_back = True
				desktop_utils.switch_back_after_launch()
			_, pending = concurrent.futures.wait(pending, timeout=0.2, return_when=concurrent.futures.FIRST_COMPLETED)
		if not switched_back:
			switched_back = True
			desktop_utils.switch_back_after_launch()
		return sum(1 for future in futures if future.result())
	except KeyboardInterrupt:
		stop_event.set()
		with _active_drivers_lock:
			drivers = list(_active_drivers)
		for driver in drivers:
			try:
				driver.quit()
			except Exception:
				pass
		raise
	finally:
		try:
			executor.shutdown(wait=True, cancel_futures=True)
		except KeyboardInterrupt:
			executor.shutdown(wait=False, cancel_futures=True)
		if not switched_back:
			try:
				desktop_utils.switch_back_after_launch()
			except Exception:
				pass


def main(unattended: bool = False, plan: RunPlan | None = None) -> int:
	global _plan
	_plan = plan or RunPlan()
	_plan = dataclasses.replace(_plan, read_state=_plan.read_state or _plan.only_if_open or _plan.check_only)
	log_utils.setup_logging()
	desktop_utils.reset_virtual_desktop_state()

	if desktop_utils.is_virtual_desktop_enabled() and not desktop_utils.is_windows():
		logger.warning("USE_VIRTUAL_DESKTOP is enabled, but virtual desktops are only supported on Windows.")

	try:
		configured = accounts.configured()
	except ValueError as exc:
		logger.error("[FAIL] %s", exc)
		run_record.open_run("cli", [], dataclasses.asdict(_plan))
		run_record.close_run("config_error", 2, str(exc))

		return 2

	recorder = run_record.open_run("cli", [account.name for account in configured], dataclasses.asdict(_plan))
	try:
		lock = run_lock.acquire("farmer", recorder.run_id)
	except BaseException:
		run_record.close_run("failed", 1)
		raise
	if lock is None:
		info = run_lock.status()
		logger.error("[FAIL] another run is using the browser profiles (started %s by %s)", info.since if info else "unknown", info.owner if info else "unknown")
		run_record.close_run("busy", 3)
		return 3
	started = 0
	result, code = "failed", 1
	try:
		if len(configured) > 1:
			started = _run_accounts_concurrently(configured)
			logger.info("%s/%s accounts ran", started, len(configured))
		else:
			if _run_account_entry(configured[0]):
				started = 1
		# Nothing is watching a container, and stdin is not a terminal there.
		# --unattended skips the prompt for scheduled runs on the host too.
		if not browser.headless_enabled() and not unattended:
			input("Press Enter to exit...")
		code = 0 if started else 1
		stats = recorder.stats
		if not started:
			result = "failed"
		elif _plan.check_only:
			result = "checked"
		elif stats["accounts_decided_no"] and not stats["accounts_ran"] and not any(stats[key] for key in ("task_fail", "browser_failed", "account_error")):
			result = "skipped"
		elif any(stats[key] for key in ("task_fail", "browser_failed", "account_error")):
			result = "partial"
		else:
			result = "ok"
		return code
	except KeyboardInterrupt:
		result, code = "stopped", 130
		raise
	finally:
		try:
			desktop_utils.cleanup_virtual_desktop()
		finally:
			try:
				run_record.close_run(result, code)
			finally:
				lock.release()


def cli(argv: list[str] | None = None) -> int:
	parser = argparse.ArgumentParser(description="Work through the Rewards tasks for every configured account.")
	parser.add_argument("--ui", action="store_true", help="launch the desktop UI")
	parser.add_argument("--unattended", action="store_true", help="exit without waiting for Enter, for scheduled runs")
	parser.add_argument("--read-state", action="store_true", help="record open work before and after the run")
	parser.add_argument("--only-if-open", action="store_true", help="run only for enough known points or an unlocked quest")
	parser.add_argument("--min-points", type=int, default=DEFAULT_MIN_POINTS, help="point threshold for --only-if-open (default: 15)")
	parser.add_argument("--run-if-unreadable", action="store_true", help="allow --only-if-open to run when the page cannot be read")
	parser.add_argument("--check-only", action="store_true", help="record open work without starting any tasks")
	arguments = parser.parse_args(argv)
	if os.path.isfile(DOTENV_PATH): dotenv.load_dotenv(DOTENV_PATH)
	if arguments.ui:
		import ui
		return ui.launch_ui()
	minimum = arguments.min_points
	if minimum < 0:
		parser.error("--min-points must not be negative")
	return main(unattended=arguments.unattended, plan=RunPlan(arguments.read_state or arguments.only_if_open or arguments.check_only,
		arguments.only_if_open, arguments.check_only, minimum, arguments.run_if_unreadable))


if __name__ == "__main__":
	sys.exit(cli())
