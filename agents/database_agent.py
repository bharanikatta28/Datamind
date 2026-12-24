from database.executor import execute_query


class DatabaseAgent:

    def run(self, sql):

        result = execute_query(sql)

        return result