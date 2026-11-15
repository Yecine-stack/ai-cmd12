"""
Per-agent retrieval over the examples_*.json datasets.

Each dataset is a list of documents:
  {
	"id": str,
	"queries": [str, ...],   # paraphrase variants, used for matching
	"command": str,
	"risk": "read" | "write" | "admin" | "none",
	"note": str
  }

Retrieval is lexical (BM25-style) over the "queries" field plus the "id".
This is deliberate: the datasets are small (10-15 docs each) and the
query variants are hand-written paraphrases, so lexical matching is more
accurate than embeddings at this scale, and it needs no model call.

Usage:
  from rag import retrieve, retrieve_for_agent, load_all

  # Top 3 documents for a query, from one agent's dataset
  docs = retrieve_for_agent("network", "what dns servers am i using", k=3)

  # Top 3 from all three datasets, each tagged with its agent
  docs = retrieve("what dns servers am i using", k=3)
"""

import json
import math
import os
import re


DATASETS = {
	"system":   "examples_system.json",
	"network":  "examples_network.json",
	"security": "examples_security.json",
}

# BM25 parameters. k1 controls term-frequency saturation, b controls
# length normalization. The defaults are the standard ones and work fine
# for short documents like these.
BM25_K1 = 1.5
BM25_B = 0.75


_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text):
	"""Lowercase, split on non-alphanumeric, drop empties."""
	return _TOKEN_RE.findall((text or "").lower())


def _doc_text(doc):
	"""
	The searchable text for a document: its id (split on '-' and '_')
	plus every paraphrase variant. We do NOT include the command or the
	note, because those contain vocabulary the user is unlikely to type.
	"""
	parts = []
	parts.append(doc.get("id", "").replace("-", " ").replace("_", " "))
	for q in doc.get("queries", []):
		parts.append(q)
	return " ".join(parts)


def _load_dataset(path):
	with open(path, "r", encoding="utf-8") as f:
		return json.load(f)


def load_all(base_dir=None):
	"""
	Load all three datasets. Returns {agent: [docs]}.
	Raises FileNotFoundError if a dataset is missing.
	"""
	base = base_dir or os.path.dirname(os.path.abspath(__file__))
	out = {}
	for agent, filename in DATASETS.items():
		path = os.path.join(base, filename)
		out[agent] = _load_dataset(path)
	return out


class _BM25Index:
	"""
	Minimal BM25 index over a list of documents. Each document is
	tokenized once at build time; scoring is O(query terms * docs).
	"""

	def __init__(self, docs):
		self.docs = docs
		self.doc_tokens = [_tokenize(_doc_text(d)) for d in docs]
		self.doc_len = [len(t) for t in self.doc_tokens]
		self.avg_len = (sum(self.doc_len) / len(self.doc_len)) if self.doc_len else 0.0

		# Document frequency per term, and the inverted index term -> [doc_idx]
		self.df = {}
		self.inverted = {}
		for idx, tokens in enumerate(self.doc_tokens):
			seen = set(tokens)
			for term in seen:
				self.df[term] = self.df.get(term, 0) + 1
				self.inverted.setdefault(term, []).append(idx)

		self.N = len(docs)

	def _idf(self, term):
		# BM25 idf with the +0.5 smoothing. Terms not in any doc get 0.
		df = self.df.get(term, 0)
		if df == 0:
			return 0.0
		return math.log(1.0 + (self.N - df + 0.5) / (df + 0.5))

	def score(self, query):
		"""Return a list of (doc_idx, score) sorted by descending score."""
		q_terms = _tokenize(query)
		if not q_terms:
			return []
		scores = [0.0] * self.N
		for term in q_terms:
			idf = self._idf(term)
			if idf == 0.0:
				continue
			for idx in self.inverted.get(term, []):
				tf = self.doc_tokens[idx].count(term)
				denom = tf + BM25_K1 * (1 - BM25_B + BM25_B * self.doc_len[idx] / (self.avg_len or 1.0))
				scores[idx] += idf * (tf * (BM25_K1 + 1)) / (denom or 1.0)
		ranked = [(i, s) for i, s in enumerate(scores) if s > 0]
		ranked.sort(key=lambda x: x[1], reverse=True)
		return ranked


_INDEX_CACHE = {}


def _get_index(agent):
	if agent in _INDEX_CACHE:
		return _INDEX_CACHE[agent]
	docs = _load_dataset(DATASETS[agent])
	index = _BM25Index(docs)
	_INDEX_CACHE[agent] = (index, docs)
	return _INDEX_CACHE[agent]


def retrieve_for_agent(agent, query, k=3, min_score=0.1):
	"""
	Retrieve the top-k documents from ONE agent's dataset.
	Returns a list of dicts (the original doc dicts, unchanged).
	Documents with a score below min_score are dropped.
	"""
	if agent not in DATASETS:
		return []
	index, docs = _get_index(agent)
	ranked = index.score(query)
	out = []
	for idx, score in ranked[:k]:
		if score < min_score:
			break
		out.append(docs[idx])
	return out


def retrieve(query, k=3, min_score=0.1):
	"""
	Retrieve the top-k documents across ALL three datasets, each tagged
	with its source agent under the key "_agent".
	"""
	pool = []
	for agent in DATASETS:
		for doc in retrieve_for_agent(agent, query, k=k * 2, min_score=min_score):
			tagged = dict(doc)
			tagged["_agent"] = agent
			pool.append(tagged)
	# Re-score the pooled docs to rank across agents fairly.
	pool_index = _BM25Index(pool)
	ranked = pool_index.score(query)
	out = []
	for idx, score in ranked[:k]:
		if score < min_score:
			break
		out.append(pool[idx])
	return out


def format_for_prompt(docs):
	"""
	Render retrieved documents as a compact block suitable for injection
	into the command prompt. Only the fields the model needs: command,
	risk, and a one-line note.
	"""
	if not docs:
		return ""
	lines = ["Reference material (use if relevant):"]
	for d in docs:
		agent = d.get("_agent")
		prefix = ("[" + agent + "] ") if agent else ""
		lines.append(
			prefix + "command: " + (d.get("command") or "")
			+ "  |  risk: " + (d.get("risk") or "")
			+ "  |  " + (d.get("note") or "")
		)
	return "\n".join(lines)


def _main():
	import sys
	if len(sys.argv) < 2:
		print("usage: python rag.py \"<query>\"")
		return
	query = " ".join(sys.argv[1:]).strip()
	print("query:", query)
	print("")
	for agent in DATASETS:
		print("--- " + agent + " ---")
		docs = retrieve_for_agent(agent, query, k=3)
		if not docs:
			print("  (no match)")
		for d in docs:
			print("  " + d["id"] + "  ->  " + d["command"])
		print("")
	print("--- cross-agent ---")
	for d in retrieve(query, k=3):
		print("  [" + d["_agent"] + "] " + d["id"] + "  ->  " + d["command"])


if __name__ == "__main__":
	_main()
