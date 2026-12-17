from __future__ import annotations

import base64
import json
import logging
import os
import random
import socket
import urllib.error
import urllib.request
from typing import Any

from .base import BaseProvider, ChatRequest, ChatResponse


logger = logging.getLogger(__name__)


class GeminiTransientError(RuntimeError):
    """A temporary Gemini failure that should not be retried with another key."""


def _http_json(
    url: str,
    payload: dict,
    headers: dict,
    timeout: int = 25,
) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")

        return json.loads(body)

    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        if exc.code == 503:
            raise GeminiTransientError(
                f"Gemini HTTP 503: {body[:3000]}"
            ) from exc

        raise RuntimeError(
            f"Gemini HTTP {exc.code}: {body[:3000]}"
        ) from exc

    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise GeminiTransientError(
                f"Gemini request timed out after {timeout}s"
            ) from exc
        raise RuntimeError(
            f"Gemini connection error: {exc.reason}"
        ) from exc

    except socket.timeout as exc:
        raise GeminiTransientError(
            f"Gemini request timed out after {timeout}s"
        ) from exc

    except TimeoutError as exc:
        raise GeminiTransientError(
            f"Gemini request timed out after {timeout}s"
        ) from exc

    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Gemini returned invalid JSON: {exc}"
        ) from exc


class GeminiProvider(BaseProvider):
    name = "gemini"
    supports_vision = True
    supports_tools = True

    def __init__(self):
        self.model = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
        self.fallback_model = os.getenv(
            "GEMINI_FALLBACK_MODEL",
            "gemini-3.5-flash-lite",
        ).strip()
        self.timeout = min(
            max(int(os.getenv("GEMINI_REQUEST_TIMEOUT", "25")), 1),
            120,
        )

    def _keys(self) -> list[str]:
        preferred = [
            value
            for key, value in sorted(os.environ.items())
            if key.startswith("GEMINI_API_KEY_") and value
        ]

        if preferred:
            return preferred

        return [
            os.environ[name]
            for name in ("API_KEY1", "API_KEY2")
            if os.environ.get(name)
        ]

    def is_configured(self) -> bool:
        return bool(self._keys())

    def _parts_from_message(
        self,
        message: dict,
        attachments: list | None = None,
    ) -> list[dict]:
        parts: list[dict] = []

        text = message.get("content") or message.get("text") or ""

        if text:
            parts.append({"text": text})

        for attachment in attachments or []:
            if not attachment.mime_type.startswith("image/"):
                continue

            parts.append({
                "inline_data": {
                    "mime_type": attachment.mime_type,
                    "data": base64.b64encode(
                        attachment.data
                    ).decode("ascii"),
                }
            })

        return parts or [{"text": ""}]

    def generate(self, request: ChatRequest) -> ChatResponse:
        keys = self._keys()

        if not keys:
            raise RuntimeError("Gemini API is not configured")

        ordered_keys = random.sample(keys, len(keys))
        try:
            return self._generate_with_model(request, self.model, ordered_keys)
        except GeminiTransientError as primary_error:
            if not self.fallback_model or self.fallback_model == self.model:
                raise

            logger.warning(
                "Gemini primary model unavailable; trying fallback: primary=%s fallback=%s",
                self.model,
                self.fallback_model,
            )
            try:
                return self._generate_with_model(
                    request,
                    self.fallback_model,
                    ordered_keys,
                )
            except Exception as fallback_error:
                raise RuntimeError(
                    f"Gemini primary model {self.model} failed: {primary_error}; "
                    f"fallback model {self.fallback_model} failed: {fallback_error}"
                ) from fallback_error

    def _generate_with_model(
        self,
        request: ChatRequest,
        model: str,
        keys: list[str],
    ) -> ChatResponse:
        contents = []

        for message in request.messages:
            role = message.get("role", "user")

            gemini_role = (
                "user"
                if role == "user"
                else "model"
            )

            if message.get("parts"):
                contents.append({
                    "role": gemini_role,
                    "parts": message["parts"],
                })
            else:
                attachments = (
                    request.attachments
                    if (
                        role == "user"
                        and message is request.messages[-1]
                    )
                    else []
                )

                contents.append({
                    "role": gemini_role,
                    "parts": self._parts_from_message(
                        message,
                        attachments,
                    ),
                })

        payload: dict[str, Any] = {
            "systemInstruction": {
                "parts": [
                    {
                        "text": request.system_prompt
                    }
                ]
            },
            "contents": contents,
            "generationConfig": {
                "temperature": request.temperature,
                "maxOutputTokens": request.max_tokens,
            },
        }

        if request.tools and self.supports_tools:
            payload["tools"] = [
                {
                    "functionDeclarations": (
                        tool.get("functionDeclarations")
                        or tool.get("function_declarations")
                        or []
                    )
                }
                for tool in request.tools
            ]

        errors = []

        for key_index, key in enumerate(keys, start=1):
            url = (
                "https://generativelanguage.googleapis.com/"
                f"v1beta/models/{model}:generateContent"
                f"?key={key}"
            )

            try:
                logger.info(
                    "Gemini request started: model=%s key=%s/%s messages=%s tools=%s",
                    model,
                    key_index,
                    len(keys),
                    len(contents),
                    bool(request.tools),
                )

                raw = _http_json(
                    url,
                    payload,
                    {"Content-Type": "application/json"},
                    self.timeout,
                )

                candidates = raw.get("candidates") or []

                if not candidates:
                    prompt_feedback = raw.get("promptFeedback", {})
                    block_reason = prompt_feedback.get("blockReason")
                    usage = raw.get("usageMetadata") or {}
                    logger.warning(
                        "Gemini response has no candidates: model=%s finish_reason=NO_CANDIDATES block_reason=%s tool_calls=0 input_tokens=%s output_tokens=%s",
                        model,
                        block_reason or "unknown",
                        usage.get("promptTokenCount", 0),
                        usage.get("candidatesTokenCount", 0),
                    )
                    raise RuntimeError(
                        "Gemini returned no candidates"
                        + (f": {block_reason}" if block_reason else "")
                    )

                candidate = candidates[0]
                parts = (candidate.get("content") or {}).get("parts") or []
                finish_reason = candidate.get("finishReason", "UNKNOWN")

                text = "".join(
                    part.get("text", "")
                    for part in parts
                    if isinstance(part, dict)
                ).strip()

                tool_calls = []
                for part in parts:
                    function_call = (
                        part.get("functionCall")
                        if isinstance(part, dict)
                        else None
                    )
                    if not isinstance(function_call, dict):
                        continue
                    args = function_call.get("args", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except json.JSONDecodeError:
                            pass
                    call = {
                        "name": function_call.get("name"),
                        "args": args,
                    }
                    if function_call.get("id"):
                        call["id"] = function_call["id"]
                    tool_calls.append(call)

                usage = raw.get("usageMetadata") or {}
                logger.info(
                    "Gemini response received: model=%s finish_reason=%s tool_calls=%s input_tokens=%s output_tokens=%s",
                    model,
                    finish_reason,
                    len(tool_calls),
                    usage.get("promptTokenCount", 0),
                    usage.get("candidatesTokenCount", 0),
                )

                if finish_reason == "MAX_TOKENS":
                    raise RuntimeError(
                        "Gemini response is incomplete: MAX_TOKENS"
                    )
                if finish_reason in {
                    "SAFETY",
                    "RECITATION",
                    "BLOCKLIST",
                    "PROHIBITED_CONTENT",
                    "SPII",
                    "IMAGE_SAFETY",
                    "MALFORMED_FUNCTION_CALL",
                }:
                    raise RuntimeError(
                        f"Gemini response was blocked: {finish_reason}"
                    )
                if finish_reason != "STOP":
                    raise RuntimeError(
                        f"Gemini ended with unsupported finish reason: {finish_reason}"
                    )
                if not text and not tool_calls:
                    raise RuntimeError(
                        f"Gemini returned no text or function calls: {finish_reason}"
                    )

                return ChatResponse(
                    text=text,
                    model=model,
                    provider=self.name,
                    raw=raw,
                    input_tokens=usage.get(
                        "promptTokenCount",
                        0,
                    ),
                    output_tokens=usage.get(
                        "candidatesTokenCount",
                        0,
                    ),
                    tool_calls=tool_calls,
                )

            except Exception as exc:
                error_message = str(exc)
                for api_key in keys:
                    error_message = error_message.replace(
                        api_key,
                        "[REDACTED]",
                    )

                if isinstance(exc, GeminiTransientError):
                    logger.error(
                        "Gemini temporary request failure: model=%s reason=%s",
                        model,
                        error_message,
                    )
                    raise GeminiTransientError(error_message) from exc

                errors.append(error_message)

                logger.error(
                    "Gemini request failed: model=%s key=%s/%s error=%s",
                    model,
                    key_index,
                    len(keys),
                    error_message,
                )

        raise RuntimeError(
            f"Gemini request failed for {model}: "
            + "; ".join(errors[-2:])
        )


class OpenAIProvider(BaseProvider):
    name = "openai"
    supports_vision = True
    supports_tools = False

    def __init__(self):
        self.api_key = os.getenv("OPENAI_API_KEY", "")
        self.model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.base_url = os.getenv(
            "OPENAI_BASE_URL",
            "https://api.openai.com/v1",
        ).rstrip("/")
        self.timeout = int(
            os.getenv("OPENAI_REQUEST_TIMEOUT", "30")
        )

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def generate(self, request: ChatRequest) -> ChatResponse:
        if not self.api_key:
            raise RuntimeError(
                "OpenAI API is not configured"
            )

        messages = [
            {
                "role": "system",
                "content": request.system_prompt,
            }
        ]

        for msg in request.messages:
            role = (
                "assistant"
                if msg.get("role") in ("assistant", "model")
                else "user"
            )

            content = (
                msg.get("content")
                or msg.get("text")
                or ""
            )

            if (
                role == "user"
                and request.attachments
                and msg is request.messages[-1]
            ):
                parts: list[dict] = [
                    {
                        "type": "text",
                        "text": content,
                    }
                ]

                for attachment in request.attachments:
                    if attachment.mime_type.startswith("image/"):
                        b64 = base64.b64encode(
                            attachment.data
                        ).decode("ascii")

                        parts.append({
                            "type": "image_url",
                            "image_url": {
                                "url": (
                                    f"data:{attachment.mime_type};"
                                    f"base64,{b64}"
                                )
                            },
                        })
                    else:
                        parts[0]["text"] += (
                            f"\n\n[ملف مرفق: "
                            f"{attachment.filename} — "
                            f"النوع {attachment.mime_type}]"
                        )

                messages.append({
                    "role": role,
                    "content": parts,
                })

            else:
                messages.append({
                    "role": role,
                    "content": content,
                })

        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": request.temperature,
            "max_tokens": request.max_tokens,
        }

        raw = _http_json(
            f"{self.base_url}/chat/completions",
            payload,
            {
                "Content-Type": "application/json",
                "Authorization": (
                    f"Bearer {self.api_key}"
                ),
            },
            self.timeout,
        )

        choice = raw.get("choices", [{}])[0]

        text = (
            (choice.get("message") or {}).get("content")
            or ""
        )

        usage = raw.get("usage") or {}

        return ChatResponse(
            text=text.strip(),
            model=self.model,
            provider=self.name,
            raw=raw,
            input_tokens=usage.get(
                "prompt_tokens",
                0,
            ),
            output_tokens=usage.get(
                "completion_tokens",
                0,
            ),
        )


class AnthropicProvider(BaseProvider):
    name = "anthropic"
    supports_vision = True
    supports_tools = False

    def __init__(self):
        self.api_key = os.getenv(
            "ANTHROPIC_API_KEY",
            "",
        )
        self.model = os.getenv(
            "ANTHROPIC_MODEL",
            "claude-3-5-haiku-latest",
        )
        self.timeout = int(
            os.getenv(
                "ANTHROPIC_REQUEST_TIMEOUT",
                "30",
            )
        )

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def generate(self, request: ChatRequest) -> ChatResponse:
        if not self.api_key:
            raise RuntimeError(
                "Anthropic API is not configured"
            )

        messages = []

        for msg in request.messages:
            role = (
                "assistant"
                if msg.get("role") in ("assistant", "model")
                else "user"
            )

            content = (
                msg.get("content")
                or msg.get("text")
                or ""
            )

            if (
                role == "user"
                and request.attachments
                and msg is request.messages[-1]
            ):
                parts: list[dict] = [
                    {
                        "type": "text",
                        "text": content,
                    }
                ]

                for attachment in request.attachments:
                    if attachment.mime_type.startswith("image/"):
                        parts.append({
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": attachment.mime_type,
                                "data": base64.b64encode(
                                    attachment.data
                                ).decode("ascii"),
                            },
                        })
                    else:
                        parts[0]["text"] += (
                            f"\n\n[ملف مرفق: "
                            f"{attachment.filename}]"
                        )

                messages.append({
                    "role": role,
                    "content": parts,
                })

            else:
                messages.append({
                    "role": role,
                    "content": content,
                })

        payload = {
            "model": self.model,
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "system": request.system_prompt,
            "messages": messages,
        }

        raw = _http_json(
            "https://api.anthropic.com/v1/messages",
            payload,
            {
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            self.timeout,
        )

        blocks = raw.get("content") or []

        text = "".join(
            block.get("text", "")
            for block in blocks
            if block.get("type") == "text"
        ).strip()

        usage = raw.get("usage") or {}

        return ChatResponse(
            text=text,
            model=self.model,
            provider=self.name,
            raw=raw,
            input_tokens=usage.get(
                "input_tokens",
                0,
            ),
            output_tokens=usage.get(
                "output_tokens",
                0,
            ),
        )