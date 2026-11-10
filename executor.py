import subprocess
import time


# Single allowlist. Only these base commands may be executed.
# Arguments after the base command are permitted.
ALLOWED_COMMANDS = {"tasklist", "ipconfig", "systeminfo"}

TIMEOUT_SECONDS = 15
MAX_OUTPUT_CHARS = 4000


def _reject(reason, cmd=None):
	return {
		"ok": False,
		"rejected": True,
		"command": cmd,
		"output": None,
		"error": reason,
		"duration_s": 0.0,
	}


def _truncate(text, limit=MAX_OUTPUT_CHARS):
	if text is None:
		return ""
	if len(text) <= limit:
		return text
	return text[:limit] + "\n... [truncated, total " + str(len(text)) + " chars]"


def execute_command(cmd_json):
	"""
	Execute a single command described by a parsed JSON dict.

	Input:  {"cmd": "tasklist"}  or  {"cmd": "tasklist /v"}  or  {"cmd": "none"}
	Output: a result dict:
		{
			"ok": bool,
			"rejected": bool,
			"command": str or None,
			"output": str or None,
			"error": str or None,
			"duration_s": float,
		}

	This function never raises. It always returns a result dict.
	"""
	if not isinstance(cmd_json, dict):
		return _reject("input is not a dict")

	raw_cmd = cmd_json.get("cmd")
	if not isinstance(raw_cmd, str):
		return _reject("missing or non-string 'cmd' field")

	cmd_string = raw_cmd.strip()
	if not cmd_string:
		return _reject("empty cmd field")

	# Explicit no-op, used by the model to decline an action.
	if cmd_string.lower() == "none":
		return {
			"ok": True,
			"rejected": False,
			"command": "none",
			"output": "",
			"error": None,
			"duration_s": 0.0,
		}

	parts = cmd_string.split()
	base = parts[0].lower()
	args = parts[1:]

	if base not in ALLOWED_COMMANDS:
		return _reject("command not in allowlist: " + base, cmd_string)

	start = time.time()
	try:
		# shell=False is mandatory: prevents injection via args like "&", "|".
		completed = subprocess.run(
			[base] + args,
			shell=False,
			capture_output=True,
			text=True,
			errors="replace",
			timeout=TIMEOUT_SECONDS,
		)
	except subprocess.TimeoutExpired:
		return {
			"ok": False,
			"rejected": False,
			"command": cmd_string,
			"output": None,
			"error": "timeout after " + str(TIMEOUT_SECONDS) + "s",
			"duration_s": round(time.time() - start, 3),
		}
	except FileNotFoundError:
		return {
			"ok": False,
			"rejected": False,
			"command": cmd_string,
			"output": None,
			"error": "command not found on system: " + base,
			"duration_s": round(time.time() - start, 3),
		}
	except Exception as e:
		return {
			"ok": False,
			"rejected": False,
			"command": cmd_string,
			"output": None,
			"error": "execution error: " + str(e),
			"duration_s": round(time.time() - start, 3),
		}

	elapsed = round(time.time() - start, 3)
	stdout = completed.stdout or ""
	stderr = completed.stderr or ""

	combined = stdout
	if stderr.strip():
		combined = combined + "\n[stderr]\n" + stderr

	combined = _truncate(combined)

	return {
		"ok": completed.returncode == 0,
		"rejected": False,
		"command": cmd_string,
		"output": combined,
		"error": None if completed.returncode == 0 else ("exit code " + str(completed.returncode)),
		"duration_s": elapsed,
	}
