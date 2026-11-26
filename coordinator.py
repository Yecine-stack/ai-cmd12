import json
import re
from datetime import datetime

import ollama

from router import route as router_route


MODEL = "qwen_14B_Q4_gpu44_9K:latest"

TEMPERATURE = 0.2
NUM_PREDICT = 400

MAX_SUBTASKS = 4

LOG_PATH = "coordinator_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"

client = ollama.Client(host="http://127.0.0.1:11434")


COORDINATOR_PROMPT = (
	"You are the Coordinator of a multi-agent OS diagnostic assistant.\n"
	"Your job is to break the user's request into a SMALL number of concrete\n"
	"diagnostic subtasks, each of which a single specialist agent can execute\n"
	"by running ONE Windows CMD command.\n"
	"\n"
	"Available agents:\n"
	"- system: CPU, RAM, disk, processes, drivers, GPU, machine name, general system info.\n"
	"- network: connectivity, DNS, adapter config, routing, listening ports, ping.\n"
	"- security: user accounts, privileges, services, shares, network exposure, anomalies.\n"
	"\n"
	"Rules:\n"
	"- Output at most " + str(MAX_SUBTASKS) + " subtasks.\n"
	"- Each subtask must be a single, self-contained diagnostic question that\n"
	"  ONE command can help answer.\n"
	"- Order subtasks so earlier results inform later ones when useful.\n"
	"- If the user's request is simple, output ONE subtask.\n"
	"- If the request is impossible or off-topic, output ONE subtask that\n"
	"  asks the System Agent to say so.\n"
	"\n"
	"Output exactly one JSON object and nothing else.\n"
	"Do NOT write prose. Do NOT use markdown fences. Do NOT add comments.\n"
	"\n"
	"Shape:\n"
	"{\"subtasks\": [\"<subtask 1>\", \"<subtask 2>\"]}\n"
	"\n"
	"Examples:\n"
	"User: why is my pc slow\n"
	"Assistant: {\"subtasks\": [\"check cpu and ram usage and identify the heaviest processes\", \"check free disk space on the system drive\"]}\n"
	"\n"
	"User: is my network secure\n"
	"Assistant: {\"subtasks\": [\"show listening ports and active connections\", \"list local user accounts and administrators\", \"show configured network shares\", \"check network adapter and dns configuration\"]}\n"
	"\n"
	"User: what is my ip address\n"
	"Assistant: {\"subtasks\": [\"show ip configuration for the primary network adapter\"]}\n"
	"\n"
	"User: hello\n"
	"Assistant: {\"subtasks\": [\"respond to the user greeting\"]}\n"
)


CHECK_PROMPT = (
	"You are the Coordinator of a multi-agent OS diagnostic assistant.\n"
	"You planned several diagnostic subtasks for the user's request and\n"
	"some of them have now run. You must decide whether the results so far\n"
	"are enough to answer the user, or whether the remaining planned\n"
	"subtasks still need to run.\n"
	"\n"
	"Output exactly one JSON object and nothing else.\n"
	"Do NOT write prose. Do NOT use markdown fences. Do NOT add comments.\n"
	"\n"
	"Shape:\n"
	"{\"done\": true, \"reason\": \"<why the findings already answer the user>\"}\n"
	"{\"done\": false, \"reason\": \"<what is still missing>\"}\n"
	"\n"
	"Rules:\n"
	"- Mark done=true if the findings already answer the user's question,\n"
	"  even if some planned subtasks have not run yet.\n"
	"- Mark done=false if at least one remaining subtask is still likely to\n"
	"  add information the user asked for.\n"
	"- If you cannot decide, mark done=false.\n"
)


SYNTHESIZER_PROMPT = (
	"You are the Coordinator of a multi-agent OS diagnostic assistant.\n"
	"Several specialist agents ran diagnostic commands on the user's machine\n"
	"to answer the user's request. Their findings are listed below.\n"
	"\n"
	"Your job right now is to write the FINAL ANSWER to the user, in natural\n"
	"language, by combining the findings into one coherent response.\n"
	"\n"
	"Rules:\n"
	"- Do NOT output JSON. Do NOT mention that you are an AI or an agent.\n"
	"- Do NOT ask the user to run commands.\n"
	"- Be concise (3 to 8 sentences unless the findings clearly need more).\n"
	"- Cite which agent produced each important claim when helpful\n"
	"  (e.g. 'The Network Agent found ...', 'The Security Agent reported ...').\n"
	"- Point out anything notable: problems, anomalies, high counts, missing data.\n"
	"- Do NOT invent values that are not in the findings.\n"
	"- If some subtasks were skipped or failed, say so briefly and answer\n"
	"  from what is available.\n"
	"- If the findings do not answer the user, say so briefly.\n"
)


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


def log_entry(entry):
	try:
		with open(LOG_PATH, "a", encoding="utf-8") as f:
			f.write(json.dumps(entry, ensure_ascii=False) + "\n")
	except Exception:
		pass


def _call_model(messages, num_predict=NUM_PREDICT):
	response = client.chat(
		model=MODEL,
		messages=messages,
		options={
			"temperature": TEMPERATURE,
			"num_predict": num_predict,
		},
	)
	return response["message"]["content"]


def plan(query):
	"""
	Decompose a user query into a small ordered list of subtasks.
	Always returns a dict: {"subtasks": [str, ...], "raw": str, "fallback": bool}
	Never raises. On any failure, falls back to a single subtask equal to the query.
	"""
	messages = [
		{"role": "system", "content": COORDINATOR_PROMPT},
		{"role": "user", "content": query},
	]

	try:
		raw = _call_model(messages, num_predict=300)
	except Exception as e:
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"error": "plan_model_call_failed: " + str(e),
			"fallback": True,
			"type": "plan",
		})
		return {"subtasks": [query], "raw": None, "fallback": True}

	parsed, method = parse_json_lenient(raw)

	if not isinstance(parsed, dict):
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"raw": raw,
			"parse_method": method,
			"fallback": True,
			"type": "plan",
		})
		return {"subtasks": [query], "raw": raw, "fallback": True}

	subtasks = parsed.get("subtasks")

	if not isinstance(subtasks, list):
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"raw": raw,
			"parse_method": method,
			"fallback": True,
			"type": "plan",
		})
		return {"subtasks": [query], "raw": raw, "fallback": True}

	cleaned = []
	for s in subtasks:
		if isinstance(s, str) and s.strip():
			cleaned.append(s.strip())
		if len(cleaned) >= MAX_SUBTASKS:
			break

	if not cleaned:
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"raw": raw,
			"parse_method": method,
			"fallback": True,
			"type": "plan",
		})
		return {"subtasks": [query], "raw": raw, "fallback": True}

	log_entry({
		"time": datetime.now().isoformat(),
		"query": query,
		"raw": raw,
		"parse_method": method,
		"subtasks": cleaned,
		"fallback": False,
		"type": "plan",
	})

	return {"subtasks": cleaned, "raw": raw, "fallback": False}


def check_done(query, findings, remaining):
	"""
	Decide whether the findings so far answer the user, or whether the
	remaining planned subtasks still need to run.

	Always returns a bool. Never raises. Defaults to False (keep going)
	on any failure, which is the safe choice.
	"""
	if not remaining:
		return True

	lines = ["User's request:", "  \"" + query + "\"", ""]
	if findings:
		lines.append("Findings so far:")
		for f in findings:
			lines.append("- [" + (f.get("agent") or "?") + "] " + (f.get("finding") or ""))
	else:
		lines.append("Findings so far: (none yet)")
	lines.append("")
	lines.append("Planned subtasks still to run:")
	for r in remaining:
		lines.append("- " + r)

	messages = [
		{"role": "system", "content": CHECK_PROMPT},
		{"role": "user", "content": "\n".join(lines)},
	]

	try:
		raw = _call_model(messages, num_predict=120)
	except Exception:
		return False

	parsed, _ = parse_json_lenient(raw)
	if not isinstance(parsed, dict):
		return False

	done = parsed.get("done")
	if not isinstance(done, bool):
		return False

	log_entry({
		"time": datetime.now().isoformat(),
		"query": query,
		"done": done,
		"reason": parsed.get("reason"),
		"type": "check",
	})

	return done


def synthesize(query, findings):
	"""
	Combine per-agent findings into a single natural-language answer.
	Never raises; returns an error string on failure.
	"""
	if not findings:
		return "No diagnostic findings were produced for this request."

	lines = ["User's request:", "  \"" + query + "\"", "", "Findings from specialist agents:"]
	for f in findings:
		lines.append("")
		lines.append("[" + (f.get("agent") or "?") + "]")
		lines.append("  subtask: " + (f.get("subtask") or ""))
		lines.append("  command: " + (f.get("command") or ""))
		lines.append("  finding: " + (f.get("finding") or ""))

	messages = [
		{"role": "system", "content": SYNTHESIZER_PROMPT},
		{"role": "user", "content": "\n".join(lines)},
	]

	try:
		return _call_model(messages, num_predict=600)
	except Exception as e:
		return "[synthesizer failed: " + str(e) + "]"


def route_subtask(subtask):
	"""
	Route one subtask to an agent. Thin wrapper over router.route so the
	coordinator has a single call site. Never raises.
	"""
	try:
		result = router_route(subtask)
		return result["agent"], result.get("fallback", False)
	except Exception:
		return "system", True
