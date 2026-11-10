# Handoff — SentinOS Multi-Agent OS Diagnostic Assistant

**Date:** November 11, 2026

**Status:** Working prototype, read-only diagnostics, demo-ready

**Location:** `C:\Users\LENOVO\Desktop\agentic project`

---

## What this is

A local multi-agent OS diagnostic assistant. A user types a natural-language question about their Windows machine. A router picks one of three specialized agents (System / Network / Security). The agent proposes a single CMD command as JSON. An allowlist-gated executor runs it. If the output was truncated, an assessor decides whether to retry with a narrower command. Finally, an interpreter answers the user in plain English.

Runs entirely locally on Qwen 7B via Ollama. No cloud. No data leaves the machine.

---

## Architecture

```

User query

    ↓

Router (qwen_7b) → picks system | network | security

    ↓

Agent command prompt → {"cmd": "..."}

    ↓

Executor (allowlist-gated)

    ├─ in allowlist → runs immediately

    └─ not in allowlist → confirmation dialog (user Allow/Deny)

    ↓

Truncation check (output >= 4000 chars?)

    ├─ no  → interpret → done

    └─ yes → assessor (answer | retry)

              ├─ answer → interpret the truncated output

              └─ retry  → agent proposes narrower command → loop (max 5 attempts)

    ↓

Interpreter → plain-English answer

```

**Key properties:**

- Allowlist is the safety wall. Only explicitly listed commands + args run without approval.

- Confirmation dialog gates everything else. Single-use nonces, 60s expiry.

- The assessor is a *separate model call* that decides "is this truncation fine or do we need more data" — the only place where truncation is judged rather than mechanically retried.

- Retry loop is capped at 5 attempts total.

- All state is per-request; nothing persists across queries except `CONVERSATION` (rolling 5-turn chat history).

---

## File inventory

| File | Purpose |

|---|---|

| `app.py` | Flask app. `/chat`, `/confirm`, `/clear` routes. The loop, the confirmation flow, the SSE-to-client-loop logic. |

| `agents.py` | All prompts: `_build_command_prompt`, `_build_retry_prompt`, `_build_assessment_prompt`, `_build_interpreter_prompt`. `AGENTS` dict. |

| `executor.py` | `ALLOWLISTS` dict. `execute_command()`. Subprocess runner with `shell=True`, 15s timeout, 4KB truncation. |

| `router.py` | Standalone router. `route(query)` returns `{agent, reason, raw, parse_method, fallback}`. |

| `templates/index.html` | Two-panel UI (attempts + executor on left, interpretation on right). Header with manual/auto toggle and clear button. |

| `test_executor.py` | ~60 cases for `execute_command`. |

| `test_json.py` | JSON parse reliability test (30 prompts). |

| `test_router.py` | Router accuracy test (17 cases). |

| `test_router_ambiguous.py` | Router on ambiguous queries (22 cases). |

| `test_assessment.py` | Assessor accuracy test (31 cases, 5 categories). |

| `test_dryrun.py` | Full-pipeline dry run (30 professional queries). |

| `agent_*.jsonl` | Runtime logs (per session). |

| `router_*.jsonl` | Router logs. |

| `dryrun_*.jsonl` | Dry-run logs. |

---

## Current state — what works

### Confirmed working (demo-ready)

| Query | Agent | Command | Result |

|---|---|---|---|

| "What is my real IP address?" | Network | `ipconfig` | Returns 192.168.0.197 (Wi-Fi, not VMware) |

| "Who are the administrators on this machine?" | Security | `net localgroup` | Lists groups; interpreter finds admin group |

| "What services are currently running?" | Security | `sc query state= all` | Truncated → assessor says answer → summary |

| "What is my default gateway?" | Network | `route print` | Returns 192.168.0.1 with explanation |

| "Is my internet actually working?" | Network | `ping 8.8.8.8` | Clean "yes, 37ms avg" answer |

| "Check my firewall status" | Network | `netsh advfirewall show allprofiles` | Confirmation dialog → shows 3 profiles |

| "How much RAM do I have?" | System | `systeminfo` | Truncated → assessor says answer → "16,092 MB" |

### Test suite results

- *`test_assessment.py`:** 27/31 passed (87% accuracy). Field: 15/15 (100%). List: 7/7 (100%). Ambiguous: 1/3. Multi-attempt: 4/6.

- *`test_router.py`:** 17/17 passed.

- *`test_router_ambiguous.py`:** 22/22 valid, 5 disagreements (acceptable).

- *`test_executor.py`:** 16/17 passed (one `tasklist /v` timeout — intentionally excluded from allowlist).

---

## Known limits (important for whoever picks this up)

### 1. Write commands don't work reliably

The allowlist is read-only by design. The following were tested and **all failed** for different reasons:

| Attempt | Command proposed | Failure |

|---|---|---|

| Stop spooler | `sc stop spooler` / `net start Spooler` | Access denied — needs elevation |

| Enable proxy | `netsh winhttp set proxy proxy-server=your_proxy_server:port` | Placeholder, needs admin, wrong command |

| Set env var | `set DEMO=hello` | Model picks `set` (session-local) instead of `setx` (persistent) |

| Create folder | `none` | `mkdir` explicitly excluded from allowlist |

**Root cause:** the model has a training bias toward `set`, `net start`, and other common write commands. It ignores `setx` even when the example is in the prompt. It returns `none` for `mkdir` because the rule says "return none if not in allowlist." This is a 7B limitation, not a config bug.

**To make writes work properly:** need a real design — explicit write allowlist with exact paths/args, preview before execution, undo tracking, and a write-mode toggle. "Add `setx` to the allowlist and hope" doesn't work.

### 2. No shared memory / blackboard

The three agents don't share findings. `CONVERSATION` is per-agent chat history, replayed to each agent, not a shared blackboard. The router doesn't see what other agents found. There's no "System Agent found X, Network Agent found Y, compare" flow.

### 3. No RAG

The interpreter answers from model training data. It can't look up Windows documentation for unusual errors or command outputs. It's accurate for common things (ping, ipconfig, systeminfo), less so for edge cases.

---

## What was fixed this session (chronological)

1. **Assessment layer added** — after each truncated attempt, an assessor decides `answer` or `retry`. Before this, truncation always triggered a retry, which wasted attempts on `tasklist` / `sc query` output.

2. **Shape framework for assessment** — FACT / SAMPLE / COMPARISON / DIAGNOSIS questions × KEY-VALUE / LIST / GROUPED outputs. Replaced command-specific heuristics with a general classification rule.

3. **C3 previews** — previous attempts show 200-char previews (not full outputs) to the assessor. Balance between context and prompt length.

4. **Retry prompt preserved context** — "keep adapter names, don't over-filter to a single process, keep netstat header."

5. **Interpreter rules added:**

   - Never report virtual adapter IPs (VMware, VirtualBox) as the user's IP

   - `findstr` exit 1 = no matches, not an error

   - Access denied / requires elevation → explain it clearly

   - `C$` / `ADMIN$` / `IPC$` are default shares, not "no shares"

   - Unix command failures → explain Windows equivalent

6. *`netsh advfirewall show` added to network allowlist** (confirmed working earlier)

7. *`localgroup administrators` removed** from security allowlist (French Windows uses `Administrateurs`)

8. *`setx` added to system allowlist + examples** (model still picks `set` — see limits)

9. *`use_reloader=False`** added to `app.run()` (elevation was being dropped by reloader subprocess)

10. **Router separated** from Flask into `router.py` with its own CLI + test files

---

## What to do next (prioritized)

### Immediate (if continuing this project)

**1. Use it for a week.**

Run the UI on real queries. Note what fails. Don't touch the code until you have a list of *actual* failures (not curated test cases). The 87% assessor accuracy and the 7 confirmed demo queries are good enough for daily use.

**2. Fix the interpreter's truncation honesty.**

Currently, when the visible output is truncated, the interpreter often says "all other X are..." — generalizing from a sample. It should say "in the visible sample, X, Y, Z — the rest was truncated." Add a prompt rule:

```

- If the tool output was truncated, say that your answer is based on the

  visible portion only. Do NOT say "all other X" based on a truncated sample.

```

**3. Add a "needs admin" pre-check.**

Instead of running a command and getting "Access is denied," check if it needs elevation first and either (a) skip it with a message, or (b) trigger a UAC prompt. This requires either running Flask elevated or a `runas` helper.

### Structural (real projects, in order)

**4. Blackboard.**

Create a `BLACKBOARD` dict that persists across attempts and across agents within one query:

```python

BLACKBOARD = {

    "original_query": str,

    "agents_called": [{"agent": str, "attempt": int, "command": str, "finding": str}],

    "findings_by_agent": {"system": [...], "network": [...], "security": [...]},

}

```

The router reads this to avoid repeating agents. The interpreter reads all findings to synthesize. The assessor uses it to decide "do I have enough across all agents, or one agent."

**5. RAG for Windows knowledge.**

Embed a knowledge base (Microsoft docs, your own log history, Stack Overflow snippets) into a vector store. When the interpreter needs to explain a finding or suggest a fix, retrieve relevant chunks and include them in the interpreter prompt.

**6. Write capability (properly).**

A separate "write mode" with:

- An explicit write allowlist (per command, exact args, no wildcards)

- Preview: "This will change X from Y to Z"

- Undo tracking: log the reverse command

- A separate confirmation dialog for writes (not the same as read confirmation)

---

## Critical gotchas

1. **Flask must run with `use_reloader=False`** if elevated. Otherwise the reloader subprocess inherits non-elevated privileges and write commands fail with "Access is denied."

2. **The allowlist is exact-match.** `tasklist /v` won't match `tasklist  /v` (double space). `setx DEMO hello` won't match `setx DEMO  hello`. This is intentional — but it means the model has to produce the exact string.

3. *`shell=True` is intentional.** It was enabled to allow pipes. It's safe *only because* every non-allowlisted command goes through the confirmation dialog (user sees verbatim command, approves or denies).

4. **The assessor test set is small (31 cases).** 87% on 31 cases has wide error bars. Real-world accuracy may be 75-90%. Don't over-tune against the test set.

5. **Virtual adapter pollution.** The user's machine has 5+ virtual adapters (VMware, VirtualBox, Hyper-V, WSL, Wi-Fi Direct). This is why the "never report virtual IPs as user's IP" rule exists. On a plain laptop, the problem wouldn't appear — but on any dev machine with VMs, it will.

6. **French Windows.** The user's Windows is French `Administrateurs`, `Invit‚`, `Connexion au r‚seau local`). Locale-specific command names need to be handled (e.g. `localgroup administrators` removed because French uses `Administrateurs`).

7. **Flask session state.** `CONVERSATION` is a module-level list. If Flask reloads, it's lost. `PENDING` (confirmation nonces) is also module-level and lost on reload. For a personal tool, fine. For multi-user, need session management.

8. *`sc query state= all` produces 110KB.** Always truncated. The assessor must classify it as SAMPLE + LIST → answer. If the assessor says "retry" on this, it wastes 2-3 attempts. Test: `test_assessment.py` case #2.

---

## Design decisions worth preserving

- **Router is separate from agents.** Don't merge them. The router's job is classification (4 options). The agents' jobs are command selection + interpretation. Conflating them makes both worse.

- **Assessor is a separate model call.** It's cheap (~1.5s) and it prevents the "always retry on truncation" waste. Keep it separate.

- **Interpreter is a separate model call.** The command selector outputs JSON; the interpreter outputs prose. Mixing them is a known failure mode (the model accidentally emits JSON when it should emit prose, or vice versa).

- **Prompts derived from allowlist.** `_format_allowlist_for_prompt` generates the "allowed commands" section from `executor.ALLOWLISTS`. The prompt and the policy are the same object — no drift.

- **Confirmation dialog shows verbatim command.** Not a summary, not a description. The exact string that will run.

- **Single-use nonces.** A confirmed command runs once. If the user wants to run it again, the model has to propose it again and the user has to approve again. This is intentional — a "remember my choice" feature was explicitly rejected.

---

## Where to pick up if continuing

**The most valuable thing** is to run the UI for a week and log the real failures. The curated test suites (30 assessment cases, 40 dry-run queries) have told you what they can. Real usage will surface different problems.

**The most obvious next feature** is the blackboard. It's the smallest structural change (a dict + routing updates) with the biggest behavior change (agents become a team, not a relay). You can build it without touching the allowlist, executor, or UI. It's a pure `app.py` + `agents.py` change.

**The riskiest next feature** is write capability. It changes the safety model from "allowlist is the wall" to "confirmation dialog is the wall." That's a real change and it deserves a real design — not "add `mkdir` to the allowlist and hope." The known failures `sc stop` needs elevation, `setx` gets `set`, `mkdir` returns `none`) are not bugs to be patched — they're the model and the allowlist working as designed. To make writes work, you need a different architecture (write mode, preview, undo).

**The most ambitious next feature** is RAG. It's substantial work (vector store, embedding pipeline, knowledge base curation) but it's what would make the interpreter genuinely useful for "what does this error mean" and "how do I fix X" queries. The current interpreter is good at reading output; RAG would make it good at *understanding* output.

---

## Quick reference — running the system

```cmd

cd "C:\Users\LENOVO\Desktop\agentic project"

venv\Scripts\activate

python [app.py](http://app.py)

```

Open `http://127.0.0.1:5000`.

**To run elevated (for write commands):**

```cmd

# Right-click Command Prompt → Run as administrator

cd "C:\Users\LENOVO\Desktop\agentic project"

venv\Scripts\activate

python [app.py](http://app.py)

```

**To run the test suites:**

```cmd

python test_[assessment.py](http://assessment.py)    # ~60s, 31 cases

python test_[router.py](http://router.py)        # ~10s, 17 cases

python test_[executor.py](http://executor.py)      # ~10s, 17 cases

python test_[dryrun.py](http://dryrun.py)        # ~3 min, 30 cases

```

**To inspect logs:**

```cmd

dir agent_*.jsonl /O-D

findstr "assessment" agent_<latest>.jsonl

```

---

## Final note

This is a working system. It is not a finished product. The architecture is sound — the router, the specialists, the executor, the assessor, the loop, the interpreter all do their jobs. The limits are real (write commands, no shared memory, no RAG), but they're *known* and *addressable*. The next person can pick up the code and know exactly what's there, what works, what doesn't, and why.

The most important thing to preserve: **the allowlist is the safety wall.** Everything else — the model, the prompts, the assessor, the retry loop — is built around that. Don't weaken it without a design that's at least as strong.

Good luck.