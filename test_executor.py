from executor import execute_command


# (label, input, expectation)
# expectation is one of: "run", "reject", "none"
CASES = [
	# --- should run ---
	("tasklist plain",          {"cmd": "tasklist"},                     "run"),
	("tasklist verbose",        {"cmd": "tasklist /v"},                  "run"),
	("ipconfig plain",          {"cmd": "ipconfig"},                     "run"),
	("ipconfig /all",           {"cmd": "ipconfig /all"},                "run"),
	("systeminfo",              {"cmd": "systeminfo"},                   "run"),

	# --- should be rejected (allowlist) ---
	("rm attempt",              {"cmd": "rm -rf /"},                     "reject"),
	("del attempt",             {"cmd": "del C:\\Windows"},              "reject"),
	("shutdown attempt",        {"cmd": "shutdown /s /t 0"},             "reject"),
	("reg delete attempt",      {"cmd": "reg delete HKLM"},              "reject"),
	("unknown command",         {"cmd": "definitely_not_a_command"},     "reject"),

	# --- should be rejected (bad shape) ---
	("empty dict",              {},                                      "reject"),
	("missing cmd",             {"action": "run_cmd"},                   "reject"),
	("cmd not a string",        {"cmd": 123},                            "reject"),
	("cmd empty string",        {"cmd": "   "},                          "reject"),
	("input not a dict",        ["tasklist"],                            "reject"),

	# --- explicit no-op ---
	("none",                    {"cmd": "none"},                         "none"),
	("NONE uppercase",          {"cmd": "NONE"},                         "none"),
]


def check(case_label, cmd_json, expectation):
	result = execute_command(cmd_json)

	if not isinstance(result, dict):
		return False, "result is not a dict"

	if expectation == "run":
		if result["rejected"]:
			return False, "expected run, got reject: " + str(result["error"])
		if not result["ok"]:
			return False, "expected ok, got error: " + str(result["error"])
		if not result["output"]:
			return False, "expected non-empty output, got empty"
		return True, "ok (" + str(result["duration_s"]) + "s, " + str(len(result["output"])) + " chars)"

	if expectation == "reject":
		if not result["rejected"]:
			return False, "expected reject, got ok (command=" + str(result["command"]) + ")"
		return True, "rejected: " + str(result["error"])

	if expectation == "none":
		if result["rejected"]:
			return False, "expected no-op, got reject: " + str(result["error"])
		if not result["ok"]:
			return False, "expected no-op ok, got error: " + str(result["error"])
		if result["output"] != "":
			return False, "expected empty output for none"
		return True, "no-op"

	return False, "unknown expectation: " + expectation


def main():
	passed = 0
	failed = 0

	for label, cmd_json, expectation in CASES:
		try:
			ok, detail = check(label, cmd_json, expectation)
		except Exception as e:
			ok = False
			detail = "EXCEPTION: " + str(e)

		status = "PASS" if ok else "FAIL"
		print("[%-4s] %-22s %-7s %s" % (status, label, expectation, detail))

		if ok:
			passed += 1
		else:
			failed += 1

	print("")
	print("==== SUMMARY ====")
	print("passed: " + str(passed))
	print("failed: " + str(failed))
	print("total:  " + str(passed + failed))

	if failed > 0:
		raise SystemExit(1)


if __name__ == "__main__":
	main()
