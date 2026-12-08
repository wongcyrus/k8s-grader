#!/usr/bin/env python3
"""Export teacher-dashboard totals or individual task marks from a deployed stack."""

import argparse
import csv
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeDeserializer


def get_stack_outputs(stack_name: str, region: str) -> dict[str, str]:
    client = boto3.client("cloudformation", region_name=region)
    response = client.describe_stacks(StackName=stack_name)
    return {
        output["OutputKey"]: output["OutputValue"]
        for output in response["Stacks"][0].get("Outputs", [])
    }


def scan_table(dynamodb, table_name: str, fields: tuple[str, ...]) -> list[dict]:
    paginator = dynamodb.get_paginator("scan")
    deserializer = TypeDeserializer()
    rows = []
    names = {f"#field{i}": name for i, name in enumerate(fields)}
    for page in paginator.paginate(
        TableName=table_name,
        ProjectionExpression=", ".join(names),
        ExpressionAttributeNames=names,
    ):
        for item in page.get("Items", []):
            rows.append({key: deserializer.deserialize(value) for key, value in item.items()})
    return rows


def safe_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def write_task_marks(writer, scopes: dict) -> tuple[int, int]:
    writer.writerow([
        "Account", "Game", "Scope", "Exam Code", "Task", "Status",
        "Score", "Skipped", "Current Phase", "Last Activity",
    ])
    rows = 0
    points = 0
    for (email, game, mode, exam_code), scope in sorted(scopes.items()):
        states = {state["task_id"]: state for state in scope["states"] if state.get("task_id")}
        task_ids = set(states)
        for session in scope["sessions"]:
            task_ids.update(session.get("allowedTasks") or [])
        for task_id in sorted(task_ids):
            state = states.get(task_id, {})
            score = safe_int(state.get("total_points"))
            writer.writerow([
                email, game, mode, exam_code, task_id,
                str(state.get("status", "not_started")).upper(),
                score, bool(state.get("skipped", False)),
                state.get("current_phase_id") or "",
                state.get("updated_at") or "",
            ])
            rows += 1
            points += score
    return rows, points


def export_marks(
    stack_name: str, region: str, output: Path, *, per_task: bool = False,
) -> tuple[int, int]:
    outputs = get_stack_outputs(stack_name, region)
    dynamodb = boto3.client("dynamodb", region_name=region)

    accounts = scan_table(dynamodb, outputs["AccountTable"], ("email", "time"))
    states = scan_table(dynamodb, outputs["TaskStateTable"], (
        "email", "game", "mode", "exam_code", "status", "skipped",
        "task_id", "current_phase_id", "total_points", "updated_at",
    ))
    sessions = scan_table(dynamodb, outputs["ExamSessionTable"], (
        "email", "game", "examCode", "verifiedAt", "allowedTasks",
    ))
    records = [] if per_task else scan_table(dynamodb, outputs["TestRecordTable"], (
        "email", "gameTime", "mode", "examCode", "testResult", "time",
    ))

    account_by_email = {account["email"]: account for account in accounts if account.get("email")}
    scopes = defaultdict(lambda: {"states": [], "sessions": [], "records": []})
    for state in states:
        key = (state.get("email", ""), state.get("game", ""),
               state.get("mode", "exercise") or "exercise", state.get("exam_code", "") or "")
        if key[0] in account_by_email and key[1]:
            scopes[key]["states"].append(state)
    for session in sessions:
        key = (session.get("email", ""), session.get("game", ""),
               "exam", session.get("examCode", "") or "")
        if key[0] in account_by_email and key[1]:
            scopes[key]["sessions"].append(session)
    for record in records:
        key = (record.get("email", ""), record.get("gameTime", "").split("#", 1)[0],
               record.get("mode", "exercise") or "exercise", record.get("examCode", "") or "")
        if key[0] in account_by_email and key[1]:
            scopes[key]["records"].append(record)

    header = [
        "Account", "Game", "Scope", "Exam Code", "Status", "Score",
        "Completed", "Skipped", "Current Task", "Current Phase",
        "Last Activity", "Latest Result",
    ]
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", newline="", encoding="utf-8") as file:
        os.fchmod(file.fileno(), 0o600)
        writer = csv.writer(file)
        if per_task:
            return write_task_marks(writer, scopes)
        writer.writerow(header)
        for email, game, mode, exam_code in sorted(scopes):
            scope = scopes[(email, game, mode, exam_code)]
            scope_states = scope["states"]
            scope_records = scope["records"]
            active = [state for state in scope_states if state.get("status") == "in_progress"]
            current = max(active, key=lambda state: state.get("updated_at", ""), default=None)
            latest_state = max(scope_states, key=lambda state: state.get("updated_at", ""), default=None)
            latest_record = max(scope_records, key=lambda record: record.get("time", ""), default=None)
            latest_session = max(scope["sessions"], key=lambda session: session.get("verifiedAt", ""), default=None)

            status = "READY"
            current_task = ""
            current_phase = ""
            if current:
                status = "ACTIVE"
                current_task = current.get("task_id", "")
                current_phase = current.get("current_phase_id") or ""
            elif latest_state:
                status = "FINISHED" if latest_state.get("status") == "completed" else str(latest_state.get("status", "")).upper()
                current_task = latest_state.get("task_id", "")
                current_phase = latest_state.get("current_phase_id") or ""
            elif latest_session:
                status = "VERIFIED"
                allowed_tasks = latest_session.get("allowedTasks") or []
                current_task = allowed_tasks[0] if allowed_tasks else ""

            last_activity = max([
                latest_state.get("updated_at", "") if latest_state else "",
                latest_session.get("verifiedAt", "") if latest_session else "",
                latest_record.get("time", "") if latest_record else "",
                str(account_by_email[email].get("time", "")),
            ])
            writer.writerow([
                email,
                game,
                mode,
                exam_code,
                status,
                sum(safe_int(state.get("total_points")) for state in scope_states),
                sum(1 for state in scope_states if state.get("status") == "completed" and not state.get("skipped", False)),
                sum(1 for state in scope_states if state.get("skipped", False)),
                current_task,
                current_phase,
                last_activity,
                latest_record.get("testResult", "") if latest_record else "",
            ])

    return len(scopes), sum(
        safe_int(state.get("total_points"))
        for scope in scopes.values() for state in scope["states"]
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Export grader mark rows to CSV.")
    parser.add_argument("stack_name")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--output", type=Path)
    parser.add_argument(
        "--per-task", action="store_true",
        help="Write one row per student/task, including unstarted allowed exam tasks.",
    )
    args = parser.parse_args()

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    prefix = "teacher-task-marks" if args.per_task else "teacher-marks"
    output = args.output or Path("reports") / f"{prefix}-{args.stack_name}-{timestamp}.csv"
    output.parent.mkdir(parents=True, exist_ok=True)

    rows, points = export_marks(args.stack_name, args.region, output, per_task=args.per_task)
    row_type = "student/task row(s)" if args.per_task else "account scope(s)"
    print(f"Exported {rows} {row_type}, {points} task points to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
