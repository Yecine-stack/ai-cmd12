import json
import re
import sys
from datetime import datetime

import ollama


MODEL = "qwen_14B_Q4_gpu44_9K:latest"

TEMPERATURE = 0.2
NUM_PREDICT = 100

VALID_AGENTS = {"system", "network", "security"}

LOG_PATH = "router_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"

client = ollama.Client(host="http://127.0.0.1:11434")


ROUTER_PROMPT = (
	"You are the Router of a multi-agent OS diagnostic assistant.\n"
	"Given a user query, choose exactly ONE agent to handle it.\n"
	"\n"
	"Available agents:\n"
	"\n"
	"- system: CPU, RAM, disk, processes, drivers, GPU, machine name,\n"
	"  general system info.\n"
	"- network: connectivity, DNS, adapter config, routing, listening\n"
	"  ports, ping.\n"
	"- security: user accounts, privileges, services, shares, network\n"
	"  exposure, anomalies.\n"
	"\n"
	"Output exactly one JSON object and nothing else.\n"
	"Do NOT write prose. Do NOT use markdown fences. Do NOT add comments.\n"
	"\n"
	"Shape:\n"
	"{\"agent\": \"<system|network|security>\"}\n"
	"\n"
	"If the query is too ambiguous to route, default to \"system\".\n"
	"If the query is vague and lacks specific technical vocabulary\n"
	"(e.g. \"it doesn't work\", \"something is wrong\"), default to \"system\".\n"
	"Only route to \"network\" or \"security\" when the query names a\n"
	"network or security concept.\n"
	"If the query is clearly outside OS diagnostics (e.g. chitchat),\n"
	"default to \"system\".\n"
	"\n"
	"Examples:\n"
	"User: why is my pc slow\n"
	"Assistant: {\"agent\": \"system\"}\n"
	"\n"
	"User: what are my gpu stats\n"
	"Assistant: {\"agent\": \"system\"}\n"
	"\n"
	"User: how much ram do i have\n"
	"Assistant: {\"agent\": \"system\"}\n"
	"\n"
	"User: is my internet working\n"
	"Assistant: {\"agent\": \"network\"}\n"
	"\n"
	"User: what dns servers am i using\n"
	"Assistant: {\"agent\": \"network\"}\n"
	"\n"
	"User: what is listening on my machine\n"
	"Assistant: {\"agent\": \"network\"}\n"
	"\n"
	"User: who are the administrators on this pc\n"
	"Assistant: {\"agent\": \"security\"}\n"
	"\n"
	"User: what user accounts exist\n"
	"Assistant: {\"agent\": \"security\"}\n"
	"\n"
	"User: what services are running\n"
	"Assistant: {\"agent\": \"security\"}\n"
	"\n"
	"User: is my wifi secure\n"
	"Assistant: {\"agent\": \"security\"}\n"
	"\n"
	"User: it doesn't work\n"
	"Assistant: {\"agent\": \"system\"}\n"
	"\n"
	"User: hello how are you\n"
	"Assistant: {\"agent\": \"system\"}\n"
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


def route(query):
	"""
	Route a query to one of {system, network, security}.
	Always returns a dict:
		{
			"agent": "system" | "network" | "security",
			"reason": str,
			"raw": str,
			"parse_method": str,
			"fallback": bool,   # True if we had to default
		}
	"""
	messages = [
		{"role": "system", "content": ROUTER_PROMPT},
		{"role": "user", "content": query},
	]

	try:
		response = client.chat(
			model=MODEL,
			messages=messages,
			options={
				"temperature": TEMPERATURE,
				"num_predict": NUM_PREDICT,
			},
		)
		raw = response["message"]["content"]
	except Exception as e:
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"error": "model_call_failed: " + str(e),
			"agent": "system",
			"fallback": True,
		})
		return {
			"agent": "system",
			"raw": None,
			"parse_method": None,
			"fallback": True,
		}

	parsed, method = parse_json_lenient(raw)

	if parsed is None or not isinstance(parsed, dict):
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"raw": raw,
			"parse_method": method,
			"agent": "system",
			"fallback": True,
		})
		return {
			"agent": "system",
			"raw": raw,
			"parse_method": method,
			"fallback": True,
		}

	agent = parsed.get("agent")

	if not isinstance(agent, str) or agent.lower() not in VALID_AGENTS:
		log_entry({
			"time": datetime.now().isoformat(),
			"query": query,
			"raw": raw,
			"parse_method": method,
			"parsed": parsed,
			"agent": "system",
			"fallback": True,
		})
		return {
			"agent": "system",
			"raw": raw,
			"parse_method": method,
			"fallback": True,
		}

	chosen = agent.lower()

	log_entry({
		"time": datetime.now().isoformat(),
		"query": query,
		"raw": raw,
		"parse_method": method,
		"agent": chosen,
		"fallback": False,
	})

	return {
		"agent": chosen,
		"raw": raw,
		"parse_method": method,
		"fallback": False,
	}


def main():
	if len(sys.argv) < 2:
		print("usage: python router.py \"<query>\"")
		print("or:    python router.py            (reads from stdin)")
		sys.exit(1)

	if len(sys.argv) == 2:
		query = sys.argv[1].strip()
	else:
		query = " ".join(sys.argv[1:]).strip()

	if not query:
		print("error: empty query")
		sys.exit(1)

	result = route(query)
	print("query:  " + query)
	print("agent:  " + result["agent"])
	if result["fallback"]:
		print("NOTE:   fallback (router could not decide cleanly)")
	print("log:    " + LOG_PATH)


if __name__ == "__main__":
	main()