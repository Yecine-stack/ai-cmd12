"""
Tests for rag.py.

Covers:
  - Dataset loading for all three agents.
  - Per-agent retrieval: the expected document is in the top-k.
  - Cross-agent retrieval: a query routes to the right agent's doc.
  - format_for_prompt output shape.
  - Edge cases: empty query, unknown agent, no-match query.

Run:
  python test_rag.py

Exits 0 on success, 1 on any failure.
"""

import rag


PASSED = 0
FAILED = 0


def check(name, condition, detail=""):
	global PASSED, FAILED
	if condition:
		PASSED += 1
		print("[PASS] " + name)
	else:
		FAILED += 1
		print("[FAIL] " + name + ("  " + detail if detail else ""))


def ids(docs):
	return [d.get("id") for d in docs]


# ---------------------------------------------------------------- load
data = rag.load_all()
check("load_all returns three agents", set(data.keys()) == {"system", "network", "security"})
check("system dataset non-empty", len(data["system"]) > 0)
check("network dataset non-empty", len(data["network"]) > 0)
check("security dataset non-empty", len(data["security"]) > 0)


# ---------------------------------------------------------------- per-agent: expected id in top-3
per_agent_cases = [
	# (agent, query, expected_id)
	("system",   "create a shortcut called demo on my desktop that opens notepad", "shortcut-notepad"),
	("system",   "set an environment variable DEMO to hello",                     "setx-demo"),
	("system",   "write report.txt on my desktop with the text done",             "write-report-file"),
	("system",   "how much free space is on my C drive",                         "diskfree-c"),
	("system",   "show my usb drivers",                                          "driver-usb-filter"),
	("system",   "is notepad running",                                           "process-running"),
	("system",   "what is my uptime",                                            "uptime"),
	("system",   "stop the spooler service",                                     "sc-stop-spooler"),
	("network",  "what DNS servers am I using",                                  "dns-servers"),
	("network",  "what wifi am I connected to",                                  "wifi-status"),
	("network",  "is my firewall on",                                            "firewall-profiles"),
	("network",  "what is using port 3306",                                      "port-owner-3306"),
	("network",  "is remote desktop listening",                                  "port-owner-3389"),
	("network",  "trace the route to google dns",                                "tracert-google-dns"),
	("network",  "is my internet working",                                       "ping-internet"),
	("network",  "what is my ip address",                                        "ip-address"),
	("network",  "resolve google.com",                                           "nslookup-google"),
	("network",  "flush my dns cache",                                           "flush-dns"),
	("security", "what privileges do I have",                                    "whoami-priv"),
	("security", "what groups am I in",                                          "whoami-groups"),
	("security", "what is my password policy",                                   "net-accounts"),
	("security", "show the config of the spooler service",                       "sc-qc-spooler"),
	("security", "who is logged on",                                             "query-user"),
	("security", "who are the administrators",                                   "list-admins"),
	("security", "what user accounts exist",                                     "net-user-list"),
	("security", "what folders are shared",                                      "net-share"),
	("security", "create a new local user called testuser",                      "net-user-add"),
	("security", "disable the account DEMO",                                     "net-user-disable"),
]

for agent, query, expected in per_agent_cases:
	docs = rag.retrieve_for_agent(agent, query, k=3)
	got = ids(docs)
	check(
		"[" + agent + "] '" + query[:40] + "' -> " + expected,
		expected in got,
		"got " + str(got),
	)


# ---------------------------------------------------------------- cross-agent: the pool returns the right agent's doc
cross_cases = [
	("what dns servers am i using",       "network",  "dns-servers"),
	("what privileges do i have",         "security", "whoami-priv"),
	("create a shortcut on my desktop",   "system",   "shortcut-notepad"),
	("is my firewall enabled",            "network",  "firewall-profiles"),
	("who are the administrators",        "security", "list-admins"),
]
for query, expected_agent, expected_id in cross_cases:
	docs = rag.retrieve(query, k=3)
	got_pairs = [(d.get("_agent"), d.get("id")) for d in docs]
	ok = (expected_agent, expected_id) in got_pairs
	check(
		"cross '" + query[:40] + "' -> [" + expected_agent + "] " + expected_id,
		ok,
		"got " + str(got_pairs),
	)


# ---------------------------------------------------------------- format_for_prompt
docs = rag.retrieve_for_agent("network", "what dns servers am i using", k=1)
text = rag.format_for_prompt(docs)
check("format_for_prompt non-empty", bool(text))
check("format_for_prompt has header", text.startswith("Reference material"))
check("format_for_prompt contains command", "netsh interface ip show dnsservers" in text)
check("format_for_prompt contains risk", "risk: read" in text)

empty = rag.format_for_prompt([])
check("format_for_prompt empty on no docs", empty == "")


# ---------------------------------------------------------------- edge cases
check("empty query -> no docs", rag.retrieve_for_agent("network", "") == [])
check("unknown agent -> no docs", rag.retrieve_for_agent("not_an_agent", "what dns") == [])
check("nonsense query -> no docs", rag.retrieve_for_agent("network", "zzzz qqqq xxxx") == [])

# Cross-agent on nonsense should also return nothing.
check("cross nonsense -> no docs", rag.retrieve("zzzz qqqq xxxx") == [])

# min_score should filter matches whose BM25 score is below the threshold.
# Note: "the" is NOT a good test — BM25 has no stopword list, and a term
# that appears in only one document gets a HIGH idf (rare = informative),
# so "the" can score above 0.5. Use a query with a real but low-scoring
# overlap instead.
weak = rag.retrieve_for_agent("network", "show", k=3, min_score=5.0)
check("min_score filters weak matches", weak == [])


# ---------------------------------------------------------------- summary
print("")
print("==== SUMMARY ====")
print("passed: " + str(PASSED))
print("failed: " + str(FAILED))
print("total:  " + str(PASSED + FAILED))

if FAILED > 0:
	raise SystemExit(1)