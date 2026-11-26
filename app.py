import ctypes
import json
import os
import re
import sys
import time
import uuid
from datetime import datetime

from flask import Flask, request, jsonify, render_template, Response, stream_with_context
import ollama

from agents import AGENTS, _build_retry_prompt, _build_assessment_prompt, _build_failure_assessment_prompt
from executor import execute_command
from router import route as router_route
from rag import retrieve_for_agent, format_for_prompt
import coordinator


def _is_admin():
	try:
		return ctypes.windll.shell32.IsUserAnAdmin()
	except Exception:
		return False


def _relaunch_as_admin():
	"""
    Re-launch this script with administrator rights via ShellExecuteW "runas".
    Returns True if the elevated process was launched (caller should exit),
    False if elevation failed (e.g. user denied UAC).
    """
	script = os.path.abspath(sys.argv[0])
	params = " ".join('"' + arg + '"' for arg in sys.argv[1:])
	try:
		ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, '"' + script + '" ' + params, None, 1
        )
	except Exception as e:
		print("ShellExecuteW exception:", e)
		return False
	print("ShellExecuteW returned:", ret, "(>32 means success)")
	return ret > 32


if not _is_admin():
	if _relaunch_as_admin():
		sys.exit(0)
	else:
		print("Elevation failed. UAC was denied or ShellExecuteW returned an error.")
		sys.exit(1)


print("=" * 50)
print("Running as admin:", _is_admin())
print("sys.argv[0]:", sys.argv[0])
print("sys.executable:", sys.executable)
print("=" * 50)

app = Flask(__name__)

MODEL = "qwen_14B_Q4_gpu44_9K:latest"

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

# Blackboard: what each agent found on the current query.
# One entry per completed agent turn. Reset on /clear and on a new query.
# This is the seam for multi-agent collaboration: the interpreter reads it,
# and a future router step can consult it before dispatching another agent.
# Phase 1: single-agent dispatch means this holds at most one entry per
# query, but the shape is ready for more.
BLACKBOARD = []

# Plans: sequential multi-subtask plans driven by coordinator.py.
# Key is a UUID plan_id; value is:
#   {
#     "query": str,
#     "subtasks": [str, ...],
#     "findings": [ {agent, subtask, command, output, finding}, ... ],
#     "index": int,            # next subtask to run
#     "status": "running" | "awaiting_confirmation" | "done",
#     "current": dict | None,  # in-flight subtask state (agent, attempts, ...)
#     "created_at": float,
#   }
# Entries expire after PLAN_TTL seconds of inactivity.
PLANS = {}
PLAN_TTL = 600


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


def call_model(messages, _tag="unknown"):
    start = time.time()
    _log_prompt(_tag, "app", messages)
    try:
        response = client.chat(
            model=MODEL,
            messages=messages,
            options={
                "temperature": TEMPERATURE,
                "num_predict": NUM_PREDICT,
            },
        )
        elapsed = round(time.time() - start, 3)
        # Ollama returns timing stats in the response when available.
        eval_count = response.get("eval_count")
        prompt_eval_count = response.get("prompt_eval_count")
        log_entry({
            "time": datetime.now().isoformat(),
            "type": "llm_call",
            "source": "app",
            "tag": _tag,
            "duration_s": elapsed,
            "model": MODEL,
            "prompt_msgs": len(messages),
            "eval_count": eval_count,
            "prompt_eval_count": prompt_eval_count,
        })
        return response["message"]["content"]
    except Exception as e:
        elapsed = round(time.time() - start, 3)
        log_entry({
            "time": datetime.now().isoformat(),
            "type": "llm_call",
            "source": "app",
            "tag": _tag,
            "duration_s": elapsed,
            "model": MODEL,
            "error": str(e),
        })
        raise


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


def _cleanup_plans():
    """
    Drop PLANS entries that are past their TTL.

    Done plans are NOT deleted immediately: a done plan may still be read
    by a late /plan/continue/stream or a client polling for the final
    answer. Deleting on 'done' races with those clients. Instead, every
    plan (done or not) is retained until PLAN_TTL seconds after creation.
    """
    now = time.time()
    expired = []
    for k, v in PLANS.items():
        if now - v.get("created_at", 0) > PLAN_TTL:
            expired.append(k)
    for k in expired:
        PLANS.pop(k, None)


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


@app.route("/blackboard", methods=["GET"])
def blackboard_debug():
	"""Read-only debug view of the current blackboard."""
	rows = []
	for i, f in enumerate(BLACKBOARD):
		rows.append(
            "<div class='entry'>"
            "<div class='entry-head'>"
            "<span class='badge'>#" + str(i + 1) + "</span>"
            "<span class='agent'>" + (f.get("agent") or "?") + "</span>"
            "</div>"
            "<div class='label'>command</div>"
            "<pre class='cmd'>" + (f.get("command") or "") + "</pre>"
            "<div class='label'>output</div>"
            "<pre class='out'>" + (f.get("output") or "(empty)") + "</pre>"
            "<div class='label'>finding</div>"
            "<div class='finding'>" + (f.get("finding") or "(empty)") + "</div>"
            "</div>"
        )
	body = "\n".join(rows) if rows else "<p class='empty'>Blackboard is empty. Run a query first.</p>"
	html = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<title>Blackboard</title>"
        "<style>"
        "body{font-family:system-ui,sans-serif;background:#f5f5f5;color:#222;margin:0;padding:24px;}"
        "h1{font-size:1.2rem;margin:0 0 4px 0;}"
        ".sub{color:#666;font-size:.85rem;margin-bottom:18px;}"
        ".count{display:inline-block;background:#2563eb;color:#fff;padding:2px 8px;border-radius:10px;font-size:.8rem;margin-left:8px;}"
        ".entry{background:#fff;border:1px solid #ddd;border-radius:8px;padding:14px 16px;margin-bottom:14px;}"
        ".entry-head{display:flex;align-items:center;gap:10px;margin-bottom:10px;}"
        ".badge{background:#e5e7eb;color:#374151;font-size:.75rem;padding:2px 7px;border-radius:6px;}"
        ".agent{font-weight:600;color:#1f2937;}"
        ".label{font-size:.72rem;text-transform:uppercase;letter-spacing:.05em;color:#6b7280;margin:8px 0 4px 0;}"
        "pre{background:#f9fafb;border:1px solid #eee;border-radius:6px;padding:8px 10px;font-size:.82rem;white-space:pre-wrap;word-break:break-all;margin:0;max-height:180px;overflow:auto;}"
        ".cmd{background:#fefce8;border-color:#fde68a;}"
        ".finding{background:#f0fdf4;border:1px solid #bbf7d0;border-radius:6px;padding:8px 10px;font-size:.9rem;line-height:1.5;}"
        ".empty{color:#888;}"
        "</style></head><body>"
        "<h1>Blackboard <span class='count'>" + str(len(BLACKBOARD)) + " entries</span></h1>"
        "<div class='sub'>Read-only view. Refreshes on reload. Cleared on /clear and on a new query.</div>"
        + body +
        "</body></html>"
    )
	return html


@app.route("/clear", methods=["POST"])
def clear():
	CONVERSATION.clear()
	BLACKBOARD.clear()
	return jsonify({"ok": True})


MAX_ATTEMPTS = 5


def _routing(data):
	user_message = (data.get("message") or "").strip()
	manual_agent = (data.get("agent") or "").strip()

	if manual_agent:
		return user_message, manual_agent, "manual", False

	routing = router_route(user_message)
	return user_message, routing["agent"], "router", routing["fallback"]


def _format_blackboard_for_prompt():
    """Render the blackboard as a compact block for the interpreter prompt."""
    if not BLACKBOARD:
        return ""
    lines = ["Findings from previous agents on this query:"]
    for f in BLACKBOARD:
        lines.append("- [" + (f.get("agent") or "?") + "] " + (f.get("finding") or ""))
    return "\n".join(lines)


def _plan_response(plan_id, plan, extra=None):
    """
    Build the JSON body the frontend (or curl) sees for a plan step.
    Includes enough state that the caller can drive the plan forward
    without re-deriving anything.
    """
    body = {
        "type": "plan",
        "plan_id": plan_id,
        "query": plan["query"],
        "subtasks": plan["subtasks"],
        "findings": plan["findings"],
        "index": plan["index"],
        "status": plan["status"],
    }
    if plan.get("final_answer"):
        body["final_answer"] = plan["final_answer"]
    if plan.get("denied_subtasks"):
        body["denied_subtasks"] = plan["denied_subtasks"]
    if extra:
        body.update(extra)
    return body


def _record_finding(plan, agent_name, subtask, command, output, finding):
    plan["findings"].append({
        "agent": agent_name,
        "subtask": subtask,
        "command": command,
        "output": output,
        "finding": finding,
    })


def _finalize_plan(plan_id):
    """Synthesize the final answer and mark the plan done."""
    plan = PLANS.get(plan_id)
    if plan is None:
        return None
    final = coordinator.synthesize(plan["query"], plan["findings"])
    plan["final_answer"] = final
    plan["status"] = "done"
    log_entry({
        "time": datetime.now().isoformat(),
        "type": "plan_final",
        "plan_id": plan_id,
        "query": plan["query"],
        "findings": plan["findings"],
        "final_answer": final,
    })
    return plan


def _run_next_subtask(plan_id):
    """
    Execute the next subtask of a plan, sequentially.

    Returns a dict describing what happened:
    - {"type": "plan", ...}                     plan advanced, more subtasks remain
    - {"type": "plan", "final_answer": "...", ...}  plan finished
    - {"type": "needs_confirmation", "plan_id", "nonce", "command", ...}
    """
    plan = PLANS.get(plan_id)
    if plan is None:
        return {"type": "error", "message": "plan not found or expired"}

    if plan["status"] == "done":
        return _plan_response(plan_id, plan)

    # If index is past the end, finalize.
    if plan["index"] >= len(plan["subtasks"]):
        _finalize_plan(plan_id)
        return _plan_response(plan_id, plan)

    subtask = plan["subtasks"][plan["index"]]

    # Route the subtask.
    agent_name, router_fallback = coordinator.route_subtask(subtask)

    # Build plan context so the command-proposer is anchored to this subtask
    # and does not drift to a command shaped by an earlier subtask.
    plan_context = _format_plan_context(plan["subtasks"], plan["index"], plan["findings"])

    # If resuming from a confirmation, seed attempts.
    resume_attempts = None
    if plan.get("current") and plan["current"].get("subtask") == subtask:
        resume_attempts = plan["current"].get("attempts")

    # Run the loop.
    loop_result = run_agent_loop(
        agent_name, subtask,
        max_attempts=MAX_ATTEMPTS,
        plan_context=plan_context,
        attempts_so_far=resume_attempts,
    )

    if loop_result["status"] == "needs_confirmation":
        # Park the plan: store the in-flight subtask, remember the nonce.
        nonce = loop_result["nonce"]
        PENDING[nonce]["plan_id"] = plan_id
        PENDING[nonce]["plan_subtask"] = subtask
        plan["status"] = "awaiting_confirmation"
        plan["current"] = {
            "agent": agent_name,
            "router_fallback": router_fallback,
            "subtask": subtask,
            "nonce": nonce,
            "attempts": loop_result.get("attempts", []),
        }
        return {
            "type": "needs_confirmation",
            "plan_id": plan_id,
            "nonce": nonce,
            "command": loop_result["command"],
            "subtask": subtask,
            "agent": agent_name,
            "agent_label": _agent_label(agent_name),
            "ttl_seconds": PENDING_TTL,
            "attempt_num": len(loop_result.get("attempts", [])) + 1,
            "attempts_so_far": loop_result.get("attempts", []),
        }

    # loop_result["status"] == "final"
    attempts = loop_result.get("attempts", [])
    last = attempts[-1] if attempts else None
    command = last.get("command") if last else ""
    output = last.get("output") if last else ""
    interpretation = loop_result.get("interpretation") or ""

    _record_finding(plan, agent_name, subtask, command, output, interpretation)
    plan["index"] += 1
    plan["current"] = None
    plan["status"] = "running"

    # Early-stop check.
    remaining = plan["subtasks"][plan["index"]:]
    if remaining:
        done = coordinator.check_done(plan["query"], plan["findings"], remaining)
        if done:
            plan["index"] = len(plan["subtasks"])
    _finalize_if_done(plan_id)

    return _plan_response(plan_id, plan)


def _finalize_if_done(plan_id):
    plan = PLANS.get(plan_id)
    if plan is None:
        return
    if plan["index"] >= len(plan["subtasks"]) and plan["status"] != "done":
        _finalize_plan(plan_id)


def _resume_plan_after_denial(plan_id):
    """
    Called from /plan/confirm when the user denied a command.
    Records the subtask as denied, advances the index, and continues.
    """
    plan = PLANS.get(plan_id)
    if plan is None:
        return None

    current = plan.get("current") or {}
    subtask = current.get("subtask") or ""
    agent_name = current.get("agent") or "system"

    _record_finding(
        plan, agent_name, subtask,
        "(denied)", "", "[command denied by user — subtask skipped]",
    )
    plan.setdefault("denied_subtasks", []).append(subtask)
    plan["index"] += 1
    plan["current"] = None
    plan["status"] = "running"

    _finalize_if_done(plan_id)
    return _run_next_subtask(plan_id)


def _resume_plan_after_allow(plan_id, nonce, decision):
    """
    Called from /plan/confirm when the user allowed a command.
    Executes it, records the attempt, advances the plan.
    """
    plan = PLANS.get(plan_id)
    if plan is None:
        return None

    entry = PENDING.pop(nonce, None)
    if entry is None:
        return {"type": "error", "message": "confirmation expired or invalid"}

    current = plan.get("current") or {}
    subtask = current.get("subtask") or ""
    agent_name = current.get("agent") or "system"
    command_string = entry.get("command") or ""
    attempts_so_far = entry.get("attempts_so_far", [])

    if agent_name not in AGENTS:
        return {"type": "error", "message": "unknown agent: " + agent_name}

    agent = AGENTS[agent_name]
    allowlist_name = agent["allowlist_name"]

    result = execute_command(
        {"cmd": command_string},
        allowlist_name,
        bypass_allowlist=True,
    )

    attempt_num = len(attempts_so_far) + 1
    attempt = _make_attempt_dict(attempt_num, result)
    attempts = attempts_so_far + [attempt]

    # Failure assessment on the allow path (same logic as /confirm).
    if (not attempt["ok"]) and (not attempt["rejected"]) and attempt_num < MAX_ATTEMPTS:
        assessment = _assess_failure(_agent_label(agent_name), subtask, attempts)
        if assessment == "retry":
            # Resume the SAME subtask, carrying prior attempts so the
            # attempt budget is not reset.
            plan_context = _format_plan_context(
                plan["subtasks"], plan["index"], plan["findings"]
            )
            loop_result = run_agent_loop(
                agent_name, subtask,
                max_attempts=MAX_ATTEMPTS,
                plan_context=plan_context,
                attempts_so_far=attempts,
            )
            if loop_result["status"] == "needs_confirmation":
                nonce2 = loop_result["nonce"]
                PENDING[nonce2]["plan_id"] = plan_id
                PENDING[nonce2]["plan_subtask"] = subtask
                plan["status"] = "awaiting_confirmation"
                plan["current"] = {
                    "agent": agent_name,
                    "subtask": subtask,
                    "nonce": nonce2,
                    "attempts": loop_result.get("attempts", attempts),
                }
                return {
                    "type": "needs_confirmation",
                    "plan_id": plan_id,
                    "nonce": nonce2,
                    "command": loop_result["command"],
                    "subtask": subtask,
                    "agent": agent_name,
                    "agent_label": _agent_label(agent_name),
                    "ttl_seconds": PENDING_TTL,
                    "attempt_num": len(loop_result.get("attempts", [])) + 1,
                    "attempts_so_far": loop_result.get("attempts", []),
                }
            # Loop reached a final state; fall through and record it.
            attempts = loop_result.get("attempts", attempts)
            last2 = attempts[-1] if attempts else None
            command_string = last2.get("command") if last2 else command_string
            attempt = last2 if last2 else attempt

    output = attempt.get("output") or ""
    cap_hit = attempt["truncated"] and attempt_num >= MAX_ATTEMPTS
    interpretation = _interpret(agent, subtask, attempts, cap_hit, attempt["rejected"])

    _record_finding(plan, agent_name, subtask, command_string, output, interpretation)
    plan["index"] += 1
    plan["current"] = None
    plan["status"] = "running"

    _finalize_if_done(plan_id)
    return _run_next_subtask(plan_id)


def _interpret(agent, user_message, attempts, cap_hit, last_rejected):
	last = attempts[-1] if attempts else None
	tool_output = ""
	last_cmd_name = ""

	if last is not None:
		last_cmd_name = last.get("command") or ""
		tool_output = (last.get("output") or "")

	messages = build_messages(agent["interpreter_prompt"])
	messages.append({"role": "user", "content": user_message})

	# Blackboard context: findings from prior agent turns on this query.
	bb_text = _format_blackboard_for_prompt()
	if bb_text:
		messages.append({"role": "user", "content": bb_text})

	if cap_hit:
		messages.append({
            "role": "user",
            "content": "TOOL OUTPUT (" + last_cmd_name + ") [TRUNCATED — "
                    + str(MAX_ATTEMPTS) + " attempts made, output still too large]:\n"
                    + tool_output,
        })
	elif last_rejected:
		messages.append({
            "role": "user",
            "content": "[the requested command was rejected by the allowlist: "
                    + str(last_cmd_name) + "]",
        })
	elif last_cmd_name == "none":
		messages.append({
            "role": "user",
            "content": "[no command was executed for this request]",
        })
	elif not tool_output:
		messages.append({
            "role": "user",
            "content": (
                "TOOL OUTPUT (" + last_cmd_name + "): [the command ran "
                + "successfully and produced no output. For a write command "
                + "like mkdir, setx, sc stop, or a PowerShell .Save(), this "
                + "means the operation succeeded. Do NOT say the command was "
                + "not run or that you cannot do it.]"
            ),
        })
	else:
		messages.append({
            "role": "user",
            "content": "TOOL OUTPUT (" + last_cmd_name + "):\n" + tool_output,
        })

	try:
		return call_model(messages, _tag="interpret")
	except Exception as e:
		return "[interpreter failed: " + str(e) + "]"


def _make_attempt_dict(attempt_num, result):
	output = result.get("output") or ""
	return {
        "attempt": attempt_num,
        "command": result.get("command") or "",
        "ok": result.get("ok"),
        "rejected": result.get("rejected"),
        "truncated": result.get("truncated", False),
        "duration_s": result.get("duration_s", 0.0),
        "output_len": len(output),
        "output": output,
        "preview": output[:200],
        "error": result.get("error"),
    }


def _assess_failure(agent_label, user_message, attempts):
	"""
    Ask the model whether the failed attempt is recoverable (retry) or
    unrecoverable (give up). Defaults to "give_up" on any error, which is
    the safe choice: don't burn attempts on a model that can't decide.
    """
	prompt = _build_failure_assessment_prompt(agent_label, user_message, attempts)
	messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "Decide now. Output only the JSON."},
    ]
	try:
		raw = call_model(messages, _tag="assess_failure")
	except Exception:
		return "give_up"

	parsed, _ = parse_json_lenient(raw)
	if not isinstance(parsed, dict):
		return "give_up"
	action = parsed.get("action")
	if action not in ("retry", "give_up"):
		return "give_up"
	return action


def _assess(agent_label, user_message, attempts):
    """
    Ask the model whether the current truncated attempt is sufficient.
    Returns "answer" or "retry". On any failure, defaults to "retry" (safe).
    """
    prompt = _build_assessment_prompt(agent_label, user_message, attempts)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": "Decide now. Output only the JSON."},
    ]
    try:
        raw = call_model(messages, _tag="assess_truncation")
    except Exception:
        return "retry"

    parsed, _ = parse_json_lenient(raw)
    if not isinstance(parsed, dict):
        return "retry"
    action = parsed.get("action")
    if action not in ("answer", "retry"):
        return "retry"
    return action


def _format_plan_context(subtasks, index, findings):
    """
    Build a compact block describing what this plan has already established,
    so the command-proposer is anchored to the CURRENT subtask and does not
    drift to a command shaped by an earlier subtask.

    Returns "" when there is no prior context (first subtask).
    """
    if index <= 0 or not findings:
        return ""

    lines = ["This is part of a multi-step diagnostic plan for the user."]
    lines.append("Subtasks already executed:")
    for i, f in enumerate(findings):
        lines.append(
            "  " + str(i + 1) + ". " + (f.get("subtask") or "")
            + "  ->  " + (f.get("finding") or "")[:200]
        )
    lines.append("")
    lines.append("The CURRENT subtask you must propose a command for is:")
    lines.append("  " + subtasks[index])
    lines.append("")
    lines.append("Propose a command that answers the CURRENT subtask.")
    lines.append("Do NOT propose a command that repeats an earlier subtask.")
    lines.append("Do NOT be influenced by the commands used for earlier subtasks.")
    return "\n".join(lines)


def run_agent_loop(agent_name, user_message, max_attempts=None,
                plan_context="", attempts_so_far=None):
    """
    Run the full propose -> execute -> assess -> retry loop for ONE agent
    on ONE message, server-side, synchronously.

    This is the server-side equivalent of the client-driven /chat loop.
    It is used by the plan executor. /chat keeps its existing client-driven
    mechanism; that is intentional, not an oversight.

    plan_context     : optional string prepended to the command prompt to
                    anchor the model to the current subtask.
    attempts_so_far  : optional list of prior attempts for THIS subtask,
                    used when resuming after a confirmation so the
                    attempt budget is not reset.

    Returns a dict:
        {
            "status": "final" | "needs_confirmation",
            "attempts": [...],
            "interpretation": str,      # present only when status == "final"
            "cap_hit": bool,            # present only when status == "final"
            "stopped_by_assessment": bool,   # present only when status == "final"
            "denied": bool,             # present only when status == "final"
            "command": str,             # present only when status == "needs_confirmation"
            "nonce": str,               # present only when status == "needs_confirmation"
            "agent": str,
            "agent_label": str,
        }

    Never raises. On any model or execution error, returns a final result
    with an error interpretation so the caller can continue.
    """
    if max_attempts is None:
        max_attempts = MAX_ATTEMPTS

    if agent_name not in AGENTS:
        return {
            "status": "final",
            "attempts": [],
            "interpretation": "[unknown agent: " + str(agent_name) + "]",
            "cap_hit": False,
            "stopped_by_assessment": False,
            "denied": False,
            "agent": agent_name,
            "agent_label": _agent_label(agent_name),
        }

    agent = AGENTS[agent_name]
    label = _agent_label(agent_name)
    allowlist_name = agent["allowlist_name"]

    # Seed attempts from prior state if this subtask is being resumed.
    attempts = list(attempts_so_far) if attempts_so_far else []

    # ---- RAG retrieval (only when starting a subtask fresh) ----
    reference_text = ""
    if not attempts:
        try:
            refs = retrieve_for_agent(agent_name, user_message, k=3)
            reference_text = format_for_prompt(refs)
            log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "rag_ids": [d.get("id") for d in refs],
                "rag_empty": not bool(reference_text),
                "type": "rag",
            })
        except Exception as e:
            log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "rag_error": str(e),
                "type": "rag",
            })

    while len(attempts) < max_attempts:
        attempt_num = len(attempts) + 1

        # ---- Determine retry mode from previous attempt ----
        retry_mode = "truncation"
        prev = attempts[-1] if attempts else None
        if prev is not None and not prev.get("truncated") and not prev.get("ok"):
            retry_mode = "failure"

        # ---- Build command prompt ----
        if attempt_num == 1:
            messages_for_command = build_messages(agent["command_prompt"])
            if reference_text:
                messages_for_command.insert(1, {
                    "role": "system",
                    "content": (
                        reference_text
                        + "\n\nIf the reference material above contains a command "
                        + "that fits the user's request, use it verbatim (same "
                        + "command string). If no reference matches, choose from "
                        + "the allowlist and examples."
                    ),
                })
            if plan_context:
                messages_for_command.append({"role": "user", "content": plan_context})
            messages_for_command.append({"role": "user", "content": user_message})
        else:
            retry_prompt = _build_retry_prompt(
                label, user_message, attempts,
                mode=retry_mode, reference_text=reference_text,
            )
            messages_for_command = [
                {"role": "system", "content": retry_prompt},
                {"role": "user", "content": "Propose the next command now."},
            ]

        try:
            command_raw = call_model(messages_for_command, _tag="propose_command_loop")
        except Exception as e:
            interpretation = "[command model call failed: " + str(e) + "]"
            return {
                "status": "final",
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "stopped_by_assessment": False,
                "denied": False,
                "agent": agent_name,
                "agent_label": label,
            }

        parsed, method = parse_json_lenient(command_raw)
        if parsed is None:
            interpretation = "[command parse error: " + method + "]"
            return {
                "status": "final",
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "stopped_by_assessment": False,
                "denied": False,
                "agent": agent_name,
                "agent_label": label,
            }

        cmd_string = parsed.get("cmd") if isinstance(parsed, dict) else None
        if not isinstance(cmd_string, str):
            interpretation = "[invalid command shape: no cmd string]"
            return {
                "status": "final",
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "stopped_by_assessment": False,
                "denied": False,
                "agent": agent_name,
                "agent_label": label,
            }

        log_entry({
            "time": datetime.now().isoformat(),
            "type": "command_proposed",
            "agent": agent_name,
            "subtask": user_message,
            "attempt_num": attempt_num,
            "command": cmd_string,
        })

        result = execute_command(parsed, allowlist_name)

        # ---- Confirmation needed -> return to caller to park and prompt ----
        if result.get("needs_confirmation"):
            _cleanup_pending()
            nonce = uuid.uuid4().hex
            PENDING[nonce] = {
                "command": result["command"],
                "agent": agent_name,
                "allowlist_name": allowlist_name,
                "user_message": user_message,
                "attempts_so_far": attempts,
                "expires_at": time.time() + PENDING_TTL,
            }
            return {
                "status": "needs_confirmation",
                "attempts": attempts,
                "command": result["command"],
                "nonce": nonce,
                "agent": agent_name,
                "agent_label": label,
            }

        attempt = _make_attempt_dict(attempt_num, result)
        attempts = attempts + [attempt]

        # ---- Failure + budget left? -> failure assessor decides retry/give_up ----
        if (not attempt["ok"]) and (not attempt["rejected"]) and attempt_num < max_attempts:
            assessment = _assess_failure(label, user_message, attempts)
            log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "attempt_num": attempt_num,
                "assessment": assessment,
                "type": "failure_assessment",
            })
            if assessment == "retry":
                continue
            # give_up falls through to final interpretation

        # ---- Truncated + budget left? -> assess whether to retry ----
        if attempt["truncated"] and attempt_num < max_attempts:
            assessment = _assess(label, user_message, attempts)
            log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "attempt_num": attempt_num,
                "assessment": assessment,
                "type": "assessment",
            })
            if assessment == "answer":
                cap_hit = False
                interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])
                return {
                    "status": "final",
                    "attempts": attempts,
                    "interpretation": interpretation,
                    "cap_hit": False,
                    "stopped_by_assessment": True,
                    "denied": False,
                    "agent": agent_name,
                    "agent_label": label,
                }
            continue

        # ---- Final ----
        cap_hit = attempt["truncated"] and attempt_num >= max_attempts
        interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])
        return {
            "status": "final",
            "attempts": attempts,
            "interpretation": interpretation,
            "cap_hit": cap_hit,
            "stopped_by_assessment": False,
            "denied": False,
            "agent": agent_name,
            "agent_label": label,
        }

    # ---- Budget exhausted without a final return (defensive) ----
    cap_hit = True
    interpretation = _interpret(agent, user_message, attempts, cap_hit, False)
    return {
        "status": "final",
        "attempts": attempts,
        "interpretation": interpretation,
        "cap_hit": True,
        "stopped_by_assessment": False,
        "denied": False,
        "agent": agent_name,
        "agent_label": label,
    }


@app.route("/chat", methods=["POST"])
def chat():
	data = request.get_json(silent=True) or {}
	user_message = (data.get("message") or "").strip()

	if not user_message:
		return jsonify({"type": "error", "message": "Empty message"}), 400

	retry_state = data.get("retry_state")
	attempts_so_far = retry_state.get("attempts", []) if retry_state else []
	agent_name = retry_state.get("agent") if retry_state else None
	router_fallback = retry_state.get("router_fallback", False) if retry_state else False
	routing_mode = retry_state.get("routing_mode", "router") if retry_state else None

	if not agent_name:
		try:
			_, agent_name, routing_mode, router_fallback = _routing(data)
		except Exception as e:
			return jsonify({"type": "error", "message": "Router failed: " + str(e)}), 500
		# New query: start a fresh blackboard.
		BLACKBOARD.clear()

	if agent_name not in AGENTS:
		return jsonify({"type": "error", "message": "Unknown agent: " + agent_name}), 400

	agent = AGENTS[agent_name]
	label = _agent_label(agent_name)

	attempt_num = len(attempts_so_far) + 1

	# ---- RAG retrieval (attempt 1 only) ----
	reference_text = ""
	if attempt_num == 1:
		try:
			refs = retrieve_for_agent(agent_name, user_message, k=3)
			reference_text = format_for_prompt(refs)
			log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "rag_ids": [d.get("id") for d in refs],
                "rag_empty": not bool(reference_text),
                "type": "rag",
            })
		except Exception as e:
			log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "user": user_message,
                "rag_error": str(e),
                "type": "rag",
            })

	# ---- Determine retry mode from previous attempt ----
	retry_mode = "truncation"
	prev = attempts_so_far[-1] if attempts_so_far else None
	if prev is not None and not prev.get("truncated") and not prev.get("ok"):
		retry_mode = "failure"

	# ---- Build command prompt ----
	if attempt_num == 1:
		messages_for_command = build_messages(agent["command_prompt"])
		if reference_text:
			messages_for_command.insert(1, {
                "role": "system",
                "content": (
                    reference_text
                    + "\n\nIf the reference material above contains a command "
                    + "that fits the user's request, use it verbatim (same "
                    + "command string). If no reference matches, choose from "
                    + "the allowlist and examples."
                ),
            })
		messages_for_command.append({"role": "user", "content": user_message})
	else:
		retry_prompt = _build_retry_prompt(
            label, user_message, attempts_so_far,
            mode=retry_mode, reference_text=reference_text,
        )
		messages_for_command = [
			{"role": "system", "content": retry_prompt},
			{"role": "user", "content": "Propose the next command now."},
		]

	try:
		command_raw = call_model(messages_for_command, _tag="propose_command_chat")
	except Exception as e:
		return jsonify({"type": "error", "message": "Command model call failed: " + str(e)}), 500

	parsed, method = parse_json_lenient(command_raw)
	if parsed is None:
		return jsonify({"type": "error", "message": "Parse error: " + method, "raw": command_raw})

	cmd_string = parsed.get("cmd") if isinstance(parsed, dict) else None
	if not isinstance(cmd_string, str):
		return jsonify({"type": "error", "message": "Invalid shape: no cmd string"})

	result = execute_command(parsed, agent["allowlist_name"])

	# ---- Confirmation needed (any attempt) ----
	if result.get("needs_confirmation"):
		_cleanup_pending()
		nonce = uuid.uuid4().hex
		PENDING[nonce] = {
            "command": result["command"],
            "agent": agent_name,
            "allowlist_name": agent["allowlist_name"],
            "user_message": user_message,
            "attempts_so_far": attempts_so_far,
            "expires_at": time.time() + PENDING_TTL,
        }
		return jsonify({
            "type": "needs_confirmation",
            "command": result["command"],
            "nonce": nonce,
            "ttl_seconds": PENDING_TTL,
            "agent": agent_name,
            "agent_label": label,
            "routing_mode": routing_mode,
            "router_fallback": router_fallback,
            "attempt_num": attempt_num,
            "attempts_so_far": attempts_so_far,
        })

	# ---- Record attempt ----
	attempt = _make_attempt_dict(attempt_num, result)
	attempts = attempts_so_far + [attempt]

	# ---- Failure + budget left? -> failure assessor decides retry/give_up ----
	if (not attempt["ok"]) and (not attempt["rejected"]) and attempt_num < MAX_ATTEMPTS:
		assessment = _assess_failure(label, user_message, attempts)
		log_entry({
            "time": datetime.now().isoformat(),
            "agent": agent_name,
            "user": user_message,
            "attempt_num": attempt_num,
            "assessment": assessment,
            "type": "failure_assessment",
        })
		if assessment == "retry":
			return jsonify({
                "type": "retry",
                "attempt": attempt,
                "attempts_so_far": attempts,
                "agent": agent_name,
                "agent_label": label,
                "routing_mode": routing_mode,
                "router_fallback": router_fallback,
            })
		# give_up falls through to final interpretation

	# ---- Truncated + budget left? -> assess whether to retry ----
	if attempt["truncated"] and attempt_num < MAX_ATTEMPTS:
		assessment = _assess(label, user_message, attempts)
		log_entry({
            "time": datetime.now().isoformat(),
            "agent": agent_name,
            "user": user_message,
            "attempt_num": attempt_num,
            "assessment": assessment,
            "type": "assessment",
        })
		if assessment == "answer":
			cap_hit = False
			interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])
			CONVERSATION.append({
                "user": user_message,
                "cmd_json": json.dumps({"cmd": attempt["command"]}),
                "cmd_name": attempt["command"],
                "tool_output": attempt["output"],
                "interpretation": interpretation,
            })
			BLACKBOARD.append({
                "agent": agent_name,
                "command": attempt["command"],
                "output": attempt["output"],
                "finding": interpretation,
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
                "cap_hit": False,
                "stopped_by_assessment": True,
                "type": "loop_result",
            })
			return jsonify({
                "type": "final",
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "agent": agent_name,
                "agent_label": label,
                "routing_mode": routing_mode,
                "router_fallback": router_fallback,
                "stopped_by_assessment": True,
            })
		# else fall through to retry
		return jsonify({
            "type": "retry",
            "attempt": attempt,
            "attempts_so_far": attempts,
            "agent": agent_name,
            "agent_label": label,
            "routing_mode": routing_mode,
            "router_fallback": router_fallback,
        })

	# ---- Final ----
	cap_hit = attempt["truncated"] and attempt_num >= MAX_ATTEMPTS
	interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])

	CONVERSATION.append({
        "user": user_message,
        "cmd_json": json.dumps({"cmd": attempt["command"]}),
        "cmd_name": attempt["command"],
        "tool_output": attempt["output"],
        "interpretation": interpretation,
    })
	BLACKBOARD.append({
        "agent": agent_name,
        "command": attempt["command"],
        "output": attempt["output"],
        "finding": interpretation,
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

	return jsonify({
        "type": "final",
        "attempts": attempts,
        "interpretation": interpretation,
        "cap_hit": cap_hit,
        "agent": agent_name,
        "agent_label": label,
        "routing_mode": routing_mode,
        "router_fallback": router_fallback,
    })


@app.route("/plan", methods=["POST"])
def plan_start():
    """
    Start a sequential multi-subtask plan for a user query.

    Body: {"message": "<query>"}
    Response: a plan step (see _plan_response) or a needs_confirmation.
    """
    _cleanup_plans()

    data = request.get_json(silent=True) or {}
    user_message = (data.get("message") or "").strip()

    if not user_message:
        return jsonify({"type": "error", "message": "Empty message"}), 400

    plan_result = coordinator.plan(user_message)
    subtasks = plan_result.get("subtasks") or [user_message]

    plan_id = uuid.uuid4().hex
    PLANS[plan_id] = {
        "query": user_message,
        "subtasks": subtasks,
        "findings": [],
        "index": 0,
        "status": "running",
        "current": None,
        "created_at": time.time(),
    }

    log_entry({
        "time": datetime.now().isoformat(),
        "type": "plan_start",
        "plan_id": plan_id,
        "query": user_message,
        "subtasks": subtasks,
        "planner_fallback": plan_result.get("fallback", False),
    })

    step = _run_next_subtask(plan_id)
    if step.get("type") == "error":
        return jsonify(step), 500
    return jsonify(step)


@app.route("/plan/continue", methods=["POST"])
def plan_continue():
    """
    Advance a parked plan. Used after a confirmation resolves, or to
    resume a plan that stopped mid-step (e.g. after a network glitch).

    Body: {"plan_id": "<id>"}
    """
    _cleanup_plans()

    data = request.get_json(silent=True) or {}
    plan_id = (data.get("plan_id") or "").strip()

    if not plan_id:
        return jsonify({"type": "error", "message": "missing plan_id"}), 400

    plan = PLANS.get(plan_id)
    if plan is None:
        return jsonify({"type": "error", "message": "plan not found or expired"}), 404

    if plan["status"] == "awaiting_confirmation":
        return jsonify({
            "type": "error",
            "message": "plan is awaiting confirmation; use /plan/confirm",
        }), 400

    if plan["status"] == "done":
        return jsonify(_plan_response(plan_id, plan))

    step = _run_next_subtask(plan_id)
    if step.get("type") == "error":
        return jsonify(step), 500
    return jsonify(step)


def _plan_event(name, data):
    """Format one SSE event for the plan stream."""
    return "event: " + name + "\ndata: " + json.dumps(data, ensure_ascii=False) + "\n\n"


def _stream_plan(plan_id, emit_plan_only=False):
    """
    Generator that runs a plan one subtask at a time and yields SSE events.

    When emit_plan_only=True, it yields ONLY the plan_start event and
    returns immediately, without running any subtask. The frontend uses
    this to render the full plan first, then kicks execution via
    /plan/continue/stream.

    Events:
    event: plan_start   data: {plan_id, query, subtasks}
    event: step         data: {index, subtask, agent, command, finding}
    event: needs_confirmation  data: {plan_id, nonce, command, subtask, agent, agent_label, ttl_seconds}
    event: final        data: {plan_id, query, subtasks, findings, final_answer, status, denied_subtasks?}
    event: error        data: {message}
    """
    plan = PLANS.get(plan_id)
    if plan is None:
        yield _plan_event("error", {"message": "plan not found or expired"})
        return

    # Small leading newline-free comment line so the SSE stream is open
    # before any model call begins. This lets the browser paint the plan
    # (which is yielded next) before the first step arrives.
    yield ": connected\n\n"

    yield _plan_event("plan_start", {
        "plan_id": plan_id,
        "query": plan["query"],
        "subtasks": plan["subtasks"],
    })

    if emit_plan_only:
        return

    # Give the browser a moment to paint the plan before the first step.
    # time.sleep(0.15) on the server holds the stream open long enough for
    # the client to receive and render plan_start on its own frame.
    time.sleep(0.15)

    # Emit steps until we park or finish.
    while True:
        plan = PLANS.get(plan_id)
        if plan is None:
            yield _plan_event("error", {"message": "plan lost"})
            return

        if plan["status"] == "done":
            payload = {
                "plan_id": plan_id,
                "query": plan["query"],
                "subtasks": plan["subtasks"],
                "findings": plan["findings"],
                "final_answer": plan.get("final_answer") or "",
                "status": "done",
            }
            if plan.get("denied_subtasks"):
                payload["denied_subtasks"] = plan["denied_subtasks"]
            yield _plan_event("final", payload)
            return

        if plan["status"] == "awaiting_confirmation":
            cur = plan.get("current") or {}
            nonce = cur.get("nonce")
            if not nonce:
                yield _plan_event("error", {"message": "plan awaiting confirmation but no nonce"})
                return
            yield _plan_event("needs_confirmation", {
                "plan_id": plan_id,
                "nonce": nonce,
                "command": cur.get("command") or "",
                "subtask": cur.get("subtask") or "",
                "agent": cur.get("agent") or "system",
                "agent_label": _agent_label(cur.get("agent") or "system"),
                "ttl_seconds": PENDING_TTL,
            })
            return

        # Run one subtask.
        before_index = plan["index"]
        before_findings = len(plan["findings"])
        step = _run_next_subtask(plan_id)

        if step.get("type") == "error":
            yield _plan_event("error", {"message": step.get("message", "unknown")})
            return

        if step.get("type") == "needs_confirmation":
            # _run_next_subtask parked the plan. Emit confirmation event.
            yield _plan_event("needs_confirmation", {
                "plan_id": plan_id,
                "nonce": step["nonce"],
                "command": step["command"],
                "subtask": step.get("subtask", ""),
                "agent": step.get("agent", "system"),
                "agent_label": step.get("agent_label", ""),
                "ttl_seconds": step.get("ttl_seconds", PENDING_TTL),
            })
            return

        # step["type"] == "plan": a subtask completed (or was skipped).
        plan = PLANS.get(plan_id)
        if plan is None:
            yield _plan_event("error", {"message": "plan lost after step"})
            return

        # Emit a step event for each NEW finding recorded during this call.
        for f in plan["findings"][before_findings:]:
            yield _plan_event("step", {
                "index": plan["index"] - 1,
                "subtask": f.get("subtask") or "",
                "agent": f.get("agent") or "system",
                "command": f.get("command") or "",
                "finding": f.get("finding") or "",
            })

        # If the plan advanced but no finding was recorded (shouldn't happen),
        # emit a generic step so the UI doesn't freeze.
        if len(plan["findings"]) == before_findings and plan["index"] > before_index:
            yield _plan_event("step", {
                "index": plan["index"] - 1,
                "subtask": plan["subtasks"][plan["index"] - 1] if plan["index"] - 1 < len(plan["subtasks"]) else "",
                "agent": "system",
                "command": "",
                "finding": "(no finding recorded)",
            })

        # Loop continues: next iteration either runs another subtask,
        # parks, or finalizes.


@app.route("/plan/stream", methods=["POST"])
def plan_stream():
    """
    Streaming version of /plan. Same body, but responds with SSE events.
    """
    _cleanup_plans()

    data = request.get_json(silent=True) or {}
    user_message = (data.get("message") or "").strip()

    if not user_message:
        return jsonify({"type": "error", "message": "Empty message"}), 400

    plan_result = coordinator.plan(user_message)
    subtasks = plan_result.get("subtasks") or [user_message]

    plan_id = uuid.uuid4().hex
    PLANS[plan_id] = {
        "query": user_message,
        "subtasks": subtasks,
        "findings": [],
        "index": 0,
        "status": "running",
        "current": None,
        "created_at": time.time(),
    }

    log_entry({
        "time": datetime.now().isoformat(),
        "type": "plan_start",
        "plan_id": plan_id,
        "query": user_message,
        "subtasks": subtasks,
        "planner_fallback": plan_result.get("fallback", False),
    })

    return Response(
        stream_with_context(_stream_plan(plan_id, emit_plan_only=True)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/plan/continue/stream", methods=["POST"])
def plan_continue_stream():
    """
    Streaming version of /plan/continue.
    """
    _cleanup_plans()

    data = request.get_json(silent=True) or {}
    plan_id = (data.get("plan_id") or "").strip()

    if not plan_id:
        return jsonify({"type": "error", "message": "missing plan_id"}), 400

    plan = PLANS.get(plan_id)
    if plan is None:
        return jsonify({"type": "error", "message": "plan not found or expired"}), 404

    if plan["status"] == "awaiting_confirmation":
        return jsonify({
            "type": "error",
            "message": "plan is awaiting confirmation; use /plan/confirm",
        }), 400

    return Response(
        stream_with_context(_stream_plan(plan_id)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/plan/confirm", methods=["POST"])
def plan_confirm():
    """
    Resolve a confirmation for a plan-scoped command.

    Body: {"plan_id": "<id>", "nonce": "<hex>", "decision": "allow"|"deny"}
    """
    _cleanup_plans()

    data = request.get_json(silent=True) or {}
    plan_id = (data.get("plan_id") or "").strip()
    nonce = (data.get("nonce") or "").strip()
    decision = (data.get("decision") or "").strip().lower()

    if not plan_id or not nonce or decision not in ("allow", "deny"):
        return jsonify({"type": "error", "message": "invalid plan_id, nonce, or decision"}), 400

    plan = PLANS.get(plan_id)
    if plan is None:
        return jsonify({"type": "error", "message": "plan not found or expired"}), 404

    if plan["status"] != "awaiting_confirmation":
        return jsonify({"type": "error", "message": "plan is not awaiting confirmation"}), 400

    current = plan.get("current") or {}
    if current.get("nonce") != nonce:
        return jsonify({"type": "error", "message": "nonce does not match the parked plan"}), 400

    if decision == "deny":
        step = _resume_plan_after_denial(plan_id)
    else:
        step = _resume_plan_after_allow(plan_id, nonce, decision)

    if step is None:
        return jsonify({"type": "error", "message": "plan resume failed"}), 500
    if step.get("type") == "error":
        return jsonify(step), 500
    return jsonify(step)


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
	attempts_so_far = entry.get("attempts_so_far", [])

	if agent_name not in AGENTS:
		return jsonify({"type": "error", "message": "unknown agent: " + agent_name}), 400

	agent = AGENTS[agent_name]
	label = _agent_label(agent_name)
	attempt_num = len(attempts_so_far) + 1

	if decision == "deny":
		# Deny: use the last successful attempt's output for interpretation.
		# If there are no prior attempts (deny on attempt 1), interpret as "denied".
		attempt = {
            "attempt": attempt_num,
            "command": command_string,
            "ok": False,
            "rejected": True,
            "truncated": False,
            "duration_s": 0.0,
            "output_len": 0,
            "output": "",
        }
		attempts = attempts_so_far + [attempt]
		cap_hit = False
		interpretation = _interpret(agent, user_message, attempts, cap_hit, last_rejected=True)

		CONVERSATION.append({
            "user": user_message,
            "cmd_json": json.dumps({"cmd": command_string}),
            "cmd_name": command_string,
            "tool_output": "",
            "interpretation": interpretation,
        })
		BLACKBOARD.append({
            "agent": agent_name,
            "command": command_string,
            "output": "",
            "finding": interpretation,
        })
		trim_history()

		log_entry({
            "time": datetime.now().isoformat(),
            "agent": agent_name,
            "routing_mode": "manual",
            "router_fallback": False,
            "user": user_message,
            "attempts": attempts,
            "interpretation": interpretation,
            "confirmation": "deny",
            "type": "loop_result",
        })

		return jsonify({
            "type": "final",
            "attempts": attempts,
            "interpretation": interpretation,
            "cap_hit": False,
            "agent": agent_name,
            "agent_label": label,
            "routing_mode": "manual",
            "router_fallback": False,
            "denied": True,
        })

	# ---- Allow: run the command ----
	result = execute_command(
        {"cmd": command_string},
        allowlist_name,
        bypass_allowlist=True,
    )

	attempt = _make_attempt_dict(attempt_num, result)
	attempts = attempts_so_far + [attempt]

	# ---- Failure + budget left? -> failure assessor decides retry/give_up ----
	if (not attempt["ok"]) and (not attempt["rejected"]) and attempt_num < MAX_ATTEMPTS:
		assessment = _assess_failure(label, user_message, attempts)
		log_entry({
            "time": datetime.now().isoformat(),
            "agent": agent_name,
            "user": user_message,
            "attempt_num": attempt_num,
            "assessment": assessment,
            "type": "failure_assessment",
        })
		if assessment == "retry":
			return jsonify({
                "type": "retry",
                "attempt": attempt,
                "attempts_so_far": attempts,
                "agent": agent_name,
                "agent_label": label,
                "routing_mode": "manual",
                "router_fallback": False,
            })
		# give_up falls through to final interpretation

	# If truncated and budget remains, assess whether to retry.
	if attempt["truncated"] and attempt_num < MAX_ATTEMPTS:
		assessment = _assess(label, user_message, attempts)
		log_entry({
            "time": datetime.now().isoformat(),
            "agent": agent_name,
            "user": user_message,
            "attempt_num": attempt_num,
            "assessment": assessment,
            "type": "assessment",
        })
		if assessment == "answer":
			cap_hit = False
			interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])
			CONVERSATION.append({
                "user": user_message,
                "cmd_json": json.dumps({"cmd": command_string}),
                "cmd_name": command_string,
                "tool_output": attempt["output"],
                "interpretation": interpretation,
            })
			BLACKBOARD.append({
                "agent": agent_name,
                "command": command_string,
                "output": attempt["output"],
                "finding": interpretation,
            })
			trim_history()
			log_entry({
                "time": datetime.now().isoformat(),
                "agent": agent_name,
                "routing_mode": "manual",
                "router_fallback": False,
                "user": user_message,
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "stopped_by_assessment": True,
                "confirmation": "allow",
                "type": "loop_result",
            })
			return jsonify({
                "type": "final",
                "attempts": attempts,
                "interpretation": interpretation,
                "cap_hit": False,
                "agent": agent_name,
                "agent_label": label,
                "routing_mode": "manual",
                "router_fallback": False,
                "stopped_by_assessment": True,
            })
		return jsonify({
            "type": "retry",
            "attempt": attempt,
            "attempts_so_far": attempts,
            "agent": agent_name,
            "agent_label": label,
            "routing_mode": "manual",
            "router_fallback": False,
        })

	# Final
	cap_hit = attempt["truncated"] and attempt_num >= MAX_ATTEMPTS
	interpretation = _interpret(agent, user_message, attempts, cap_hit, attempt["rejected"])

	CONVERSATION.append({
        "user": user_message,
        "cmd_json": json.dumps({"cmd": command_string}),
        "cmd_name": command_string,
        "tool_output": attempt["output"],
        "interpretation": interpretation,
    })
	BLACKBOARD.append({
        "agent": agent_name,
        "command": command_string,
        "output": attempt["output"],
        "finding": interpretation,
    })
	trim_history()

	log_entry({
        "time": datetime.now().isoformat(),
        "agent": agent_name,
        "routing_mode": "manual",
        "router_fallback": False,
        "user": user_message,
        "attempts": attempts,
        "interpretation": interpretation,
        "cap_hit": cap_hit,
        "confirmation": "allow",
        "type": "loop_result",
    })

	return jsonify({
        "type": "final",
        "attempts": attempts,
        "interpretation": interpretation,
        "cap_hit": cap_hit,
        "agent": agent_name,
        "agent_label": label,
        "routing_mode": "manual",
        "router_fallback": False,
    })


if __name__ == "__main__":
	print("Logging to: " + LOG_PATH)
	app.run(host="127.0.0.1", port=5000, debug=True, use_reloader=False)