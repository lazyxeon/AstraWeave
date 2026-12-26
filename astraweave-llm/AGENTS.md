# astraweave-llm agent rules

Nested under the root [`AGENTS.md`](../AGENTS.md). This file holds the exact rules behind the root "Local LLMs only" ⛔. It does not relax it.

- `loopback_model_url` replaces a userinfo URL with `http://127.0.0.1:11434` before the `allow_remote` branch.
- When `require_kept_model_url` would rewrite the URL, the constructor returns `Err` before the struct exists, so `LocalHttpClient` and `RemoteEmbeddingClient` (in `astraweave-embeddings`) store an API key only for a URL that helper keeps.
- `loopback_http_client` sets `no_proxy`, follows a redirect only when `is_loopback_http_url` accepts the next hop, and pins `localhost` and `localhost.` to `127.0.0.1` (the URL port stays).
- `probe_ollama_tags` in `examples/llm_integration` builds its client with `build_model_client`.
- New model HTTP code uses `require_kept_model_url` and `build_model_client`.
- `allowing_remote` keeps a non-loopback URL that has no userinfo on reqwest's default client.
- Model HTTP tests need `--features ollama`; CI runs them in the Model HTTP tests step of `.github/workflows/ci.yml`. Run the lines there that cover the code you change.
