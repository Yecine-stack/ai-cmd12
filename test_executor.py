from executor import execute_command


# The tests exercise the production "system" allowlist. If a test needs a
# policy that must not exist in production, add a named "test" allowlist to
# executor.ALLOWLISTS instead of widening "system".
TEST_ALLOWLIST_NAME = "system"


# (label, input, expectation)
# expectation is one of: "run", "reject", "none"
CASES = [
    # ---- Tier 1 commands (None) ----
    ("systeminfo",               {"cmd": "systeminfo"},                  "run"),
    ("driverquery",              {"cmd": "driverquery"},                 "run"),
    ("driverquery /v",           {"cmd": "driverquery /v"},              "run"),
    ("getmac",                   {"cmd": "getmac"},                      "run"),
    ("getmac /v",                {"cmd": "getmac /v"},                   "run"),
    ("hostname",                 {"cmd": "hostname"},                    "run"),
    ("whoami",                   {"cmd": "whoami"},                      "run"),
    ("ver",                      {"cmd": "ver"},                         "run"),
    ("vol",                      {"cmd": "vol"},                         "run"),

    # ---- Tier 2 commands: allowed argsets ----
    ("tasklist plain",           {"cmd": "tasklist"},                    "run"),
    ("tasklist /svc",            {"cmd": "tasklist /svc"},               "run"),
    ("tasklist /fo csv",         {"cmd": "tasklist /fo csv"},            "run"),
    ("ipconfig plain",           {"cmd": "ipconfig"},                    "run"),
    ("ipconfig /all",            {"cmd": "ipconfig /all"},               "run"),
    ("ipconfig /displaydns",     {"cmd": "ipconfig /displaydns"},        "run"),
    ("netstat -an",              {"cmd": "netstat -an"},                 "run"),
    ("arp -a",                   {"cmd": "arp -a"},                      "run"),
    ("route print",              {"cmd": "route print"},                 "run"),
    ("net share",                {"cmd": "net share"},                   "run"),
    ("net user",                 {"cmd": "net user"},                    "run"),
    ("sc query",                 {"cmd": "sc query"},                    "run"),
    ("date /t",                  {"cmd": "date /t"},                     "run"),
    ("time /t",                  {"cmd": "time /t"},                     "run"),

    # ---- Tier 2 commands: dangerous args must be rejected ----
    ("ipconfig /release",        {"cmd": "ipconfig /release"},           "reject"),
    ("ipconfig /renew",          {"cmd": "ipconfig /renew"},             "reject"),
    ("ipconfig /flushdns",       {"cmd": "ipconfig /flushdns"},          "reject"),
    ("tasklist /v (slow, banned)", {"cmd": "tasklist /v"},               "reject"),
    ("net stop wuauserv",        {"cmd": "net stop wuauserv"},           "reject"),
    ("net user bob /delete",     {"cmd": "net user bob /delete"},        "reject"),
    ("sc stop wuauserv",         {"cmd": "sc stop wuauserv"},            "reject"),
    ("sc start wuauserv",        {"cmd": "sc start wuauserv"},           "reject"),
    ("route delete 0.0.0.0",     {"cmd": "route delete 0.0.0.0"},       "reject"),
    ("arp -d *",                 {"cmd": "arp -d *"},                    "reject"),
    ("date bare (would set)",    {"cmd": "date"},                        "reject"),
    ("time bare (would set)",    {"cmd": "time"},                        "reject"),

    # ---- Base command not in allowlist ----
    ("rm attempt",               {"cmd": "rm -rf /"},                    "reject"),
    ("del attempt",              {"cmd": "del C:\\Windows"},             "reject"),
    ("shutdown attempt",         {"cmd": "shutdown /s /t 0"},            "reject"),
    ("taskkill attempt",         {"cmd": "taskkill /f /im chrome.exe"},  "reject"),
    ("reg delete attempt",       {"cmd": "reg delete HKLM"},             "reject"),
    ("powershell attempt",       {"cmd": "powershell -c calc"},          "reject"),
    ("unknown command",          {"cmd": "definitely_not_a_command"},    "reject"),

    # ---- Special characters must be rejected ----
    ("tasklist /fo \"csv\"",     {"cmd": "tasklist /fo \"csv\""},        "reject"),
    ("cmd with pipe",            {"cmd": "tasklist | more"},             "reject"),
    ("cmd with ampersand",       {"cmd": "tasklist & shutdown"},         "reject"),
    ("cmd with semicolon",       {"cmd": "tasklist; shutdown"},          "reject"),

    # ---- Malformed input ----
    ("empty dict",               {},                                     "reject"),
    ("missing cmd",              {"action": "run_cmd"},                  "reject"),
    ("cmd not a string",         {"cmd": 123},                           "reject"),
    ("cmd empty string",         {"cmd": "   "},                         "reject"),
    ("input not a dict",         ["tasklist"],                           "reject"),

    # ---- Explicit no-op ----
    ("none",                     {"cmd": "none"},                        "none"),
    ("NONE uppercase",           {"cmd": "NONE"},                        "none"),
]


def check(case_label, cmd_json, expectation):
	result = execute_command(cmd_json, TEST_ALLOWLIST_NAME)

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
		print("[%-4s] %-26s %-7s %s" % (status, label, expectation, detail))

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