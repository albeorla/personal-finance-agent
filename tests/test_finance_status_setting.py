"""The standing "Finance status" task is a household setting.

SURFACE_FINANCE_STATUS_TASK in the finances .env turns it off. Unset keeps
today's behavior: the task is surfaced and carries the rollup members.
"""

import pytest
from test_surface_queue import (
    _checking,
    _db,
    _fresh_sync,
    _seed_estimate,
    _seed_needs_review_match,
)

from financial_agent.config import get_finance_config
from financial_agent.surface_queue import (
    build_surface_items,
    build_surface_retire_keys,
    get_surface_queue,
    resolve_finance_status_task,
)
from financial_agent.todoist_outbox import (
    FA_AUTO_LABEL,
    surface_to_todoist,
    verify_surface_coverage,
)

AS_OF = "2026-06-24"
SETTING = "SURFACE_FINANCE_STATUS_TASK"
HEADLINE = "GREEN: cushion holds"


def _seeded(tmp_path):
    conn = _db(tmp_path / "t.db")
    _checking(conn)
    _fresh_sync(conn)
    # A match to confirm rolls up into the status task; an estimate review has its own task.
    _seed_needs_review_match(conn, "ap", "Card paydown", due_date="2026-06-10", amount=-300.0, txn_id="TRN-x")
    _seed_estimate(conn, "elec", "Electric bill", due_date="2026-06-28", amount=-140.0, review_after="2026-06-20")
    conn.commit()
    return conn


def _surface(conn):
    queue = get_surface_queue(conn, as_of_date=AS_OF, limit=None)
    items = build_surface_items(conn, as_of_date=AS_OF, headline=HEADLINE, action_queue=queue)
    return queue, items


def _without_trace(queue):
    return {k: v for k, v in queue.items() if k != "trace_id"}


class _Spy:
    def __init__(self):
        self.calls = []
        self._next = 0

    def __call__(self, token, path, body, **kwargs):
        self.calls.append(path)
        if path == "/tasks":
            self._next += 1
            return {"id": f"T{self._next}"}
        return {}


def _empty_board(token, project_id, *, cursor=None, timeout=30):
    return {"results": [], "next_cursor": None}


# --- reading and validating the setting -------------------------------------


def test_unset_setting_means_the_task_is_on(monkeypatch):
    monkeypatch.delenv(SETTING, raising=False)
    assert get_finance_config()["surface_finance_status_task"] is None
    assert resolve_finance_status_task() is True
    assert resolve_finance_status_task("   ") is True


def test_setting_is_read_from_the_env_file(tmp_path):
    env = tmp_path / "finances.env"
    env.write_text(f"{SETTING}=false\n")
    raw = get_finance_config(env_path=env)["surface_finance_status_task"]
    assert resolve_finance_status_task(raw) is False


@pytest.mark.parametrize("text", ["1", "true", "TRUE", "yes", "on", " On "])
def test_truthy_text_keeps_the_task(text):
    assert resolve_finance_status_task(text) is True


@pytest.mark.parametrize("text", ["0", "false", "False", "no", "off"])
def test_falsy_text_turns_the_task_off(text):
    assert resolve_finance_status_task(text) is False


@pytest.mark.parametrize("text", ["flase", "maybe", "2", "disabled"])
def test_bad_value_is_an_error_not_a_silent_default(text):
    with pytest.raises(ValueError, match=SETTING):
        resolve_finance_status_task(text)


# --- default and enabled: unchanged -------------------------------------------


def test_enabled_matches_the_default_exactly(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.delenv(SETTING, raising=False)
    default_queue, default_items = _surface(conn)
    default_retire = build_surface_retire_keys(conn, as_of_date=AS_OF)

    monkeypatch.setenv(SETTING, "true")
    queue, items = _surface(conn)
    assert items == default_items
    assert _without_trace(queue) == _without_trace(default_queue)
    assert build_surface_retire_keys(conn, as_of_date=AS_OF) == default_retire

    status = next(i for i in default_items if i["surface_key"] == "finance-status")
    match = next(i for i in default_queue["items"] if i["type"] == "match_confirmation")
    assert match["id"] in status["description"]


# --- disabled ----------------------------------------------------------------


def test_disabled_emits_no_status_task_and_nothing_else_changes(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.delenv(SETTING, raising=False)
    on_queue, on_items = _surface(conn)

    monkeypatch.setenv(SETTING, "false")
    off_queue, off_items = _surface(conn)

    assert not any(i["surface_key"] == "finance-status" for i in off_items)
    assert off_items == [i for i in on_items if i["surface_key"] != "finance-status"]
    # The action queue (and so the rolled-up items) is exactly as before.
    assert _without_trace(off_queue) == _without_trace(on_queue)
    assert any(i["coverage"]["kind"] == "rollup" for i in off_queue["items"])


def test_disabled_retires_an_open_status_task_from_an_earlier_run(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.delenv(SETTING, raising=False)
    _, on_items = _surface(conn)
    spy = _Spy()
    created = surface_to_todoist(
        conn, on_items, AS_OF, write_enabled=True, token="tok", project_id="proj",
        send_func=spy, list_func=_empty_board,
    )
    assert created["created"] == len(on_items)
    status_task = conn.execute(
        "SELECT todoist_task_id, status FROM todoist_emissions WHERE surface_key = 'finance-status'"
    ).fetchone()
    assert status_task["status"] == "open"
    # While the setting is on, the open status task is never retired.
    assert "finance-status" not in build_surface_retire_keys(conn, as_of_date=AS_OF)

    monkeypatch.setenv(SETTING, "false")
    _, off_items = _surface(conn)
    retire_keys = build_surface_retire_keys(conn, as_of_date=AS_OF)
    assert "finance-status" in retire_keys

    deleted = []
    result = surface_to_todoist(
        conn, off_items, AS_OF, write_enabled=True, token="tok", project_id="proj",
        send_func=spy, list_func=_empty_board,
        delete_func=lambda token, task_id: deleted.append(task_id) or True,
        retire_keys=retire_keys,
    )
    assert deleted == [status_task["todoist_task_id"]]
    assert result["retired"] == 1 and result["created"] == 0
    assert conn.execute(
        "SELECT status FROM todoist_emissions WHERE surface_key = 'finance-status'"
    ).fetchone()["status"] == "retired"
    # Once it is gone there is nothing left to retire.
    assert "finance-status" not in build_surface_retire_keys(conn, as_of_date=AS_OF)


def test_disabled_with_no_status_task_on_the_board_retires_nothing(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.setenv(SETTING, "false")
    assert "finance-status" not in build_surface_retire_keys(conn, as_of_date=AS_OF)


def test_rolled_up_items_are_not_coverage_gaps_when_the_task_is_off(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.setenv(SETTING, "false")
    queue, items = _surface(conn)
    rollup_ids = [i["id"] for i in queue["items"] if i["coverage"]["kind"] == "rollup"]
    assert rollup_ids

    spy = _Spy()
    surface_to_todoist(
        conn, items, AS_OF, write_enabled=True, token="tok", project_id="proj",
        send_func=spy, list_func=_empty_board,
    )
    board = [
        {"id": row["todoist_task_id"], "content": "x", "description": f"[fa:{row['surface_key']}]",
         "labels": [FA_AUTO_LABEL]}
        for row in conn.execute("SELECT surface_key, todoist_task_id FROM todoist_emissions WHERE status = 'open'")
    ]

    def listed(token, project_id, *, cursor=None, timeout=30):
        return {"results": board, "next_cursor": None}

    report = verify_surface_coverage(
        conn, action_queue=queue, surface_items=items, as_of_date=AS_OF,
        token="tok", project_id="proj", list_func=listed,
    )
    assert not set(rollup_ids) & set(report["missing"])
    assert report["ok"] is True, report
    assert report["actionable_total"] == len(queue["items"])
    assert report["rollup_unsurfaced"] == len(rollup_ids)


def test_rolled_up_items_without_the_task_are_still_gaps_by_default(tmp_path, monkeypatch):
    conn = _seeded(tmp_path)
    monkeypatch.delenv(SETTING, raising=False)
    queue, items = _surface(conn)
    rollup_ids = [i["id"] for i in queue["items"] if i["coverage"]["kind"] == "rollup"]
    no_status = [i for i in items if i["surface_key"] != "finance-status"]
    report = verify_surface_coverage(
        conn, action_queue=queue, surface_items=no_status, as_of_date=AS_OF,
        token="tok", project_id="proj", list_func=_empty_board,
    )
    assert set(rollup_ids) <= set(report["missing"])
    assert "rollup_unsurfaced" not in report
