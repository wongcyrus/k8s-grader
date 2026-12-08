import csv
import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

from boto3.dynamodb.types import TypeSerializer


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "export_teacher_marks.py"
spec = importlib.util.spec_from_file_location("export_teacher_marks", SCRIPT)
exporter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(exporter)


def test_export_scopes_statuses_and_safe_account_fields(tmp_path):
    tables = {
        "AccountTable": [
            {"email": "student@example.com", "time": 100, "client_key": "private-key"},
            {"email": "empty@example.com", "time": 100, "kubeconfig": "private-config"},
        ],
        "TaskStateTable": [
            {"email": "student@example.com", "game": "game01", "task_id": "01",
             "status": "completed", "total_points": 10, "updated_at": "2026-01-01"},
            {"email": "student@example.com", "game": "game01", "task_id": "02",
             "status": "completed", "skipped": True, "total_points": 0, "updated_at": "2026-01-02"},
            {"email": "student@example.com", "game": "game01", "task_id": "03",
             "status": "in_progress", "total_points": 5, "current_phase_id": "check",
             "updated_at": "2026-01-03"},
            {"email": "student@example.com", "game": "game03", "task_id": "01",
             "status": "completed", "total_points": 3, "updated_at": "2026-01-03"},
            {"email": "orphan@example.com", "game": "game01", "task_id": "01",
             "status": "completed", "total_points": 99, "updated_at": "2026-01-01"},
        ],
        "ExamSessionTable": [
            {"email": "student@example.com", "game": "game02", "examCode": "exam-1",
             "verifiedAt": "2026-01-04", "allowedTasks": ["04"]},
        ],
        "TestRecordTable": [
            {"email": "student@example.com", "gameTime": "game01#record",
             "time": "2026-01-05", "testResult": "TESTS_FAILED", "reportUrl": "signed-secret"},
        ],
    }
    serializer = TypeSerializer()
    requested_fields = {}

    def paginate(*, TableName, ProjectionExpression, ExpressionAttributeNames):
        fields = set(ExpressionAttributeNames.values())
        requested_fields[TableName] = fields
        assert set(ProjectionExpression.split(", ")) == set(ExpressionAttributeNames)
        items = [
            {key: serializer.serialize(value) for key, value in item.items() if key in fields}
            for item in tables[TableName]
        ]
        yield {"Items": items[:1]}
        yield {"Items": items[1:]}

    cfn = Mock()
    cfn.describe_stacks.return_value = {
        "Stacks": [{"Outputs": [{"OutputKey": key, "OutputValue": key} for key in tables]}]
    }
    dynamodb = Mock()
    dynamodb.get_paginator.return_value.paginate.side_effect = paginate
    output = tmp_path / "marks.csv"

    with patch.object(exporter.boto3, "client", side_effect=lambda name, **_: {
        "cloudformation": cfn, "dynamodb": dynamodb,
    }[name]):
        count, score = exporter.export_marks("test-stack", "us-east-1", output)

    with output.open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    assert (count, score) == (3, 18)
    exercise, exam, finished = rows
    assert (exercise["Status"], exercise["Score"], exercise["Completed"], exercise["Skipped"]) == (
        "ACTIVE", "15", "1", "1",
    )
    assert (exercise["Current Task"], exercise["Current Phase"], exercise["Latest Result"]) == (
        "03", "check", "TESTS_FAILED",
    )
    assert (exam["Status"], exam["Current Task"], exam["Exam Code"]) == ("VERIFIED", "04", "exam-1")
    assert (finished["Status"], finished["Score"], finished["Completed"]) == ("FINISHED", "3", "1")
    assert requested_fields["AccountTable"] == {"email", "time"}
    assert "reportUrl" not in requested_fields["TestRecordTable"]
    assert output.stat().st_mode & 0o777 == 0o600


def test_export_overwrites_with_private_permissions(tmp_path):
    output = tmp_path / "marks.csv"
    output.write_text("old", encoding="utf-8")
    output.chmod(0o644)
    outputs = {key: key for key in ("AccountTable", "TaskStateTable", "ExamSessionTable", "TestRecordTable")}
    with patch.object(exporter, "get_stack_outputs", return_value=outputs), \
         patch.object(exporter.boto3, "client"), \
         patch.object(exporter, "scan_table", return_value=[]):
        assert exporter.export_marks("test-stack", "us-east-1", output) == (0, 0)
    assert output.stat().st_mode & 0o777 == 0o600


def test_export_per_task_marks_and_unstarted_exam_tasks(tmp_path):
    outputs = {key: key for key in ("AccountTable", "TaskStateTable", "ExamSessionTable")}
    tables = {
        "AccountTable": [{"email": "student@example.com"}],
        "TaskStateTable": [
            {"email": "student@example.com", "game": "game01", "task_id": "01",
             "mode": "exam", "exam_code": "exam-1", "status": "completed",
             "total_points": 10, "updated_at": "2026-01-01"},
            {"email": "student@example.com", "game": "game01", "task_id": "02",
             "mode": "exam", "exam_code": "exam-1", "status": "completed",
             "skipped": True, "total_points": 0},
            {"email": "student@example.com", "game": "game01", "task_id": "03",
             "mode": "exam", "exam_code": "exam-1", "status": "in_progress",
             "total_points": 5, "current_phase_id": "check"},
            {"email": "student@example.com", "game": "game01", "task_id": "01",
             "status": "completed", "total_points": 7},
            {"email": "orphan@example.com", "game": "game01", "task_id": "01",
             "status": "completed", "total_points": 99},
        ],
        "ExamSessionTable": [
            {"email": "student@example.com", "game": "game01", "examCode": "exam-1",
             "allowedTasks": ["01", "02", "03", "04"]},
            {"email": "student@example.com", "game": "game01", "examCode": "exam-2",
             "allowedTasks": ["01"]},
        ],
    }
    output = tmp_path / "task-marks.csv"
    with patch.object(exporter, "get_stack_outputs", return_value=outputs), \
         patch.object(exporter.boto3, "client"), \
         patch.object(exporter, "scan_table", side_effect=lambda _, table, fields: tables[table]):
        assert exporter.export_marks("test-stack", "us-east-1", output, per_task=True) == (6, 22)

    with output.open(newline="", encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    completed, skipped, active, unstarted, other_exam, exercise = rows
    assert (completed["Task"], completed["Score"], completed["Status"]) == ("01", "10", "COMPLETED")
    assert (skipped["Task"], skipped["Score"], skipped["Skipped"]) == ("02", "0", "True")
    assert (active["Task"], active["Score"], active["Current Phase"]) == ("03", "5", "check")
    assert (unstarted["Task"], unstarted["Score"], unstarted["Status"]) == ("04", "0", "NOT_STARTED")
    assert (other_exam["Exam Code"], other_exam["Score"]) == ("exam-2", "0")
    assert (exercise["Scope"], exercise["Exam Code"], exercise["Score"]) == ("exercise", "", "7")
    assert output.stat().st_mode & 0o777 == 0o600


def test_per_task_cli(tmp_path):
    output = tmp_path / "task-marks.csv"
    with patch("sys.argv", [
        str(SCRIPT), "test-stack", "--per-task", "--output", str(output),
    ]), patch.object(exporter, "export_marks", return_value=(6, 22)) as export:
        assert exporter.main() == 0
    export.assert_called_once_with("test-stack", "us-east-1", output, per_task=True)
