import argparse
import json
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table,
    TableStyle, Preformatted, PageBreak, Image,
)

root = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--team", default="Group of seven / member names and student IDs pending")
parser.add_argument("--repo")
parser.add_argument("--video")
options = parser.parse_args()
data = json.loads((root / "results.json").read_text(encoding="utf-8"))

styles = getSampleStyleSheet()
ink = colors.HexColor("#171717")
styles.add(ParagraphStyle(
    name="Copy", fontName="Helvetica", fontSize=10.5,
    leading=15.5, textColor=colors.HexColor("#262626"), spaceAfter=9,
))
styles["Heading2"].textColor = ink
styles["Heading2"].spaceBefore = 14
styles["Title"].textColor = ink
styles["Title"].alignment = TA_LEFT
styles["Title"].fontSize = 28
styles["Title"].leading = 34
story = []


def paragraph(text, kind="Copy"):
    story.append(Paragraph(text, styles[kind]))


def heading(text):
    paragraph(text, "Heading2")


def code(text):
    story.append(Preformatted(text, styles["Code"]))
    story.append(Spacer(1, 8))


def table(rows, widths):
    item = Table(
        [[Paragraph(escape(str(cell)), styles["BodyText"]) for cell in row] for row in rows],
        colWidths=widths,
    )
    item.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#efefef")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#fafafa")]),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d4d4d4")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(item)
    story.append(Spacer(1, 8))


paragraph("DSC5003 / COURSE PROJECT / TRACK 1")
paragraph("StudySpace", "Title")
paragraph("Campus study-room reservations, conflict-safe FIFO waitlists, and utilization analytics")
paragraph(escape(options.team))

heading("1. Abstract")
paragraph(
    "StudySpace is a database-backed web application for university study-room scheduling. "
    "It combines attribute-filtered availability search, atomic multi-hour booking, check-in and no-show release, "
    "a conflict-aware FIFO waitlist, role-based facilities management, and room/hourly demand analytics. "
    "Database integrity is enforced in SQLite (WAL mode) through partial unique indexes and BEFORE INSERT triggers "
    "that prevent double booking, cross-room time overlap per student, and daily quota abuse."
)

heading("2. Problem and objectives")
paragraph(
    "Campus libraries face three recurring bottlenecks: fragmented room discovery across capacity and equipment needs, "
    "repeated manual polling when popular slots are full, and seat waste caused by overlapping reservations or no-shows. "
    "StudySpace serves both students (fast search, multi-hour booking, check-in, automatic waitlist promotion) and "
    "facilities staff (room maintenance toggles, no-show release, and utilization analytics)."
)

heading("3. Database design and normalization")
table([
    ["Relation", "Keys, attributes, and integrity rules"],
    ["room", "id (PK), name (AK), zone, seats (>0), room_type (quiet/group), has_whiteboard, has_display, is_active"],
    ["student", "id (PK), student_no (AK), name, role (student/admin), created_at"],
    ["slot", "id (PK), room_id (FK), day (YYYY-MM-DD), hour (9..19); AK (room_id, day, hour)"],
    ["booking", "id (PK), slot_id (FK), student_id (FK), status (active/checked_in/cancelled/no_show), timestamps"],
    ["waitlist", "id (PK), slot_id (FK), student_id (FK), status (waiting/withdrawn/promoted/skipped), timestamps"],
], [85, 375])
paragraph(
    "All five base relations satisfy BCNF: every non-trivial functional dependency has a superkey on the left-hand side. "
    "Partial unique indexes enforce at most one active/checked-in booking per slot and one waiting entry per (slot, student). "
    "Two BEFORE INSERT triggers enforce cross-room time-overlap exclusion per student and a 3-hour daily booking quota. "
    "Secondary indexes (room_seats_active, one_active_booking, booking_student_status) eliminate full table scans on "
    "availability probes and per-student activity lookups."
)

heading("4. Transactions and concurrency")
paragraph(
    "All write operations run under BEGIN IMMEDIATE with SQLite WAL mode enabled. Multi-hour reservations execute as "
    "all-or-nothing transactions. Cancellation and admin no-show release run a SAVEPOINT-protected FIFO promotion loop: "
    "if the earliest waiter now holds a conflicting room or reached the daily quota, that entry is marked skipped and "
    "promotion proceeds cleanly to the next eligible waiter."
)

story.append(PageBreak())
heading("5. Evaluation and benchmark results")
paragraph(
    f"The synthetic benchmark contains {data['slots']:,} slots across 100 rooms and 365 dates, "
    f"with {data['bookings']:,} active bookings. Querying {data['query_day']} (seats >= {data['minimum_seats']}) "
    f"returns {data['rows']} rows identically in both modes. Enabling the secondary indexes reduced availability "
    f"median latency from {data['without']['median_ms']} ms to {data['with']['median_ms']} ms ({data['speedup_x']}x speedup), "
    f"and student booking-history latency from {data['without']['history_median_ms']} ms to "
    f"{data['with']['history_median_ms']} ms ({data['history_speedup_x']}x speedup)."
)
table([
    ["Query & Index state", "Leading SQLite query plan step", "Median (ms)"],
    ["Availability / Unindexed", data["without"]["plan"][0], data["without"]["median_ms"]],
    ["Availability / Indexed", data["with"]["plan"][0], data["with"]["median_ms"]],
    ["Student history / Unindexed", data["without"]["history_plan"][0], data["without"]["history_median_ms"]],
    ["Student history / Indexed", data["with"]["history_plan"][0], data["with"]["history_median_ms"]],
], [130, 250, 80])

heading("6. Correctness verification")
table([
    ["Test scenario", "Verified outcome"],
    ["Concurrent reserve race on one slot", "Exactly one HTTP 200 and one HTTP 409."],
    ["Same student books two rooms at same hour", "Blocked by prevent_student_time_overlap trigger (HTTP 409)."],
    ["Daily active quota (>3 hours)", "Blocked by enforce_daily_quota trigger (HTTP 409)."],
    ["Multi-hour atomic reservation", "2-hour consecutive booking succeeds atomically."],
    ["Past-hour reservation attempt", "Rejected by hour-level expiration check (HTTP 404)."],
    ["Conflict-skipping FIFO promotion", "Conflicted waiter marked skipped; next eligible waiter promoted."],
    ["Injected promotion failure", "Rollback preserves original booking and queue state."],
    ["Check-in, no-show & admin RBAC", "Student receives 403 on admin routes; admin no-show triggers promotion."],
], [190, 270])

preview = root / "analytics.png"
if preview.exists():
    story.append(Image(str(preview), width=360, height=236))

heading("7. Related systems and references")
paragraph("1. Springshare LibCal (https://www.springshare.com/libcal/) — Commercial library space & seat booking platform supporting capacity filters, mediated bookings, check-in, and utilization reporting.")
paragraph("2. CityU Run Run Shaw Library Study Room Booking System — Campus room scheduling workflow with daily quota limits and no-show release policies.")
paragraph("3. Skedda (https://www.skedda.com/) — Rule-driven venue and workspace scheduling system enforcing quota and overlap constraints.")
paragraph("4. Ramakrishnan, R., & Gehrke, J. Database Management Systems (3rd ed.) — BCNF normalization, indexing, query evaluation, and ACID transaction isolation.")
paragraph("5. DSC5003 Course Slides — ER Modeling, Design Theory, Storage & Indexing, Query Evaluation, and Transactions, City University of Hong Kong.")

heading("8. Deliverables")
for title, url, local in [
    ("Source code repository", options.repo, "StudySpace-source.zip"),
    ("Video demonstration", options.video, "StudySpace-demo.mp4"),
]:
    if url:
        paragraph(f'<link href={quoteattr(url)} color="#171717">{title}</link>')
    else:
        paragraph(f"{title} / local companion file {local}. Hosted link pending.")


def footer(canvas, document):
    canvas.setFont("Helvetica", 9)
    canvas.setFillColor(ink)
    canvas.drawString(68, 34, "DSC5003  /  STUDYSPACE")
    canvas.drawRightString(527, 34, str(document.page))


out = root / "output/pdf"
out.mkdir(parents=True, exist_ok=True)
SimpleDocTemplate(
    str(out / "StudySpace-report.pdf"),
    pagesize=(595.28, 841.89),
    leftMargin=67, rightMargin=67, topMargin=49, bottomMargin=51,
).build(story, onFirstPage=footer, onLaterPages=footer)
