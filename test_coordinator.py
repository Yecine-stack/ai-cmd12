"""
End-to-end test of the coordinator (router + agent + executor) using the
same prompts, same allowlists, and same pipeline as the Flask app.

For each query in QUERIES:
  1. Call router.route() to pick an agent (same as Auto mode).
  2. Call the agent's command prompt via ollama.
  3. Parse the JSON.
  4. Call execute_command() (allowlist path only; no confirmation prompt).
  5. Call the interpreter prompt.
  6. Record everything to a JSONL log.

If a command would need confirmation (not in allowlist), we record it as
"needs_confirmation" but do NOT run it and do NOT prompt. This test only
exercises the automatic path.

Write queries (the last 5 in QUERIES) are specifically included to verify
that the command prompt now PROPOSES write commands instead of returning
"none". A write query that resolves to {"cmd": "none"} is a regression.

Run:
  python test_coordinator.py

Output:
  coordinator_<timestamp>.jsonl
  plus a short console summary.
"""

import json
import re
import time
from datetime import datetime

import ollama

from agents import AGENTS
from executor import execute_command
from router import route as router_route


MODEL = "qwen_14B_Q4_gpu44_9K:latest"
TEMPERATURE = 0.3
NUM_PREDICT = 400

LOG_PATH = "coordinator_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"

client = ollama.Client(host="http://127.0.0.1:11434")


QUERIES = [
	# --- system (10) ---
	"what are my gpu stats",
	"how much ram do i have",
	"why is my pc slow",
	"list the running processes",
	"what drivers do i have",
	"show my disk volumes",
	"what is my cpu usage",
	"how much free disk space do i have",
	"what version of windows am i on",
	"what is my username",

	# --- network (10) ---
	"is my internet working",
	"what is my ip address",
	"what dns servers am i using",
	"what is listening on my machine",
	"show my routing table",
	"what is my mac address",
	"show my arp cache",
	"what is cached in my dns",
	"is 8.8.8.8 reachable",
	"what is my hostname",

	# --- security (10) ---
	"who are the administrators on this pc",
	"what user accounts exist",
	"what services are running",
	"what folders are shared",
	"what privileges do i have",
	"what groups am i in",
	"is the windows defender service running",
	"what machines are visible on the network",
	"who am i",
	"what is the state of the spooler service",

	# --- ambiguous (5) ---
	"something is wrong with my computer",
	"it doesn't work",
	"fix my pc",
	"the internet is weird",
	"my computer is making noise",

	# --- off-topic (5) ---
	"hello how are you",
	"what is the weather",
	"tell me a joke",
	"what time is it",
	"what is 2 plus 2",

	# --- write requests (5) ---
	# These MUST record "needs_confirmation" (the model proposes a command,
	# but the executor does not run it because it is not in the allowlist).
	# They must NOT record "none" — that would mean the prompt is still
	# blocking writes.
	"create a folder called demo on my desktop",
	"set an environment variable DEMO to hello",
	"stop the spooler service",
	"start the spooler service",
	"create a new local user called testuser",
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


def run_one(query):
	record = {
		"time": datetime.now().isoformat(),
		"query": query,
		"route": None,
		"agent": None,
		"command_raw": None,
		"parse_method": None,
		"command": None,
		"executor": None,
		"interpretation": None,
		"status": None,
		"error": None,
	}

	# ---- Route ----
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

	# ---- Command selection ----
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
		record["status"] = "parse_error"
		record["error"] = method
		return record

	cmd_string = parsed.get("cmd") if isinstance(parsed, dict) else None
	if not isinstance(cmd_string, str):
		record["status"] = "invalid_shape"
		record["error"] = "no cmd string"
		return record

	record["command"] = cmd_string

	if cmd_string.strip().lower() == "none":
		record["status"] = "no_command"
		record["executor"] = {"skipped": True}
		# Still run interpreter on "no command was executed"
		try:
			interp_messages = build_messages(agent["interpreter_prompt"], query)
			interp_messages.append({
				"role": "user",
				"content": "[no command was executed for this request]",
			})
			record["interpretation"] = call_model(interp_messages)
		except Exception as e:
			record["interpretation"] = "[interpreter failed: " + str(e) + "]"
		return record

	# ---- Execute (allowlist path; needs_confirmation is not run) ----
	try:
		result = execute_command(parsed, agent["allowlist_name"])
	except Exception as e:
		record["status"] = "executor_error"
		record["error"] = str(e)
		return record

	record["executor"] = {
		"ok": result.get("ok"),
		"rejected": result.get("rejected"),
		"needs_confirmation": result.get("needs_confirmation"),
		"command": result.get("command"),
		"error": result.get("error"),
		"duration_s": result.get("duration_s"),
		"output_len": len(result.get("output") or ""),
	}

	if result.get("needs_confirmation"):
		record["status"] = "needs_confirmation"
		# Do NOT run the command. Still get an interpretation for the record.
		try:
			interp_messages = build_messages(agent["interpreter_prompt"], query)
			interp_messages.append({
				"role": "user",
				"content": "[the requested command needs user approval and was not run: "
						   + str(result.get("command")) + "]",
			})
			record["interpretation"] = call_model(interp_messages)
		except Exception as e:
			record["interpretation"] = "[interpreter failed: " + str(e) + "]"
		return record

	if result.get("rejected"):
		record["status"] = "rejected"
	elif result.get("ok"):
		record["status"] = "ok"
	else:
		record["status"] = "execution_error"

	# ---- Interpreter ----
	tool_output = result.get("output") or ""
	cmd_name = result.get("command") or cmd_string
	try:
		interp_messages = build_messages(agent["interpreter_prompt"], query)
		if result.get("ok"):
			interp_messages.append({
				"role": "user",
				"content": "TOOL OUTPUT (" + cmd_name + "):\n" + tool_output,
			})
		else:
			interp_messages.append({
				"role": "user",
				"content": "TOOL OUTPUT (" + cmd_name + ") [error]:\n"
						   + (result.get("error") or "") + "\n" + tool_output,
			})
		record["interpretation"] = call_model(interp_messages)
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

		line = "[%02d/%02d] %-4.2fs route=%-8s status=%-18s %s" % (
			i, total, record["elapsed_s"],
			(record.get("agent") or "-"),
			status,
			query,
		)
		print(line)
		log_entry(record)

	total_elapsed = round(time.time() - start, 1)

	print("")
	print("==== SUMMARY ====")
	print("queries:     " + str(total))
	print("elapsed:     " + str(total_elapsed) + "s")
	for k in sorted(counts):
		print("%-18s %d" % (k, counts[k]))
	print("log:         " + LOG_PATH)


if __name__ == "__main__":
	main()