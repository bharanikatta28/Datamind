from database.schema_discovery import discover_schema, get_relevant_schema


class SchemaAgent:

    def run(self, question="", context=""):
        full_schema = discover_schema()
        schema = get_relevant_schema(
            question=question,
            context=context,
            full_schema=full_schema,
        )
        return schema


