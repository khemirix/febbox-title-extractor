from __future__ import annotations

import time
from pathlib import Path
from typing import Any, List

import pytest

from febbox_extractor import main as main_module
from febbox_extractor.html_extract import ExtractionError
from febbox_extractor.http_client import FetchError
from febbox_extractor.main import RunFailed, run, select_batch, select_window
from febbox_extractor.supabase_client import InsertOutcome, SupabaseError
from febbox_extractor.worker_contract import ELIGIBLE_REASON
from febbox_extractor.urls import ParsedUrl

from tests.helpers import (
    FakePageFetcher,
    FakeStore,
    log_events,
    make_config,
    make_logger,
    make_page,
)


def page(title: str, key: str = "abc") -> Any:
    html = (
        "<!doctype html><html><head>"
        f'<meta property="og:title" content="{title}">'
        "</head><body></body></html>"
    )
    return make_page(html, url=f"https://www.febbox.com/share/{key}")


def urls(*keys: str) -> str:
    return "".join(f"https://www.febbox.com/share/{key}\n" for key in keys)


def parsed(key: str, line_no: int = 1) -> ParsedUrl:
    return ParsedUrl(
        line_no=line_no,
        raw=f"https://www.febbox.com/share/{key}",
        canonical_url=f"https://www.febbox.com/share/{key}",
        share_key=key,
    )


class LookupErrorStore(FakeStore):
    def __init__(self, error: SupabaseError) -> None:
        super().__init__()
        self.error = error

    def existing_keys(self, keys):
        raise self.error


def test_select_batch_empty_and_zero_limit() -> None:
    assert select_batch([], set(), 0, 5) == ([], 0)
    assert select_batch([parsed("a")], set(), 0, 0) == ([], 0)


def test_select_batch_rotation_advances_by_a_full_batch() -> None:
    items = [parsed("a"), parsed("b"), parsed("c"), parsed("d"), parsed("e")]

    batch0, offset0 = select_batch(items, set(), 0, 2)
    batch1, offset1 = select_batch(items, set(), 1, 2)
    batch2, offset2 = select_batch(items, set(), 2, 2)

    assert [item.share_key for item in batch0] == ["a", "b"]
    assert [item.share_key for item in batch1] == ["c", "d"]
    assert [item.share_key for item in batch2] == ["e", "a"]
    assert (offset0, offset1, offset2) == (0, 2, 4)


def test_select_batch_skips_existing_keys() -> None:
    items = [parsed("a"), parsed("b"), parsed("c"), parsed("d")]
    batch, _ = select_batch(items, {"a", "c"}, 0, 2)
    assert [item.share_key for item in batch] == ["b", "d"]


def test_select_batch_scan_window_is_bounded() -> None:
    items = [parsed(f"k{i}") for i in range(10)]
    batch, _ = select_batch(items, {"k0", "k1"}, 0, 2, scan_factor=1)
    assert batch == []


def test_select_batch_lookup_window_is_capped() -> None:
    items = [parsed(f"k{i}") for i in range(20_000)]
    batch, _ = select_batch(items, set(), 0, 5000, scan_factor=10)
    # scan_factor would ask for 50000, but the lookup window caps it at 10000.
    assert len(batch) == 5000
    assert batch[0].share_key == "k0"
    assert batch[-1].share_key == "k4999"


def test_select_batch_supports_5000_urls_per_run() -> None:
    items = [parsed(f"k{i}") for i in range(6000)]
    batch, offset = select_batch(items, set(), run_number=0, limit=5000)
    assert offset == 0
    assert len(batch) == 5000
    assert batch[0].share_key == "k0"
    assert batch[-1].share_key == "k4999"


def test_select_batch_negative_run_number_is_treated_as_zero() -> None:
    items = [parsed("a"), parsed("b")]
    batch, offset = select_batch(items, set(), -5, 1)
    assert [item.share_key for item in batch] == ["a"]
    assert offset == 0


def test_select_window_is_bounded_and_rotates() -> None:
    items = [parsed(f"k{i}") for i in range(1000)]
    window, offset = select_window(items, run_number=3, limit=20)
    assert offset == 60
    assert len(window) == 80
    assert window[0].share_key == "k60"
    assert window[-1].share_key == "k139"


def test_lookup_is_bounded_to_the_rotation_window(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        urls(*[f"k{i}" for i in range(500)]),
        max_urls_per_run=2,
    )
    logger, _ = make_logger("test.main.lookupbound")
    store = FakeStore()
    fetcher = FakePageFetcher([page("A", key="k0"), page("B", key="k1")])

    run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert len(store.lookup_calls) == 1
    assert len(store.lookup_calls[0]) == 8
    assert store.lookup_calls[0] == [f"k{i}" for i in range(8)]


def test_empty_file_is_a_read_only_idle_run(tmp_path: Path) -> None:
    config = make_config(tmp_path, "# no urls yet\n\n")
    logger, stream = make_logger("test.main.idle")
    store = FakeStore()
    fetcher = FakePageFetcher([])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=1)

    assert summary.status == "idle"
    assert summary.attempted == 0
    assert summary.urls_valid == 0
    assert summary.urls_comments == 1
    assert summary.urls_empty == 1
    assert store.lookup_calls == []
    assert store.insert_calls == 0
    assert fetcher.calls == []
    events = log_events(stream)
    assert events[0]["event"] == "urls_read"
    assert events[-1]["event"] == "run_summary"
    assert events[-1]["status"] == "idle"


def test_missing_file_is_a_fatal_run_failure(tmp_path: Path) -> None:
    config = make_config(tmp_path, "", urls_file=tmp_path / "absent.txt")
    config.urls_file.unlink()
    logger, _ = make_logger("test.main.missing")
    with pytest.raises(RunFailed) as excinfo:
        run(config, logger=logger, fetcher=FakePageFetcher([]), store=FakeStore())
    assert excinfo.value.code == "urls_file_missing"


def test_store_is_required_in_live_mode(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, _ = make_logger("test.main.nostore")
    with pytest.raises(RunFailed) as excinfo:
        run(config, logger=logger, fetcher=FakePageFetcher([]), store=None)
    assert excinfo.value.code == "store_missing"


def test_happy_path_inserts_the_exact_contract_payload(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("matrix"))
    logger, stream = make_logger("test.main.happy")
    store = FakeStore()
    fetcher = FakePageFetcher(
        [page("The Matrix (1999) Shared by Neo", key="matrix")]
    )

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.status == "ok"
    assert summary.inserted == 1
    assert summary.attempted == 1
    assert fetcher.calls == ["https://www.febbox.com/share/matrix"]
    assert store.lookup_calls == [["matrix"]]
    assert store.inserted == [
        {
            "source_id": None,
            "source_name": "The Matrix (1999) Shared by Neo",
            "cleaned_title": "The Matrix",
            "uploader": "Neo",
            "share_url": "https://www.febbox.com/share/matrix",
            "share_key": "matrix",
            "reason": ELIGIBLE_REASON,
        }
    ]
    names = [event["event"] for event in log_events(stream)]
    for expected in (
        "urls_read",
        "batch_selected",
        "url_start",
        "fetch_ok",
        "extract_ok",
        "insert_ok",
        "run_summary",
    ):
        assert expected in names
    assert summary.errors == {}


def test_invalid_lines_are_counted_and_logged(tmp_path: Path) -> None:
    text = (
        "# comment\n"
        "https://evil.com/share/bad\n"
        "https://www.febbox.com/share/good\n"
    )
    config = make_config(tmp_path, text)
    logger, stream = make_logger("test.main.invalid")
    store = FakeStore()

    summary = run(
        config,
        logger=logger,
        fetcher=FakePageFetcher([page("Good Movie", key="good")]),
        store=store,
        run_number=0,
    )

    assert summary.urls_invalid == 1
    assert summary.errors == {"invalid_host": 1}
    assert summary.inserted == 1
    invalid_event = [e for e in log_events(stream) if e["event"] == "url_invalid"][0]
    assert invalid_event["error"] == "invalid_host"
    assert invalid_event["line_no"] == 2


def test_invalid_url_query_secrets_are_redacted(tmp_path: Path) -> None:
    config = make_config(
        tmp_path, "https://evil.com/share/x?token=supersecret\n"
    )
    logger, stream = make_logger("test.main.redact")
    run(config, logger=logger, fetcher=FakePageFetcher([]), store=FakeStore())
    output = stream.getvalue()
    assert "supersecret" not in output
    assert "token=***" in output


def test_existing_keys_are_skipped(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b", "c"))
    logger, _ = make_logger("test.main.existing")
    store = FakeStore(existing={"a", "b"})
    fetcher = FakePageFetcher([page("C Movie", key="c")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.skipped_existing == 2
    assert summary.batch_size == 1
    assert summary.inserted == 1
    assert fetcher.calls == ["https://www.febbox.com/share/c"]
    assert [record["share_key"] for record in store.inserted] == ["c"]


def test_appended_url_is_picked_up_after_processed_ones(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "new"))
    logger, _ = make_logger("test.main.appended")
    store = FakeStore(existing={"a"})
    fetcher = FakePageFetcher([page("New Movie", key="new")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.inserted == 1
    assert fetcher.calls == ["https://www.febbox.com/share/new"]


def test_all_existing_is_an_idle_run(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.allexisting")
    store = FakeStore(existing={"a", "b"})
    fetcher = FakePageFetcher([])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.status == "idle"
    assert summary.batch_size == 0
    assert summary.attempted == 0
    assert fetcher.calls == []


def test_batch_limit_is_respected(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b", "c", "d", "e"), max_urls_per_run=2)
    logger, _ = make_logger("test.main.batch")
    store = FakeStore()
    fetcher = FakePageFetcher([page("A", key="a"), page("B", key="b")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.batch_size == 2
    assert summary.attempted == 2
    assert fetcher.calls == [
        "https://www.febbox.com/share/a",
        "https://www.febbox.com/share/b",
    ]


def test_rotation_reaches_later_urls(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b", "c", "d"), max_urls_per_run=2)
    logger, _ = make_logger("test.main.rotation")
    store = FakeStore()
    fetcher = FakePageFetcher([page("C", key="c"), page("D", key="d")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=1)

    assert summary.inserted == 2
    assert fetcher.calls == [
        "https://www.febbox.com/share/c",
        "https://www.febbox.com/share/d",
    ]


def test_attempt_limit_stops_the_run(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        urls("a", "b", "c"),
        max_urls_per_run=3,
        max_attempts_per_run=1,
    )
    logger, stream = make_logger("test.main.attemptlimit")
    fetcher = FakePageFetcher([page("A", key="a")])

    summary = run(config, logger=logger, fetcher=fetcher, store=FakeStore(), run_number=0)

    assert summary.attempted == 1
    assert len(fetcher.calls) == 1
    assert any(e["event"] == "run_attempt_limit_reached" for e in log_events(stream))


def test_run_deadline_stops_before_the_job_timeout(tmp_path: Path) -> None:
    config = make_config(
        tmp_path,
        urls("a", "b", "c"),
        max_urls_per_run=3,
        max_run_seconds=30.0,
    )
    logger, stream = make_logger("test.main.deadline")
    fetcher = FakePageFetcher([page("A", key="a")])

    ticks = [0.0, 0.0, 31.0]

    def clock() -> float:
        return ticks.pop(0) if ticks else 31.0

    summary = run(
        config,
        logger=logger,
        fetcher=fetcher,
        store=FakeStore(),
        run_number=0,
        clock=clock,
    )

    assert summary.attempted == 1
    assert len(fetcher.calls) == 1
    assert any(e["event"] == "run_deadline_reached" for e in log_events(stream))


def test_fetch_failure_is_counted_and_the_batch_continues(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.fetchfail")
    fetcher = FakePageFetcher(
        [FetchError("http_403", status=403), page("B Movie", key="b")]
    )
    store = FakeStore()

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.failed_fetch == 1
    assert summary.inserted == 1
    assert summary.status == "partial"
    assert summary.errors == {"http_403": 1}


def test_extract_failure_is_counted_and_the_batch_continues(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.extractfail")
    generic = make_page(
        "<html><head><title>Just a moment...</title></head></html>",
        url="https://www.febbox.com/share/a",
    )
    fetcher = FakePageFetcher([generic, page("B Movie", key="b")])
    store = FakeStore()

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.failed_extract == 1
    assert summary.inserted == 1
    assert summary.status == "partial"
    assert "cloudflare_challenge" in summary.errors


def test_nonfatal_insert_failure_continues(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.insertfail")
    fetcher = FakePageFetcher([page("A", key="a"), page("B", key="b")])
    store = FakeStore(
        outcomes=[
            SupabaseError("request_rejected", status=400, fatal=False),
            InsertOutcome("inserted", "b", row_id=2),
        ]
    )

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.failed_insert == 1
    assert summary.inserted == 1
    assert summary.status == "partial"


def test_fatal_insert_failure_aborts_the_run(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.fatalinsert")
    fetcher = FakePageFetcher([page("A", key="a"), page("B", key="b")])
    store = FakeStore(outcomes=[SupabaseError("auth_error", status=401, fatal=True)])

    with pytest.raises(RunFailed) as excinfo:
        run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert excinfo.value.code == "supabase_insert_failed"
    assert fetcher.calls == ["https://www.febbox.com/share/a"]


def test_fatal_lookup_failure_aborts_before_fetching(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, _ = make_logger("test.main.fatallookup")
    fetcher = FakePageFetcher([])
    store = LookupErrorStore(SupabaseError("auth_error", status=401, fatal=True))

    with pytest.raises(RunFailed) as excinfo:
        run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert excinfo.value.code == "supabase_lookup_failed"
    assert fetcher.calls == []


def test_transient_lookup_failure_continues_and_relies_on_db_dedup(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, stream = make_logger("test.main.transientlookup")
    fetcher = FakePageFetcher([page("A", key="a")])
    store = LookupErrorStore(
        SupabaseError("server_error", status=503, retryable=True, fatal=False)
    )

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.inserted == 1
    assert any(e["event"] == "supabase_lookup_failed" for e in log_events(stream))


def test_duplicate_and_cross_table_outcomes_are_counted(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a", "b"))
    logger, _ = make_logger("test.main.dupes")
    fetcher = FakePageFetcher([page("A", key="a"), page("B", key="b")])
    store = FakeStore(
        outcomes=[
            InsertOutcome("duplicate", "a"),
            InsertOutcome("cross_table_duplicate", "b"),
        ]
    )

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.inserted == 0
    assert summary.duplicates == 1
    assert summary.skipped_processed == 1
    assert summary.status == "ok"


def test_cross_table_duplicate_is_not_a_failure(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, _ = make_logger("test.main.cross")
    fetcher = FakePageFetcher([page("A", key="a")])
    store = FakeStore(outcomes=[InsertOutcome("cross_table_duplicate", "a")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.failed_insert == 0
    assert summary.skipped_processed == 1
    assert summary.status == "ok"


def test_dry_run_extracts_without_a_store(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"), dry_run=True)
    logger, stream = make_logger("test.main.dryrun")
    fetcher = FakePageFetcher([page("A Movie", key="a")])

    summary = run(config, logger=logger, fetcher=fetcher, store=None, run_number=0)

    assert summary.dry_run == 1
    assert summary.inserted == 0
    assert summary.status == "ok"
    event = [e for e in log_events(stream) if e["event"] == "dry_run_insert"][0]
    assert event["record"]["reason"] == ELIGIBLE_REASON
    assert event["record"]["share_url"] == "https://www.febbox.com/share/a"


def test_no_secret_appears_in_run_logs(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, stream = make_logger("test.main.secret")
    fetcher = FakePageFetcher([page("A", key="a")])
    store = FakeStore(
        outcomes=[
            SupabaseError(
                "server_error",
                status=500,
                fatal=False,
                detail="token=sb_secret_leaked_123456",
            )
        ]
    )

    run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    output = stream.getvalue()
    assert "sb_secret_leaked_123456" not in output
    assert "token=***" in output


def test_run_number_from_github_env(monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "42")
    assert main_module._run_number() == 42


def test_run_number_falls_back_to_time_slot(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_NUMBER", raising=False)
    monkeypatch.setattr(main_module.time, "time", lambda: 1800.0)
    assert main_module._run_number() == 2


def test_main_idle_run_exits_zero(tmp_path: Path, monkeypatch, capsys) -> None:
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text("# empty\n", encoding="utf-8")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("URLS_FILE", str(urls_file))
    monkeypatch.setenv("LOG_LEVEL", "INFO")
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)

    assert main_module.main([]) == 0
    out = capsys.readouterr().out
    assert '"event": "run_complete"' in out
    assert '"status": "idle"' in out


def test_main_missing_file_exits_one(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("URLS_FILE", str(tmp_path / "absent.txt"))
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)

    assert main_module.main([]) == 1
    out = capsys.readouterr().out
    assert "urls_file_missing" in out


def test_main_invalid_config_exits_two(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("MODE", raising=False)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)

    assert main_module.main([]) == 2
    out = capsys.readouterr().out
    assert "config_invalid" in out


def test_main_success_path_wires_fakes(tmp_path: Path, monkeypatch, capsys) -> None:
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(urls("a"), encoding="utf-8")
    store = FakeStore()
    fetcher = FakePageFetcher([page("A", key="a")])
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_not_logged")
    monkeypatch.setenv("URLS_FILE", str(urls_file))
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "0")
    monkeypatch.setattr(main_module, "build_fetcher", lambda config, logger: fetcher)
    monkeypatch.setattr(main_module, "build_store", lambda config, logger: store)

    assert main_module.main([]) == 0
    assert len(store.inserted) == 1
    out = capsys.readouterr().out
    assert "sb_secret_not_logged" not in out
    assert '"inserted": 1' in out


def test_unknown_insert_outcome_is_a_failure(tmp_path: Path) -> None:
    config = make_config(tmp_path, urls("a"))
    logger, _ = make_logger("test.main.unknown")
    fetcher = FakePageFetcher([page("A", key="a")])
    store = FakeStore(outcomes=[InsertOutcome("mystery", "a")])

    summary = run(config, logger=logger, fetcher=fetcher, store=store, run_number=0)

    assert summary.failed_insert == 1
    assert summary.errors == {"unknown_insert_outcome": 1}
    assert summary.status == "partial"
