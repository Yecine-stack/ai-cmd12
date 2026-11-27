"""
Single point of configuration for the whole app.

CHANGE MODEL OR BACKEND HERE. Nothing else needs to change.

  BACKEND = "ollama"        -> local Ollama (default)
  BACKEND = "grok"          -> xAI Grok API (needs LLM_API_KEY)
  BACKEND = "openai"        -> OpenAI API (needs LLM_API_KEY)

When BACKEND is not "ollama", set the LLM_API_KEY environment variable
before starting the app. LLM_BASE_URL is optional; if empty, the client
uses the provider's default URL.
"""

import os

# ---- Backend and model ----------------------------------------------------
BACKEND = "ollama"
MODEL = "qwen_7b_fullGPU:latest"

# ---- Generation parameters ------------------------------------------------
TEMPERATURE = 0.3
MAX_TOKENS = 400

# ---- Cloud credentials (ignored when BACKEND == "ollama") -----------------
API_KEY = os.environ.get("LLM_API_KEY", "")
BASE_URL = os.environ.get("LLM_BASE_URL", "")

# ---- Prompt log path (full prompts dumped here for inspection) ------------
PROMPTS_LOG_PATH = "llm_prompts.log"
