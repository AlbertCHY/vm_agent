"""共用 Gemini Chat Model 工廠 (Supervisor 與各子圖共用同一份設定)"""
from functools import lru_cache
from typing import Any, Iterator, Optional

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_google_genai import ChatGoogleGenerativeAI

import config
from core.privacy import get_privacy_masker


def _mask_message_for_llm(msg: BaseMessage) -> BaseMessage:
    """僅遮罩送往 Gemini 的 System/Human/Tool 訊息；絕不改動 AIMessage (保留 thought_signature)"""
    if isinstance(msg, AIMessage):
        return msg
    masker = get_privacy_masker()
    if not masker.enabled:
        return msg
    content = msg.content
    if isinstance(content, str):
        masked = masker.mask_text(content)
        return msg.model_copy(update={"content": masked}) if masked != content else msg
    if isinstance(content, list):
        changed = False
        new_blocks: list[Any] = []
        for block in content:
            if isinstance(block, str):
                m = masker.mask_text(block)
                changed = changed or (m != block)
                new_blocks.append(m)
            elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                orig_t = block["text"]
                m = masker.mask_text(orig_t)
                if m != orig_t:
                    changed = True
                    new_blocks.append({**block, "text": m})
                else:
                    new_blocks.append(block)
            else:
                new_blocks.append(block)
        return msg.model_copy(update={"content": new_blocks}) if changed else msg
    return msg


class MaskingChatGoogleGenerativeAI(ChatGoogleGenerativeAI):
    """在呼叫 Gemini API 前統一對非 AIMessage 套用本機假名化遮罩"""

    @staticmethod
    def _mask_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
        masker = get_privacy_masker()
        if not masker.enabled:
            return messages
        return [_mask_message_for_llm(m) for m in messages]

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> ChatResult:
        return super()._generate(
            self._mask_messages(messages),
            stop=stop,
            run_manager=run_manager,
            **kwargs,
        )

    def _stream(
        self,
        messages: list[BaseMessage],
        stop: Optional[list[str]] = None,
        run_manager: Optional[CallbackManagerForLLMRun] = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        return super()._stream(
            self._mask_messages(messages),
            stop=stop,
            run_manager=run_manager,
            **kwargs,
        )


@lru_cache(maxsize=4)
def get_llm(model: str | None = None, temperature: float | None = None) -> ChatGoogleGenerativeAI:
    kwargs: dict[str, Any] = {
        "model": model or config.GEMINI_MODEL,
        "google_api_key": config.GOOGLE_API_KEY,
        "include_thoughts": config.SHOW_AGENT_THOUGHTS,
    }
    if temperature is not None:
        kwargs["temperature"] = temperature
    if config.PRIVACY_MASK_ENABLED:
        return MaskingChatGoogleGenerativeAI(**kwargs)
    return ChatGoogleGenerativeAI(**kwargs)
