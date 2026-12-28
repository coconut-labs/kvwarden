# Show HN: KVWarden — per-tenant fairness for vLLM/SGLang without Kubernetes

> Corrected in December 2026. Earlier versions compared a FIFO run that kept its first 10 s with a KVWarden run that did not. See [CORRECTIONS C8](../../results/CORRECTIONS.md).

On one A100, Llama-3.1-8B, vLLM 0.19.1, with a flooder at 32 RPS sharing the engine with a quiet user at 1 RPS over a 300 s bench, the quiet user's p99 TTFT is **81.5 ms** under FIFO admission and **61.5 ms** with KVWarden's per-tenant token-bucket rate limit at the budget gate. Alone it is 52.4 ms. So the limit is about 1.3× better at p99, and the flooder pays with a 429 on 68% of its requests. One run per arm, first 10 s left out of each, n=310 to 311. It takes ten lines of YAML and no application code change.

KVWarden is middleware that sits on top of vLLM or SGLang and adds three things engines can't do internally: per-tenant token-bucket rate limiting, multi-model lifecycle on a single GPU, and an OpenAI-compatible HTTP API in front of multiple engines. It's aimed at teams running multi-tenant inference on a shared box (1–4 GPUs) who don't want to stand up Dynamo or llm-d. The load-bearing mechanism is the rate limit *at the budget gate* — before the engine admits the request — because vLLM's continuous batcher is tenant-blind by design, and in our runs admission caps and DRR-only reordering did not help.

What's measured: the 2-tenant run above, plus N=6 (aggregate p99 61.0 ms, 1.16× of solo), plus a Gate 2.3 Llama-3.1-70B TP=4 run where the code path runs cleanly. With short prompts at 32 RPS, FIFO was slower for the quiet user but stayed under 2× of solo, on both A100 and H100, so that is not starvation. It got worse under more pressure on an H100: at 128 RPS with 7 quiet users (180 s), the slowest one's p99 was 109.0 ms on FIFO and 52.5 ms with the bucket, against 45.0 ms solo. v0.1.5 on PyPI, ~200 unit tests, ~$24 total compute across the full experimental arc.

Repo: https://github.com/coconut-labs/kvwarden. Waitlist + launch post: https://kvwarden.org. The data I actually need is adversarial benches — run it against your own traffic, tell me where it breaks. That's worth more to me than a star.
