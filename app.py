import json
import re
from datetime import datetime

from flask import Flask, request, jsonify, render_template
import ollama

from agents import AGENTS
from executor import execute_command
from router import route as router_route


app = Flask(__name__)

MODEL = "qwen_7b_fullGPU:latest"

client = ollama.Client(host="http://127.0.0.1:11434")

TEMPERATURE = 0.3
NUM_PREDICT = 400

MAX_TURNS = 5

LOG_PATH = "agent_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"


# Single shared conversation. Each turn is a dict:
#   {"user": str, "cmd_json": str, "tool_output": str, "interpretation": str}
# All of these fields are strings so they can be replayed into Ollama's
# message list verbatim. Turns are appended after both model calls complete.
CONVERSATION = []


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


def build_messages(command_prompt):
	"""
    Build the Ollama message list from the shared conversation.
    Every completed turn contributes:
       user: user_text
       assistant: cmd_json
       user: "TOOL OUTPUT (...):\n..."
       assistant: interpretation
    """
	messages = [{"role": "system", "content": command_prompt}]
	for turn in CONVERSATION:
		messages.append({"role": "user", "content": turn["user"]})
		messages.append({"role": "assistant", "content": turn["cmd_json"]})
		if turn["tool_output"]:
			messages.append({
                "role": "user",
                "content": "TOOL OUTPUT (" + turn["cmd_name"] + "):\n" + turn["tool_output"],
            })
		else:
			messages.append({
                "role": "user",
                "content": "[no command was executed for this request]",
            })
		if turn["interpretation"]:
			messages.append({"role": "assistant", "content": turn["interpretation"]})
	return messages


def call_model(messages):
	response = client.chat(
        model=MODEL,
        messages=messages,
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
		pass


def trim_history():
	while len(CONVERSATION) > MAX_TURNS:
		CONVERSATION.pop(0)


@app.route("/")
def index():
	return render_template("index.html")


@app.route("/clear", methods=["POST"])
def clear():
	CONVERSATION.clear()
	return jsonify({"ok": True})


@app.route("/chat", methods=["POST"])
def chat():
	data = request.get_json(silent=True) or {}
	user_message = (data.get("message") or "").strip()
	manual_agent = (data.get("agent") or "").strip()

	if not user_message:
		return jsonify({"type": "error", "message": "Empty message"}), 400

	# ---- Route: manual override or router ----
	router_fallback = False
	if manual_agent:
		agent_name = manual_agent
		routing_mode = "manual"
	else:
		routing = router_route(user_message)
		agent_name = routing["agent"]
		router_fallback = routing["fallback"]
		routing_mode = "router"

	if agent_name not in AGENTS:
		return jsonify({"type": "error", "message": "Unknown agent: " + agent_name}), 400

	agent = AGENTS[agent_name]

	# ---- Call 1: choose a command ----
	messages_for_command = build_messages(agent["command_prompt"])
	messages_for_command.append({"role": "user", "content": user_message})

	try:
		command_raw = call_model(messages_for_command)
	except Exception as e:
		log_entry({
            "time": datetime.now().isoformat(),
            "user": user_message,
            "error": "command_call_failed: " + str(e),
        })
		return jsonify({"type": "error", "message": "Command model call failed: " + str(e)}), 500

	parsed, method = parse_json_lenient(command_raw)

	# ---- Execute the command (allowlist enforced inside executor) ----
	if parsed is None:
		executor_result = {
            "ok": False,
            "rejected": False,
            "command": None,
            "output": None,
            "error": "parse_error: " + method,
            "duration_s": 0.0,
        }
		tool_output = ""
		cmd_name = ""
	else:
		executor_result = execute_command(parsed, agent["allowlist_name"])
		tool_output = executor_result["output"] or ""
		cmd_name = executor_result["command"] or ""

	# ---- Call 2: interpret ----
	# Build the same conversation, then append the current user turn
	# plus the tool output so the interpreter can reference both.
	messages_for_interpret = build_messages(agent["interpreter_prompt"])
	messages_for_interpret.append({"role": "user", "content": user_message})

	if executor_result["rejected"]:
		messages_for_interpret.append({
            "role": "user",
            "content": "[the requested command was rejected by the allowlist: "
                       + str(executor_result["command"]) + "]",
        })
	elif executor_result["command"] == "none" or parsed is None:
		messages_for_interpret.append({
            "role": "user",
            "content": "[no command was executed for this request]",
        })
	else:
		messages_for_interpret.append({
            "role": "user",
            "content": "TOOL OUTPUT (" + cmd_name + "):\n" + tool_output,
        })

	try:
		interpretation = call_model(messages_for_interpret)
	except Exception as e:
		interpretation = "[interpreter failed: " + str(e) + "]"

	# ---- Persist the completed turn ----
	CONVERSATION.append({
        "user": user_message,
        "cmd_json": command_raw,
        "cmd_name": cmd_name,
        "tool_output": tool_output,
        "interpretation": interpretation,
    })
	trim_history()

	log_entry({
        "time": datetime.now().isoformat(),
        "agent": agent_name,
        "routing_mode": routing_mode,
        "router_fallback": router_fallback,
        "user": user_message,
        "command_raw": command_raw,
        "parse_method": method,
        "executor": {
            "ok": executor_result["ok"],
            "rejected": executor_result["rejected"],
            "command": executor_result["command"],
            "error": executor_result["error"],
            "duration_s": executor_result["duration_s"],
            "output_len": len(tool_output),
        },
        "interpretation": interpretation,
    })

	return jsonify({
        "executor_result": {
            "ok": executor_result["ok"],
            "rejected": executor_result["rejected"],
            "command": executor_result["command"],
            "output": executor_result["output"],
            "error": executor_result["error"],
            "duration_s": executor_result["duration_s"],
        },
        "interpretation": interpretation,
        "parse_method": method,
        "raw_command": command_raw,
        "agent": agent_name,
        "routing_mode": routing_mode,
        "router_fallback": router_fallback,
    })


if __name__ == "__main__":
	print("Logging to: " + LOG_PATH)
	app.run(host="127.0.0.1", port=5000, debug=True)