from pydantic import BaseModel, Field


class ConversationMetadata(BaseModel):
    session_id: str
    conversation_summary: str = ""
    recent_questions: list[str] = Field(default_factory=list)
    recent_responses: list[str] = Field(default_factory=list)
    recent_intents: list[str] = Field(default_factory=list)
    operation_refs: list[str] = Field(default_factory=list)


class ConversationContextAgent:
    def build_context(
        self,
        session_id,
        history,
        max_messages=10,
    ):
        recent = list(history)[-max_messages:]
        summary_entries = []
        for item in recent:
            if not isinstance(item, dict) or not item.get("question"):
                continue
            intent = item.get("intent", "").strip()
            question = item["question"].strip()
            summary_entries.append(
                f"{intent}: {question}" if intent else question
            )
            memory_response = str(
                item.get("memory_response") or ""
            ).strip()
            if memory_response:
                summary_entries.append(
                    f"Assistant reply: {memory_response}"
                )
        questions = [
            item["question"]
            for item in recent
            if isinstance(item, dict) and item.get("question")
        ]
        responses = [
            str(item["memory_response"])
            for item in recent
            if isinstance(item, dict) and item.get("memory_response")
        ]
        intents = [
            item["intent"]
            for item in recent
            if isinstance(item, dict) and item.get("intent")
        ]
        operation_refs = [
            item["operation_ref"]
            for item in recent
            if isinstance(item, dict) and item.get("operation_ref")
        ]
        return ConversationMetadata(
            session_id=str(session_id),
            conversation_summary="\n".join(summary_entries),
            recent_questions=questions,
            recent_responses=responses,
            recent_intents=intents,
            operation_refs=list(dict.fromkeys(operation_refs)),
        )

    def format_context(self, metadata):
        lines = []
        if metadata.conversation_summary:
            lines.append(
                "Retrieved relevant chat memory (oldest to newest):\n"
                + metadata.conversation_summary
            )
        if metadata.operation_refs:
            lines.append(
                "Operation references: "
                + " | ".join(metadata.operation_refs)
            )
        return "\n".join(lines)
