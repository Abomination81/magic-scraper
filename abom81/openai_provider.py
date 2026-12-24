"""
OpenAI-compatible ChatProvider for hcaptcha-challenger.

The 0.19.x hcaptcha-challenger only ships a Gemini provider, but its reasoners
accept any object matching the ChatProvider protocol. This adapter routes the
same image+schema calls to the OpenAI chat-completions API (strict JSON mode),
so hCaptcha solving works with an OpenAI key when no Gemini key exists.

Key resolution order (secret values never live in the repo):
  1. env ABOM81_OPENAI_API_KEY
  2. config.toml [solvers].openai_api_key
  3. macOS Keychain generic password under the SecretBridge secret id
     specified by ABOM81_SECRET_ID or config.toml [solvers].secret_id
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path
from typing import Type, TypeVar

import httpx
from pydantic import BaseModel

from abom81.config import settings

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-5.4-mini"

ResponseT = TypeVar("ResponseT", bound=BaseModel)


def _keychain_secret(secret_id: str) -> str | None:
    try:
        r = subprocess.run(
            ["security", "find-generic-password", "-a", secret_id, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    return None


def resolve_openai_key() -> str | None:
    key = os.getenv("ABOM81_OPENAI_API_KEY") or str(settings.solvers.get("openai_api_key", "") or "")
    if key:
        return key
    secret_id = os.getenv("ABOM81_SECRET_ID") or str(settings.solvers.get("secret_id", "") or "")
    return _keychain_secret(secret_id) if secret_id else None


def _image_data_url(path: Path) -> str:
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
        Path(path).suffix.lower(), "image/png"
    )
    return f"data:{mime};base64,{base64.b64encode(Path(path).read_bytes()).decode()}"


def _to_openai_schema(pydantic_model: Type[BaseModel]) -> dict:
    """
    Convert a pydantic JSON schema into an OpenAI strict json_schema payload.
    OpenAI strict mode requires additionalProperties=false on every object and
    every key present in `required`.
    """
    schema = pydantic_model.model_json_schema()
    return {
        "type": "json_schema",
        "json_schema": {
            "name": pydantic_model.__name__,
            "strict": True,
            "schema": _force_strict(schema),
        },
    }


def _force_strict(node):
    if isinstance(node, dict):
        node = {k: _force_strict(v) for k, v in node.items()}
        if node.get("type") == "object":
            node["additionalProperties"] = False
            node.setdefault("required", list(node.get("properties", {}).keys()))
        if "$ref" in node and isinstance(node["$ref"], str) and node["$ref"].startswith("#/$defs/"):
            # keep refs; defs are forced separately
            pass
        if "$defs" in node:
            node["$defs"] = {k: _force_strict(v) for k, v in node["$defs"].items()}
        return node
    if isinstance(node, list):
        return [_force_strict(v) for v in node]
    return node


class OpenAIChatProvider:
    """ChatProvider implementation backed by the OpenAI chat-completions API."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self._api_key = api_key or resolve_openai_key()
        # hcaptcha-challenger defaults are gemini-* model names; map anything
        # non-OpenAI-looking onto the configured OpenAI model.
        if model and model in {"gemini-2.5-flash", "gemini-2.5-pro"} or not model:
            self._model = os.getenv("ABOM81_OPENAI_MODEL") or DEFAULT_MODEL
        else:
            self._model = model
        self._last_content: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    async def generate_with_images(
        self,
        *,
        images,
        response_schema: Type[ResponseT],
        user_prompt: str | None = None,
        description: str | None = None,
        **kwargs,
    ) -> ResponseT:
        if not self._api_key:
            raise RuntimeError(
                "No OpenAI API key for hcaptcha-challenger. Set ABOM81_OPENAI_API_KEY "
                "or config [solvers].openai_api_key, or store it in the Keychain under the SecretBridge id."
            )

        content: list = []
        if description:
            content.append({"type": "text", "text": description})
        if user_prompt:
            content.append({"type": "text", "text": user_prompt})
        for img in images or []:
            if img and Path(img).exists():
                content.append({"type": "image_url", "image_url": {"url": _image_data_url(Path(img))}})
        if not any(part.get("type") == "image_url" for part in content):
            content.append({"type": "text", "text": "(no image was provided)"})

        body = {
            "model": self._model,
            "messages": [{"role": "user", "content": content}],
            "response_format": _to_openai_schema(response_schema),
        }

        last_err: Exception | None = None
        for attempt in range(3):
            try:
                async with httpx.AsyncClient(timeout=120) as client:
                    r = await client.post(
                        OPENAI_CHAT_URL,
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json=body,
                    )
                    r.raise_for_status()
                data = r.json()
                text = data["choices"][0]["message"]["content"]
                self._last_content = text
                return response_schema.model_validate_json(text)
            except Exception as e:  # noqa: BLE001
                last_err = e
                import asyncio
                await asyncio.sleep(2 * (attempt + 1))
        raise RuntimeError(f"OpenAI chat provider failed after retries: {last_err}")

    def cache_response(self, path: Path) -> None:
        """Mirror hcaptcha-challenger's response-caching contract."""
        if not self._last_content:
            return
        try:
            parsed = json.loads(self._last_content)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(parsed, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
