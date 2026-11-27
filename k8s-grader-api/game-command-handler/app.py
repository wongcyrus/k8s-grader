import json
import logging
import os
from decimal import Decimal
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import boto3
from aws_durable_execution_sdk_python import DurableContext, durable_execution, durable_step
from jinja2 import Environment

from common.database import ExecutionGuardRepository, GameAccessRepository
from common.database import get_npc_background, get_user_data
from common.file import clear_tmp_directory, write_k8s_access_files
from common.google_spreadsheet import get_easter_egg_link
from common.handler import extract_k8s_access_config, setup_paths, to_player_safe_game_message
from common.kubeconfig import session_data_from_access_config
from common.models.task_manifest import TaskManifest
from common.models.task_state import TaskStatus
from common.session import generate_session
from common.services.task_phase_estimate_service import TaskPhaseEstimateService
from common.services.task_service import GameProgress, TaskService
from common.state_machine.task_state_machine import TaskStateMachine
from common.status import TestResult
from common.task_sources import (
    DOOM_TASK_SOURCE,
    HKZERO_TASK_SOURCE,
    is_interactive_task_source,
)


logging.setLogRecordFactory(logging.LogRecord)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

setup_paths()

task_service = TaskService()
execution_guard_repo = ExecutionGuardRepository()
task_phase_estimate_service = TaskPhaseEstimateService()
game_access_repo = GameAccessRepository()


class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return int(obj) if obj % 1 == 0 else float(obj)
        return super().default(obj)


def _send_ws_message(endpoint: str, connection_id: str, payload: Dict[str, Any]) -> None:
    client = boto3.client("apigatewaymanagementapi", endpoint_url=endpoint)
    message = json.dumps(payload, cls=DecimalEncoder).encode("utf-8")
    try:
        client.post_to_connection(ConnectionId=connection_id, Data=message)
    except client.exceptions.GoneException:
        logger.info("Game websocket connection %s is gone", connection_id)


def _push_game_update(endpoint: str, connection_id: str, source_action: str, data: Dict[str, Any]) -> None:
    _send_ws_message(
        endpoint,
        connection_id,
        {
            "type": "game_status",
            "source_action": source_action,
            "data": data,
        },
    )


def _render_template(template: Optional[str], session_data: Dict[str, Any]) -> str:
    if not template:
        return ""
    try:
        env = Environment()
        return env.from_string(template).render(session_data)
    except Exception as err:
        logger.warning("Failed to render template: %s", err)
        return template


def _phase_hint(phase_id: Optional[str]) -> str:
    return phase_id.upper() if phase_id else ""


def _error_payload(message: str) -> Dict[str, Any]:
    return {"status": "ERROR", "message": to_player_safe_game_message(message)}


def _advance_game_answer_phase(state, manifest) -> bool:
    if not state or state.current_phase_id != "answer" or not manifest:
        return False

    challenge_phase = manifest.get_phase("challenge")
    challenge_state = state.get_phase_state("challenge") if challenge_phase else None
    challenge_status = getattr(getattr(challenge_state, "status", None), "value", getattr(challenge_state, "status", None))
    next_phase = manifest.get_next_phase("answer")
    phase_state = state.get_or_create_phase_state("answer")
    phase_status = getattr(getattr(phase_state, "status", None), "value", getattr(phase_state, "status", None))
    if phase_status != "passed":
        phase_state.mark_passed("", 0)
    if challenge_phase and challenge_status != "passed":
        state.current_phase_id = challenge_phase.id
    else:
        state.current_phase_id = next_phase.id if next_phase else None
    task_service.task_repo.save(state)
    logger.info(
        "Advanced game answer phase for %s/%s to %s without running test_03_answer.py",
        state.game,
        state.task_id,
        state.current_phase_id,
    )
    return True


def _ensure_game_challenge_before_check(state, manifest) -> bool:
    if not state or state.current_phase_id != "check" or not manifest:
        return False

    challenge_phase = manifest.get_phase("challenge")
    if not challenge_phase:
        return False

    challenge_state = state.get_phase_state("challenge")
    challenge_status = getattr(getattr(challenge_state, "status", None), "value", getattr(challenge_state, "status", None))
    if challenge_status == "passed":
        return False

    state.current_phase_id = challenge_phase.id
    task_service.task_repo.save(state)
    logger.info(
        "Redirected game flow for %s/%s back to challenge before check",
        state.game,
        state.task_id,
    )
    return True


def _execute_game_phase(
    email: str,
    game: str,
    task_id: str,
    endpoint: str,
    connection_id: str,
    state,
    manifest,
    source_action: str = "talk",
):
    _push_game_update(endpoint, connection_id, source_action, _running_payload(state, manifest))
    executed_phase_id = state.current_phase_id
    result = task_service.execute_phase(email, game, task_id)
    manifest = result["manifest"]
    state = result["state"]
    if executed_phase_id:
        save_game_test_record(email, game, task_id, executed_phase_id, result)
    return result, manifest, state, executed_phase_id


def _advance_doom_to_playable_phase(state, manifest) -> None:
    _advance_game_answer_phase(state, manifest)


def _doom_progress_payload(state, manifest, report_url: str = "") -> Dict[str, Any]:
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    phase_message = current_phase.description if current_phase else manifest.description or "Continue the task."
    payload = _base_task_payload(
        state,
        manifest,
        status="OK",
        message=phase_message,
        report_url=report_url,
    )
    payload["points"] = state.total_points
    return payload


def _reset_doom_check_to_challenge(state, manifest) -> None:
    challenge_phase = manifest.get_phase("challenge")
    if not challenge_phase:
        return
    state.current_phase_id = challenge_phase.id
    task_service.task_repo.save(state)


def _doom_failed_check_payload(result: Dict[str, Any], manifest) -> Dict[str, Any]:
    payload = _phase_failed_payload(result, manifest)
    state = result["state"]
    challenge_phase = manifest.get_phase("challenge")
    if challenge_phase:
        _reset_doom_check_to_challenge(state, manifest)
        payload["current_phase"] = "challenge"
        payload["phase_name"] = challenge_phase.name
        payload["next_game_phrase"] = "CHALLENGE"
    else:
        payload["current_phase"] = "check"
        payload["phase_name"] = "Check"
        payload["next_game_phrase"] = "CHECK"
    return payload


def _handle_doom_talk(
    email: str,
    game: str,
    current_task: str,
    endpoint: str,
    connection_id: str,
    state,
    manifest,
) -> Dict[str, Any]:
    _advance_doom_to_playable_phase(state, manifest)

    if not state.current_phase_id:
        completion_result = task_service.complete_task(email, game, current_task, state)
        return _task_completed_payload(completion_result, "")

    if state.current_phase_id in {"setup", "ready"}:
        last_report_url = ""
        while state.current_phase_id in {"setup", "ready"}:
            result, manifest, state, _ = _execute_game_phase(
                email,
                game,
                current_task,
                endpoint,
                connection_id,
                state,
                manifest,
            )
            if not result["success"]:
                return _phase_failed_payload(result, manifest)
            last_report_url = result.get("report_url", "")
            _advance_doom_to_playable_phase(state, manifest)
        return _doom_progress_payload(state, manifest, last_report_url)

    if state.current_phase_id == "challenge":
        result, manifest, state, _ = _execute_game_phase(
            email,
            game,
            current_task,
            endpoint,
            connection_id,
            state,
            manifest,
        )
        if not result["success"]:
            return _phase_failed_payload(result, manifest)

        _advance_doom_to_playable_phase(state, manifest)
        if state.current_phase_id != "check":
            if not state.current_phase_id:
                completion_result = task_service.complete_task(email, game, current_task, state)
                return _task_completed_payload(completion_result, result.get("report_url", ""))
            return _doom_progress_payload(state, manifest, result.get("report_url", ""))

        check_result, manifest, state, _ = _execute_game_phase(
            email,
            game,
            current_task,
            endpoint,
            connection_id,
            state,
            manifest,
        )
        if not check_result["success"]:
            return _doom_failed_check_payload(check_result, manifest)

        can_complete, _ = TaskStateMachine(manifest, state).can_complete_task()
        if can_complete:
            completion_result = task_service.complete_task(email, game, current_task, state)
            return _task_completed_payload(completion_result, check_result.get("report_url", ""))

        _advance_doom_to_playable_phase(state, manifest)
        return _doom_progress_payload(state, manifest, check_result.get("report_url", ""))

    if state.current_phase_id == "check":
        check_result, manifest, state, _ = _execute_game_phase(
            email,
            game,
            current_task,
            endpoint,
            connection_id,
            state,
            manifest,
        )
        if not check_result["success"]:
            return _doom_failed_check_payload(check_result, manifest)

        can_complete, _ = TaskStateMachine(manifest, state).can_complete_task()
        if can_complete:
            completion_result = task_service.complete_task(email, game, current_task, state)
            return _task_completed_payload(completion_result, check_result.get("report_url", ""))

        _advance_doom_to_playable_phase(state, manifest)
        return _doom_progress_payload(state, manifest, check_result.get("report_url", ""))

    result, manifest, state, _ = _execute_game_phase(
        email,
        game,
        current_task,
        endpoint,
        connection_id,
        state,
        manifest,
    )
    if not result["success"]:
        return _phase_failed_payload(result, manifest)

    _advance_doom_to_playable_phase(state, manifest)
    can_complete, _ = TaskStateMachine(manifest, state).can_complete_task()
    if can_complete:
        completion_result = task_service.complete_task(email, game, current_task, state)
        return _task_completed_payload(completion_result, result.get("report_url", ""))
    return _doom_progress_payload(state, manifest, result.get("report_url", ""))


def _base_task_payload(state, manifest, *, status: str, message: str, report_url: str = "") -> Dict[str, Any]:
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    manifest_description = getattr(manifest, "description", None)
    task_description_src = manifest_description if isinstance(manifest_description, str) and manifest_description else message
    payload = {
        "status": status,
        "task_id": state.task_id,
        "current_phase": state.current_phase_id,
        "phase_name": current_phase.name if current_phase else "",
        "message": _render_template(message, state.session_data),
        "task_description": _render_template(task_description_src, state.session_data),
        "progress": state.calculate_progress(manifest),
        "total_points": state.total_points,
        "next_game_phrase": _phase_hint(state.current_phase_id),
    }
    if report_url:
        payload["report_url"] = report_url
    return _attach_exact_estimates(
        payload,
        getattr(state, "game", None),
        getattr(state, "task_id", None),
        manifest,
        getattr(state, "current_phase_id", None),
    )


def _attach_exact_estimates(
    payload: Dict[str, Any],
    game: Optional[str],
    task_id: Optional[str],
    manifest,
    current_phase_id: Optional[str],
) -> Dict[str, Any]:
    if not game or not task_id or manifest is None:
        return payload
    estimates = task_phase_estimate_service.get_estimate_payload(
        game,
        task_id,
        current_phase_id=current_phase_id,
        manifest=manifest,
    )
    payload.update(estimates)
    return payload


def _running_payload(state, manifest) -> Dict[str, Any]:
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    phase_message = current_phase.description if current_phase else "Working on the task."
    payload = _base_task_payload(
        state,
        manifest,
        status="RUNNING",
        message=phase_message,
    )
    payload["progress_message"] = f"Running {current_phase.name if current_phase else state.current_phase_id or 'task'}"
    return payload


def _task_started_payload(state, manifest) -> Dict[str, Any]:
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    phase_message = current_phase.description if current_phase else "Task started!"
    payload = _base_task_payload(
        state,
        manifest,
        status="STARTED",
        message=phase_message,
    )
    payload["progress"] = 0.0
    return payload


def _phase_passed_payload(result: Dict[str, Any], manifest) -> Dict[str, Any]:
    state = result["state"]
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    next_phase = manifest.get_next_phase(state.current_phase_id) if state.current_phase_id else None
    next_phase_message = next_phase.description if next_phase else "Continue to next phase"
    payload = _base_task_payload(
        state,
        manifest,
        status="OK",
        message=next_phase_message,
        report_url=result.get("report_url", ""),
    )
    payload["next_phase"] = next_phase.id if next_phase else None
    payload["phase_name"] = current_phase.name if current_phase else ""
    payload["points"] = state.total_points
    payload["next_game_phrase"] = _phase_hint(payload["next_phase"])
    return payload


def _phase_failed_payload(result: Dict[str, Any], manifest) -> Dict[str, Any]:
    state = result["state"]
    current_phase = manifest.get_phase(state.current_phase_id) if state and state.current_phase_id else None
    phase_state = state.get_phase_state(state.current_phase_id) if state and state.current_phase_id else None
    
    state_machine_error = result.get("error")
    if state_machine_error and not result.get("test_result"):
        fail_msg = f"❌ Phase Blocked: {state_machine_error}"
        test_name = "PREREQUISITE_FAILED"
    else:
        test_result = result.get("test_result", TestResult.TESTS_FAILED)
        test_name = test_result.name if hasattr(test_result, "name") else str(test_result)
        fail_msg = f"❌ Check Failed ({test_name}). Please verify your Kubernetes cluster resources and try again."

    payload = _base_task_payload(
        state,
        manifest,
        status="FAILED",
        message=fail_msg,
        report_url=result.get("report_url", ""),
    )
    payload["attempts"] = phase_state.attempts if phase_state else 0
    payload["max_attempts"] = current_phase.max_attempts if current_phase else 3
    payload["test_result"] = test_name
    payload["easter_egg_url"] = get_easter_egg_link(result.get("test_result")) or ""
    return payload


def _task_completed_payload(completion_result: Dict[str, Any], report_url: str) -> Dict[str, Any]:
    state = completion_result["state"]
    payload = {
        "status": "COMPLETED",
        "task_id": state.task_id,
        "message": f"🎉 Task completed! You earned {state.total_points} points!",
        "report_url": report_url,
        "easter_egg_url": get_easter_egg_link(TestResult.OK) or "",
        "progress": 1.0,
        "total_points": state.total_points,
        "next_game_phrase": "",
    }
    return payload


def _task_abandoned_payload(abandon_result: Dict[str, Any], report_url: str) -> Dict[str, Any]:
    state = abandon_result["state"]
    reason = abandon_result["reason"]
    payload = {
        "status": "ABANDONED",
        "task_id": state.task_id,
        "message": f"❌ Task abandoned: {reason}. You can try again with the same NPC.",
        "reason": reason,
        "report_url": report_url,
        "easter_egg_url": get_easter_egg_link(TestResult.TESTS_FAILED) or "",
        "progress": 0.0,
        "total_points": state.total_points,
        "next_game_phrase": "",
    }
    return payload


def _handle_game_skip(email: str, game: str) -> Dict[str, Any]:
    progress = task_service.get_game_progress(email, game, mode="exercise")
    current_task = progress.current_task
    if not current_task:
        return _build_game_status_payload(email, game, progress=progress)

    result = task_service.skip_task(email, game, current_task)
    try:
        progress.replace_state(result["state"])
        payload = _build_game_status_payload(email, game, progress=progress)
    except Exception:
        logger.exception("Failed to load exercise progress after skipping task")
        payload = _error_payload(
            f"Skipped {current_task}, but the next task could not be loaded. "
            "Check total score before using Skip again."
        )
        payload["skipped_task"] = current_task
        return payload
    if (
        payload.get("status") == "NOT_STARTED"
        and payload.get("message")
        and not payload.get("task_description")
    ):
        payload["task_description"] = payload["message"]
    payload["message"] = f"Skipped {current_task}."
    payload["skipped_task"] = current_task
    return payload


def save_game_test_record(email: str, game: str, task_id: str, phase_id: str, result: Dict[str, Any]) -> None:
    test_result = result.get("test_result")
    if not test_result:
        return

    from common.database.repositories import TestRecordRepository

    test_record_repo = TestRecordRepository()
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S")
    report_url = result.get("report_url", "")
    bucket = os.getenv("TestResultBucket", "") if report_url else ""
    key = f"{game}/{email}/{task_id}/test_report_{phase_id}_{now_str}.html" if bucket and report_url else ""
    test_record_repo.save(
        email=email,
        game=game,
        current_task=task_id,
        game_phase=phase_id or "unknown",
        test_result=test_result.name,
        bucket=bucket,
        key=key,
        report_url=report_url,
        now_str=now_str,
        mode="exercise",
    )


def _handle_game_reset(email: str, game: str) -> Dict[str, Any]:
    current_task = task_service.get_current_task(email, game, mode="exercise")
    if not current_task:
        return _error_payload("All tasks are already completed. Reset is unavailable.")

    try:
        task_service.reset_task(email, game, current_task)
    except ValueError as err:
        return _error_payload(str(err))

    payload = _build_game_status_payload(email, game)
    payload["status"] = "RESET"
    payload["message"] = "Task reset. Return to the game client and start the task again. Attempt history was preserved."
    payload["reset_task"] = current_task
    return payload


def _handle_game_reset_all(email: str, game: str) -> Dict[str, Any]:
    try:
        result = task_service.reset_game_progress(email, game)
    except ValueError as err:
        return _error_payload(str(err))
    except RuntimeError as err:
        return _error_payload(str(err))

    payload = _build_game_status_payload(email, game)
    payload["status"] = "RESET_ALL"
    payload["message"] = (
        "Whole exercise reset completed. All saved progress for this game was cleared. "
        "Trial records were preserved for teacher review."
    )
    payload["deleted_task_count"] = result["deleted_task_count"]
    payload["deleted_task_ids"] = result["deleted_task_ids"]
    return payload


def _build_game_status_payload(
    email: str, game: str, *, progress: Optional[GameProgress] = None
) -> Dict[str, Any]:
    if progress is None:
        progress = task_service.get_game_progress(email, game, mode="exercise")
    total_score = progress.total_score
    completed_tasks = progress.completed_tasks
    skipped_tasks = progress.skipped_tasks
    current_task = progress.current_task
    if not current_task:
        return {
            "status": "COMPLETED",
            "message": "🎉 Congratulations! You've completed all tasks!",
            "progress": 1.0,
            "total_score": total_score,
            "completed_tasks": completed_tasks,
            "skipped_tasks": skipped_tasks,
            "next_game_phrase": "",
        }

    state = progress.states_by_task.get(current_task)
    if not state:
        manifest = TaskManifest.load(game, current_task)
        session_data = generate_session(email, game, current_task)
        task_description = manifest.description or "Talk to the NPC to begin."
        rendered_description = _render_template(task_description, session_data)
        first_phase = manifest.get_first_phase()
        payload = {
            "status": "NOT_STARTED",
            "task_id": current_task,
            "message": rendered_description,
            "total_score": total_score,
            "completed_tasks": completed_tasks,
            "skipped_tasks": skipped_tasks,
            "next_game_phrase": _phase_hint(first_phase.id if first_phase else None),
        }
        return _attach_exact_estimates(payload, game, current_task, manifest, first_phase.id if first_phase else None)

    manifest = TaskManifest.load(game, current_task)
    _advance_game_answer_phase(state, manifest)
    _ensure_game_challenge_before_check(state, manifest)
    challenge_phase = manifest.get_phase("challenge") if manifest else None
    challenge_state = state.get_phase_state("challenge") if challenge_phase else None
    challenge_status = getattr(getattr(challenge_state, "status", None), "value", getattr(challenge_state, "status", None))
    if state.current_phase_id == "check" and challenge_phase and challenge_status != "passed":
        state.current_phase_id = "challenge"
        task_service.task_repo.save(state)
    current_phase = manifest.get_phase(state.current_phase_id) if state.current_phase_id else None
    phase_message = (
        current_phase.description
        if current_phase and getattr(current_phase, "description", "")
        else manifest.description or "Continue the task."
    )
    payload = {
        "status": state.status.value.upper() if isinstance(state.status, TaskStatus) else str(state.status).upper(),
        "task_id": current_task,
        "current_phase": state.current_phase_id,
        "phase_name": current_phase.name if current_phase else "",
        "message": _render_template(phase_message, state.session_data),
        "total_points": state.total_points,
        "total_score": total_score,
        "completed_tasks": completed_tasks,
        "skipped_tasks": skipped_tasks,
        "progress": state.calculate_progress(manifest),
        "next_game_phrase": _phase_hint(state.current_phase_id),
    }
    return _attach_exact_estimates(payload, game, current_task, manifest, state.current_phase_id)


def _handle_game_talk(email: str, game: str, npc: str, endpoint: str, connection_id: str) -> Dict[str, Any]:
    if not email or not game or not npc:
        return _error_payload("Missing required websocket parameters")
    if not game.isalnum():
        return _error_payload("Game parameter must be alphanumeric")
    if not is_interactive_task_source(npc) and not get_npc_background(npc):
        return _error_payload(f"NPC '{npc}' not found")

    if not is_interactive_task_source(npc):
        can_access, error = task_service.validate_npc_access(email, game, npc)
        if not can_access:
            return _error_payload(error)

    user_data = get_user_data(email)
    if not user_data:
        return _error_payload("User account not found")

    access_config = extract_k8s_access_config(user_data)
    endpoint_url = access_config.get("endpoint")
    if not endpoint_url or not access_config.get("kubeconfig"):
        return _error_payload("K8s credentials missing or incomplete")

    clear_tmp_directory()
    write_k8s_access_files(access_config)

    current_task = task_service.get_current_task(email, game, mode="exercise")
    if not current_task:
        return {
            "status": "COMPLETED",
            "message": "🎉 Congratulations! You've completed all tasks!",
            "progress": 1.0,
            "next_game_phrase": "",
        }

    manifest = TaskManifest.load(game, current_task)
    state = task_service.task_repo.get(email, game, current_task)

    if state and state.status == TaskStatus.ABANDONED:
        task_service.task_repo.delete(email, game, current_task)
        state = None

    if not state:
        state = task_service.start_task(email, game, current_task, npc)
        manifest = TaskManifest.load(game, current_task)
        _push_game_update(endpoint, connection_id, "talk", _running_payload(state, manifest))

    state.session_data.update(session_data_from_access_config(access_config))
    state.session_data["$email"] = email
    task_service.task_repo.save(state)

    if state.status == TaskStatus.COMPLETED:
        return _task_completed_payload({"state": state}, state.get_phase_state(state.current_phase_id).report_url if state.current_phase_id else "")

    if is_interactive_task_source(npc):
        return _handle_doom_talk(email, game, current_task, endpoint, connection_id, state, manifest)

    while True:
        _advance_game_answer_phase(state, manifest)
        _ensure_game_challenge_before_check(state, manifest)

        if not state.current_phase_id:
            completion_result = task_service.complete_task(email, game, current_task, state)
            return _task_completed_payload(completion_result, "")

        result, manifest, state, _ = _execute_game_phase(
            email,
            game,
            current_task,
            endpoint,
            connection_id,
            state,
            manifest,
        )

        if not result["success"]:
            return _phase_failed_payload(result, manifest)

        can_complete, _ = TaskStateMachine(manifest, state).can_complete_task()
        if can_complete:
            completion_result = task_service.complete_task(email, game, current_task, state)
            return _task_completed_payload(completion_result, result.get("report_url", ""))


def _accessible_task_catalog(email: str, game: str) -> Dict[str, Any]:
    if game != "game02" or game_access_repo.get_mode(game) != "exercise":
        return _error_payload("The accessible task view is only available while game02 is in exercise mode.")

    from common.pytest import get_tasks

    states = {
        state.task_id: state
        for state in task_service.task_repo.list_by_game(email, game)
        if getattr(state, "mode", "exercise") == "exercise"
    }
    tasks = []
    for task_id in get_tasks(game):
        manifest = TaskManifest.load(game, task_id)
        state = states.get(task_id)
        tasks.append(
            {
                "task_id": task_id,
                "description": manifest.description or task_id,
                "status": state.status.value if state else TaskStatus.NOT_STARTED.value,
                "current_phase": state.current_phase_id if state else None,
                "progress": state.calculate_progress(manifest) if state else 0.0,
                "total_points": state.total_points if state else 0,
            }
        )
    return {"status": "TASK_LIST", "game": game, "tasks": tasks}


def _handle_accessible_start(email: str, game: str, task_id: str) -> Dict[str, Any]:
    catalog = _accessible_task_catalog(email, game)
    if catalog.get("status") == "ERROR":
        return catalog
    if task_id not in {task["task_id"] for task in catalog["tasks"]}:
        return _error_payload("The selected task is not available in game02.")

    try:
        state = task_service.start_accessible_task(email, game, task_id)
    except ValueError as err:
        return _error_payload(str(err))

    manifest = TaskManifest.load(game, task_id)
    if state.status == TaskStatus.COMPLETED:
        return _task_completed_payload({"state": state}, "")
    return _task_started_payload(state, manifest)


def _handle_accessible_run(
    email: str,
    game: str,
    task_id: str,
    endpoint: str,
    connection_id: str,
) -> Dict[str, Any]:
    catalog = _accessible_task_catalog(email, game)
    if catalog.get("status") == "ERROR":
        return catalog
    if task_id not in {task["task_id"] for task in catalog["tasks"]}:
        return _error_payload("The selected task is not available in game02.")

    state = task_service.task_repo.get(email, game, task_id)
    if not state or getattr(state, "mode", "exercise") != "exercise":
        return _error_payload("Start this exercise task before selecting Run.")
    if state.status != TaskStatus.IN_PROGRESS:
        if state.status == TaskStatus.COMPLETED:
            return _task_completed_payload({"state": state}, "")
        return _error_payload("This exercise task is not currently in progress.")

    user_data = get_user_data(email)
    if not user_data:
        return _error_payload("K8s credentials not found. Please sign in through the exercise portal first.")
    access_config = extract_k8s_access_config(user_data)
    if not access_config.get("endpoint") or not access_config.get("kubeconfig"):
        return _error_payload("K8s credentials are missing or incomplete.")

    clear_tmp_directory()
    write_k8s_access_files(access_config)
    state.session_data.update(session_data_from_access_config(access_config))
    state.session_data["$email"] = email
    task_service.task_repo.save(state)
    manifest = TaskManifest.load(game, task_id)
    _advance_game_answer_phase(state, manifest)
    _ensure_game_challenge_before_check(state, manifest)

    if not state.current_phase_id:
        completion_result = task_service.complete_task(email, game, task_id, state)
        return _task_completed_payload(completion_result, "")

    result, manifest, state, _ = _execute_game_phase(
        email,
        game,
        task_id,
        endpoint,
        connection_id,
        state,
        manifest,
        source_action="accessible-run",
    )
    if not result["success"]:
        return _phase_failed_payload(result, manifest)

    can_complete, _ = TaskStateMachine(manifest, state).can_complete_task()
    if can_complete:
        completion_result = task_service.complete_task(email, game, task_id, state)
        return _task_completed_payload(completion_result, result.get("report_url", ""))
    return _phase_passed_payload(result, manifest)


def execute_game_command(
    action: str,
    email: str,
    game: str,
    npc: str,
    endpoint: str,
    connection_id: str,
    task_id: str = "",
) -> Dict[str, Any]:
    if action == "talk":
        return _handle_game_talk(email, game, npc, endpoint, connection_id)
    if action == "status":
        return _build_game_status_payload(email, game)
    if action == "reset":
        return _handle_game_reset(email, game)
    if action == "reset-all":
        return _handle_game_reset_all(email, game)
    if action == "skip":
        return _handle_game_skip(email, game)
    if action == "accessible-list":
        return _accessible_task_catalog(email, game)
    if action == "accessible-start":
        return _handle_accessible_start(email, game, task_id)
    if action == "accessible-run":
        return _handle_accessible_run(email, game, task_id, endpoint, connection_id)
    return _error_payload(f"Unsupported game action: {action}")


@durable_step
def execute_game_command_step(
    step_context,
    action: str,
    email: str,
    game: str,
    npc: str,
    endpoint: str,
    connection_id: str,
    task_id: str = "",
) -> Dict[str, Any]:
    del step_context
    return execute_game_command(action, email, game, npc, endpoint, connection_id, task_id)


@durable_execution
def lambda_handler(event: Dict[str, Any], context: DurableContext) -> Dict[str, Any]:
    connection_id = event.get("connection_id")
    endpoint = event.get("connection_endpoint")
    action = event.get("action")
    email = event.get("email", "")
    game = event.get("game", "")
    npc = event.get("npc", "")
    task_id = event.get("task_id", "")
    execution_guard_key = event.get("execution_guard_key", "")

    if not connection_id or not endpoint:
        return {
            "statusCode": 400,
            "body": json.dumps(_error_payload("Missing websocket connection details"), cls=DecimalEncoder),
        }

    try:
        payload = context.step(
            execute_game_command_step(action, email, game, npc, endpoint, connection_id, task_id)
        )
    except Exception as err:
        logger.exception("Game command failed")
        payload = _error_payload(str(err))
    finally:
        if execution_guard_key:
            execution_guard_repo.release(execution_guard_key)

    _push_game_update(endpoint, connection_id, action or "error", payload)
    return {"statusCode": 200, "body": json.dumps({"status": "OK"}, cls=DecimalEncoder)}
