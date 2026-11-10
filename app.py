import json
import re
import time
import uuid
from datetime import datetime

from flask import Flask, request, jsonify, render_template, Response, stream_with_context
import ollama

from agents import AGENTS, _build_retry_prompt
from executor import execute_command
from router import route as router_route


app = Flask(__name__)

MODEL = "qwen_7b_fullGPU:latest"

client = ollama.Client(host="http://127.0.0.1:11434")

TEMPERATURE = 0.3
NUM_PREDICT = 400

MAX_TURNS = 5
MAX_ATTEMPTS = 5
MAX_PREVIEW = 800

LOG_PATH = "agent_" + datetime.now().strftime("%Y%m%d_%H%M%S") + ".jsonl"


# Single shared conversation. Each turn is a dict:
#   {"user": str, "cmd_json": str, "tool_output": str, "interpretation": str}
# All of these fields are strings so they can be replayed into Ollama's
# message list verbatim. Turns are appended after both model calls complete.
CONVERSATION = []

# Pending user-approved commands. Key is a UUID nonce, value is
# {"command": str, "agent": str, "allowlist_name": str, "expires_at": float}.
# Entries are single-use and expire after PENDING_TTL seconds.
PENDING = {}
PENDING_TTL = 60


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


def _cleanup_pending():
    """Drop expired PENDING entries. Called opportunistically."""
    now = time.time()
    expired = [k for k, v in PENDING.items() if v["expires_at"] < now]
    for k in expired:
        PENDING.pop(k, None)


def _sse(name, data):
    """Format a Server-Sent Event."""
    return "event: " + name + "\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def _agent_label(agent_name):
    return {
        "system": "System Agent",
        "network": "Network Agent",
        "security": "Security Agent",
    }.get(agent_name, agent_name)


@app.route("/")
def index():
	return render_template("index.html")


@app.route("/clear", methods=["POST"])
def clear():
	CONVERSATION.clear()
	return jsonify({"ok": True})


MAX_ATTEMPTS = 5


@app.route("/chat", methods=["POST"])
def chat():
    data = request.get_json(silent=True) or {}
    user_message = (data.get("message") or "").strip()
    manual_agent = (data.get("agent") or "").strip()

    if not user_message:
        return jsonify({"type": "error", "message": "Empty message"}), 400

    def generate():
        # ---- Route ----
        router_fallback = False
        if manual_agent:
            agent_name = manual_agent
            routing_mode = "manual"
        else:
            try:
                routing = router_route(user_message)
                agent_name = routing["agent"]
                router_fallback = routing["fallback"]
                routing_mode = "router"
            except Exception as e:
                yield _sse("error", {"message": "Router failed: " + str(e)})
                return

        if agent_name not in AGENTS:
            yield _sse("error", {"message": "Unknown agent: " + agent_name})
            return

        agent = AGENTS[agent_name]
        label = _agent_label(agent_name)

        yield _sse("route", {
            "agent": agent_name,
            "agent_label": label,
            "routing_mode": routing_mode,
            "router_fallback": router_fallback,
        })

        # ---- Attempt loop ----
        attempts = []
        last_result = None
        last_cmd_name = ""
        cap_hit = False

        for attempt_num in range(1, MAX_ATTEMPTS + 1):
            if attempt_num == 1:
                messages_for_command = build_messages(agent["command_prompt"])
                messages_for_command.append({"role": "user", "content": user_message})
                try:
                    command_raw = call_model(messages_for_command)
                except Exception as e:
                    yield _sse("error", {"message": "Command model call failed: " + str(e)})
                    return
            else:
                retry_prompt = _build_retry_prompt(label, user_message, attempts)
                messages_for_command = [
                    {"role": "system", "content": retry_prompt},
                    {"role": "user", "content": "Propose the next narrower command now."},
                ]
                try:
                    command_raw = call_model(messages_for_command)
                except Exception as e:
                    yield _sse("error", {"message": "Retry model call failed: " + str(e)})
                    return

            parsed, method = parse_json_lenient(command_raw)

            if parsed is None:
                yield _sse("error", {"message": "Parse error: " + method, "raw": command_raw})
                return

            cmd_string = parsed.get("cmd") if isinstance(parsed, dict) else None
            if not isinstance(cmd_string, str):
                yield _sse("error", {"message": "Invalid shape: no cmd string"})
                return

            # First attempt: may trigger confirmation path
            if attempt_num == 1:
                result = execute_command(parsed, agent["allowlist_name"])

                if result.get("needs_confirmation"):
                    _cleanup_pending()
                    nonce = uuid.uuid4().hex
                    PENDING[nonce] = {
                        "command": result["command"],
                        "agent": agent_name,
                        "allowlist_name": agent["allowlist_name"],
                        "user_message": user_message,
                        "expires_at": time.time() + PENDING_TTL,
                    }
                    yield _sse("needs_confirmation", {
                        "command": result["command"],
                        "nonce": nonce,
                        "ttl_seconds": PENDING_TTL,
                        "agent": agent_name,
                        "routing_mode": routing_mode,
                        "router_fallback": router_fallback,
                    })
                    log_entry({
                        "time": datetime.now().isoformat(),
                        "agent": agent_name,
                        "routing_mode": routing_mode,
                        "router_fallback": router_fallback,
                        "user": user_message,
                        "command_raw": command_raw,
                        "parse_method": method,
                        "executor": {
                            "needs_confirmation": True,
                            "command": result["command"],
                        },
                        "interpretation": None,
                        "confirmation": "pending",
                    })
                    return
            else:
                result = execute_command(parsed, agent["allowlist_name"])

            # Record this attempt
            attempt = {
                "attempt": attempt_num,
                "command": cmd_string,
                "ok": result.get("ok"),
                "rejected": result.get("rejected"),
                "truncated": result.get("truncated", False),
                "duration_s": result.get("duration_s", 0.0),
                "output_len": len(result.get("output") or ""),
                "output_preview": (result.get("output") or "")[:MAX_PREVIEW],
            }
            attempts.append(attempt)
            last_result = result
            last_cmd_name = cmd_string

            yield _sse("attempt", attempt)

            if not result.get("truncated"):
                break

            # Truncated: loop for a narrower command (unless cap reached)
            if attempt_num == MAX_ATTEMPTS:
                cap_hit = True

        # ---- Interpretation ----
        messages_for_interpret = build_messages(agent["interpreter_prompt"])
        messages_for_interpret.append({"role": "user", "content": user_message})

        tool_output = last_result.get("output") or ""

        if cap_hit:
            messages_for_interpret.append({
                "role": "user",
                "content": "TOOL OUTPUT (" + last_cmd_name + ") [TRUNCATED — " +
                        str(MAX_ATTEMPTS) + " attempts made, output still too large]:\n" +
                        tool_output,
            })
        elif last_result.get("rejected"):
            messages_for_interpret.append({
                "role": "user",
                "content": "[the requested command was rejected by the allowlist: "
                        + str(last_cmd_name) + "]",
            })
        elif last_cmd_name == "none" or not tool_output:
            messages_for_interpret.append({
                "role": "user",
                "content": "[no command was executed for this request]",
            })
        else:
            messages_for_interpret.append({
                "role": "user",
                "content": "TOOL OUTPUT (" + last_cmd_name + "):\n" + tool_output,
            })

        try:
            interpretation = call_model(messages_for_interpret)
        except Exception as e:
            interpretation = "[interpreter failed: " + str(e) + "]"

        # ---- Persist the turn ----
        CONVERSATION.append({
            "user": user_message,
            "cmd_json": json.dumps({"cmd": last_cmd_name}),
            "cmd_name": last_cmd_name,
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
            "attempts": attempts,
            "interpretation": interpretation,
            "cap_hit": cap_hit,
            "type": "loop_result",
        })

        yield _sse("interpretation", {
            "text": interpretation,
            "cap_hit": cap_hit,
            "final_command": last_cmd_name,
            "final_output": tool_output,
        })
        yield _sse("done", {})

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


@app.route("/confirm", methods=["POST"])
def confirm():
	data = request.get_json(silent=True) or {}
	nonce = (data.get("nonce") or "").strip()
	decision = (data.get("decision") or "").strip().lower()

	if not nonce or decision not in ("allow", "deny"):
		return jsonify({"type": "error", "message": "invalid nonce or decision"}), 400

	_cleanup_pending()
	entry = PENDING.pop(nonce, None)

	if entry is None:
		return jsonify({"type": "error", "message": "confirmation expired or invalid"}), 400

	agent_name = entry["agent"]
	allowlist_name = entry["allowlist_name"]
	user_message = entry["user_message"]
	command_string = entry["command"]

	if agent_name not in AGENTS:
		return jsonify({"type": "error", "message": "unknown agent: " + agent_name}), 400

	agent = AGENTS[agent_name]

	# ---- Build the interpretation context based on the decision ----
	messages_for_interpret = build_messages(agent["interpreter_prompt"])
	messages_for_interpret.append({"role": "user", "content": user_message})

	if decision == "deny":
		executor_result = {
			"ok": False,
			"rejected": True,
			"needs_confirmation": False,
			"command": command_string,
			"output": None,
			"error": "denied by user",
			"duration_s": 0.0,
		}
		tool_output = ""
		cmd_name = command_string
		messages_for_interpret.append({
			"role": "user",
			"content": "[the requested command was denied by the user and did not run: "
					+ command_string + "]",
		})
	else:
		# User approved. Run the command with bypass_allowlist=True.
		executor_result = execute_command(
			{"cmd": command_string},
			allowlist_name,
			bypass_allowlist=True,
		)
		tool_output = executor_result.get("output") or ""
		cmd_name = executor_result.get("command") or command_string

		if executor_result.get("error") and not executor_result.get("ok"):
			messages_for_interpret.append({
				"role": "user",
				"content": "TOOL OUTPUT (" + cmd_name + ") [user-approved, error]:\n"
						+ (executor_result.get("error") or "") + "\n"
						+ (tool_output or ""),
			})
		else:
			messages_for_interpret.append({
				"role": "user",
				"content": "TOOL OUTPUT (" + cmd_name + ") [user-approved]:\n" + tool_output,
			})

	try:
		interpretation = call_model(messages_for_interpret)
	except Exception as e:
		interpretation = "[interpreter failed: " + str(e) + "]"

	CONVERSATION.append({
		"user": user_message,
		"cmd_json": json.dumps({"cmd": command_string}),
		"cmd_name": cmd_name,
		"tool_output": tool_output,
		"interpretation": interpretation,
	})
	trim_history()

	log_entry({
		"time": datetime.now().isoformat(),
		"agent": agent_name,
		"routing_mode": "manual",
		"router_fallback": False,
		"user": user_message,
		"command_raw": json.dumps({"cmd": command_string}),
		"parse_method": "confirmation",
		"executor": {
			"ok": executor_result.get("ok", False),
			"rejected": executor_result.get("rejected", False),
			"needs_confirmation": False,
			"command": cmd_name,
			"error": executor_result.get("error"),
			"duration_s": executor_result.get("duration_s", 0.0),
			"output_len": len(tool_output),
		},
		"interpretation": interpretation,
		"confirmation": decision,
	})

	return jsonify({
		"type": "executor_result",
		"executor_result": {
			"ok": executor_result.get("ok", False),
			"rejected": executor_result.get("rejected", False),
			"needs_confirmation": False,
			"command": cmd_name,
			"output": executor_result.get("output"),
			"error": executor_result.get("error"),
			"duration_s": executor_result.get("duration_s", 0.0),
		},
		"interpretation": interpretation,
		"parse_method": "confirmation",
		"raw_command": json.dumps({"cmd": command_string}),
		"agent": agent_name,
		"routing_mode": "manual",
		"router_fallback": False,
		"confirmation": decision,
	})


if __name__ == "__main__":
	print("Logging to: " + LOG_PATH)
	app.run(host="127.0.0.1", port=5000, debug=True)