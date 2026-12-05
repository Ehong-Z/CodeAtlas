"""Select a wire protocol without contacting the configured endpoint."""

def model_adapter_type(protocol):
    if protocol == "openai_chat":
        from app.models.model import OpenAICompatibleModel
        return OpenAICompatibleModel
    if protocol == "openai_responses":
        from app.models.responses_model import OpenAIResponsesModel
        return OpenAIResponsesModel
    if protocol in {"anthropic_messages", "gemini"}:
        from app.models.native_models import AnthropicMessagesModel, GeminiModel
        return AnthropicMessagesModel if protocol == "anthropic_messages" else GeminiModel
    raise ValueError("CODEATLAS_MODEL_PROTOCOL")
