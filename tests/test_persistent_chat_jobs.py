from database.conversation_memory import SQLiteConversationMemory


def test_pending_job_survives_memory_reopen_and_is_listed(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    thread_id = "6a6af5d9-7760-4cb3-9bf3-8364f81a9c22"
    owner = "tester@example.local"
    assert memory.claim(thread_id, owner, False)
    memory.create_chat_job(
        "job-1",
        thread_id,
        owner,
        "What is total revenue?",
        {
            "question": "What is total revenue?",
            "thread_id": thread_id,
            "context": "",
            "skip_confirm": False,
        },
    )

    reopened = SQLiteConversationMemory(path)
    latest = reopened.latest_chat_job(thread_id)
    assert latest["status"] == "queued"
    assert latest["question"] == "What is total revenue?"
    assert reopened.list_threads(10)[0]["thread_id"] == thread_id
    assert reopened.get_chat_job("job-1")["request"]["question"] == "What is total revenue?"


def test_only_one_worker_can_claim_a_job(tmp_path):
    memory = SQLiteConversationMemory(tmp_path / "memory.sqlite3")
    thread_id = "a3eecf23-8df6-478e-9a48-babd77482ee8"
    memory.claim(thread_id, "tester@example.local", False)
    memory.create_chat_job("job-2", thread_id, "tester@example.local", "Question", {"question": "Question"})

    assert memory.claim_chat_job("job-2") is True
    assert memory.claim_chat_job("job-2") is False
    assert memory.get_chat_job("job-2")["status"] == "running"


def test_completed_job_result_and_restart_recovery(tmp_path):
    path = tmp_path / "memory.sqlite3"
    memory = SQLiteConversationMemory(path)
    thread_id = "d8f48fe4-50e0-4595-ae69-933c043a2df4"
    memory.claim(thread_id, "tester@example.local", False)
    memory.create_chat_job("job-3", thread_id, "tester@example.local", "Question", {"question": "Question"})
    assert memory.claim_chat_job("job-3") is True

    reopened = SQLiteConversationMemory(path)
    recovered = reopened.recover_chat_jobs()
    assert len(recovered) == 1
    assert recovered[0]["job_id"] == "job-3"
    assert reopened.claim_chat_job("job-3") is True
    reopened.complete_chat_job("job-3", {"answer": "Revenue is 100."})
    result = reopened.get_chat_job("job-3")
    assert result["status"] == "completed"
    assert result["result"]["answer"] == "Revenue is 100."


def test_failed_job_state_persists(tmp_path):
    memory = SQLiteConversationMemory(tmp_path / "memory.sqlite3")
    thread_id = "cc955260-6fdc-4e4c-91a3-40d30e75a29a"
    memory.claim(thread_id, "tester@example.local", False)
    memory.create_chat_job("job-4", thread_id, "tester@example.local", "Question", {"question": "Question"})
    memory.fail_chat_job("job-4", "Provider timed out")
    job = memory.latest_chat_job(thread_id)
    assert job["status"] == "failed"
    assert job["error"] == "Provider timed out"


def test_background_worker_persists_result(monkeypatch):
    import ast
    from pathlib import Path
    from types import SimpleNamespace

    web_source = Path(__file__).resolve().parents[1] / "web.py"
    tree = ast.parse(web_source.read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_persisted_chat_job"
    )

    class FakeMemory:
        def __init__(self):
            self.completed = None
            self.failed = None

        def get_chat_job(self, job_id):
            return {
                "job_id": job_id,
                "thread_id": "e1c1b858-7f63-4a24-8b5b-5ad45b1ee70d",
                "owner": "tester@example.local",
                "is_admin": False,
                "request": {"question": "What is revenue?"},
            }

        def claim_chat_job(self, job_id):
            return True

        def complete_chat_job(self, job_id, result):
            self.completed = (job_id, result)

        def fail_chat_job(self, job_id, error):
            self.failed = (job_id, error)

    class FakeHTTPException(Exception):
        def __init__(self, detail):
            self.detail = detail

    memory = FakeMemory()
    scope = {
        "SimpleNamespace": SimpleNamespace,
        "conversation_memory": memory,
        "QuestionRequest": lambda **values: values,
        "ask_question": lambda request, http: {
            "answer": "Revenue is 100.",
            "question": request["question"],
            "user": http.state.user,
        },
        "HTTPException": FakeHTTPException,
        "logger": SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                                   exception=lambda *a, **k: None),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(web_source), "exec"), scope)
    scope["_run_persisted_chat_job"]("worker-job")

    assert memory.completed[0] == "worker-job"
    assert memory.completed[1]["answer"] == "Revenue is 100."
    assert memory.completed[1]["user"] == "tester@example.local"
    assert memory.failed is None
