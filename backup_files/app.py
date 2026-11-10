import json
import re
import time
from datetime import datetime

from flask import Flask, request, jsonify, render_template
import ollama

from agents import AGENTS
from executor import execute_command


app = Flask(__name__)

MODEL = "qwen_7b_fullGPU:latest"

client = ollama.Client(host="http://127.0.0.1:11434")

TEMPERATURE = 0.3
NUM_PREDICT = 200

LOG_PATH = "agent_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"


def parse_json_lenient(raw):
	"""Try to parse raw as JSON. Returns (parsed_or_None, method_or_error)."""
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


def call_model(user_message):
	response = client.chat(
		model=MODEL,
		messages=[
			{"role": "system", "content": AGENTS["system"]["system_prompt"]},
			{"role": "user", "content": user_message},
		],
		options={
			"temperature": TEMPERATURE,
			"num_predict": NUM_PREDICT,
		},
	)
	return response["message"]["content"]


def log_entry(entry):
	try:
		with open(LOG_PATH, "a", encoding="utf-8") as f:
			f.write(json.dumps(entry, ensure_ascii=False) + "\n")
	except Exception:
		# Logging must never break the request.
		pass


@app.route("/")
def index():
	return render_template("index.html")


@app.route("/chat", methods=["POST"])
def chat():
	data = request.get_json(silent=True) or {}
	user_message = (data.get("message") or "").strip()

	if not user_message:
		return jsonify({"type": "error", "message": "Empty message"}), 400

	# 1. Ask the model which command to run.
	try:
		raw = call_model(user_message)
	except Exception as e:
		log_entry({
			"time": datetime.now().isoformat(),
			"user": user_message,
			"error": "model_call_failed: " + str(e),
		})
		return jsonify({"type": "error", "message": "Model call failed: " + str(e)}), 500

	# 2. Parse the model's JSON.
	parsed, method = parse_json_lenient(raw)

	if parsed is None:
		log_entry({
			"time": datetime.now().isoformat(),
			"user": user_message,
			"raw": raw,
			"parse_method": method,
			"type": "parse_error",
		})
		return jsonify({
			"type": "parse_error",
			"raw": raw,
			"detail": method,
		})

	# 3. Execute the command (allowlist enforced inside execute_command).
	result = execute_command(parsed)

	log_entry({
		"time": datetime.now().isoformat(),
		"user": user_message,
		"raw": raw,
		"parse_method": method,
		"parsed": parsed,
		"executor": {
			"ok": result["ok"],
			"rejected": result["rejected"],
			"command": result["command"],
			"error": result["error"],
			"duration_s": result["duration_s"],
			"output_len": len(result["output"] or ""),
		},
		"type": "executor_result",
	})

	return jsonify({
		"type": "executor_result",
		"command": result["command"],
		"ok": result["ok"],
		"rejected": result["rejected"],
		"output": result["output"],
		"error": result["error"],
		"duration_s": result["duration_s"],
	})


if __name__ == "__main__":
	print("Logging to: " + LOG_PATH)
	app.run(host="127.0.0.1", port=5000, debug=True)
