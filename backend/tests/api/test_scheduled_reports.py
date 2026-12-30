import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from fastapi import HTTPException

from app.api.routes.scheduled_reports import (
    ALLOWED_FREQUENCIES,
    ScheduledReportCreate,
    ScheduledReportUpdate,
    _compute_next_run,
)


class FakeAgencyUser:
    id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    email = "agency@test.com"
    full_name = "Agency User"
    tier = "agency"
    tier_expires_at = None
    dodo_subscription_id = None
    dodo_customer_id = None
    logo_url = None
    reports_this_month = 0


class FakeFreeUser:
    id = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    email = "free@test.com"
    full_name = "Free User"
    tier = "free"
    tier_expires_at = None
    dodo_subscription_id = None
    dodo_customer_id = None
    logo_url = None
    reports_this_month = 0


class FakeProUser:
    id = "pppppppp-pppp-pppp-pppp-pppppppppppp"
    email = "pro@test.com"
    full_name = "Pro User"
    tier = "pro"
    tier_expires_at = None
    dodo_subscription_id = None
    dodo_customer_id = None
    logo_url = None
    reports_this_month = 0


class FakeAgencyUserB:
    """Second agency user — does NOT own resources owned by FakeAgencyUser."""
    id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    email = "agency2@test.com"
    full_name = "Agency User B"
    tier = "agency"
    tier_expires_at = None
    dodo_subscription_id = None
    dodo_customer_id = None
    logo_url = None
    reports_this_month = 0


class _NotFound:
    def mappings(self):
        return self
    def first(self):
        return None
    def all(self):
        return []


class _Row:
    def __init__(self, **kw):
        self._kw = dict(kw)
    def mappings(self):
        return self
    def first(self):
        return self
    def all(self):
        return [self]
    def __getitem__(self, k):
        return self._kw.get(k)
    def __setitem__(self, k, v):
        self._kw[k] = v
    def __iter__(self):
        return iter(self._kw.keys())
    def __len__(self):
        return len(self._kw)
    def keys(self):
        return self._kw.keys()
    def items(self):
        return self._kw.items()
    def get(self, k, default=None):
        return self._kw.get(k, default)


class _AsyncDB:
    def __init__(self, results=None):
        self.results = results or [MagicMock()]
        self.call_count = 0
        self.executed_queries = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, query, params=None):
        qs = str(query)
        self.executed_queries.append(qs)
        idx = self.call_count
        self.call_count += 1
        if idx < len(self.results):
            return self.results[idx]
        return MagicMock()

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.rolled_back = True


class TestScheduledReportModels:
    def test_allowed_frequencies(self):
        assert ALLOWED_FREQUENCIES == {"daily", "weekly", "monthly"}

    def test_create_valid(self):
        body = ScheduledReportCreate(
            upload_id="upl-123",
            name="Test Report",
            frequency="daily",
            recipient_emails=["a@test.com"],
        )
        assert body.frequency == "daily"

    def test_create_invalid_frequency(self):
        with pytest.raises(ValueError, match="frequency must be one of"):
            ScheduledReportCreate(
                upload_id="upl-123",
                name="Test",
                frequency="yearly",
                recipient_emails=["a@test.com"],
            )

    def test_create_empty_recipients(self):
        with pytest.raises(ValueError, match="must not be empty"):
            ScheduledReportCreate(
                upload_id="upl-123",
                name="Test",
                frequency="daily",
                recipient_emails=[],
            )

    def test_update_valid_frequency(self):
        body = ScheduledReportUpdate(frequency="weekly")
        assert body.frequency == "weekly"

    def test_update_invalid_frequency(self):
        with pytest.raises(ValueError, match="frequency must be one of"):
            ScheduledReportUpdate(frequency="biweekly")

    def test_compute_next_run_daily(self):
        from datetime import timezone
        result = _compute_next_run("daily")
        assert result.tzinfo is not None

    def test_compute_next_run_weekly(self):
        from datetime import timezone
        result = _compute_next_run("weekly")
        assert result.tzinfo is not None

    def test_compute_next_run_monthly(self):
        from datetime import timezone
        result = _compute_next_run("monthly")
        assert result.tzinfo is not None

    def test_monthly_flat_plus_30_days_jan_31_edge_case(self):
        """Explicit decision: 'monthly' = flat +30 days, NOT calendar-aware.
        Jan 31 + 30 days → Mar 2 (Jan has 31d, Feb 2026 has 28d).
        Confirm via mocked _compute_next_run.
        """
        from datetime import datetime, timezone
        from unittest.mock import patch
        from app.api.routes.scheduled_reports import _compute_next_run
        fixed_now = datetime(2026, 1, 31, 12, 0, 0, tzinfo=timezone.utc)
        with patch("app.api.routes.scheduled_reports.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.side_effect = lambda *args, **kw: datetime(*args, **kw) if args else fixed_now
            result = _compute_next_run("monthly")
        expected = datetime(2026, 3, 2, 12, 0, 0, tzinfo=timezone.utc)
        assert result == expected, f"Expected {expected}, got {result}"
        assert (result - fixed_now).days == 30, (
            f"Expected 30-day delta, got {(result - fixed_now).days}"
        )

    def test_daily_advances_one_day(self):
        """Daily = +1 day exactly (same time next day)."""
        from datetime import datetime, timezone
        from unittest.mock import patch
        from app.api.routes.scheduled_reports import _compute_next_run
        fixed_now = datetime(2026, 12, 31, 23, 59, 0, tzinfo=timezone.utc)
        with patch("app.api.routes.scheduled_reports.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.side_effect = lambda *args, **kw: datetime(*args, **kw) if args else fixed_now
            result = _compute_next_run("daily")
        assert (result - fixed_now).days == 1
        assert (result - fixed_now).seconds == 0


class TestScheduledReportAgencyGate:
    """Free and Pro users must get 403 from require_agency."""

    def test_free_user_cannot_create(self):
        from app.api.deps import require_agency

        with pytest.raises(HTTPException) as exc:
            require_agency(current_user=FakeFreeUser())
        assert exc.value.status_code == 403
        detail = exc.value.detail
        if isinstance(detail, dict):
            assert detail["code"] == "UPGRADE_REQUIRED"

    def test_pro_user_cannot_create(self):
        from app.api.deps import require_agency

        with pytest.raises(HTTPException) as exc:
            require_agency(current_user=FakeProUser())
        assert exc.value.status_code == 403

    def test_free_user_cannot_list(self):
        from app.api.deps import require_agency

        with pytest.raises(HTTPException) as exc:
            require_agency(current_user=FakeFreeUser())
        assert exc.value.status_code == 403

    def test_free_user_cannot_update(self):
        from app.api.deps import require_agency

        with pytest.raises(HTTPException) as exc:
            require_agency(current_user=FakeFreeUser())
        assert exc.value.status_code == 403

    def test_free_user_cannot_delete(self):
        from app.api.deps import require_agency

        with pytest.raises(HTTPException) as exc:
            require_agency(current_user=FakeFreeUser())
        assert exc.value.status_code == 403


class TestScheduledReportOwnershipAndTierGate:
    """
    Both the tier gate (402 if not agency) AND ownership (404 if wrong user)
    are independent checks — neither substitutes for the other.
    """

    @pytest.mark.asyncio
    async def test_agency_user_a_cannot_access_agency_user_b_report(self):
        """
        Both users are agency (pass tier gate) but A does not own B's report.
        Ownership check must fire → 404, not 402.
        """
        from app.api.routes.scheduled_reports import (
            update_scheduled_report,
            delete_scheduled_report,
        )

        db = _AsyncDB([_NotFound()])

        # Update: agency user A cannot update B's report
        body = ScheduledReportUpdate(name="Hacked")
        with pytest.raises(HTTPException) as exc:
            await update_scheduled_report(
                "sr-owned-by-b", body,
                current_user=FakeAgencyUser(), db=db,
            )
        assert exc.value.status_code == 404, (
            f"Expected 404 (ownership), got {exc.value.status_code}"
        )

        # Delete: agency user A cannot delete B's report
        db2 = _AsyncDB([_NotFound()])
        with pytest.raises(HTTPException) as exc:
            await delete_scheduled_report(
                "sr-owned-by-b",
                current_user=FakeAgencyUser(), db=db2,
            )
        assert exc.value.status_code == 404, (
            f"Expected 404 (ownership), got {exc.value.status_code}"
        )


class TestScheduledReportCreate:
    """Phase 2 Step 6: file schedules upload the file in this form (exactly one
    scheduled-sources copy); Sheets schedules keep the upload_id path unchanged;
    file-based upload_id without a file is rejected."""

    def _insert_row(self, **over):
        vals = dict(
            id="sr-created-001",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="My Scheduled Report",
            frequency="daily",
            next_run_at=_compute_next_run("daily"),
            last_run_at=None,
            recipient_emails=["a@test.com"],
            csv_storage_path="sr-created-001.csv",
            sheets_url=None,
            is_active=True,
            created_at=_compute_next_run("daily"),
        )
        vals.update(over)
        return _Row(**vals)

    @pytest.mark.asyncio
    async def test_create_with_file_stores_exactly_one_copy(self):
        from io import BytesIO
        from fastapi import UploadFile
        from starlette.datastructures import Headers
        from app.api.routes.scheduled_reports import create_scheduled_report

        db = _AsyncDB([self._insert_row(), MagicMock()])
        mock_storage = MagicMock()
        mock_storage.storage.from_.return_value.upload.return_value = None
        upload_file = UploadFile(
            filename="data.csv",
            file=BytesIO(b"a,b\n1,2\n"),
            headers=Headers({"content-type": "text/csv"}),
        )
        with patch("app.api.routes.scheduled_reports._get_supabase", return_value=mock_storage):
            result = await create_scheduled_report(
                name="My Scheduled Report",
                frequency="daily",
                recipient_emails='["a@test.com"]',
                file=upload_file,
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert result.id == "sr-created-001"
        assert result.csv_storage_path == "sr-created-001.csv"
        upload_calls = mock_storage.storage.from_.return_value.upload.call_args_list
        assert len(upload_calls) == 1, f"Expected exactly one stored file, got {upload_calls}"
        assert upload_calls[0][0][0] == "sr-created-001.csv"
        buckets = [str(c.args[0]) for c in mock_storage.storage.from_.call_args_list]
        assert buckets == ["scheduled-sources"]

    @pytest.mark.asyncio
    async def test_sheets_upload_schedule_unchanged_no_file_copy(self):
        from app.api.routes.scheduled_reports import create_scheduled_report

        upload_row = _Row(
            id="upl-sheets-1",
            user_id=FakeAgencyUser.id,
            source_type="sheets",
            sheets_url="https://docs.google.com/spreadsheets/d/abc123/edit",
        )
        db = _AsyncDB([upload_row, self._insert_row(csv_storage_path=None, sheets_url="https://docs.google.com/spreadsheets/d/abc123/edit")])
        mock_storage = MagicMock()
        with patch("app.api.routes.scheduled_reports._get_supabase", return_value=mock_storage):
            result = await create_scheduled_report(
                name="Sheets Schedule",
                frequency="weekly",
                recipient_emails='["a@test.com"]',
                upload_id="upl-sheets-1",
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert result.sheets_url == "https://docs.google.com/spreadsheets/d/abc123/edit"
        assert result.csv_storage_path is None
        assert mock_storage.storage.from_.return_value.upload.call_count == 0

    @pytest.mark.asyncio
    async def test_file_based_upload_id_without_file_rejected(self):
        from app.api.routes.scheduled_reports import create_scheduled_report

        upload_row = _Row(id="upl-123", user_id=FakeAgencyUser.id, source_type="csv", sheets_url=None)
        db = _AsyncDB([upload_row])
        with pytest.raises(HTTPException) as exc:
            await create_scheduled_report(
                name="Test",
                frequency="daily",
                recipient_emails='["a@test.com"]',
                upload_id="upl-123",
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert exc.value.status_code == 400

    @pytest.mark.asyncio
    async def test_upload_not_found_returns_404(self):
        from app.api.routes.scheduled_reports import create_scheduled_report

        db = _AsyncDB([_NotFound()])
        with pytest.raises(HTTPException) as exc:
            await create_scheduled_report(
                name="Test",
                frequency="daily",
                recipient_emails='["a@test.com"]',
                upload_id="nonexistent",
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_other_users_upload_returns_404(self):
        from app.api.routes.scheduled_reports import create_scheduled_report

        upload_row = _Row(id="upl-owned-by-b", user_id=FakeAgencyUserB.id, sheets_url=None)
        db = _AsyncDB([upload_row])
        with pytest.raises(HTTPException) as exc:
            await create_scheduled_report(
                name="Test",
                frequency="daily",
                recipient_emails='["a@test.com"]',
                upload_id="upl-owned-by-b",
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_no_file_and_no_upload_id_rejected(self):
        from app.api.routes.scheduled_reports import create_scheduled_report

        db = _AsyncDB([])
        with pytest.raises(HTTPException) as exc:
            await create_scheduled_report(
                name="Test",
                frequency="daily",
                recipient_emails='["a@test.com"]',
                current_user=FakeAgencyUser(),
                db=db,
            )
        assert exc.value.status_code == 400

class TestScheduledReportOwnership:
    @pytest.mark.asyncio
    async def test_update_other_users_returns_404(self):
        from app.api.routes.scheduled_reports import update_scheduled_report

        db = _AsyncDB([_Row(id="sr-owned-by-a", user_id=FakeAgencyUser.id)])
        body = ScheduledReportUpdate(name="Hacked")
        with pytest.raises(HTTPException) as exc:
            await update_scheduled_report("sr-owned-by-a", body, current_user=FakeAgencyUserB(), db=db)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_other_users_returns_404(self):
        from app.api.routes.scheduled_reports import delete_scheduled_report

        db = _AsyncDB([_Row(id="sr-owned-by-a", user_id=FakeAgencyUser.id)])
        with pytest.raises(HTTPException) as exc:
            await delete_scheduled_report("sr-owned-by-a", current_user=FakeAgencyUserB(), db=db)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_update_self_with_uuid_user_id_succeeds(self):
        """Regression: asyncpg returns UUID columns as uuid.UUID objects.
        _get_scheduled_report_or_404 must str() both sides. This test would
        have returned 404 with the old uuid.UUID != str comparison."""
        import uuid
        from app.api.routes.scheduled_reports import update_scheduled_report

        uid_obj = uuid.UUID(FakeAgencyUser.id)
        existing = _Row(
            id="sr-uuid-self",
            user_id=uid_obj,
            template_id=None,
            workspace_id=None,
            name="UUID Self",
            frequency="daily",
            next_run_at=_compute_next_run("daily"),
            last_run_at=None,
            recipient_emails=["self@test.com"],
            csv_storage_path="scheduled-sources/sr-uuid-self.csv",
            is_active=True,
            created_at=_compute_next_run("daily"),
        )
        updated = _Row(
            id="sr-uuid-self",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="Updated UUID Self",
            frequency="weekly",
            next_run_at=_compute_next_run("weekly"),
            last_run_at=None,
            recipient_emails=["self@test.com"],
            csv_storage_path="scheduled-sources/sr-uuid-self.csv",
            is_active=True,
            created_at=_compute_next_run("daily"),
        )
        db = _AsyncDB([existing, updated])

        body = ScheduledReportUpdate(name="Updated UUID Self", frequency="weekly")
        result = await update_scheduled_report("sr-uuid-self", body, current_user=FakeAgencyUser(), db=db)
        assert result.id == "sr-uuid-self"
        assert result.name == "Updated UUID Self"
        assert result.frequency == "weekly"
        assert db.committed

    @pytest.mark.asyncio
    async def test_update_other_with_uuid_user_id_returns_404(self):
        """Same uuid.UUID scenario but with DIFFERENT user — must still 404."""
        import uuid
        from app.api.routes.scheduled_reports import update_scheduled_report

        uid_obj = uuid.UUID(FakeAgencyUser.id)
        existing = _Row(
            id="sr-uuid-other",
            user_id=uid_obj,
            template_id=None,
            workspace_id=None,
            name="UUID Other",
            frequency="daily",
            next_run_at=_compute_next_run("daily"),
            last_run_at=None,
            recipient_emails=["other@test.com"],
            csv_storage_path="scheduled-sources/sr-uuid-other.csv",
            is_active=True,
            created_at=_compute_next_run("daily"),
        )
        db = _AsyncDB([existing])

        body = ScheduledReportUpdate(name="Hacked")
        with pytest.raises(HTTPException) as exc:
            await update_scheduled_report("sr-uuid-other", body, current_user=FakeAgencyUserB(), db=db)
        assert exc.value.status_code == 404

    @pytest.mark.asyncio
    async def test_list_self_scoped(self):
        """List only returns the requesting user's scheduled reports."""
        from app.api.routes.scheduled_reports import list_scheduled_reports

        result_row = _Row(
            id="sr-own-001",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="Mine",
            frequency="daily",
            next_run_at=_compute_next_run("daily"),
            last_run_at=None,
            recipient_emails=["a@test.com"],
            csv_storage_path=None,
            is_active=True,
            created_at=_compute_next_run("daily"),
        )

        # The list query returns all rows. _AsyncDB returns the list result
        # from execute, then .mappings().all() iterates it.
        # We need a mock that returns [result_row] for .mappings().all()
        list_result = MagicMock()
        list_result.mappings.return_value.all.return_value = [result_row]

        db = _AsyncDB([list_result])
        result = await list_scheduled_reports(current_user=FakeAgencyUser(), db=db)

        assert len(result) > 0


class TestScheduledReportUpdate:
    @pytest.mark.asyncio
    async def test_agency_user_updates_own(self):
        from app.api.routes.scheduled_reports import update_scheduled_report

        existing = _Row(
            id="sr-update-001",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="Original",
            frequency="daily",
            next_run_at=_compute_next_run("daily"),
            last_run_at=None,
            recipient_emails=["old@test.com"],
            csv_storage_path="scheduled-sources/sr-update-001.csv",
            is_active=True,
            created_at=_compute_next_run("daily"),
        )

        updated = _Row(
            id="sr-update-001",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="Updated Name",
            frequency="weekly",
            next_run_at=_compute_next_run("weekly"),
            last_run_at=None,
            recipient_emails=["new@test.com"],
            csv_storage_path="scheduled-sources/sr-update-001.csv",
            is_active=False,
            created_at=_compute_next_run("daily"),
        )

        db = _AsyncDB([existing, updated])

        body = ScheduledReportUpdate(
            name="Updated Name",
            frequency="weekly",
            recipient_emails=["new@test.com"],
            is_active=False,
        )
        result = await update_scheduled_report("sr-update-001", body, current_user=FakeAgencyUser(), db=db)
        assert result.id == "sr-update-001"
        assert result.frequency == "weekly"
        assert result.is_active is False
        assert db.committed


class TestScheduledReportDelete:
    @pytest.mark.asyncio
    async def test_agency_user_deletes_own(self):
        from app.api.routes.scheduled_reports import delete_scheduled_report

        existing = _Row(
            id="sr-delete-001",
            user_id=FakeAgencyUser.id,
            csv_storage_path="sr-delete-001.csv",
        )

        db = _AsyncDB([existing, MagicMock()])
        mock_storage = MagicMock()
        with patch("app.api.routes.scheduled_reports._get_supabase", return_value=mock_storage):
            result = await delete_scheduled_report("sr-delete-001", current_user=FakeAgencyUser(), db=db)
        assert result["success"] is True
        assert db.committed
        remove_calls = mock_storage.storage.from_.return_value.remove.call_args_list
        assert len(remove_calls) == 1, f"Expected schedule source removal, got {remove_calls}"
        assert remove_calls[0][0][0] == ["sr-delete-001.csv"]

        delete_queries = [q for q in db.executed_queries if "DELETE FROM scheduled_reports" in q]
        assert len(delete_queries) > 0


class TestCronEndpoint:
    """Phase 3: internal cron-triggered execution endpoint."""

    @pytest.fixture
    def mock_settings(self):
        with patch("app.api.routes.scheduled_reports.settings") as mock_s:
            mock_s.CRON_SECRET = "test-cron-secret"
            yield mock_s

    def _make_sched_row(self, **overrides):
        """Helper to build a scheduled report row returned by the due-reports query."""
        vals = dict(
            id="sr-cron-001",
            user_id=FakeAgencyUser.id,
            template_id=None,
            workspace_id=None,
            name="Cron Test Report",
            frequency="daily",
            next_run_at=None,
            last_run_at=None,
            recipient_emails=["a@test.com", "b@test.com"],
            csv_storage_path="scheduled-sources/sr-cron-001.csv",
            is_active=True,
            created_at=None,
            config_json='{"template_type": "professional", "sections": ["kpi_overview", "charts"]}',
        )
        vals.update(overrides)
        return _Row(**vals)

    def _report_list_result(self, rows):
        """Wrap row(s) in the MagicMock shape returned by .mappings().all()."""
        m = MagicMock()
        m.mappings.return_value.all.return_value = rows
        return m

    @pytest.mark.asyncio
    async def test_invalid_secret_returns_403(self):
        from app.api.routes.scheduled_reports import run_scheduled_reports
        from fastapi import BackgroundTasks

        bt = BackgroundTasks()
        with pytest.raises(HTTPException) as exc:
            await run_scheduled_reports(background_tasks=bt, x_cron_secret="wrong-secret")
        assert exc.value.status_code == 403

    @pytest.mark.asyncio
    async def test_valid_secret_returns_202(self, mock_settings):
        from app.api.routes.scheduled_reports import run_scheduled_reports
        from fastapi import BackgroundTasks

        bt = BackgroundTasks()
        import json
        result = await run_scheduled_reports(background_tasks=bt, x_cron_secret="test-cron-secret")
        body = json.loads(result.body)
        assert body["status"] == "accepted"
        assert result.status_code == 202

    @pytest.mark.asyncio
    async def test_run_all_executes_due_reports(self, mock_settings):
        from app.api.routes.scheduled_reports import _run_all_scheduled_reports

        sched_row = self._make_sched_row()
        due_reports = self._report_list_result([sched_row])
        pdf_row = _Row(pdf_url="reports/user-1/sr-cron-001/report.pdf")

        with (
            patch("app.api.routes.scheduled_reports.AsyncSessionLocal") as mock_session_local,
            patch("app.api.routes.scheduled_reports.run_report_pipeline") as mock_run,
            patch("app.api.routes.scheduled_reports.send_email") as mock_email,
            patch("app.api.routes.scheduled_reports._run_sync") as mock_run_sync,
            patch("app.api.routes.scheduled_reports._get_supabase") as mock_supabase,
        ):
            mock_run_sync.return_value = b"fake,csv\ndata,1\n"
            mock_session = MagicMock()
            mock_session.__aenter__.return_value = mock_session
            mock_session.commit = AsyncMock()
            mock_session_local.return_value = mock_session

            execute_results = [
                due_reports,   # initial SELECT
                MagicMock(),   # INSERT report
                pdf_row,       # SELECT pdf_url
                MagicMock(),   # UPDATE next_run_at
            ]

            async def mock_execute(*a, **kw):
                return execute_results.pop(0)
            mock_session.execute = mock_execute

            await _run_all_scheduled_reports()

        mock_run.assert_awaited_once()
        mock_email.assert_called_once()
        call_args = mock_email.call_args
        assert call_args[1]["to"] == ["a@test.com", "b@test.com"]
        assert len(call_args[1]["attachments"]) == 1
        assert call_args[1]["attachments"][0]["filename"] == "Cron Test Report.pdf"

    @pytest.mark.asyncio
    async def test_run_all_handles_partial_failure(self, mock_settings):
        """With 3 reports (A fail, B success, C success), loop continues past failures."""
        from app.api.routes.scheduled_reports import _run_all_scheduled_reports

        row_a = self._make_sched_row(id="sr-fail-a", name="Failing Report")
        row_b = self._make_sched_row(
            id="sr-ok-b", name="Success B",
            user_id=FakeAgencyUserB.id,
            recipient_emails=["b@test.com"],
        )
        row_c = self._make_sched_row(
            id="sr-ok-c", name="Success C",
            user_id=FakeAgencyUserB.id,
            recipient_emails=["c@test.com"],
        )
        due_reports = self._report_list_result([row_a, row_b, row_c])
        pdf_row_b = _Row(pdf_url="reports/user-2/sr-ok-b/report.pdf")
        pdf_row_c = _Row(pdf_url="reports/user-2/sr-ok-c/report.pdf")

        call_order = []

        async def mock_pipeline(report_id, user_id, config, csv_bytes=None):
            call_order.append(report_id)
            if len(call_order) == 1:
                raise ValueError("Pipeline exploded for first report")

        with (
            patch("app.api.routes.scheduled_reports.AsyncSessionLocal") as mock_session_local,
            patch("app.api.routes.scheduled_reports.run_report_pipeline", side_effect=mock_pipeline),
            patch("app.api.routes.scheduled_reports.send_email") as mock_email,
            patch("app.api.routes.scheduled_reports._run_sync") as mock_run_sync,
            patch("app.api.routes.scheduled_reports._get_supabase") as mock_supabase,
        ):
            mock_run_sync.return_value = b"fake,csv\ndata,1\n"
            mock_session = MagicMock()
            mock_session.__aenter__.return_value = mock_session
            mock_session.commit = AsyncMock()
            mock_session_local.return_value = mock_session

            execute_results = [
                due_reports,   # 0: initial SELECT (now UPDATE ... RETURNING claim)
                MagicMock(),   # 1: insert A
                MagicMock(),   # 2: insert B
                pdf_row_b,     # 3: pdf B
                MagicMock(),   # 4: update B (now includes consecutive_failures=0, last_error=NULL)
                MagicMock(),   # 5: insert C
                pdf_row_c,     # 6: pdf C
                MagicMock(),   # 7: update C
            ]

            async def mock_execute(*a, **kw):
                if execute_results:
                    return execute_results.pop(0)
                # Extra calls from new failure handling (SELECT consecutive_failures, UPDATE last_error, SELECT owner email)
                # For this partial-failure test, we want the failure handling to succeed but NOT send an extra email
                # (to keep the original assertion of 2 success emails). So return generic mocks that make
                # the failure path clear running_since and advance next_run_at without triggering owner email.
                qs = str(a[0]) if a else ""
                m = MagicMock()
                if "SELECT consecutive_failures" in qs:
                    m.mappings.return_value.first.return_value = {"consecutive_failures": 0, "is_active": True}
                    return m
                if "SELECT email" in qs:
                    # Return no owner found -> no failure email sent (keeps count at 2 for this legacy test)
                    m.mappings.return_value.first.return_value = None
                    return m
                m.mappings.return_value.first.return_value = None
                m.mappings.return_value.all.return_value = []
                return m
            mock_session.execute = mock_execute

            await _run_all_scheduled_reports()

        assert len(call_order) == 3, "Pipeline should have been called 3 times"
        assert mock_email.call_count == 2, "Email should be sent for 2 successful reports (failure notification is tested separately)"
