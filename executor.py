import re
import subprocess
import time


# Safety rule: read-only commands only.
#
# Tier 1 (None): every possible argument is read-only, so any args are allowed.
# Tier 2 (list): the command has safe and unsafe modes, so only these exact
#                argument strings are permitted. Case-sensitive on purpose:
#                Windows command flags are case-sensitive in practice.
#
# If a command is not listed here, it is rejected.
#
# Deliberately excluded (state-changing or escape hatches):
#   shutdown, restart, logoff, taskkill, del, erase, rd, rmdir, md, mkdir,
#   copy, move, xcopy, robocopy, reg add/delete/import, net stop/start,
#   sc stop/start/config/create/delete, format, diskpart, chkdsk /f,
#   sfc /scannow, wevtutil cl, powershell, cmd /c, wsl, pip, npm, git,
#   curl, wget, attrib, icacls, takeown, wmic.

ALLOWLISTS = {
    "system": {
    # ---- Tier 1: every argument is read-only ----
    "systeminfo":  None,
    "driverquery": None,
    "getmac":      None,
    "hostname":    None,
    "whoami":      None,
    "ver":         None,
    "vol":         None,
    # nvidia-smi: read-only GPU diagnostics (name, memory, temp, utilization).
    # Requires an NVIDIA GPU and driver. On systems without one, the executor
    # returns FileNotFoundError as a normal error result.
    "nvidia-smi":  None,

    # ---- Tier 2: explicit arg whitelists (unsafe args exist) ----
    # tasklist /v is read-only but very slow; excluded to avoid timeouts.
    "tasklist":   ["", "/svc", "/fo csv", "/fo list", "/fo table", "/nh"],
    "ipconfig":   ["", "/all", "/displaydns"],
    "netstat":    ["-an", "-a", "-n", "-ano", "-s", "-e"],
    "arp":        ["-a", "-g"],
    "route":      ["print", "print -4", "print -6"],
    "net":        ["share", "user", "view", "localgroup", "time", "statistics"],
    "sc":         ["query", "query state= all", "qc"],
    "fsutil":     ["fsinfo drives", "fsinfo drive c:", "fsinfo volume c:"],
    "date":       ["/t"],
    "time":       ["/t"],
    # setx: user-scoped environment variables. No admin needed.
    # Only allow setting a variable to a single word value; no paths,
    # no quotes, no special characters. The user-scoped registry write
    # goes through the confirmation dialog only if not in this allowlist,
    # but adding it here means the model can propose it directly.
    "setx":       ["DEMO hello", "DEMO", "DEMO \"\""],
    },
    "network": {
    # ---- Tier 1: every argument is read-only ----
    "hostname":   None,
    "getmac":     None,

    # ---- Tier 2: explicit arg whitelists ----
    # ipconfig without /release, /renew, /flushdns (state-changing).
    "ipconfig":   ["", "/all", "/displaydns"],
    "netstat":    ["-an", "-a", "-n", "-ano", "-s", "-e"],
    "arp":        ["-a", "-g"],
    "route":      ["print", "print -4", "print -6"],
    # ping only to specific safe targets (loopback and a well-known public IP).
    "ping":       ["127.0.0.1", "8.8.8.8"],
    # netsh read-only subcommand: shows WinHTTP proxy configuration.
    "netsh":      ["winhttp show proxy"],
    },
    "security": {
    # ---- Tier 1: every argument is read-only ----
    # whoami covers plain, /groups, /priv, /all — all read-only.
    "whoami":     None,
    "hostname":   None,
    "getmac":     None,

    # ---- Tier 2: explicit arg whitelists ----
    # net: only read-only subcommands. No /add, /delete, /stop, /start.
    # Note: "localgroup administrators" is omitted because the group name
    # is locale-specific (French Windows uses "Administrateurs"). Use bare
    # "localgroup" to list groups and let the interpreter find the admins.
    "net":        ["user", "localgroup", "share", "view"],
    "tasklist":   ["", "/svc"],
    # sc: only query subcommands. No stop/start/config/create/delete.
    "sc":         ["query", "query state= all", "qc"],
    # netstat: listening ports and connections only.
    "netstat":    ["-an", "-ano"],
    # ipconfig /all shows DNS servers and adapter config (read-only).
    # Excludes /displaydns (needs elevation) and /release, /renew.
    "ipconfig":   ["/all"],
    },
}

TIMEOUT_SECONDS = 15
MAX_OUTPUT_CHARS = 4000

# Allowlist-path commands (i.e. commands the model proposed that matched an
# allowlist entry) must contain only this character set. This is defense in
# depth: the allowlist already constrains the base command and args, but the
# regex catches escaping bugs and whitespace/unicode surprises before the
# shell sees them. The bypass path (user-approved verbatim) is exempt, because
# the user has already seen and approved the exact string.
SAFE_CHARS_PATTERN = re.compile(r"[a-zA-Z0-9._\-/ %\\=:]+")

# "none" is a sentinel, not a real command. Reject it inside the command
# allowlist but accept it as an explicit no-op.
NONE_SENTINEL = "none"


def _reject(reason, cmd=None):
    return {
        "ok": False,
        "rejected": True,
        "command": cmd,
        "output": None,
        "error": reason,
        "duration_s": 0.0,
        "truncated": False,
    }


def _truncate(text, limit=MAX_OUTPUT_CHARS):
	if text is None:
		return ""
	if len(text) <= limit:
		return text
	return text[:limit] + "\n... [truncated, total " + str(len(text)) + " chars]"


def execute_command(cmd_json, allowlist_name, bypass_allowlist=False):
	"""
    Execute a single command described by a parsed JSON dict.

    When bypass_allowlist is False (the normal case), the command is
    validated against the named allowlist. Commands not in the allowlist
    return a needs_confirmation result instead of being rejected outright.

    When bypass_allowlist is True, the allowlist check is skipped entirely.
    This is ONLY used by the /confirm endpoint after the user has explicitly
    approved a command. Never call this with bypass_allowlist=True from
    anywhere the user has not just clicked "Allow".

    Input:  {"cmd": "tasklist"}  or  {"cmd": "ipconfig /all"}  or  {"cmd": "none"}
    Output: a result dict. See the return statements for the shape.

    This function never raises. It always returns a result dict.
    """
	allowlist = ALLOWLISTS.get(allowlist_name)
	if allowlist is None:
		return _reject("unknown allowlist: " + str(allowlist_name))

	if not isinstance(cmd_json, dict):
		return _reject("input is not a dict")

	raw_cmd = cmd_json.get("cmd")
	if not isinstance(raw_cmd, str):
		return _reject("missing or non-string 'cmd' field")

	cmd_string = raw_cmd.strip()
	if not cmd_string:
		return _reject("empty cmd field")

	# Explicit no-op sentinel.
	if cmd_string.lower() == NONE_SENTINEL:
		return {
			"ok": True,
			"rejected": False,
			"command": NONE_SENTINEL,
			"output": "",
			"error": None,
			"duration_s": 0.0,
			"truncated": False,
		}

	parts = cmd_string.split()
	base = parts[0].lower()
	args = parts[1:]
	args_str = " ".join(args).strip()

	if bypass_allowlist:
		# User has explicitly approved this command via /confirm.
		# Skip allowlist checks entirely. The command runs as-is.
		pass
	else:
		if base not in allowlist:
			return {
				"ok": False,
				"rejected": False,
				"needs_confirmation": True,
				"command": cmd_string,
				"output": None,
				"error": None,
				"duration_s": 0.0,
				"truncated": False,
			}

		allowed = allowlist[base]
		if allowed is not None:
			if args_str not in allowed:
				return {
					"ok": False,
					"rejected": False,
					"needs_confirmation": True,
					"command": cmd_string,
					"output": None,
					"error": None,
					"duration_s": 0.0,
					"truncated": False,
				}

		# Allowlist-path defense in depth: reject unsafe characters before
		# the shell sees them. Bypass path is exempt (user approved verbatim).
		if not SAFE_CHARS_PATTERN.fullmatch(cmd_string):
			return _reject("unsafe characters in command", cmd_string)

	start = time.time()
	import ctypes as _ct
	try:
		_exec_admin = bool(_ct.windll.shell32.IsUserAnAdmin())
	except Exception:
		_exec_admin = False
	try:
		with open("executor_admin_debug.log", "a", encoding="utf-8") as _f:
			_f.write("IsUserAnAdmin=" + str(_exec_admin) + "  cmd=" + cmd_string + "\n")
	except Exception:
		pass
	print("[executor] IsUserAnAdmin from executor process:", _exec_admin)
	try:
		# shell=True allows pipes, redirects, and chaining. This is safe
		# ONLY because every non-allowlisted command is shown verbatim in
		# the confirmation dialog and approved by the user before running.
		# The user is the injection filter.
		completed = subprocess.run(
			cmd_string,
			shell=True,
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
		"truncated": len(combined) >= MAX_OUTPUT_CHARS,
	}