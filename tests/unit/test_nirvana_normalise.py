from app.nirvana.normalise import nirvana_task_to_normalised


def test_normalise_live_shape_with_due():
    """Live API shape (verified 2026-10-21, 243/243 tasks):
    `due` is the date key, `done` is the completion bool."""
    task = {"name": "Buy milk", "due": "2026-08-01", "done": False}
    result = nirvana_task_to_normalised(task)
    assert result.title == "Buy milk"
    assert result.due_date == "2026-08-01"
    assert result.is_completed is False


def test_normalise_live_shape_without_due():
    """Live API shape: payload omits due date entirely."""
    task = {"name": "X", "due": None, "done": False}
    result = nirvana_task_to_normalised(task)
    assert result.due_date is None


def test_normalise_live_done_true_is_completed():
    """BLOCKER-1: `done` is the live completion signal (243/243 tasks).
    The pre-2026 shape stored a date string in `completed` instead."""
    task = {"name": "X", "due": None, "done": True}
    result = nirvana_task_to_normalised(task)
    assert result.is_completed is True
    assert isinstance(result.is_completed, bool)


def test_normalise_live_done_false_is_not_completed():
    """Live API shape: `done: False` means not completed."""
    task = {"name": "X", "due": None, "done": False}
    result = nirvana_task_to_normalised(task)
    assert result.is_completed is False


def test_normalise_missing_date_key_is_none():
    """A payload with NO date key at all (neither `due` nor `duedate`)
    normalises to a None due_date."""
    task = {"name": "X", "done": False}
    result = nirvana_task_to_normalised(task)
    assert result.due_date is None
    assert result.is_completed is False


def test_normalise_priority_is_a_placeholder_always_overridden_by_caller():
    """2026-07-28 decision: Nirvana has no priority mapping. The value here
    is always replaced by app.worker.jobs._execute_sync with zoho_norm.priority
    before hashing — see that module's docstring/comment for why."""
    task = {"name": "X", "due": None, "done": False}
    result = nirvana_task_to_normalised(task)
    assert isinstance(result.priority, int)


def test_normalise_legacy_duedate_fallback():
    """Fallback: a payload using the pre-2026 `duedate` key still normalises.
    Keep this test — the dual-read in nirvana_task_to_normalised is cheap insurance."""
    task = {"name": "X", "duedate": "2026-08-01", "completed": None}
    result = nirvana_task_to_normalised(task)
    assert result.due_date == "2026-08-01"
    assert result.is_completed is False


def test_normalise_legacy_completed_date_string_is_completed():
    """Fallback: `completed` holding a date string still reads as complete."""
    task = {"name": "X", "duedate": None, "completed": "2026-07-23"}
    result = nirvana_task_to_normalised(task)
    assert result.is_completed is True


def test_normalise_done_true_wins_over_legacy_null_completed():
    """`done: True` with `completed: None` is the live trash shape
    (live probe 2026-10-21: completed_at set, done True, completed None).
    It must read as completed — this is the exact case that made
    direction 5 unreachable before BLOCKER-1 was fixed."""
    task = {"name": "X", "due": None, "done": True, "completed": None}
    result = nirvana_task_to_normalised(task)
    assert result.is_completed is True


def test_normalise_never_reads_startdate():
    """`startdate` is the pre-2026 scheduled-start field; it must never feed
    due_date (D-08). Pass it through to keep the fixture realistic — the API
    ignores unknown keys."""
    task = {
        "name": "X",
        "due": "2026-08-01",
        "startdate": "2026-07-25",
        "done": False,
    }
    result = nirvana_task_to_normalised(task)
    assert result.due_date == "2026-08-01"


def test_normalise_unknown_state_does_not_raise():
    """Unknown `state` values must not raise — `state` is a query filter,
    not a response field, so the normaliser must tolerate it appearing in
    a payload anyway."""
    task = {"name": "X", "state": "recurring", "due": None, "done": False}
    result = nirvana_task_to_normalised(task)
    assert isinstance(result.priority, int)
