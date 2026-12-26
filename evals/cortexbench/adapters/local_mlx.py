"""可选的离线 MLX 适配器。只加载给定本地目录，线上 CI 不需要 MLX。"""
from __future__ import annotations

from importlib.metadata import version
from pathlib import Path

from evals.cortexbench.adapters.live_llm import LLMCallOutcome, parse_structured_json


class LocalMLXClient:
    provider = "mlx-local"

    def __init__(self, path: Path):
        import mlx_lm

        location = path.expanduser().resolve(strict=True)
        if not location.is_dir() or not (location / "config.json").is_file():
            raise ValueError("需要已缓存的本地 MLX 模型目录")
        self.model_name = location.name
        if location.parent.name == "snapshots":
            self.model_name = location.parents[1].name.removeprefix("models--").replace("--", "/") + "@" + location.name
        self.versions = {name: version(name) for name in ("mlx", "mlx-lm", "transformers")}
        self.model, self.tokenizer = mlx_lm.load(str(location))

    async def complete_json(
        self, *, system_prompt: str, user_prompt: str, max_tokens: int = 96, temperature: float = 0.0,
    ) -> LLMCallOutcome:
        import mlx_lm
        from mlx_lm.sample_utils import make_sampler

        prompt = self.tokenizer.apply_chat_template(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
            tokenize=True, add_generation_prompt=True,
        )
        if hasattr(prompt, "input_ids"):
            prompt = prompt.input_ids
        if len(prompt) + max_tokens > 1024:
            raise ValueError("单次请求超出 1024 token 的对照组预算")
        text = []
        last = None
        for chunk in mlx_lm.stream_generate(
            self.model, self.tokenizer, prompt=prompt, max_tokens=max_tokens, sampler=make_sampler(temp=temperature),
        ):
            text.append(chunk.text)
            last = chunk
        if last is None:
            raise RuntimeError("本地模型未返回结果")
        raw = "".join(text)
        return LLMCallOutcome(
            raw, parse_structured_json(raw), last.prompt_tokens, 0, last.generation_tokens, 0.0,
        )
