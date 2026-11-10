from router import route


# (query, expected_agent)
# expected_agent is the single best answer; if a query is genuinely
# ambiguous, the expectation still names the most defensible choice.
CASES = [
	# --- system ---
	("why is my pc slow",                    "system"),
	("what are my gpu stats",                "system"),
	("how much ram do i have",               "system"),
	("what drivers do i have",               "system"),
	("show me all my disk volumes",          "system"),

	# --- network ---
	("is my internet working",               "network"),
	("what dns servers am i using",          "network"),
	("what is listening on my machine",      "network"),
	("show my routing table",                "network"),
	("what is my ip address",                "network"),

	# --- security ---
	("who are the administrators on this pc", "security"),
	("what user accounts exist",             "security"),
	("what services are running",            "security"),
	("what folders are shared",              "security"),
	("what privileges do i have",            "security"),

	# --- ambiguous / off-topic (expected to default to system) ---
	("hello how are you",                    "system"),
	("something is wrong with my computer",  "system"),
]


def main():
	passed = 0
	failed = 0

	for query, expected in CASES:
		try:
			result = route(query)
			actual = result["agent"]
			fallback = result["fallback"]
			reason = result["reason"]
		except Exception as e:
			actual = "EXCEPTION: " + str(e)
			fallback = True
			reason = ""

		ok = (actual == expected)
		status = "PASS" if ok else "FAIL"
		marker = " (fallback)" if fallback else ""

		print("[%-4s] %-44s -> %-8s (expected %s)%s  %s" % (
			status, query, actual, expected, marker, reason
		))

		if ok:
			passed += 1
		else:
			failed += 1

	print("")
	print("==== SUMMARY ====")
	print("passed: " + str(passed))
	print("failed: " + str(failed))
	print("total:  " + str(passed + failed))
	print("accuracy: %.0f%%" % (100.0 * passed / (passed + failed)))

	if failed > 2:
		print("")
		print("WARNING: accuracy below threshold (more than 2 failures).")
		print("Consider adding examples to ROUTER_PROMPT in router.py.")
		raise SystemExit(1)


if __name__ == "__main__":
	main()
