# Source before running the server or the index check for the FineART eval:
#   source evals/fineart/openrouter_env.sh
# Uses the OpenRouter key already in .env (the commented AGENT_API_KEY line) without
# copying it anywhere. Environment variables override .env in pydantic-settings.
_ORK=$(grep -m1 -E '^#[[:space:]]*AGENT_API_KEY=sk-or-' "$(git rev-parse --show-toplevel)/.env" | sed -E 's/^#[[:space:]]*AGENT_API_KEY=//')
export AGENT_BASE_URL=https://openrouter.ai/api/v1 AGENT_API_KEY=$_ORK AGENT_MODEL=deepseek/deepseek-v4.1-flash
# Pixel tools and roll-ups need a vision model; DeepSeek V4.1 Flash is text-only.
export LLM_BASE_URL=https://openrouter.ai/api/v1 LLM_API_KEY=$_ORK LLM_MODEL=qwen/qwen3.5-27b
export EMBEDDING_PROVIDER=openai EMBEDDING_BASE_URL=https://openrouter.ai/api/v1 EMBEDDING_API_KEY=$_ORK
export EMBEDDING_MODEL=google/gemini-embedding-2 EMBEDDING_DIMENSION=1536
export SANDBOX_BACKEND=inprocess TRANSCRIBER=none INGEST_CONCURRENCY=6 INDEX_CONCURRENCY=6
# A separate SQLite index (real BM25) for the eval, so it never mixes with other sessions.
export INDEX_BACKEND=sqlite INDEX_SQLITE_PATH="$(git rev-parse --show-toplevel)/evals/fineart/runs/index.sqlite"
unset _ORK
# Tempora-1 on Modal (video-chunker app), read from that repo's .env.
_VC="$(git rev-parse --show-toplevel)/../video-chunker/.env"
export SEGMENTER_BASE_URL=$(grep -m1 '^VC_MODAL_URL=' "$_VC" | cut -d= -f2-)
export SEGMENTER_API_KEY=$(grep -m1 '^VC_MODAL_API_TOKEN=' "$_VC" | cut -d= -f2-)
export SEGMENTER_CONCURRENCY=4
unset _VC
