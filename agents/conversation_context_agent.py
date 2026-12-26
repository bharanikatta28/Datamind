from pydantic import BaseModel, Field


class ConversationMetadata(BaseModel):
    session_id: str
    conversation_summary: str = ""
    recent_questions: list[str] = Field(default_factory=list)
    recent_responses: list[str] = Field(default_factory=list)
    recent_intents: list[str] = Field(default_factory=list)
    operation_refs: list[str] = Field(default_factory=list)


class ConversationContextAgent:
    """Builds bounded context from this thread's messages and safe metadata only."""

    MAX_CONTEXT_CHARS = 6000

    def build_context(self, session_id, history, max_messages=10):
        recent = list(history)[-max_messages:]
        summary_entries = []
        questions, responses, intents, operation_refs = [], [], [], []
        for item in recent:
            if not isinstance(item, dict) or not item.get("question"):
                continue
            intent = str(item.get("intent") or "").strip()
            question = str(item["question"]).strip()
            summary_entries.append(f"{intent}: {question}" if intent else question)
            metadata = item.get("context_metadata") or {}
            if isinstance(metadata, dict):
                metric = metadata.get("metric")
                dimensions = metadata.get("dimensions") or []
                period = metadata.get("time_period")
                date_range = metadata.get("date_range")
                filters = metadata.get("filters") or []
                if metric or dimensions or period or date_range or filters:
                    details = []
                    if metric:
                        details.append(f"metric={metric}")
                    if dimensions:
                        details.append("dimensions=" + ", ".join(map(str, dimensions)))
                    if period:
                        details.append(f"time_period={period}")
                    if date_range:
                        details.append("date_range=" + str(date_range))
                    if filters:
                        details.append("filters=" + str(filters))
                    summary_entries.append("Previous query metadata: " + "; ".join(details))
                if metadata.get("query_ref"):
                    summary_entries.append("Previous SQL reference: " + str(metadata["query_ref"]))
            memory_response = str(item.get("memory_response") or "").strip()
            if memory_response:
                summary_entries.append("Assistant reply: " + memory_response)
            questions.append(question)
            if memory_response:
                responses.append(memory_response)
            if intent:
                intents.append(intent)
            operation_ref = str(item.get("operation_ref") or "")
            if operation_ref:
                operation_refs.append(operation_ref)

        # Keep the newest useful context while preserving message boundaries.
        summary = "\n".join(summary_entries)
        if len(summary) > self.MAX_CONTEXT_CHARS:
            summary = "[Older context omitted]\n" + summary[-self.MAX_CONTEXT_CHARS:]
        return ConversationMetadata(
            session_id=str(session_id),
            conversation_summary=summary,
            recent_questions=questions[-max_messages:],
            recent_responses=responses[-max_messages:],
            recent_intents=intents[-max_messages:],
            operation_refs=list(dict.fromkeys(operation_refs)),
        )

    def format_context(self, metadata):
        lines = []
        if metadata.conversation_summary:
            lines.append(
                "Retrieved conversation history for this chat only (oldest to newest):\n"
                + metadata.conversation_summary
            )
        if metadata.operation_refs:
            lines.append("Operation references: " + " | ".join(metadata.operation_refs))
        lines.append(
            "Context rule: use earlier messages only to resolve references and preserve "
            "explicit metrics, dimensions and filters. Always query PostgreSQL again for "
            "current values; never reuse an old result as current data."
        )
        return "\n".join(lines)[: self.MAX_CONTEXT_CHARS + 500]
