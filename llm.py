"""
Unified LLM client. One chat() method, multiple backends.

The rest of the app does:

	from llm import llm
	text = llm.chat(messages, tag="interpret")

and never touches a provider SDK directly. Changing backend or model is
a one-line edit in config.py.

Backends supported:
  - ollama               (local, via ollama Python client)
  - grok, openai         (OpenAI-compatible chat completions API)

Each chat() call writes one llm_call entry to the app's JSONL log via
log_entry, with normalized token counts so the logs stay comparable
across backends.
"""

import json
import time
from datetime import datetime

from config import (
	BACKEND, MODEL, TEMPERATURE, MAX_TOKENS,
	API_KEY, BASE_URL, PROMPTS_LOG_PATH,
)


# log_entry is injected by the caller's module at import time. This avoids
# a circular import: app.py sets llm.log_entry = app.log_entry after import.
log_entry = lambda entry: None


def set_logger(fn):
	"""Called by app.py at startup to wire the shared JSONL logger."""
	global log_entry
	log_entry = fn


# ---------------------------------------------------------------------------
# Prompt dump (full messages array) to llm_prompts.log
# ---------------------------------------------------------------------------

def _log_prompt(tag, messages):
	try:
		with open(PROMPTS_LOG_PATH, "a", encoding="utf-8") as f:
			f.write("=" * 80 + "\n")
			f.write("time: " + datetime.now().isoformat() + "\n")
			f.write("tag: " + str(tag) + "   backend: " + BACKEND + "   model: " + MODEL + "\n")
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


# ---------------------------------------------------------------------------
# Token-count normalization
# ---------------------------------------------------------------------------

def _normalize_ollama_usage(response):
	return {
		"prompt_tokens": response.get("prompt_eval_count"),
		"completion_tokens": response.get("eval_count"),
	}


def _normalize_openai_usage(response):
	usage = getattr(response, "usage", None)
	if usage is None:
		return {"prompt_tokens": None, "completion_tokens": None}
	return {
		"prompt_tokens": getattr(usage, "prompt_tokens", None),
		"completion_tokens": getattr(usage, "completion_tokens", None),
	}


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------

class LLMClient:

	def __init__(self):
		self._ollama_client = None
		self._openai_client = None

	# ---- Ollama -----------------------------------------------------------

	def _get_ollama_client(self):
		if self._ollama_client is None:
			import ollama
			self._ollama_client = ollama.Client(host="http://127.0.0.1:11434")
		return self._ollama_client

	def _chat_ollama(self, messages):
		client = self._get_ollama_client()
		response = client.chat(
			model=MODEL,
			messages=messages,
			options={
				"temperature": TEMPERATURE,
				"num_predict": MAX_TOKENS,
			},
		)
		text = response["message"]["content"]
		usage = _normalize_ollama_usage(response)
		return text, usage

	# ---- OpenAI-compatible (Grok + OpenAI) --------------------------------

	def _get_openai_compatible_client(self):
		if self._openai_client is None:
			from openai import OpenAI
			kwargs = {"api_key": API_KEY}
			if BASE_URL:
				kwargs["base_url"] = BASE_URL
			elif BACKEND == "grok":
				kwargs["base_url"] = "https://api.x.ai/v1"
			self._openai_client = OpenAI(**kwargs)
		return self._openai_client

	def _chat_openai_compatible(self, messages, json_mode):
		client = self._get_openai_compatible_client()
		kwargs = {
			"model": MODEL,
			"messages": messages,
			"temperature": TEMPERATURE,
			"max_tokens": MAX_TOKENS,
		}
		if json_mode:
			kwargs["response_format"] = {"type": "json_object"}
		response = client.chat.completions.create(**kwargs)
		text = response.choices[0].message.content
		usage = _normalize_openai_usage(response)
		return text, usage

	# ---- Dispatch ---------------------------------------------------------

	def chat(self, messages, tag="unknown", json_mode=False):
		_log_prompt(tag, messages)
		start = time.time()
		try:
			if BACKEND == "ollama":
				text, usage = self._chat_ollama(messages)
			elif BACKEND in ("grok", "openai"):
				text, usage = self._chat_openai_compatible(messages, json_mode)
			else:
				raise ValueError("unknown BACKEND: " + str(BACKEND))

			elapsed = round(time.time() - start, 3)
			log_entry({
				"time": datetime.now().isoformat(),
				"type": "llm_call",
				"tag": tag,
				"backend": BACKEND,
				"model": MODEL,
				"duration_s": elapsed,
				"prompt_msgs": len(messages),
				"prompt_tokens": usage.get("prompt_tokens"),
				"completion_tokens": usage.get("completion_tokens"),
			})
			return text

		except Exception as e:
			elapsed = round(time.time() - start, 3)
			log_entry({
				"time": datetime.now().isoformat(),
				"type": "llm_call",
				"tag": tag,
				"backend": BACKEND,
				"model": MODEL,
				"duration_s": elapsed,
				"error": str(e),
			})
			raise


llm = LLMClient()
