"""Pin the no-flag console against upstream main, without starting a browser."""

import contextlib
import io
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from selenium.common.exceptions import NoSuchElementException, TimeoutException, WebDriverException
import browser
import constants
import log_utils
import main
import rewards_tasks


def capture_console(accounts_env: str | None = "one,two,three"):
	root = logging.getLogger()
	old_handlers, old_level, old_disabled = root.handlers[:], root.level, root.manager.disable
	output = io.StringIO()
	task_class = rewards_tasks.RewardsTaskUtils
	root.handlers = []
	logging.disable(logging.NOTSET)
	try:
		with tempfile.TemporaryDirectory() as folder:
			class Driver:
				def __init__(self, options, service=None):
					profile = next(arg for arg in options.arguments if arg.startswith("--user-data-dir="))
					self.name = os.path.basename(profile.split("=", 1)[1])
					self.window_handles = ["main"]
					self.current_url = rewards_tasks.REWARDS_HOME_URL

				def quit(self):
					if self.name == "three":
						raise WebDriverException("browser already gone")

			def tasks_for(driver):
				if driver.name == "two":
					raise ValueError("first page did not load")
				tasks = task_class.__new__(task_class)
				tasks.driver = driver
				tasks.main_window = "main"
				tasks.tab_utils = types.SimpleNamespace(close_all_other_tabs=lambda **kwargs: None)
				steps = (
					"complete_bing_daily_set", "complete_explore_on_bing_tasks", "complete_visual_search",
					"complete_misc_cards", "complete_quests", "complete_required_searches", "claim_bonus_points",
				)
				for method in steps:
					def step(name=method):
						if name == "complete_explore_on_bing_tasks":
							raise NoSuchElementException("no Explore on Bing section")
						if name == "complete_visual_search":
							tasks.progress = "opened the sidebar"
							raise rewards_tasks.ElementNeverAppeared("nothing matched")
						if name == "complete_required_searches":
							raise TimeoutException("fixed timeout")
						if name == "complete_misc_cards":
							raise WebDriverException("chrome not reachable")
					setattr(tasks, method, step)
				return tasks

			env = {"USER_DATA_DIR": folder, "REWARDS_HEADLESS": "true"}
			if accounts_env is not None:
				env["REWARDS_ACCOUNTS"] = accounts_env

			with contextlib.ExitStack() as stack:
				stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
				stack.enter_context(mock.patch.object(constants, "RUNS_DIR", os.path.join(folder, "runs"), create=True))
				stack.enter_context(mock.patch.object(constants, "REPO_ROOT", folder))
				stack.enter_context(mock.patch.object(log_utils, "_configured", False))
				stack.enter_context(mock.patch.object(browser.webdriver, "Edge", Driver))
				stack.enter_context(mock.patch.object(main.rewards_tasks, "RewardsTaskUtils", tasks_for))
				for method in ("reset_virtual_desktop_state", "switch_back_after_launch", "cleanup_virtual_desktop"):
					stack.enter_context(mock.patch.object(main.desktop_utils, method, lambda: None))
				stack.enter_context(mock.patch.object(main.desktop_utils, "prepare_desktop_before_launch", lambda: True))
				stack.enter_context(contextlib.redirect_stdout(output))
				code = main.main()
				if code != 0:
					raise AssertionError(f"capture exited {code}")
	finally:
		for handler in root.handlers:
			handler.close()
		root.handlers = old_handlers
		root.setLevel(old_level)
		logging.disable(old_disabled)
	return re.sub(r"(?m)^\d{2}:\d{2}:\d{2} ", "", output.getvalue())


class ConsoleGolden(unittest.TestCase):
	EXPECTED_TASK_LINES = [
		"INFO     rewards_tasks: [OK] Bing daily set",
		"WARNING  rewards_tasks: [SKIP] Explore on Bing: not available in this UI variant (NoSuchElementException)",
		"ERROR    rewards_tasks: [FAIL] Visual search: opened the sidebar, then the next element never appeared (ElementNeverAppeared)",
		"ERROR    rewards_tasks: [FAIL] Misc cards: WebDriverException: Message: chrome not reachable",
		"INFO     rewards_tasks: [OK] Quests",
		"ERROR    rewards_tasks: [FAIL] Required searches: on the page but not ready in time (TimeoutException)",
		"INFO     rewards_tasks: [OK] Bonus points",
	]

	def test_single_account_preserves_clean_console_format(self):
		lines = capture_console(accounts_env=None).splitlines()
		self.assertEqual(lines, self.EXPECTED_TASK_LINES)

	def test_multi_account_console_tags_each_account_and_reports_summary(self):
		lines = capture_console("one,two,three").splitlines()
		self.assertEqual(lines[0], "INFO     main: Starting 3 accounts concurrently: one, two, three")
		self.assertEqual(lines[-1], "INFO     main: 2/3 accounts ran")
		for name in ("one", "two", "three"):
			self.assertIn(f"INFO     main: === account: {name} ===", lines)

		def lines_for(name: str) -> list[str]:
			marker = f"[{name}] "
			return [line.replace(marker, "", 1) for line in lines if marker in line]

		self.assertEqual(lines_for("one"), self.EXPECTED_TASK_LINES)
		self.assertEqual(
			lines_for("two"),
			["ERROR    main: [FAIL] two: ValueError: first page did not load"],
		)
		self.assertEqual(
			lines_for("three"),
			[
				*self.EXPECTED_TASK_LINES,
				"WARNING  main: three: the driver did not shut down cleanly: Message: browser already gone",
			],
		)


if __name__ == "__main__":
	if "--capture" in sys.argv:
		print(capture_console(), end="")
	else:
		unittest.main()
