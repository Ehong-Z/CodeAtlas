"""Select a wire protocol without contacting the configured endpoint."""

def model_adapter_type(protocol):
    if protocol == "openai_chat":
        from app.runtime.model import OpenAICompatibleModel
        return OpenAICompatibleModel
    if protocol == "openai_responses":
        from app.runtime.responses_model import OpenAIResponsesModel
        return OpenAIResponsesModel
    if protocol in {"anthropic_messages", "gemini"}:
        from app.runtime.native_models import AnthropicMessagesModel, GeminiModel
        return AnthropicMessagesModel if protocol == "anthropic_messages" else GeminiModel
    raise ValueError("CODEATLAS_MODEL_PROTOCOL")
