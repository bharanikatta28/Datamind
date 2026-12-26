"""Choose the LLM provider from environment variables, with optional fallback.

LLM_PROVIDER=gemini|groq            main provider (default gemini)
LLM_FALLBACK_PROVIDER=groq|gemini   tried only if the main provider raises an error

Privacy is unchanged by the provider choice: agents send questions and schema
metadata only, never database rows, so a fallback receives the same safe prompt.
Logs record the provider name and error type, never prompts or answers."""
import logging
import time

logger = logging.getLogger(__name__)

PROVIDERS = ("gemini", "groq")


class LLMUnavailable(RuntimeError):
    """Every configured provider failed."""


class FailoverLLM:
    """Offers the two calls the agents use (invoke, with_structured_output) over a provider list."""

    def __init__(self, models):
        if not models:
            raise ValueError("At least one LLM provider is required")
        self.models = list(models)
        self.resting = {}

    def invoke(self, *args, **kwargs):
        failures = []
        now = time.monotonic()
        ready = [m for m in self.models if self.resting.get(m[0], 0) <= now]
        for name, model in ready or self.models:
            call_started = time.perf_counter()
            try:
                result = model.invoke(*args, **kwargs)
                logger.info("LLM provider %s completed in %.3fs", name, time.perf_counter() - call_started)
                return result
            except Exception as error:
                logger.warning("LLM provider %s failed after %.3fs (%s)",
                               name, time.perf_counter() - call_started, type(error).__name__)
                failures.append((name, error))
                text = f"{type(error).__name__} {error}".lower()
                if any(word in text for word in ("429", "ratelimit", "rate_limit", "quota")):
                    self.resting[name] = time.monotonic() + 60
        if len(failures) == 1:
            raise failures[0][1]
        names = ", ".join(f"{n}: {type(e).__name__}" for n, e in failures)
        raise LLMUnavailable(f"All LLM providers failed ({names}).") from failures[-1][1]

    def with_structured_output(self, schema, **kwargs):
        return FailoverLLM([(n, m.with_structured_output(schema, **kwargs)) for n, m in self.models])


def _gemini(env):
    key = env.get("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY is missing")
    from langchain_google_genai import ChatGoogleGenerativeAI
    return ChatGoogleGenerativeAI(model=env.get("GEMINI_MODEL", "gemini-3.5-flash-lite"), google_api_key=key,
                                  timeout=30, max_retries=1)


DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
RETIRED_GROQ_MODELS = {
    "llama-3.3-70b-versatile", "llama-3.1-8b-instant", "llama-3.1-70b-versatile",
    "llama3-70b-8192", "llama3-8b-8192", "mixtral-8x7b-32768", "qwen/qwen3-32b",
    "qwen/qwen3.6-27b", "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
}


class GroqModel:
    """ChatGroq that asks for JSON-schema output, which gpt-oss follows better than tool calls."""

    def __init__(self, chat):
        self.chat = chat

    def invoke(self, *args, **kwargs):
        return self.chat.invoke(*args, **kwargs)

    def with_structured_output(self, schema, **kwargs):
        kwargs.setdefault("method", "json_schema")
        return self.chat.with_structured_output(schema, **kwargs)


def _groq(env):
    key = env.get("GROQ_API_KEY")
    if not key:
        raise ValueError("GROQ_API_KEY is missing")
    try:
        from langchain_groq import ChatGroq
    except ImportError as error:
        raise ValueError("Install langchain-groq to use the Groq provider") from error
    model = (env.get("GROQ_MODEL") or "").strip() or DEFAULT_GROQ_MODEL
    if model in RETIRED_GROQ_MODELS:
        logger.warning("Groq model %s is retired; using %s", model, DEFAULT_GROQ_MODEL)
        model = DEFAULT_GROQ_MODEL
    options = {"reasoning_effort": "low"} if "gpt-oss" in model else {}
    return GroqModel(ChatGroq(
        model=model, api_key=key, temperature=0, timeout=30, max_retries=1, **options
    ))


FACTORIES = {"gemini": _gemini, "groq": _groq}


def build_llm(env, factories=None):
    factories = factories or FACTORIES
    names = []
    if env.get("GROQ_API_KEY") and env.get("GEMINI_API_KEY") and not env.get("LLM_PROVIDER"):
        env = {**env, "LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "gemini"}
    for setting, default in (("LLM_PROVIDER", "gemini"), ("LLM_FALLBACK_PROVIDER", "")):
        name = (env.get(setting) or default).strip().lower()
        if not name:
            continue
        if name not in factories:
            raise ValueError(f"{setting} must be one of: {', '.join(sorted(factories))}")
        if name not in names:
            names.append(name)
    return FailoverLLM([(name, factories[name](env)) for name in names])
