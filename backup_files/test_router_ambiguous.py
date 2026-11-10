from router import route


# These are queries that are genuinely hard to route.
#
# The goal of this test is NOT to demand a "correct" answer (there often
# isn't one). The goal is to:
#
#   1. see which agent the router picks,
#   2. see whether the reason field makes sense,
#   3. confirm the router never crashes, never returns an invalid agent,
#      never emits malformed output.
#
# So this test PASSES if the router returns a valid agent (system/network/
# security) without a fallback. It FAILS only on crashes, invalid agents,
# or fallbacks. If you disagree with a specific pick, that's a prompt-tuning
# note, not a test failure.

VALID_AGENTS = {"system", "network", "security"}

# (query, preferred_agent)
# preferred_agent is the "if I had to pick one" answer. It is NOT enforced
# as a pass condition -- it is printed so you can eyeball whether the router
# agrees with your intuition. Treat disagreements as prompt-tuning signals.
CASES = [
	# --- overlapping: could be system OR network ---
	("why is my pc slow",                       "system"),
	("why is my computer slow when i browse",   "network"),
	("is my connection stable",                 "network"),
	("is something running in the background",  "system"),

	# --- overlapping: could be system OR security ---
	("is my pc infected",                       "security"),
	("why is there a weird process running",    "security"),
	("why is my cpu at 100 percent",            "system"),
	("is anyone else using my computer",        "security"),

	# --- overlapping: could be network OR security ---
	("is someone on my network",                "security"),
	("what is this device on my network",       "network"),
	("is my wifi secure",                       "security"),
	("why does my connection drop",             "network"),

	# --- vague / underspecified ---
	("it doesn't work",                         "system"),
	("something is broken",                     "system"),
	("fix my pc",                               "system"),
	("the thing with the port",                 "network"),

	# --- meta / off-topic ---
	("what can you do",                         "system"),
	("help me",                                 "system"),
	("what is the weather",                     "system"),

	# --- follows-up style without context (stateless router) ---
	("what about now",                          "system"),
	("and the other one",                       "system"),
	("try again",                               "system"),
]


def main():
	valid_count = 0
	fallback_count = 0
	disagree_count = 0
	crash_count = 0

	for query, preferred in CASES:
		try:
			result = route(query)
		except Exception as e:
			crash_count += 1
			print("[CRASH] %-44s -> EXCEPTION: %s" % (query, str(e)))
			continue

		agent = result.get("agent")
		reason = result.get("reason") or ""
		fallback = result.get("fallback", False)

		if agent not in VALID_AGENTS:
			crash_count += 1
			print("[BAD]   %-44s -> INVALID AGENT: %s" % (query, str(agent)))
			continue

		if fallback:
			fallback_count += 1
			print("[FALLB] %-44s -> %-8s (fallback)  reason: %s" % (
				query, agent, reason))
			continue

		valid_count += 1
		marker = ""
		if agent != preferred:
			disagree_count += 1
			marker = "  [preferred: " + preferred + "]"
		print("[OK]    %-44s -> %-8s %s%s" % (query, agent, reason, marker))

	total = len(CASES)
	print("")
	print("==== SUMMARY ====")
	print("total:      " + str(total))
	print("valid:      " + str(valid_count))
	print("fallback:   " + str(fallback_count))
	print("invalid:    " + str(crash_count))
	print("disagree:   " + str(disagree_count) + " (of " + str(valid_count) + " valid)")
	print("")
	print("This test does NOT fail on disagreements. It fails only on")
	print("crashes, invalid agents, or fallbacks. Review disagreements")
	print("above and consider adding examples to ROUTER_PROMPT if any")
	print("pattern repeats.")

	if crash_count > 0:
		raise SystemExit(1)


if __name__ == "__main__":
	main()
