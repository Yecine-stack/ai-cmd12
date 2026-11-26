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
    "JOIN RULE (important):\n"
    "- If answering the question requires combining data from TWO different\n"
    "  sources that live with different agents (e.g. mapping a network PID to\n"
    "  a process name, or mapping a port to a running service), plan ONE\n"
    "  subtask per data source, phrased around what that agent can produce.\n"
    "- Do NOT plan two subtasks that both require the same agent's data.\n"
    "- The synthesizer will join the results. Your job is to make the join\n"
    "  POSSIBLE by producing one subtask per data source.\n"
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
    "User: which process is using my network connection the most\n"
    "Assistant: {\"subtasks\": [\"show active network connections with their process ids\", \"list running processes with their process ids and names\"]}\n"
    "\n"
    "User: are any unexpected programs listening on network ports\n"
    "Assistant: {\"subtasks\": [\"show listening ports with their process ids\", \"list running services and their status\"]}\n"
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
    "to answer the user's request. Their findings and raw command output\n"
    "excerpts are listed below.\n"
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
    "- Do NOT invent values that are not in the findings or raw output.\n"
    "- If some subtasks were skipped or failed, say so briefly and answer\n"
    "  from what is available.\n"
    "- If the findings do not answer the user, say so briefly.\n"
    "\n"
    "JOIN RULE (important):\n"
    "- If two findings share an identifier (e.g. the SAME PID, the SAME port,\n"
    "  the SAME process name), you MUST join them in the answer instead of\n"
    "  listing them separately. Use the raw output to resolve the identifier.\n"
    "- Example: if finding 1 says 'PID 6196 has 14 established connections'\n"
    "  and finding 2 says 'PID 6196 is sshd.exe', write 'sshd.exe (PID 6196)\n"
    "  has 14 established connections', NOT two separate bullets.\n"
    "- Use the raw output excerpts to do this lookup. The summaries alone\n"
    "  may not contain enough detail.\n"
    "- If you cannot resolve an identifier from the available data, say so\n"
    "  (e.g. 'PID 6196 owns 14 connections, but the process name was not\n"
    "  available'), instead of ignoring the identifier or inventing a name.\n"
    "\n"
    "ANSWER RULE (important):\n"
    "- Your job is to ANSWER THE USER'S ORIGINAL QUESTION, not to report\n"
    "  what each agent found. Use the findings as evidence toward the answer.\n"
    "- Lead with the answer if you have one. If the findings point to a\n"
    "  specific process, port, user, or value, name it in the first sentence.\n"
    "- If the data is incomplete, give the BEST answer you can from what is\n"
    "  visible, then state what specific piece is missing and why. Do not\n"
    "  give up wholesale unless there is zero relevant data.\n"
    "- Do NOT end with 'you can run X' or 'use Resource Monitor' or similar\n"
    "  tool suggestions. You are the agent that already ran the commands.\n"
    "  If data is missing, say what is missing — not what the user could do.\n"
    "\n"
    "HONESTY RULE:\n"
    "- Do NOT attribute the user's problem to a finding unless the evidence\n"
    "  is direct. If a key subtask failed, say what you could not determine.\n"
    "  Do NOT fill the gap with a guess.\n"
    "- Honesty and the ANSWER RULE work together: prefer a partial answer\n"
    "  with a clear note about what is missing over a refusal. 'I cannot\n"
    "  determine X because the process list was truncated' is better than\n"
    "  'I cannot answer.'\n"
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


PROMPTS_LOG_PATH = "llm_prompts.log"


def _log_prompt(tag, source, messages):
    """
    Append the full prompt (all messages) to llm_prompts.log for inspection.
    Format: a header, then each message as [i] ROLE: content, then a separator.
    Does NOT raise.
    """
    try:
        with open(PROMPTS_LOG_PATH, "a", encoding="utf-8") as f:
            f.write("=" * 80 + "\n")
            f.write("time: " + datetime.now().isoformat() + "\n")
            f.write("tag: " + str(tag) + "   source: " + str(source) + "\n")
            f.write("num_messages: " + str(len(messages)) + "\n")
            f.write("-" * 80 + "\n")
            for i, m in enumerate(messages):
                role = m.get("role", "?")
                content = m.get("content", "")
                f.write("[" + str(i) + "] " + role.upper() + ":\n")
                f.write(content if isinstance(content, str) else str(content))
                f.write("\n\n")
            f.write("=" * 80 + "\n\n")
    except Exception:
        pass


def _call_model(messages, num_predict=NUM_PREDICT, _tag="unknown"):
    import time as _time
    start = _time.time()
    _log_prompt(_tag, "coordinator", messages)
    try:
        response = client.chat(
            model=MODEL,
            messages=messages,
            options={
                "temperature": TEMPERATURE,
                "num_predict": num_predict,
            },
        )
        elapsed = round(_time.time() - start, 3)
        log_entry({
            "time": datetime.now().isoformat(),
            "type": "llm_call",
            "source": "coordinator",
            "tag": _tag,
            "duration_s": elapsed,
            "model": MODEL,
            "prompt_msgs": len(messages),
            "eval_count": response.get("eval_count"),
            "prompt_eval_count": response.get("prompt_eval_count"),
        })
        return response["message"]["content"]
    except Exception as e:
        elapsed = round(_time.time() - start, 3)
        log_entry({
            "time": datetime.now().isoformat(),
            "type": "llm_call",
            "source": "coordinator",
            "tag": _tag,
            "duration_s": elapsed,
            "model": MODEL,
            "error": str(e),
        })
        raise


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
		raw = _call_model(messages, num_predict=300, _tag="plan")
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
		raw = _call_model(messages, num_predict=120, _tag="check_done")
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
		raw = (f.get("output") or "").strip()
		if raw:
			excerpt = raw[:4000]
			if len(raw) > 4000:
				excerpt += "\n... [excerpt truncated; " + str(len(raw)) + " chars total]"
			lines.append("  raw output (excerpt):")
			lines.append("    " + excerpt.replace("\n", "\n    "))

	messages = [
		{"role": "system", "content": SYNTHESIZER_PROMPT},
		{"role": "user", "content": "\n".join(lines)},
	]

	try:
		return _call_model(messages, num_predict=600, _tag="synthesize")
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