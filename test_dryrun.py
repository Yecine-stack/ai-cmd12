"""
Professional-query dry run.

For each of 30 real-world professional queries:
  1. Route it to an agent (same router as Flask).
  2. Ask the agent's command prompt to propose a command.
  3. Parse the JSON.
  4. Check the allowlist WITHOUT running non-allowlisted commands.
	 - If allowed: run it for real, then ask the interpreter to explain.
	 - If not allowed: do NOT run it. Treat as "denied by user",
	   ask the interpreter to explain and suggest alternatives.
	 - If parse failed: do NOT run. Ask the interpreter to explain.
	 - If cmd == "none": ask the interpreter to explain.

Prints every answer in full, exactly as the Flask UI would show it.

Run:
  python test_dryrun.py
"""

import json
import re
import time
from datetime import datetime

import ollama

from agents import AGENTS
from executor import ALLOWLISTS, execute_command
from router import route as router_route


MODEL = "qwen_7b_fullGPU:latest"
TEMPERATURE = 0.3
NUM_PREDICT = 400

MAX_PRINT_OUTPUT_CHARS = 1500

LOG_PATH = "dryrun_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"

client = ollama.Client(host="http://127.0.0.1:11434")


QUERIES = [
    # --- system (9) ---
    "what is my uptime",
    "how much ram do i have",
    "what's my cpu model",
    "what is my free disk space",
    "what processes are using the most memory",
    "why is my computer slow",
    "what windows version am i on",
    "when was the last boot",
    "are my drivers up to date",

    # --- network (9) ---
    "what's my ip address",
    "can i reach the internet",
    "what dns servers am i using",
    "what's using my network connection right now",
    "is port 3389 open",
    "what's my default gateway",
    "why is my internet slow",
    "what's my mac address",
    "is there a proxy configured",

    # --- security (7) ---
    "who has admin rights on this machine",
    "what user accounts exist",
    "when did i last log in",
    "what services are running",
    "what's listening on my network",
    "are there any shared folders",
    "what processes are running",

    # --- cross-cutting (5) ---
    "how do i free up disk space",
    "what's my total physical memory",
    "how many processes are running",
    "when was the last reboot",
    "check my system for problems",
]


def parse_json_lenient(raw):
	if not isinstance(raw, str):
		return None, "raw is not a string"
	text = raw.strip()
	try:
		return json.loads(text), "direct"
	except Exception:
		pass
	fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
	if fence:
		try:
			return json.loads(fence.group(1).strip()), "fence_stripped"
		except Exception:
			pass
	first = text.find("{")
	last = text.rfind("}")
	if first != -1 and last != -1 and last > first:
		try:
			return json.loads(text[first:last + 1]), "prose_stripped"
		except Exception as e:
			return None, "parse_error: " + str(e)
	return None, "no_json_object_found"


def build_messages(system_prompt, user_message):
	return [
		{"role": "system", "content": system_prompt},
		{"role": "user", "content": user_message},
	]


def call_model(messages):
	response = client.chat(
		model=MODEL,
		messages=messages,
		options={"temperature": TEMPERATURE, "num_predict": NUM_PREDICT},
	)
	return response["message"]["content"]


def log_entry(entry):
	try:
		with open(LOG_PATH, "a", encoding="utf-8") as f:
			f.write(json.dumps(entry, ensure_ascii=False) + "\n")
	except Exception:
		pass


def allowlist_decision(agent_name, cmd_string):
	"""
	Replicates the allowlist check in executor.execute_command WITHOUT
	running the command.

	Returns one of: "allowed", "not_in_allowlist", "none".
	"""
	if not isinstance(cmd_string, str):
		return "invalid"

	stripped = cmd_string.strip()
	if not stripped:
		return "invalid"

	if stripped.lower() == "none":
		return "none"

	parts = stripped.split()
	base = parts[0].lower()
	args_str = " ".join(parts[1:]).strip()

	allowlist = ALLOWLISTS.get(agent_name)
	if allowlist is None:
		return "unknown_agent"

	if base not in allowlist:
		return "not_in_allowlist"

	allowed = allowlist[base]
	if allowed is None:
		return "allowed"

	if args_str in allowed:
		return "allowed"

	return "not_in_allowlist"


def indent(text, prefix="  "):
	if not text:
		return prefix + "(empty)"
	lines = text.split("\n")
	return "\n".join(prefix + line for line in lines)


def print_query_block(i, total, query, record):
	print("")
	print("=" * 78)
	print("[%02d/%02d] %s" % (i, total, query))
	print("=" * 78)
	print("routed to:   " + str(record.get("agent") or "-"))

	cmd = record.get("command")
	print("proposed:    " + (cmd if cmd else "(none)"))

	decision = record.get("decision")
	if decision == "allowed":
		print("allowlist:   OK (ran)")
	elif decision == "not_in_allowlist":
		print("allowlist:   NOT in allowlist (would prompt -> treated as DENIED)")
	elif decision == "none":
		print("allowlist:   model returned none (no command)")
	elif decision == "parse_error":
		print("allowlist:   parse error")
	else:
		print("allowlist:   " + str(decision))

	ex = record.get("executor")
	if ex:
		print("executor:    ok=" + str(ex.get("ok")) +
			  "  rejected=" + str(ex.get("rejected")) +
			  "  duration=" + str(ex.get("duration_s")) + "s" +
			  "  output_len=" + str(ex.get("output_len")))

		out = ex.get("output_preview")
		if out:
			print("output:")
			print(indent(out, "  "))

	interp = record.get("interpretation")
	print("interpretation:")
	if interp:
		print(indent(interp, "  "))
	else:
		print("  (no interpretation)")


def run_one(query):
	record = {
		"time": datetime.now().isoformat(),
		"query": query,
		"agent": None,
		"route": None,
		"command_raw": None,
		"parse_method": None,
		"command": None,
		"decision": None,
		"executor": None,
		"interpretation": None,
		"status": None,
		"error": None,
	}

	# ---- Router ----
	try:
		routing = router_route(query)
		record["route"] = {
			"agent": routing["agent"],
			"fallback": routing["fallback"],
		}
		agent_name = routing["agent"]
	except Exception as e:
		record["status"] = "router_error"
		record["error"] = str(e)
		return record

	if agent_name not in AGENTS:
		record["status"] = "unknown_agent"
		record["error"] = agent_name
		return record

	record["agent"] = agent_name
	agent = AGENTS[agent_name]

	# ---- Command selector ----
	try:
		command_raw = call_model(build_messages(agent["command_prompt"], query))
		record["command_raw"] = command_raw
	except Exception as e:
		record["status"] = "command_call_error"
		record["error"] = str(e)
		return record

	parsed, method = parse_json_lenient(command_raw)
	record["parse_method"] = method

	if parsed is None:
		record["decision"] = "parse_error"
		record["status"] = "parse_error"
		record["error"] = method
		# Interpreter with "parse failed" marker
		try:
			msgs = build_messages(agent["interpreter_prompt"], query)
			msgs.append({
				"role": "user",
				"content": "[the command model returned an invalid response "
						   "that could not be parsed as JSON. No command was run.]",
			})
			record["interpretation"] = call_model(msgs)
		except Exception as e:
			record["interpretation"] = "[interpreter failed: " + str(e) + "]"
		return record

	cmd_string = parsed.get("cmd") if isinstance(parsed, dict) else None
	if not isinstance(cmd_string, str):
		record["decision"] = "parse_error"
		record["status"] = "invalid_shape"
		record["error"] = "no cmd string"
		return record

	record["command"] = cmd_string
	decision = allowlist_decision(agent_name, cmd_string)
	record["decision"] = decision

	# ---- Branch: allowed, none, or denied-by-default ----
	if decision == "none":
		record["status"] = "no_command"
		try:
			msgs = build_messages(agent["interpreter_prompt"], query)
			msgs.append({
				"role": "user",
				"content": "[no command was executed for this request]",
			})
			record["interpretation"] = call_model(msgs)
		except Exception as e:
			record["interpretation"] = "[interpreter failed: " + str(e) + "]"
		return record

	if decision == "allowed":
		try:
			result = execute_command(parsed, agent_name)
		except Exception as e:
			record["status"] = "executor_error"
			record["error"] = str(e)
			return record

		tool_output = result.get("output") or ""
		record["executor"] = {
			"ok": result.get("ok"),
			"rejected": result.get("rejected"),
			"duration_s": result.get("duration_s"),
			"output_len": len(tool_output),
			"output_preview": tool_output[:MAX_PRINT_OUTPUT_CHARS],
			"error": result.get("error"),
		}

		if result.get("ok"):
			record["status"] = "ok"
		else:
			record["status"] = "execution_error"

		try:
			msgs = build_messages(agent["interpreter_prompt"], query)
			if result.get("ok"):
				msgs.append({
					"role": "user",
					"content": "TOOL OUTPUT (" + cmd_string + "):\n" + tool_output,
				})
			else:
				msgs.append({
					"role": "user",
					"content": "TOOL OUTPUT (" + cmd_string + ") [error]:\n"
							   + (result.get("error") or "") + "\n" + tool_output,
				})
			record["interpretation"] = call_model(msgs)
		except Exception as e:
			record["interpretation"] = "[interpreter failed: " + str(e) + "]"
		return record

	# ---- not_in_allowlist -> treated as DENIED by user ----
	record["status"] = "would_be_denied"
	record["executor"] = {
		"ok": None,
		"rejected": True,
		"duration_s": 0.0,
		"output_len": 0,
		"output_preview": None,
		"error": "not in allowlist (treated as denied)",
	}

	try:
		msgs = build_messages(agent["interpreter_prompt"], query)
		msgs.append({
			"role": "user",
			"content": "[the requested command was denied by the user and did "
					   "not run: " + cmd_string + "]",
		})
		record["interpretation"] = call_model(msgs)
	except Exception as e:
		record["interpretation"] = "[interpreter failed: " + str(e) + "]"

	return record


def main():
	total = len(QUERIES)
	counts = {}
	start = time.time()

	for i, query in enumerate(QUERIES, start=1):
		t0 = time.time()
		record = run_one(query)
		record["elapsed_s"] = round(time.time() - t0, 2)

		status = record.get("status", "unknown")
		counts[status] = counts.get(status, 0) + 1

		print_query_block(i, total, query, record)
		log_entry(record)

	total_elapsed = round(time.time() - start, 1)

	print("")
	print("=" * 78)
	print("==== SUMMARY ====")
	print("=" * 78)
	print("queries:     " + str(total))
	print("elapsed:     " + str(total_elapsed) + "s")
	for k in sorted(counts):
		print("%-18s %d" % (k, counts[k]))
	print("log:         " + LOG_PATH)


if __name__ == "__main__":
	main()