"""Private JSON-lines worker; only the parent process can access stdin/stdout."""

import base64
import contextlib
import io
import json
import os
import sys
from pathlib import Path


def _has_multimodal_content(messages):
    return any(isinstance(m.get("content"), list) for m in messages)


def _ensure_pil_available():
    try:
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        repo_root = Path(__file__).resolve().parents[4]
        for candidate in (repo_root / ".venv").glob("lib/python*/site-packages"):
            if (candidate / "PIL").is_dir() and str(candidate) not in sys.path:
                sys.path.append(str(candidate))
        try:
            from PIL import Image  # noqa: F401
            return True
        except ImportError:
            return False


def _load_multimodal_processor(base, tokenizer):
    if not _ensure_pil_available():
        return None
    from transformers import AutoProcessor

    try:
        return AutoProcessor.from_pretrained(str(base), local_files_only=True)
    except Exception:
        pass
    try:
        from transformers.models.qwen2_vl.image_processing_pil_qwen2_vl import (
            Qwen2VLImageProcessorPil,
        )
        from transformers.models.qwen3_vl.processing_qwen3_vl import Qwen3VLProcessor
        from transformers.processing_utils import ProcessorMixin

        img_proc = Qwen2VLImageProcessorPil.from_pretrained(str(base), local_files_only=True)
        orig_check = ProcessorMixin.check_argument_for_proper_class
        ProcessorMixin.check_argument_for_proper_class = lambda self, name, arg: None
        try:
            return Qwen3VLProcessor(
                image_processor=img_proc,
                tokenizer=tokenizer,
                chat_template=getattr(tokenizer, "chat_template", None),
            )
        finally:
            ProcessorMixin.check_argument_for_proper_class = orig_check
    except Exception:
        return None


def _decode_multimodal_messages(messages):
    """Convert data:image/...;base64,... URL blocks into PIL images for AutoProcessor."""
    from PIL import Image

    converted = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            converted.append(
                {
                    "role": msg.get("role", "user"),
                    "content": [{"type": "text", "text": str(content or "")}],
                }
            )
            continue
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image" and isinstance(part.get("url"), str):
                url = part["url"]
                if url.startswith("data:image/") and ";base64," in url:
                    b64 = url.split(";base64,", 1)[1]
                    img = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
                    parts.append({"type": "image", "image": img})
                    continue
            parts.append(part)
        converted.append({"role": msg.get("role", "user"), "content": parts})
    return converted


def main():
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    _ensure_pil_available()
    import torch
    from peft import PeftModel
    from transformers import AutoModelForImageTextToText, AutoTokenizer

    torch.set_num_threads(max(1, int(os.environ.get("MEMO_AGENT_CPU_THREADS", "4"))))
    root = Path(
        os.environ.get(
            "MEMO_AGENT_WEIGHTS",
            str(
                Path(__file__).resolve().parents[4]
                / ".memo-vault/model-weights-20261113"
            ),
        )
    )
    base = root / "qwen35-08b"
    requested_device = os.environ.get("MEMO_AGENT_DEVICE", "auto")
    device = (
        "cuda" if requested_device != "cpu" and torch.cuda.is_available() else "cpu"
    )
    model = None
    if device == "cuda":
        try:
            from transformers import BitsAndBytesConfig

            quantization = BitsAndBytesConfig(
                load_in_4bit=True,
                bnb_4bit_quant_type="nf4",
                bnb_4bit_compute_dtype=torch.bfloat16,
                bnb_4bit_use_double_quant=True,
            )
            model = AutoModelForImageTextToText.from_pretrained(
                str(base),
                quantization_config=quantization,
                device_map={"": "cuda:0"},
                dtype=torch.bfloat16,
                local_files_only=True,
            )
        except (torch.cuda.OutOfMemoryError, ImportError) as exc:
            print(
                f"GPU load unavailable, using CPU: {exc}", file=sys.stderr, flush=True
            )
            torch.cuda.empty_cache()
            device = "cpu"
    if device == "cpu":
        # CUDA-only kernel wrappers must not run on CPU tensors.
        from transformers.models.qwen3_5 import modeling_qwen3_5 as qwen35

        for name in (
            "causal_conv1d_fn",
            "causal_conv1d_update",
            "torch_chunk_gated_delta_rule",
            "torch_recurrent_gated_delta_rule",
        ):
            function = getattr(qwen35, name)
            setattr(qwen35, name, getattr(function, "__wrapped__", function))
        model = AutoModelForImageTextToText.from_pretrained(
            str(base), dtype=torch.float32, device_map="cpu", local_files_only=True
        )
    tokenizer = AutoTokenizer.from_pretrained(str(base), local_files_only=True)
    processor = _load_multimodal_processor(base, tokenizer)
    model = PeftModel.from_pretrained(
        model, str(root / "openhands"), adapter_name="openhands", is_trainable=False
    )
    for name in ("sweagent", "agentlab"):
        model.load_adapter(str(root / name), adapter_name=name, is_trainable=False)
    model.eval()
    mapping = {"openhands": "openhands", "swe": "sweagent", "agentlab": "agentlab"}
    for line in sys.stdin:
        try:
            req = json.loads(line)
            agent = req["agent"]
            history = req["messages"]
            if agent not in ("default", *mapping):
                raise ValueError("unknown agent")
            truncated = False
            # Bound the encoded prompt, always retaining the most recent user message.
            is_multimodal = _has_multimodal_content(history)
            if is_multimodal and processor is None:
                raise RuntimeError("当前推理环境未加载多模态 Processor，暂无法处理图片附件")
            while True:
                if is_multimodal:
                    mm_history = _decode_multimodal_messages(history)
                    inputs = processor.apply_chat_template(
                        mm_history,
                        tokenize=True,
                        add_generation_prompt=True,
                        return_tensors="pt",
                        enable_thinking=False,
                        return_dict=True,
                    )
                else:
                    inputs = tokenizer.apply_chat_template(
                        history,
                        tokenize=True,
                        add_generation_prompt=True,
                        return_tensors="pt",
                        enable_thinking=False,
                        return_dict=True,
                    )
                max_ctx = 4096 if is_multimodal else 2048
                if inputs["input_ids"].shape[-1] <= max_ctx:
                    break
                if len(history) <= 1:
                    raise ValueError("框架消息超过模型上下文预算，请缩短对话")
                if history[0]["role"] == "system":
                    if len(history) <= 2:
                        raise ValueError("框架消息超过模型上下文预算，请缩短对话")
                    history = (
                        [history[0], *history[3:]]
                        if len(history) > 3
                        else [history[0], history[-1]]
                    )
                else:
                    history = history[2:] if len(history) > 2 else history[-1:]
                truncated = True
            inputs = inputs.to(device)
            if agent != "default":
                model.set_adapter(mapping[agent])
            ctx = (
                model.disable_adapter()
                if agent == "default"
                else contextlib.nullcontext()
            )
            with ctx, torch.inference_mode():
                result = model.generate(
                    **inputs,
                    max_new_tokens=int(
                        os.environ.get("MEMO_AGENT_MAX_NEW_TOKENS", "256")
                    ),
                    do_sample=False,
                    pad_token_id=tokenizer.pad_token_id,
                )
            text = tokenizer.decode(
                result[0, inputs["input_ids"].shape[-1] :], skip_special_tokens=True
            )
            if truncated:
                text = "（对话较长，已省略较早的上下文。）\n\n" + text
            print(
                json.dumps(
                    {"text": text, "agent": agent, "device": device}, ensure_ascii=False
                ),
                flush=True,
            )
        except Exception as exc:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
