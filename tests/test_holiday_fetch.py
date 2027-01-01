import datetime as dt

import pytest

from services import academic as academic_service
from storage import write_json_file


@pytest.mark.parametrize("holidays", [[], [{"name": "国庆", "begin_day": "2026-10-01", "end_day": "2026-10-07"}]])
def test_holidays_read_local_cache_without_network_or_browser(tmp_path, monkeypatch, holidays):
    path = tmp_path / "holiday_cache.json"
    monkeypatch.setattr(academic_service, "_HOLIDAY_CACHE_FILE", path)
    write_json_file(path, {"holidays": holidays, "fetched_at": "2000-01-01T00:00:00+08:00"})
    assert academic_service._get_holidays() == holidays


def test_missing_holiday_cache_is_immediate_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(academic_service, "_HOLIDAY_CACHE_FILE", tmp_path / "missing.json")
    assert academic_service._get_holidays() == []
    status = academic_service.get_day_calendar_status(dt.date(2027, 1, 1))
    assert status["is_holiday"] is False
    assert status["is_makeup_workday"] is False
    assert status["classes_suspended"] is False


def test_day_calendar_status_handles_holidays_makeups_and_malformed_entries(tmp_path, monkeypatch):
    path = tmp_path / "holiday_cache.json"
    monkeypatch.setattr(academic_service, "_HOLIDAY_CACHE_FILE", path)
    write_json_file(
        path,
        {
            "holidays": [
                {"bad": "entry"},
                {"name": "元旦", "begin_day": "2027-01-01", "end_day": "2027-01-03"},
            ],
            "makeups": [
                {"date": "2027-05-08", "follows_weekday": 2, "name": "劳动节调休补课（按周三课表）"},
                {"date": "2027-10-09", "follows_date": "2027-10-06"},
            ],
        },
    )

    ny = academic_service.get_day_calendar_status(dt.date(2027, 1, 1))
    assert ny["is_holiday"] is True
    assert ny["holiday_name"] == "元旦"
    assert ny["classes_suspended"] is True
    assert "元旦" in ny["calendar_note"]

    makeup = academic_service.get_day_calendar_status(dt.date(2027, 5, 8))
    assert makeup["is_holiday"] is False
    assert makeup["is_makeup_workday"] is True
    assert makeup["follows_weekday"] == 2
    assert "周三" in makeup["calendar_note"]

    makeup_by_date = academic_service.get_day_calendar_status("2027-10-09")
    assert makeup_by_date["is_makeup_workday"] is True
    assert makeup_by_date["follows_date"] == "2027-10-06"
    assert makeup_by_date["follows_weekday"] == 2

    regular = academic_service.get_day_calendar_status(dt.date(2027, 3, 10))
    assert regular["is_holiday"] is False
    assert regular["is_makeup_workday"] is False
    assert regular["calendar_note"] == ""
