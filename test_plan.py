"""
Standalone test harness for the planning step of the multi-agent system.

This file tests the PLAN itself — not coordinator.py's internals. It runs
coordinator.plan() on a range of user queries and asserts properties of
the resulting plan (shape, cap, relevance of subtasks), then prints the
plan so you can eyeball whether the decomposition is sensible.

Run with:
	python test_plan.py

Or with a specific query:
	python test_plan.py "why is my pc slow and is my network secure"

Ollama must be running and the configured model must be available.
No pytest, no Flask. Only coordinator.py is imported.
"""

import sys

import coordinator


PASS = 0
FAIL = 0

CASES = [
	# (query, expected_min_subtasks, expected_max_subtasks, must_mention_any)
	("what is my ip address", 1, 1, ["ip", "adapter", "network"]),
	("what is my hostname", 1, 1, ["hostname", "machine", "name"]),
	("why is my pc slow", 1, 3, ["cpu", "ram", "memory", "disk", "process"]),
	("list the running processes", 1, 2, ["process", "task"]),
	("what are my gpu stats", 1, 1, ["gpu", "graphics", "nvidia"]),
	("is my network secure", 2, coordinator.MAX_SUBTASKS, ["port", "user", "share", "dns", "network"]),
	("is my internet working", 1, coordinator.MAX_SUBTASKS, ["ping", "connect", "network", "dns"]),
	("what dns servers am i using", 1, 1, ["dns", "ip", "adapter"]),
	("who are the administrators on this pc", 1, 2, ["user", "admin", "group", "account"]),
	("what services are running", 1, 2, ["service", "running"]),
	("what is my free disk space", 1, 1, ["disk", "space", "drive", "volume"]),
	("check my cpu and ram usage", 1, 2, ["cpu", "ram", "memory", "usage"]),
	("show my routing table", 1, 1, ["route", "routing", "gateway"]),
	("hello", 1, 1, ["greet", "respond", "hello"]),
	("tell me a joke about cats", 1, 1, ["greet", "respond", "cannot", "unable", "joke", "off", "diagnostic"]),
	("why is my pc slow and is my network secure too", 2, coordinator.MAX_SUBTASKS, ["cpu", "ram", "disk", "port", "user", "share", "dns", "network"]),
]


def _report(name, ok, detail=""):
	global PASS, FAIL
	if ok:
		PASS += 1
		print("PASS  " + name + (("  " + detail) if detail else ""))
	else:
		FAIL += 1
		print("FAIL  " + name + (("  " + detail) if detail else ""))


def _subtasks_lower(subtasks):
	return [s.lower() for s in subtasks]


def _any_subtask_mentions(subtasks, needles):
	joined = " ".join(_subtasks_lower(subtasks))
	return any(n in joined for n in needles)


def _run_case(query, min_n, max_n, must_mention_any):
	print("")
	print("QUERY: " + query)
	result = coordinator.plan(query)
	subtasks = result.get("subtasks") or []
	fallback = result.get("fallback")

	print("  fallback: " + str(fallback))
	for i, s in enumerate(subtasks):
		print("  #" + str(i + 1) + ": " + s)

	ok_shape = (
		isinstance(result, dict)
		and isinstance(subtasks, list)
		and all(isinstance(s, str) and s.strip() for s in subtasks)
	)
	_report("  shape is valid", ok_shape)

	ok_cap = len(subtasks) <= coordinator.MAX_SUBTASKS
	_report("  respects MAX_SUBTASKS (" + str(coordinator.MAX_SUBTASKS) + ")", ok_cap,
			"n=" + str(len(subtasks)))

	ok_min = len(subtasks) >= min_n
	_report("  at least " + str(min_n) + " subtask(s)", ok_min, "n=" + str(len(subtasks)))

	ok_max = len(subtasks) <= max_n
	_report("  at most " + str(max_n) + " subtask(s)", ok_max, "n=" + str(len(subtasks)))

	if must_mention_any:
		ok_kw = _any_subtask_mentions(subtasks, must_mention_any)
		_report("  mentions one of " + str(must_mention_any), ok_kw)
	else:
		_report("  mentions one of (none required)", True)


def _run_single_query(query):
	print("")
	print("QUERY: " + query)
	result = coordinator.plan(query)
	subtasks = result.get("subtasks") or []
	print("  fallback: " + str(result.get("fallback")))
	for i, s in enumerate(subtasks):
		print("  #" + str(i + 1) + ": " + s)

	ok_shape = (
		isinstance(result, dict)
		and isinstance(subtasks, list)
		and len(subtasks) >= 1
		and all(isinstance(s, str) and s.strip() for s in subtasks)
	)
	_report("  shape is valid", ok_shape)
	_report("  respects MAX_SUBTASKS", len(subtasks) <= coordinator.MAX_SUBTASKS,
			"n=" + str(len(subtasks)))


def main():
	args = sys.argv[1:]

	print("plan test harness")
	print("model: " + coordinator.MODEL)
	print("MAX_SUBTASKS: " + str(coordinator.MAX_SUBTASKS))

	if args:
		query = " ".join(args).strip()
		if not query:
			print("error: empty query")
			sys.exit(1)
		_run_single_query(query)
	else:
		print("running " + str(len(CASES)) + " cases")
		for (query, min_n, max_n, must_mention_any) in CASES:
			_run_case(query, min_n, max_n, must_mention_any)

	print("")
	print("PASS: " + str(PASS) + "   FAIL: " + str(FAIL))
	sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
	main()