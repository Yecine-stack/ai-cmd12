from flask import Flask, request, jsonify, render_template
import ollama

app = Flask(__name__)

MODEL = "qwen_7b_fullGPU:latest"

# Explicit client pinned to IPv4 loopback.
# On Windows "localhost" resolves to IPv6 (::1) first, while Ollama
# listens on 127.0.0.1 (IPv4 only), causing connection failures.
client = ollama.Client(host="http://127.0.0.1:11434")


def ask_model(user_message: str) -> str:
    """
    Single, stateless call to Ollama.
    No history is kept. This is the ONE place that talks to the LLM,
    so a tool-allowlist dispatcher can be added here later.
    """
    response = client.chat(
        model=MODEL,
        messages=[
            {"role": "user", "content": user_message}
        ],
    )
    return response["message"]["content"]


@app.route("/")
def index():
	return render_template("index.html")


@app.route("/chat", methods=["POST"])
def chat():
	data = request.get_json(silent=True) or {}
	user_message = (data.get("message") or "").strip()

	if not user_message:
		return jsonify({"error": "Empty message"}), 400

	try:
		reply = ask_model(user_message)
	except Exception as e:
		return jsonify({"error": str(e)}), 500

	return jsonify({"reply": reply})


if __name__ == "__main__":
	app.run(host="127.0.0.1", port=5000, debug=True)