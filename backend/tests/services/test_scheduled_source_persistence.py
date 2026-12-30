import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..'))

import pytest
from unittest.mock import patch, MagicMock, AsyncMock
from io import BytesIO
from fastapi import UploadFile
from starlette.datastructures import Headers
from starlette.requests import Request
import pandas as pd


def _fake_request() -> Request:
    req = Request(scope={
        "type": "http",
        "method": "POST",
        "path": "/reports/upload",
        "headers": [],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
        "scheme": "http",
        "query_string": b"",
    })
    req.state._rate_limiting_complete = True
    req.state.view_rate_limit = None
    return req


def _csv_upload() -> UploadFile:
    return UploadFile(
        filename="data.csv",
        file=BytesIO(b"a,b\n1,2\n3,4"),
        headers=Headers({"content-type": "text/csv"}),
    )


def _user(tier: str):
    u = MagicMock()
    u.id = "user-abc"
    u.tier = tier
    u.reports_this_month = 0
    return u


def _mock_storage():
    m = MagicMock()
    m.storage.from_.return_value.upload.return_value = None
    return m


def _mock_db():
    db = AsyncMock()
    db.execute.return_value.mappings.return_value.first.return_value = None
    db.commit.return_value = None
    return db


async def _do_upload(user):
    from app.api.routes.reports import upload_file
    mock_storage = _mock_storage()
    with (
        patch("app.api.routes.reports._get_supabase", return_value=mock_storage),
        patch("app.api.routes.reports.parse_csv") as mock_parse,
        patch("slowapi.extension.Limiter._check_request_limit"),
    ):
        mock_parse.return_value = pd.DataFrame({"a": [1, 3], "b": [2, 4]})
        result = await upload_file(
            request=_fake_request(),
            file=_csv_upload(),
            current_user=user,
            db=_mock_db(),
        )
    return result, mock_storage


class TestUploadRetentionPhase2:
    """Step 6: only the primary copy is written for non-Agency; Agency also keeps
    permanent/ for PPTX export. The unused scheduled-sources/{id}/raw copy is gone."""

    @pytest.mark.asyncio
    async def test_pro_upload_writes_only_primary(self):
        result, mock_storage = await _do_upload(_user("pro"))
        assert result["success"] is True
        upload_calls = mock_storage.storage.from_.return_value.upload.call_args_list
        assert len(upload_calls) == 1, f"Expected exactly 1 upload call, got {len(upload_calls)}"
        assert upload_calls[0][0][0].endswith("/raw.csv")
        buckets = [str(c.args[0]) for c in mock_storage.storage.from_.call_args_list]
        assert buckets == ["uploads"], f"Expected only uploads bucket, got {buckets}"

    @pytest.mark.asyncio
    async def test_free_upload_writes_only_primary(self):
        result, mock_storage = await _do_upload(_user("free"))
        assert result["success"] is True
        upload_calls = mock_storage.storage.from_.return_value.upload.call_args_list
        assert len(upload_calls) == 1

    @pytest.mark.asyncio
    async def test_agency_upload_writes_primary_and_permanent_only(self):
        result, mock_storage = await _do_upload(_user("agency"))
        assert result["success"] is True
        upload_calls = mock_storage.storage.from_.return_value.upload.call_args_list
        paths = [c[0][0] for c in upload_calls]
        assert len(paths) == 2, f"Expected primary+permanent, got {paths}"
        assert any(p.endswith("/raw.csv") for p in paths)
        assert any(p.startswith("permanent/user-abc/") for p in paths)
        buckets = [str(c.args[0]) for c in mock_storage.storage.from_.call_args_list]
        assert set(buckets) == {"uploads"}, f"scheduled-sources must not be written at upload, got {buckets}"

    @pytest.mark.asyncio
    async def test_upload_response_shape_unchanged(self):
        result, _ = await _do_upload(_user("pro"))
        assert result["success"] is True
        assert "upload_id" in result["data"]
        assert "filename" in result["data"]
        assert not result["data"]["file_url"].startswith("uploads/")
        assert "row_count" in result["data"]
        assert "columns" in result["data"]
        assert "preview_rows" in result["data"]


class TestAfterGenerationCleanup:
    """After generation the primary copy is removed; pipeline never touches scheduled-sources/."""

    @pytest.mark.asyncio
    async def test_pipeline_deletes_primary_only(self):
        import app.services.report_service as svc
        from app.services.report_service import run_report_pipeline

        mock_storage = MagicMock()
        mock_storage.storage.from_.return_value.download.return_value = b"a,b\n1,2\n"

        with (
            patch.object(svc, "_get_supabase", return_value=mock_storage),
            patch.object(svc, "get_upload") as mock_get_upload,
            patch.object(svc, "get_user") as mock_get_user,
            patch.object(svc, "data_service") as mock_data,
            patch.object(svc, "chart_service") as mock_chart,
            patch.object(svc, "pdf_service") as mock_pdf,
            patch.object(svc, "ai_service") as mock_ai,
            patch.object(svc, "AsyncSessionLocal") as mock_session_maker,
            patch.object(svc, "update_status"),
            patch.object(svc, "increment_report_count"),
            patch.object(svc, "mark_upload_used"),
        ):
            mock_get_upload.return_value = {
                "id": "upload-123",
                "file_url": "user-abc/upload-123/raw.csv",
            }
            mock_get_user.return_value = {"tier": "pro"}
            mock_data.parse_csv.return_value = pd.DataFrame({"a": [1]})
            mock_data.normalize_for_aggregation.return_value = mock_data.parse_csv.return_value
            mock_chart.generate_sync.return_value = []
            mock_pdf.build_sync.return_value = None
            mock_ai.detect_anomalies.return_value = []
            mock_ai.detect_trends.return_value = []

            mock_session = AsyncMock()
            mock_session.__aenter__.return_value = mock_session
            mock_session_maker.return_value = mock_session

            await run_report_pipeline(
                report_id="report-1",
                user_id="user-abc",
                config={"upload_id": "upload-123", "sections": []},
            )

        remove_calls = mock_storage.storage.from_.return_value.remove.call_args_list
        assert len(remove_calls) == 1, f"Expected exactly the primary deletion, got {remove_calls}"
        assert remove_calls[0][0][0] == ["user-abc/upload-123/raw.csv"]
        for call in mock_storage.storage.method_calls:
            if call[0] == "from_" and len(call.args) > 0:
                assert "scheduled-sources" not in str(call.args[0]), (
                    "Pipeline must not touch scheduled-sources/"
                )
