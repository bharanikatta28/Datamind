import pytest

from llm_provider import FailoverLLM, LLMUnavailable, build_llm


class Fake:
    def __init__(self, name, fail=False):
        self.name, self.fail, self.calls = name, fail, []

    def invoke(self, prompt):
        self.calls.append(prompt)
        if self.fail:
            raise RuntimeError("quota")
        return f"{self.name}:{prompt}"

    def with_structured_output(self, schema):
        parent = self
        return type("S", (), {"invoke": lambda s, p: parent.invoke(p) + f"|{schema}"})()


def test_main_provider_answers_and_fallback_is_untouched():
    a, b = Fake("a"), Fake("b")
    assert FailoverLLM([("a", a), ("b", b)]).invoke("hi") == "a:hi"
    assert b.calls == []


def test_fallback_used_when_main_fails():
    a, b = Fake("a", fail=True), Fake("b")
    assert FailoverLLM([("a", a), ("b", b)]).invoke("hi") == "b:hi"


def test_structured_output_also_fails_over():
    a, b = Fake("a", fail=True), Fake("b")
    assert FailoverLLM([("a", a), ("b", b)]).with_structured_output("Plan").invoke("q") == "b:q|Plan"


def test_all_failing_raises_clear_error():
    with pytest.raises(LLMUnavailable, match="All LLM providers failed"):
        FailoverLLM([("a", Fake("a", fail=True)), ("b", Fake("b", fail=True))]).invoke("hi")


def test_single_provider_keeps_its_own_error():
    with pytest.raises(RuntimeError, match="quota"):
        FailoverLLM([("a", Fake("a", fail=True))]).invoke("hi")


def test_build_from_env():
    made = []
    factories = {n: (lambda env, n=n: made.append(n) or Fake(n)) for n in ("gemini", "groq")}
    assert [n for n, _ in build_llm({}, factories).models] == ["gemini"]
    both = build_llm({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "gemini"}, factories)
    assert [n for n, _ in both.models] == ["groq", "gemini"]
    assert len(build_llm({"LLM_PROVIDER": "groq", "LLM_FALLBACK_PROVIDER": "groq"}, factories).models) == 1
    with pytest.raises(ValueError, match="LLM_PROVIDER must be one of"):
        build_llm({"LLM_PROVIDER": "openai"}, factories)


def test_missing_keys_are_named():
    with pytest.raises(ValueError, match="GROQ_API_KEY is missing"):
        build_llm({"LLM_PROVIDER": "groq"})
    with pytest.raises(ValueError, match="GEMINI_API_KEY is missing"):
        build_llm({})
