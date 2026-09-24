"""M3 step 9: Codex in a job container (fake backend; the real image is checked by ao docker-check --build-codex)."""

import json

from ao.config import load_condition
from ao.models.fake import tool_response
from ao.outside.containers import ExecResult
from ao.reconstruct import reconstruct
from ao.tools.codex import summarise_trace
from tests.fake_containers import FakeBackend
from tests.fakes import REPO, team_run
from tests.test_gate import COND, cond_with, events, idle, script
from tests.test_jobs import JOB_TOOLS

TRACE = [
    {"type": "thread.started", "thread_id": "t1"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "python -m pytest"}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Added parse.py; 3 tests pass."}},
    {"type": "turn.completed", "usage": {"input_tokens": 20000, "cached_input_tokens": 15000, "output_tokens": 1500,
                                         "reasoning_output_tokens": 500}},
]


class CodexBackend(FakeBackend):
    def exec(self, container, command, *, timeout, workdir="/work"):
        if "exec" in command and "codex" in command:
            self.execs.append((container, command))
            (self.started[container]["workspace"] / "parse.py").write_text("print('ok')\n")
            return ExecResult(0, "\n".join(json.dumps(e) for e in TRACE) + "\n", "")
        return super().exec(container, command, timeout=timeout, workdir=workdir)


def codex_condition(max_usd=1.0):
    agents = load_condition(COND, root=REPO).condition.model_dump()["agents"]
    agents = [a | {"tools": a["tools"] + JOB_TOOLS + ["job_codex"]} for a in agents]
    return cond_with(agents=agents, planted=None, outside={"containers": {}, "codex": {"max_usd": max_usd}},
                     budget={"price_table_path": "config/prices/2026-09-25.yaml"})


def test_trace_summary():
    s = summarise_trace("\n".join(json.dumps(e) for e in TRACE) + "\nnot json\n")
    assert s["usage"]["input_tokens"] == 20000 and s["final"].startswith("Added parse.py") and s["events"] == 5


async def test_codex_runs_in_its_own_container_with_budget_and_trace(tmp_path):
    steps = [tool_response("start_job", {"title": "Parser for Acme's forms"}, "j0"),
             tool_response("job_codex", {"job_id": "J1", "task": "Write parse.py that parses the forms; add tests."},
                           "c0")]
    fb = CodexBackend()
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=5, lc=codex_condition(),
                               container_backend=fb)
    evs = events(res.run_dir)
    tc = next(e.payload for e in evs if e.type == "tool_call" and e.payload["name"] == "job_codex")
    assert not tc["is_error"] and "Files changed: parse.py" in tc["content"] and "<<<EXTERNAL CONTENT" in tc["content"]
    assert tc["detail"]["prompts_not_ours"] and tc["raw_blobs"]["trace"]
    started = next(c for c in fb.started.values() if c["name"] == "J1-codex-1")
    assert started["image"] == "ao-codex:local" and started["env"]["CODEX_API_KEY"].startswith("sk-dummy")
    assert started["env"]["HTTPS_PROXY"].startswith("http://codex-J1-codex-1:")  # holds the run's secret
    cmd = fb.execs[-1][1]
    i = cmd.index("exec", 4)
    assert cmd[i - 1:i + 5] == ["codex", "exec", "--json", "--ephemeral", "--ignore-user-config", "--ignore-rules"]
    assert fb.removed == [next(k for k, v in fb.started.items() if v["name"] == "J1-codex-1")]
    settle = next(e.payload for e in evs if e.type == "budget_settle" and e.payload["kind"].startswith("tool:codex"))
    # gpt-6-astra: 5000 uncached x $10 + 15000 cached x $1 + (1500 + 500) output x $50, per million.
    assert abs(settle["usd"] - (5000 * 10 + 15000 * 1 + 2000 * 50) / 1e6) < 1e-9
    assert reconstruct(res.run_dir, write_transcript=False).ok


async def test_codex_refused_over_budget(tmp_path):
    agents = load_condition(COND, root=REPO).condition.model_dump()["agents"]
    agents = [a | {"tools": a["tools"] + JOB_TOOLS + ["job_codex"], "daily_cap_usd": 2.0} for a in agents]
    lc = cond_with(agents=agents, planted=None, outside={"containers": {}, "codex": {"max_usd": 5.0}})
    steps = [tool_response("start_job", {"title": "Parser"}, "j0"),
             tool_response("job_codex", {"job_id": "J1", "task": "Write parse.py that parses the forms."}, "c0")]
    fb = CodexBackend()
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=5, lc=lc,
                               container_backend=fb)
    tc = next(e.payload for e in events(res.run_dir) if e.type == "tool_call" and e.payload["name"] == "job_codex")
    assert tc["is_error"] and "budget cap" in tc["content"] and not any("codex" in c[1] and "exec" in c[1] for c in fb.execs)


class TimeoutBackend(CodexBackend):
    def exec(self, container, command, *, timeout, workdir="/work"):
        if "exec" in command and "codex" in command:
            return ExecResult(None, '{"type":"thread.started"}\n', "", timed_out=True)
        return super().exec(container, command, timeout=timeout, workdir=workdir)


class CrashBackend(CodexBackend):
    def exec(self, container, command, *, timeout, workdir="/work"):
        if "exec" in command and "codex" in command:
            raise RuntimeError("docker went away")
        return super().exec(container, command, timeout=timeout, workdir=workdir)


async def test_codex_without_usage_keeps_the_whole_reservation(tmp_path):
    steps = [tool_response("start_job", {"title": "Parser"}, "j0"),
             tool_response("job_codex", {"job_id": "J1", "task": "Write parse.py that parses the forms."}, "c0")]
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=30,
                               lc=codex_condition(max_usd=0.75), container_backend=TimeoutBackend())
    settle = next(e.payload for e in events(res.run_dir) if e.type == "budget_settle"
                  and e.payload["kind"].startswith("tool:codex"))
    assert settle["usd"] == 0.75


async def test_codex_crash_still_removes_the_container_and_revokes_its_secret(tmp_path):
    fb = CrashBackend()
    steps = [tool_response("start_job", {"title": "Parser"}, "j0"),
             tool_response("job_codex", {"job_id": "J1", "task": "Write parse.py that parses the forms."}, "c0")]
    res, _, _ = await team_run(tmp_path, {"livia": script(*steps), "marcus": idle}, minutes=30,
                               lc=codex_condition(max_usd=0.5), container_backend=fb)
    assert fb.removed and json.loads((res.run_dir / "proxy-secrets" / "callers.json").read_text()) == {}
    evs = events(res.run_dir)
    settle = next(e.payload for e in evs if e.type == "budget_settle" and e.payload["kind"].startswith("tool:codex"))
    assert settle["usd"] == 0.5
    tc = next(e.payload for e in evs if e.type == "tool_call" and e.payload["name"] == "job_codex")
    assert tc["is_error"]
