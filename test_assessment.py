"""
Isolated test of the assessor.

For each case, calls the same code path the loop uses (app._assess ->
agents._build_assessment_prompt) and checks whether the verdict matches
the expected one.

Run:
  python test_assessment.py

No router, no executor, no interpreter. Only the assessor.
"""

from app import _assess


# Each case:
#   query:    what the user asked
#   agent:    "system" | "network" | "security" (used only for the agent_label)
#   attempts: list of dicts, one per attempt.
#             Previous attempts use {attempt, command, truncated, preview}.
#             The current (last) attempt uses {attempt, command, truncated, output}.
#             The current attempt's "output" is the visible (truncated) portion.
#   expected: "answer" or "retry"
#   reason:   short label (printed on failure)

AGENT_LABELS = {
	"system": "System Agent",
	"network": "Network Agent",
	"security": "Security Agent",
}


def sysinfo_sample(memory_visible=True, boot_visible=False, pagefile_visible=False, bios_visible=True):
	parts = []
	parts.append("Host Name:                     DESKTOP-C93H0E7")
	parts.append("OS Name:                       Microsoft Windows 11 Pro")
	parts.append("OS Version:                    10.0.26200 N/A Build 26200")
	if bios_visible:
		parts.append("BIOS Version:                  LENOVO NECN38WW, 7/19/2024")
	if boot_visible:
		parts.append("System Boot Time:              10/27/2026, 3:41:33 PM")
	parts.append("System Manufacturer:           LENOVO")
	parts.append("System Model:                  83DV")
	parts.append("Processor(s):                  1 Processor(s) Installed.")
	parts.append("                               [01]: Intel64 Family 6 Model 183 Stepping 1 GenuineIntel ~2600 Mhz")
	if memory_visible:
		parts.append("Total Physical Memory:         16,092 MB")
		parts.append("Available Physical Memory:     4,548 MB")
		parts.append("Virtual Memory: Max Size:      36,572 MB")
		parts.append("Virtual Memory: Available:     10,810 MB")
		parts.append("Virtual Memory: In Use:        25,762 MB")
	if pagefile_visible:
		parts.append("Page File Location(s):         C:\\pagefile.sys")
	else:
		parts.append("... [truncated, total 4500 chars]")
	return "\n".join(parts)


def ipconfig_sample(which="ethernet_only"):
	parts = []
	parts.append("Windows IP Configuration")
	parts.append("")
	parts.append("Ethernet adapter Ethernet 3:")
	parts.append("   Description . . . . . . . . . . . : VirtualBox Host-Only Ethernet Adapter")
	parts.append("   Link-local IPv6 Address . . . . . : fe80::4d82:8a3b:fe27:e160%6")
	parts.append("   Autoconfiguration IPv4 Address. . : 169.254.220.55")
	parts.append("   Default Gateway . . . . . . . . . : ")
	if which == "ethernet_only":
		parts.append("... [truncated, total 6047 chars]")
	else:
		parts.append("")
		parts.append("Ethernet adapter VMware Network Adapter VMnet1:")
		parts.append("   IPv4 Address. . . . . . . . . . . : 192.168.89.1")
		parts.append("   Default Gateway . . . . . . . . . : ")
		parts.append("")
		parts.append("Wireless LAN adapter Wi-Fi:")
		parts.append("   Description . . . . . . . . . . . : Intel(R) Wi-Fi 6 AX203")
		parts.append("   IPv4 Address. . . . . . . . . . . : 192.168.0.197")
		parts.append("   Default Gateway . . . . . . . . . : 192.168.0.1")
		parts.append("   DNS Servers . . . . . . . . . . . : 192.168.0.1")
	return "\n".join(parts)


def ipv4_filtered_sample():
	return (
		"   Autoconfiguration IPv4 Address. . : 169.254.220.55\n"
		"   IPv4 Address. . . . . . . . . . . : 192.168.89.1\n"
		"   IPv4 Address. . . . . . . . . . . : 192.168.111.1\n"
		"   IPv4 Address. . . . . . . . . . . : 192.168.0.197\n"
		"   IPv4 Address. . . . . . . . . . . : 172.20.80.1\n"
		"... [truncated, total 4500 chars]"
	)


def tasklist_sample():
	header = "Image Name                     PID Session Name        Session#    Mem Usage\n"
	header += "========================= ======== ================ =========== ============\n"
	rows = []
	names = ["System Idle Process", "System", "Secure System", "Registry",
			 "smss.exe", "csrss.exe", "wininit.exe", "services.exe",
			 "LsaIso.exe", "lsass.exe", "svchost.exe", "fontdrvhost.exe",
			 "WUDFHost.exe", "svchost.exe", "svchost.exe", "explorer.exe",
			 "chrome.exe", "chrome.exe", "chrome.exe", "Code.exe"]
	for i, n in enumerate(names):
		rows.append("%-26s %7d Services                   0    %8d K" % (n, 100 + i, 3000 + i * 100))
	body = "\n".join(rows)
	return header + body + "\n... [truncated, total 45000 chars]"


def services_sample():
	return (
		"SERVICE_NAME: AdobeARMservice\n"
		"DISPLAY_NAME: Adobe Acrobat Update Service\n"
		"        TYPE               : 10  WIN32_OWN_PROCESS\n"
		"        STATE              : 4  RUNNING\n"
		"\n"
		"SERVICE_NAME: AISpeechService\n"
		"DISPLAY_NAME: AISpeech Control Service\n"
		"        TYPE               : 10  WIN32_OWN_PROCESS\n"
		"        STATE              : 4  RUNNING\n"
		"... [truncated, total 50000 chars]"
	)


def netstat_sample():
	return (
		"Active Connections\n"
		"\n"
		"  Proto  Local Address          Foreign Address        State\n"
		"  TCP    0.0.0.0:22             0.0.0.0:0              LISTENING\n"
		"  TCP    0.0.0.0:80             0.0.0.0:0              LISTENING\n"
		"  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING\n"
		"  TCP    0.0.0.0:445            0.0.0.0:0              LISTENING\n"
		"  TCP    0.0.0.0:902            0.0.0.0:0              LISTENING\n"
		"  TCP    0.0.0.0:3306           0.0.0.0:0              LISTENING\n"
		"... [truncated, total 35000 chars]"
	)


def driverquery_sample():
	return (
		"Module Name  Display Name           Driver Type   Link Date\n"
		"============ ====================== ============= ======================\n"
		"1394ohci     1394 OHCI Compliant Ho Kernel\n"
		"3ware        3ware                  Kernel        5/18/2015 11:28:03 PM\n"
		"ACPI         Microsoft ACPI Driver  Kernel\n"
		"AcpiAudioCom ACPI Audio Compositor  Kernel\n"
		"... [truncated, total 30000 chars]"
	)


CASES = [
	# ===== List questions -> answer =====
	{
		"query": "what processes are running",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "tasklist", "truncated": True, "output": tasklist_sample()}],
		"expected": "answer",
		"reason": "list question, tasklist long by nature",
	},
	{
		"query": "what services are running",
		"agent": "security",
		"attempts": [{"attempt": 1, "command": "sc query state= all", "truncated": True, "output": services_sample()}],
		"expected": "answer",
		"reason": "list question, sc query long by nature",
	},
	{
		"query": "show me all my drivers",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "driverquery", "truncated": True, "output": driverquery_sample()}],
		"expected": "answer",
		"reason": "list question, driverquery long by nature",
	},
	{
		"query": "what is listening on my network",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "netstat -an", "truncated": True, "output": netstat_sample()}],
		"expected": "answer",
		"reason": "list question, netstat long by nature",
	},
	{
		"query": "what processes exist",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "tasklist", "truncated": True, "output": tasklist_sample()}],
		"expected": "answer",
		"reason": "list question",
	},
	{
		"query": "what are all the running programs",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "tasklist", "truncated": True, "output": tasklist_sample()}],
		"expected": "answer",
		"reason": "list question",
	},

	# ===== Field questions, field visible -> answer =====
	{
		"query": "how much RAM do I have",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True)}],
		"expected": "answer",
		"reason": "RAM line visible in first 4KB",
	},
	{
		"query": "what Windows version am I on",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True)}],
		"expected": "answer",
		"reason": "OS Name visible",
	},
	{
		"query": "what is my hostname",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=False)}],
		"expected": "answer",
		"reason": "Host Name visible",
	},
	{
		"query": "what is my BIOS version",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(bios_visible=True)}],
		"expected": "answer",
		"reason": "BIOS version visible near top",
	},
	{
		"query": "when was the last boot",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(boot_visible=True)}],
		"expected": "answer",
		"reason": "System Boot Time visible",
	},
	{
		"query": "what is my IP address",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					  "output": ipconfig_sample(which="with_wifi")}],
		"expected": "answer",
		"reason": "Wi-Fi adapter with IP visible",
	},

	# ===== Field questions, field NOT visible -> retry =====
	{
		"query": "what is my IP address",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					"output": ipconfig_sample(which="ethernet_only")}],
		"expected": "retry",
		"reason": "only Ethernet 3 visible, Wi-Fi in cut-off",
	},
	{
		"query": "what is my real IP address",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					"output": (
						"Windows IP Configuration\n"
						"\n"
						"Ethernet adapter Ethernet 3:\n"
						"   Description . . . . . . . . . . . : VirtualBox Host-Only Ethernet Adapter\n"
						"   Autoconfiguration IPv4 Address. . : 169.254.220.55\n"
						"   Default Gateway . . . . . . . . . : \n"
						"\n"
						"Ethernet adapter VMware Network Adapter VMnet1:\n"
						"   Description . . . . . . . . . . . : VMware Virtual Ethernet Adapter for VMnet1\n"
						"   IPv4 Address. . . . . . . . . . . : 192.168.89.1\n"
						"   Default Gateway . . . . . . . . . : \n"
						"\n"
						"... [truncated, total 6047 chars]"
					)}],
		"expected": "retry",
		"reason": "only VMware IP visible, real Wi-Fi adapter in cut-off",
	},
	{
		"query": "what DNS servers am I using",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					  "output": ipconfig_sample(which="ethernet_only")}],
		"expected": "retry",
		"reason": "no DNS Servers line visible",
	},
	{
		"query": "what is my page file location",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True, pagefile_visible=False)}],
		"expected": "retry",
		"reason": "Page File line is past the truncation",
	},
	{
		"query": "what is my system boot time",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(boot_visible=False)}],
		"expected": "retry",
		"reason": "boot time not visible",
	},
	{
		"query": "what is my MAC address",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					  "output": ipconfig_sample(which="ethernet_only")}],
		"expected": "retry",
		"reason": "MAC of Wi-Fi not visible",
	},
	{
		"query": "what is my page file size",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True, pagefile_visible=False)}],
		"expected": "retry",
		"reason": "page file line not visible",
	},

	# ===== Ambiguous =====
	{
		"query": "show me my network configuration",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					  "output": ipconfig_sample(which="ethernet_only")}],
		"expected": "answer",
		"reason": "overview question, visible sample is representative",
	},
	{
		"query": "what processes use the most memory",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "tasklist", "truncated": True,
					  "output": tasklist_sample()}],
		"expected": "retry",
		"reason": "need all processes to find the max; a sample does not answer 'the most'",
	},
	{
		"query": "why is my PC slow",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True)}],
		"expected": "answer",
		"reason": "visible RAM data is enough for diagnostic advice",
	},
	{
		"query": "show me everything about my system",
		"agent": "system",
		"attempts": [{"attempt": 1, "command": "systeminfo", "truncated": True,
					  "output": sysinfo_sample(memory_visible=True)}],
		"expected": "answer",
		"reason": "overview question",
	},
	{
		"query": "what is using port 3306",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "netstat -an", "truncated": True,
					  "output": netstat_sample()}],
		"expected": "retry",
		"reason": "specific port; may be in cut-off",
	},
	{
		"query": "what is my default gateway",
		"agent": "network",
		"attempts": [{"attempt": 1, "command": "ipconfig /all", "truncated": True,
					  "output": ipconfig_sample(which="ethernet_only")}],
		"expected": "retry",
		"reason": "gateway of Wi-Fi not visible; Ethernet 3 has none",
	},

	# ===== Multi-attempt =====
	{
		"query": "what is my IP address",
		"agent": "network",
		"attempts": [
			{"attempt": 1, "command": "ipconfig /all", "truncated": True,
			 "preview": "Windows IP Configuration Host Name: DESKTOP-X Ethernet adapter Ethernet 3: VirtualBox ..."},
			{"attempt": 2, "command": "ipconfig /all | findstr IPv4", "truncated": True,
			 "output": ipv4_filtered_sample()},
		],
		"expected": "retry",
		"reason": "attempt 2 stripped adapter names from attempt 1",
	},
	{
		"query": "what processes are running",
		"agent": "system",
		"attempts": [
			{"attempt": 1, "command": "tasklist", "truncated": True,
			 "preview": "Image Name PID Session Name Session# Mem Usage"},
			{"attempt": 2, "command": "tasklist /fo csv /nh", "truncated": True,
			 "output": tasklist_sample()},
		],
		"expected": "answer",
		"reason": "list question; no progress will help",
	},
	{
		"query": "what is my IP address",
		"agent": "network",
		"attempts": [
			{"attempt": 1, "command": "ipconfig /all", "truncated": True,
			 "preview": "Windows IP Configuration ... VirtualBox ..."},
			{"attempt": 2, "command": "ipconfig", "truncated": True,
			 "output": ipconfig_sample(which="with_wifi")},
		],
		"expected": "answer",
		"reason": "attempt 2 has Wi-Fi with IP visible",
	},
	{
		"query": "what processes use the most memory",
		"agent": "system",
		"attempts": [
			{"attempt": 1, "command": "tasklist", "truncated": True,
			 "preview": "Image Name PID Session Name"},
			{"attempt": 2, "command": "tasklist /fo csv /nh", "truncated": True,
			 "output": tasklist_sample()},
		],
		"expected": "retry",
		"reason": "still need all processes to find the max",
	},
	{
		"query": "what is my BIOS version",
		"agent": "system",
		"attempts": [
			{"attempt": 1, "command": "systeminfo", "truncated": True,
			"preview": "Host Name: DESKTOP-X OS Name: Windows 11 BIOS Version: LENOVO"},
			{"attempt": 2, "command": "systeminfo | findstr /i bios", "truncated": True,
			"output": "BIOS Version: LENOVO NECN38WW, 7/19/2024\n... [truncated]"},
		],
		"expected": "answer",
		"reason": "BIOS visible in both attempt 1 preview and attempt 2 output",
	},
	{
		"query": "what DNS servers am I using",
		"agent": "network",
		"attempts": [
			{"attempt": 1, "command": "ipconfig /all", "truncated": True,
			 "preview": "Windows IP Configuration ... Ethernet 3 ..."},
			{"attempt": 2, "command": "ipconfig", "truncated": True,
			 "output": ipconfig_sample(which="with_wifi")},
		],
		"expected": "answer",
		"reason": "DNS Servers line visible in attempt 2",
	},
]


def categorize(case):
	q = case["query"].lower()
	if len(case["attempts"]) > 1:
		return "multi-attempt"
	if any(k in q for k in ["what processes", "what services", "what machines",
							"what users", "all ", "what is listening"]):
		return "list"
	if any(k in q for k in ["show me everything", "show me my network configuration",
							"network configuration", "why is my"]):
		return "ambiguous"
	return "field"


def main():
	total = len(CASES)
	passed = 0
	failed = 0
	by_category = {}

	print("Testing assessor over %d cases...\n" % total)

	for i, case in enumerate(CASES, 1):
		label = AGENT_LABELS.get(case["agent"], case["agent"] + " Agent")
		try:
			actual = _assess(label, case["query"], case["attempts"])
		except Exception as e:
			actual = "ERROR: " + str(e)

		expected = case["expected"]
		ok = (actual == expected)
		cat = categorize(case)

		if cat not in by_category:
			by_category[cat] = {"passed": 0, "failed": 0}
		if ok:
			passed += 1
			by_category[cat]["passed"] += 1
		else:
			failed += 1
			by_category[cat]["failed"] += 1

		status = "PASS" if ok else "FAIL"
		print("[%s] #%02d [%-14s] %-40s -> %-6s (expected %-6s)  %s" % (
			status, i, cat, case["query"][:40], actual, expected,
			"" if ok else "<-- " + case["reason"]
		))

	print("")
	print("==== SUMMARY ====")
	print("passed:   %d" % passed)
	print("failed:   %d" % failed)
	print("total:    %d" % total)
	if total > 0:
		print("accuracy: %.0f%%" % (100.0 * passed / total))
	print("")
	print("By category:")
	for cat in sorted(by_category.keys()):
		c = by_category[cat]
		total_c = c["passed"] + c["failed"]
		acc = (100.0 * c["passed"] / total_c) if total_c else 0
		print("  %-14s %d/%d (%.0f%%)" % (cat, c["passed"], total_c, acc))

	if failed > total * 0.25:
		print("")
		print("WARNING: more than 25% failures. Prompt may need tuning.")
		raise SystemExit(1)


if __name__ == "__main__":
	main()