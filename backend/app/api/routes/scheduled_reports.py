import asyncio
import base64
import html as _html
import json
import logging
import uuid

import sentry_sdk
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Header, Form, File, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_agency
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.models.user import User
from app.services.email_service import send_email
from app.services import sheets_service
from app.services.report_service import run_report_pipeline, _get_supabase, _run_sync
# Mirrors reports.py upload limits for schedule source files.
SCHEDULE_ALLOWED_MIME_TYPES = ["text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"]
SCHEDULE_MAX_FILE_SIZE = 10 * 1024 * 1024

logger = logging.getLogger(__name__)

router = APIRouter(tags=["scheduled_reports"])

ALLOWED_FREQUENCIES = {"daily", "weekly", "monthly"}


class ScheduledReportCreate(BaseModel):
    upload_id: str
    name: str
    frequency: str
    recipient_emails: list[str]
    template_id: str | None = None
    workspace_id: str | None = None
    config_json: str | None = None

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str) -> str:
        if v not in ALLOWED_FREQUENCIES:
            raise ValueError(f"frequency must be one of: {', '.join(sorted(ALLOWED_FREQUENCIES))}")
        return v

    @field_validator("recipient_emails")
    @classmethod
    def validate_recipients(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("recipient_emails must not be empty")
        return v


class ScheduledReportUpdate(BaseModel):
    name: str | None = None
    frequency: str | None = None
    recipient_emails: list[str] | None = None
    is_active: bool | None = None
    template_id: str | None = None
    config_json: str | None = None

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str | None) -> str | None:
        if v is not None and v not in ALLOWED_FREQUENCIES:
            raise ValueError(f"frequency must be one of: {', '.join(sorted(ALLOWED_FREQUENCIES))}")
        return v


class ScheduledReportResponse(BaseModel):
    id: str
    name: str
    frequency: str
    next_run_at: datetime
    last_run_at: datetime | None
    recipient_emails: list[str]
    csv_storage_path: str | None
    config_json: str | None
    is_active: bool
    created_at: datetime
    template_id: str | None
    workspace_id: str | None
    sheets_url: str | None = None


def _compute_next_run(frequency: str) -> datetime:
    now = datetime.now(timezone.utc)
    if frequency == "daily":
        return now + timedelta(days=1)
    elif frequency == "weekly":
        return now + timedelta(weeks=1)
    elif frequency == "monthly":
        return now + timedelta(days=30)
    return now + timedelta(days=1)


async def _get_scheduled_report_or_404(
    report_id: str, user_id: str, db: AsyncSession,
) -> dict:
    result = await db.execute(
        text("SELECT * FROM scheduled_reports WHERE id = :rid"),
        {"rid": report_id},
    )
    row = result.mappings().first()
    if not row or str(row["user_id"]) != user_id:
        raise HTTPException(status_code=404, detail="Scheduled report not found")
    return dict(row)


def _row_to_response(row: dict) -> ScheduledReportResponse:
    return ScheduledReportResponse(
        id=str(row["id"]),
        name=row["name"],
        frequency=row["frequency"],
        next_run_at=row["next_run_at"],
        last_run_at=row.get("last_run_at"),
        recipient_emails=list(row["recipient_emails"]),
        csv_storage_path=row.get("csv_storage_path"),
        config_json=row.get("config_json"),
        is_active=row["is_active"],
        created_at=row["created_at"],
        template_id=str(row["template_id"]) if row.get("template_id") else None,
        workspace_id=str(row["workspace_id"]) if row.get("workspace_id") else None,
        sheets_url=row.get("sheets_url"),
    )


@router.post("/scheduled-reports", response_model=ScheduledReportResponse)
async def create_scheduled_report(
    name: str = Form(...),
    frequency: str = Form(...),
    recipient_emails: str = Form(...),
    template_id: str | None = Form(None),
    workspace_id: str | None = Form(None),
    config_json: str | None = Form(None),
    upload_id: str | None = Form(None),
    file: UploadFile | None = File(None),
    current_user: User = Depends(require_agency),
    db: AsyncSession = Depends(get_db),
):
    """Create a schedule. File schedules upload the CSV/XLSX in this form
    (stored once as scheduled-sources/{schedule_id}.csv, deleted with the
    schedule). Google Sheets schedules pass upload_id of a sheets upload
    and are unchanged (live fetch at run time, no file copy)."""
    # FastAPI Form/File defaults are param objects when called directly (tests);
    # normalize anything non-str to None (real web requests already inject None).
    upload_id = upload_id if isinstance(upload_id, str) else None
    template_id = template_id if isinstance(template_id, str) else None
    workspace_id = workspace_id if isinstance(workspace_id, str) else None
    config_json = config_json if isinstance(config_json, str) else None
    if frequency not in ALLOWED_FREQUENCIES:
        raise HTTPException(status_code=422, detail=f"frequency must be one of: {', '.join(sorted(ALLOWED_FREQUENCIES))}")
    try:
        recipients = json.loads(recipient_emails)
    except (json.JSONDecodeError, TypeError):
        raise HTTPException(status_code=422, detail="recipient_emails must be a JSON array")
    if not isinstance(recipients, list) or not recipients:
        raise HTTPException(status_code=422, detail="recipient_emails must not be empty")

    sheets_url: str | None = None
    content: bytes | None = None
    content_type = "text/csv"

    if isinstance(file, UploadFile):
        if file.content_type not in SCHEDULE_ALLOWED_MIME_TYPES:
            raise HTTPException(status_code=400, detail=f"Only CSV and XLSX files are allowed. Received: {file.content_type}")
        content = await file.read()
        if len(content) > SCHEDULE_MAX_FILE_SIZE:
            raise HTTPException(status_code=400, detail="File too large. Maximum size is 10MB.")
        content_type = file.content_type
    elif upload_id:
        upload_result = await db.execute(
            text("SELECT id, user_id, source_type, sheets_url FROM uploads WHERE id = :uid"),
            {"uid": upload_id},
        )
        upload = upload_result.mappings().first()
        if not upload or str(upload["user_id"]) != str(current_user.id):
            raise HTTPException(status_code=404, detail="Upload not found")
        if not upload.get("sheets_url"):
            raise HTTPException(
                status_code=400,
                detail="Upload the file again in this form to schedule it from a file. "
                       "Only Google Sheets uploads can be scheduled by upload_id.",
            )
        sheets_url = upload["sheets_url"]
    else:
        raise HTTPException(status_code=400, detail="Provide a file, or an upload_id for a Google Sheets schedule.")

    next_run_at = _compute_next_run(frequency)

    result = await db.execute(
        text("""
            INSERT INTO scheduled_reports
                (user_id, template_id, workspace_id, name, frequency,
                 next_run_at, recipient_emails, config_json, is_active,
                 sheets_url)
            VALUES (:user_id, :template_id, :workspace_id, :name, :frequency,
                    :next_run_at, :recipient_emails, :config_json, TRUE,
                    :sheets_url)
            RETURNING *
        """),
        {
            "user_id": str(current_user.id),
            "template_id": template_id,
            "workspace_id": workspace_id,
            "name": name,
            "frequency": frequency,
            "next_run_at": next_run_at,
            "recipient_emails": recipients,
            "config_json": config_json,
            "sheets_url": sheets_url,
        },
    )
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=500, detail="Failed to create scheduled report")
    row_data = dict(row)
    scheduled_report_id = str(row_data["id"])

    if content is not None:
        dest_path = f"{scheduled_report_id}.csv"
        try:
            await _run_sync(
                _get_supabase().storage.from_("scheduled-sources").upload,
                dest_path,
                content,
                {"content-type": content_type},
            )
        except Exception as e:
            logger.error("Failed to store schedule source file %s: %s", dest_path, e)
            await db.execute(
                text("DELETE FROM scheduled_reports WHERE id = :rid"),
                {"rid": scheduled_report_id},
            )
            await db.commit()
            raise HTTPException(status_code=500, detail="Failed to save schedule source file")
        await db.execute(
            text("UPDATE scheduled_reports SET csv_storage_path = :path WHERE id = :rid"),
            {"path": dest_path, "rid": scheduled_report_id},
        )
        row_data["csv_storage_path"] = dest_path

    await db.commit()
    return _row_to_response(row_data)

@router.get("/scheduled-reports", response_model=list[ScheduledReportResponse])
async def list_scheduled_reports(
    current_user: User = Depends(require_agency),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        text("""
            SELECT * FROM scheduled_reports
            WHERE user_id = :uid
            ORDER BY created_at DESC
        """),
        {"uid": str(current_user.id)},
    )
    rows = result.mappings().all()
    return [_row_to_response(dict(r)) for r in rows]


@router.patch("/scheduled-reports/{report_id}", response_model=ScheduledReportResponse)
async def update_scheduled_report(
    report_id: str,
    body: ScheduledReportUpdate,
    current_user: User = Depends(require_agency),
    db: AsyncSession = Depends(get_db),
):
    existing = await _get_scheduled_report_or_404(report_id, str(current_user.id), db)

    updates: dict[str, object] = {}
    if body.name is not None:
        updates["name"] = body.name
    if body.frequency is not None:
        updates["frequency"] = body.frequency
        updates["next_run_at"] = _compute_next_run(body.frequency)
    if body.recipient_emails is not None:
        updates["recipient_emails"] = body.recipient_emails
    if body.is_active is not None:
        updates["is_active"] = body.is_active
    if body.template_id is not None:
        updates["template_id"] = body.template_id
    if body.config_json is not None:
        updates["config_json"] = body.config_json

    if not updates:
        return _row_to_response(existing)

    set_clause = ", ".join(f"{k} = :{k}" for k in updates)
    updates["rid"] = report_id

    result = await db.execute(
        text(f"UPDATE scheduled_reports SET {set_clause} WHERE id = :rid RETURNING *"),
        updates,
    )
    await db.commit()

    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=500, detail="Failed to update scheduled report")

    return _row_to_response(dict(row))


@router.delete("/scheduled-reports/{report_id}")
async def delete_scheduled_report(
    report_id: str,
    current_user: User = Depends(require_agency),
    db: AsyncSession = Depends(get_db),
):
    existing = await _get_scheduled_report_or_404(report_id, str(current_user.id), db)

    # Deleting the schedule deletes its source file (Phase 2 Step 6).
    csv_storage_path = existing.get("csv_storage_path")
    if csv_storage_path:
        try:
            await _run_sync(
                _get_supabase().storage.from_("scheduled-sources").remove,
                [csv_storage_path.split("/")[-1]],
            )
        except Exception as e:
            logger.warning("Failed to delete schedule source %s (non-fatal): %s", csv_storage_path, e)

    await db.execute(
        text("DELETE FROM scheduled_reports WHERE id = :rid"),
        {"rid": report_id},
    )
    await db.commit()

    return {"success": True, "message": "Scheduled report deleted"}


# ── Internal: cron-triggered execution ──────────────────────────────


async def _run_all_scheduled_reports() -> None:
    """Runs all due scheduled reports. Called in background from the cron endpoint.

    Uses an atomic claim via running_since to prevent duplicate processing when
    two cron ticks overlap. The claim is UPDATE ... RETURNING with FOR UPDATE
    SKIP LOCKED, committed immediately so a concurrent worker skips already-claimed
    rows. Claim is cleared (running_since=NULL) on both success (alongside
    next_run_at advance) and failure (so the schedule can be retried next tick).
    Stale locks older than 30 minutes are reclaimable (crash recovery).
    """
    logger.info("[scheduler] _run_all_scheduled_reports started")
    # Phase 1: atomically claim due schedules (short transaction, no pipeline work)
    claimed: list[dict] = []
    try:
        async with AsyncSessionLocal() as claim_db:
            now_claim = datetime.now(timezone.utc)
            result = await claim_db.execute(
                text("""
                    UPDATE scheduled_reports SET running_since = NOW()
                    WHERE id IN (
                        SELECT id FROM scheduled_reports
                        WHERE next_run_at <= :now AND is_active = TRUE
                          AND (running_since IS NULL OR running_since < NOW() - INTERVAL '30 minutes')
                        ORDER BY next_run_at ASC
                        FOR UPDATE SKIP LOCKED
                    )
                    RETURNING *
                """),
                {"now": now_claim},
            )
            claimed_rows = result.mappings().all()
            await claim_db.commit()
            claimed = [dict(r) for r in claimed_rows]
            logger.info("[scheduler] claimed %s due reports", len(claimed))
            if not claimed:
                return
    except Exception as e:
        logger.error("[scheduler] FATAL ERROR claiming due reports: %s", e, exc_info=True)
        return

    # Phase 2: process each claimed schedule outside the claim transaction
    # Use per-schedule DB sessions so one slow pipeline does not keep a single
    # long transaction open for the whole batch.
    for row in claimed:
        sched = dict(row)
        sched_id = str(sched["id"])
        user_id = str(sched["user_id"])
        sched_name = sched["name"]

        try:
            async with AsyncSessionLocal() as db:
                # 1. Download CSV data — try live Sheets fetch first if available
                sheets_url = sched.get("sheets_url")
                data_source_stale = False

                if sheets_url:
                    try:
                        sheet_id = sheets_service.extract_sheet_id(sheets_url)
                        creds = sheets_service.build_credentials(
                            settings.GOOGLE_SERVICE_ACCOUNT_JSON
                        )
                        loop = asyncio.get_event_loop()
                        df_fresh = await loop.run_in_executor(
                            None, sheets_service.fetch_sheet_as_df, sheet_id, creds,
                        )
                        csv_bytes = df_fresh.to_csv(index=False).encode("utf-8")
                        logger.info(
                            "[scheduler] live sheets fetch OK sched=%s sheet=%s",
                            sched_id, sheet_id,
                        )
                    except Exception as e:
                        logger.warning(
                            "[scheduler] live sheets fetch failed sched=%s: %s — "
                            "falling back to cached CSV",
                            sched_id, e,
                        )
                        data_source_stale = True
                        csv_bytes = None
                else:
                    csv_bytes = None

                if csv_bytes is None:
                    csv_storage_path = sched.get("csv_storage_path")
                    if not csv_storage_path:
                        raise ValueError(f"Scheduled report {sched_id} has no csv_storage_path — cannot generate report")
                    # Verified dead branch removed: scheduled reports always use scheduled-sources
                    # (see copy_upload_to_scheduled_source → scheduled-sources/{id}.csv; grep confirms
                    # no writer of scheduled_reports.csv_storage_path ever produces permanent/ prefix)
                    filename = csv_storage_path.split("/")[-1]
                    csv_bytes = await _run_sync(
                        _get_supabase().storage.from_("scheduled-sources").download,
                        filename,
                    )

                # 2. Create a new report record
                report_id = str(uuid.uuid4())

                config_raw = sched.get("config_json") or "{}"
                if isinstance(config_raw, str):
                    try:
                        config = json.loads(config_raw)
                    except (json.JSONDecodeError, TypeError) as e:
                        logger.error(
                            "Failed to parse config_json for scheduled report %s: %s (raw=%r) — falling back to default config",
                            sched_id,
                            e,
                            str(config_raw)[:500],
                        )
                        config = {}
                else:
                    # JSONB returns dict directly (TEXT would have been str); keep as-is
                    config = config_raw

                config.setdefault("template_type", "professional")
                config.setdefault("sections", [
                    "kpi_overview",
                    "charts",
                    "executive_summary",
                    "insights",
                    "anomalies",
                    "recommendations",
                    "data_table",
                ])

                await db.execute(
                    text("""
                        INSERT INTO reports
                            (id, user_id, title, template_type, status, source_type,
                             source_filename, config, data_source_stale,
                             created_at, updated_at)
                        VALUES (:id, :uid, :title, :template, 'pending', 'csv',
                                :filename, :config, :stale,
                                NOW(), NOW())
                    """),
                    {
                        "id": report_id,
                        "uid": user_id,
                        "title": sched_name,
                        "template": config.get("template_type", "professional"),
                        "filename": f"scheduled/{sched_id}.csv",
                        "config": json.dumps(config),
                        "stale": data_source_stale,
                    },
                )
                await db.commit()

                # 3. Run the report pipeline
                await run_report_pipeline(
                    report_id=report_id,
                    user_id=user_id,
                    config=config,
                    csv_bytes=csv_bytes,
                )

                # 4. Fetch the completed report to get PDF storage path
                report_row = await db.execute(
                    text("SELECT pdf_url FROM reports WHERE id = :rid"),
                    {"rid": report_id},
                )
                report_data = report_row.mappings().first()

                if report_data and report_data["pdf_url"]:
                    pdf_bytes = await _run_sync(
                        _get_supabase().storage.from_("reports").download,
                        report_data["pdf_url"],
                    )

                    pdf_b64 = base64.b64encode(pdf_bytes).decode("utf-8")

                    # 5. Email PDF to all recipients — check send_email bool (Resend may return False on 429/bad key)
                    # A report that generated successfully but never reaches the client is a real service gap;
                    # it has no last_error/consecutive_failures visibility, so alert strongly (Sentry + Telegram)
                    # rather than just logging, same as pipeline failures.
                    recipients = list(sched.get("recipient_emails", []))
                    if recipients:
                        sched_name_esc = _html.escape(str(sched_name), quote=False)
                        ok = send_email(
                            to=recipients,
                            subject=f"{sched_name} — {config.get('brand', {}).get('company_name') or config.get('title') or 'Report'} | {datetime.now().strftime('%d %b %Y')}",
                            html=(
                                f"<p>Your scheduled report <strong>{sched_name_esc}</strong> "
                                f"is ready.</p><p>The report PDF is attached.</p>"
                            ),
                            attachments=[{
                                "filename": f"{sched_name}.pdf",
                                "content": pdf_b64,
                            }],
                        )
                        if not ok:
                            logger.error(
                                "Failed to send scheduled report success email for sched_id=%s to=%s report_id=%s",
                                sched_id,
                                recipients,
                                report_id,
                            )
                            try:
                                sentry_sdk.capture_message(
                                    f"Failed to send scheduled report email for {sched_id} to {recipients} report {report_id}",
                                    level="error",
                                )
                            except Exception:
                                pass
                            try:
                                from app.utils.error_notifier import notify_telegram_error

                                notify_telegram_error(
                                    Exception(f"Failed to send scheduled report email for {sched_id}"),
                                    {
                                        "stage": "scheduled_report_email_success",
                                        "sched_id": sched_id,
                                        "report_id": report_id,
                                        "recipients": recipients,
                                    },
                                )
                            except Exception:
                                pass

                # 6. Update next_run_at and clear claim on success — reset failure state
                next_run = _compute_next_run(sched["frequency"])
                now_done = datetime.now(timezone.utc)
                await db.execute(
                    text("""
                        UPDATE scheduled_reports
                        SET last_run_at = :now, next_run_at = :next, running_since = NULL,
                            consecutive_failures = 0, last_error = NULL
                        WHERE id = :rid
                    """),
                    {"now": now_done, "next": next_run, "rid": sched_id},
                )
                await db.commit()

        except Exception as e:
            logger.error("Failed to process scheduled report %s: %s", sched_id, e)
            # Failure policy: advance next_run_at to next normal interval (not 15 min),
            # increment consecutive_failures, set last_error, and auto-disable after 3.
            # This avoids infinite 15-min retry storm while giving transient failures a chance.
            # Clear running_since so the schedule is not stuck claimed.
            try:
                error_msg = str(e)[:2000] if str(e) else "Unknown error"
                next_run_on_fail = _compute_next_run(sched.get("frequency", "daily"))
                # Need current consecutive_failures — read from claimed row (may be stale if updated concurrently)
                # Use atomic increment: consecutive_failures = COALESCE(consecutive_failures,0)+1
                async with AsyncSessionLocal() as fail_db:
                    # Fetch current failures to decide is_active
                    cur_res = await fail_db.execute(
                        text("SELECT consecutive_failures, is_active FROM scheduled_reports WHERE id = :rid"),
                        {"rid": sched_id},
                    )
                    cur_row = cur_res.mappings().first()
                    cur_failures = int(cur_row["consecutive_failures"] or 0) if cur_row else 0
                    new_failures = cur_failures + 1
                    should_disable = new_failures >= 3
                    await fail_db.execute(
                        text("""
                            UPDATE scheduled_reports
                            SET running_since = NULL,
                                last_error = :err,
                                consecutive_failures = :failures,
                                next_run_at = :next,
                                is_active = :active
                            WHERE id = :rid
                        """),
                        {
                            "err": error_msg,
                            "failures": new_failures,
                            "next": next_run_on_fail,
                            "active": not should_disable,
                            "rid": sched_id,
                        },
                    )
                    await fail_db.commit()
                    # Notify the schedule owner (not the client recipients) — owner can fix data source
                    try:
                        owner_res = await fail_db.execute(
                            text("SELECT email, full_name FROM users WHERE id = :uid"),
                            {"uid": user_id},
                        )
                        owner_row = owner_res.mappings().first()
                        owner_email = owner_row["email"] if owner_row and owner_row.get("email") else None
                        if owner_email:
                            sched_name_esc = _html.escape(str(sched_name), quote=False)
                            error_esc = _html.escape(str(error_msg[:500]), quote=False)
                            if should_disable:
                                subject = f'Your scheduled report "{sched_name}" has been paused after 3 failures'
                                html = (
                                    f"<p>Your scheduled report <strong>{sched_name_esc}</strong> failed 3 times in a row and has been paused.</p>"
                                    f"<p>Last error: <code>{error_esc}</code></p>"
                                    f"<p>Please check your data source (Google Sheet access, CSV, or AI key) and re-enable the schedule in Settings &rarr; Scheduled Reports.</p>"
                                    f"<p>Next retry would have been {next_run_on_fail.strftime('%Y-%m-%d %H:%M UTC')}.</p>"
                                )
                            else:
                                subject = f'Your scheduled report "{sched_name}" failed — will retry {next_run_on_fail.strftime("%Y-%m-%d %H:%M UTC")}'
                                html = (
                                    f"<p>Your scheduled report <strong>{sched_name_esc}</strong> failed to generate.</p>"
                                    f"<p>Error: <code>{error_esc}</code></p>"
                                    f"<p>We will retry at the next scheduled time ({next_run_on_fail.strftime('%Y-%m-%d %H:%M UTC')}). "
                                    f"If this was a transient issue (e.g. AI provider timeout), no action is needed. "
                                    f"Otherwise, please check your data source.</p>"
                                )
                            # send_email returns False on Resend failure (does not raise) — must check bool explicitly,
                            # not just the surrounding try/except. This is the "notification about a notification failing" case,
                            # so escalate with strongest signal (Sentry + Telegram) if it fails.
                            ok = send_email(to=owner_email, subject=subject, html=html)
                            if not ok:
                                logger.error(
                                    "Failed to send scheduled report failure email for sched_id=%s to owner %s (should_disable=%s)",
                                    sched_id,
                                    owner_email,
                                    should_disable,
                                )
                                try:
                                    sentry_sdk.capture_message(
                                        f"Failed to send scheduled failure email for {sched_id} to owner {owner_email} should_disable={should_disable}",
                                        level="error",
                                    )
                                except Exception:
                                    pass
                                try:
                                    from app.utils.error_notifier import notify_telegram_error

                                    notify_telegram_error(
                                        Exception(f"Failed to send scheduled failure email for {sched_id}"),
                                        {
                                            "stage": "scheduled_report_failure_email",
                                            "sched_id": sched_id,
                                            "owner_email": owner_email,
                                            "should_disable": should_disable,
                                            "error_msg": error_msg[:500],
                                        },
                                    )
                                except Exception:
                                    pass
                    except Exception as email_e:
                        logger.warning("[scheduler] failed to send failure email for %s: %s", sched_id, email_e)
            except Exception as clear_e:
                logger.error("[scheduler] failed to update failure state for %s: %s", sched_id, clear_e)


@router.post("/internal/scheduled-reports/run", status_code=202)
async def run_scheduled_reports(
    background_tasks: BackgroundTasks,
    x_cron_secret: str = Header(...),
):
    if x_cron_secret != settings.CRON_SECRET:
        raise HTTPException(status_code=403, detail="Invalid cron secret")

    background_tasks.add_task(_run_all_scheduled_reports)
    return JSONResponse({"status": "accepted"}, status_code=202)