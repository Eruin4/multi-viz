"""Translate Muse's FORMASTER requests into native Hermes Kanban Swarms."""

import fcntl
import json
import os
import pwd
import re
import sqlite3
import stat
import subprocess
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from hermes_chat import reply
from muse_swarm_inputs.data import BOARD, BOARD_DB, MAX_INPUTS, STAGING, card_details, reader
from muse_swarm_inputs.output import output_parts, output_present
from server import normalize_request

INBOX = Path("/home/muse/terminal-home/workspace/FORMASTER/hermes-inbox")
HERMES = Path.home() / ".local/bin/hermes"
LOCK = Path.home() / ".hermes/muse-hermes-swarm.lock"
WORKERS = frozenset({"muse-researcher", "muse-analyst"})
REVIEWER = "muse-reviewer"
WRITER = "muse-writer"
REQUEST_NAME = re.compile(r"muse-swarm-[a-z0-9][a-z0-9-]{0,63}\.json")
TASK_ID = re.compile(r"t_[a-zA-Z0-9_-]{1,64}")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_REQUEST = 32768
TERMINAL = {"done", "failed", "cancelled"}


def open_directory(path):
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_file(fd, name, owner, limit=MAX_REQUEST):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
            raise ValueError("Unexpected file owner or type")
        value = stream.read() if limit is None else stream.read(limit + 1)
    if limit is not None and len(value) > limit:
        raise ValueError(f"{name} exceeds {limit} bytes")
    return json.loads(value)


def request_args(value, name):
    if not isinstance(value, dict) or value.get("id") != name[:-5] or value.get("created_by") != "muse":
        raise ValueError("Request ID or author does not match the inbox protocol")
    goal, result, swarm = value.get("prompt"), value.get("deliverable"), value.get("swarm")
    if not all(isinstance(x, str) and x.strip() for x in (goal, result)) or not isinstance(swarm, dict):
        raise ValueError("Supply prompt, deliverable and a swarm object")
    workers = swarm.get("workers")
    if not isinstance(workers, list) or not workers or len(workers) > len(WORKERS):
        raise ValueError("Specify one or two Swarm workers")
    if swarm.get("verifier") != REVIEWER or swarm.get("synthesizer") != WRITER:
        raise ValueError(f"Use {REVIEWER} as verifier and {WRITER} as synthesizer")
    artifact = value.get("output_file")
    artifact_instruction = ""
    if artifact is not None:
        path = "FORMASTER/" + "/".join(output_parts(artifact))
        artifact_instruction = (
            f"The synthesizer must use muse_swarm_write after gate=pass to create {path}. "
            "Complete only after the tool confirms the write and include its path in the completion. "
            "If the write fails, block with the tool error. "
        )
    args = ["swarm", "--json", "--tenant", "muse", "--created-by", "muse",
            "--idempotency-key", name[:-5], "--verifier", REVIEWER, "--synthesizer", WRITER]
    assigned, notes = set(), []
    for worker in workers:
        if not isinstance(worker, dict):
            raise ValueError("Each worker must be an object")
        profile, title, task = (worker.get(key) for key in ("profile", "title", "task"))
        if not isinstance(profile, str) or profile not in WORKERS or profile in assigned:
            raise ValueError("Choose distinct approved worker profiles")
        if not isinstance(title, str) or not re.fullmatch(r"[^:\r\n\x00]{1,100}", title) or not title.strip():
            raise ValueError("Each worker title must fit on one line and omit colons")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("Each worker needs a task")
        assigned.add(profile)
        args.extend(("--worker", f"{profile}:{title}"))
        notes.append(f"- {profile}, card {title}: {task}")
    instructions = (
        f"{goal.strip().splitlines()[0][:80]}\n\n"
        "Use muse_swarm_read(index) to discover this swarm's inputs and cards. "
        "Read attached inputs with source=input and use source=assignment if these instructions are truncated. "
        "Use source=handoff for a worker or verifier's full completion summary and metadata, "
        "and source=blackboard for root comments. For large reads, continue at next_offset. "
        "Use these focused reads for verification. Workers and verifier should keep completion "
        "summaries under 800 characters describing findings, evidence references and blockers. "
        "Put extra detail in completion metadata. The synthesizer's completion summary is returned to Muse. "
        + artifact_instruction + "\n\n"
        f"Final deliverable: {result}\n\n"
        "Per-worker assignments:\n" + "\n".join(notes) + f"\n\nGoal:\n{goal}"
    )
    return [*args, "--", instructions]


def kanban(hermes, *args, json_output=True):
    result = subprocess.run(
        [str(hermes), "kanban", "--board", BOARD, *args],
        text=True, capture_output=True, timeout=30, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Hermes Kanban {args[0]} exited with code {result.returncode}")
    if json_output:
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Hermes Kanban {args[0]} returned invalid JSON") from exc


def cards_for(receipt):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("worker_ids"), list):
        raise ValueError("Invalid Swarm receipt")
    ids = [receipt.get("root_id"), *receipt["worker_ids"],
           receipt.get("verifier_id"), receipt.get("synthesizer_id")]
    if not all(isinstance(item, str) and TASK_ID.fullmatch(item) for item in ids):
        raise ValueError("Invalid native Kanban task IDs")
    return ids


def get_details(receipt, db):
    with reader(db) as conn:
        return card_details(conn, cards_for(receipt))


def current_status(receipt, details):
    ids = cards_for(receipt)
    final_id = receipt["synthesizer_id"]
    final = details[final_id]
    if final["status"] == "done":
        return "done", "Hermes Swarm completed.", final["summary"] or final["result"] or ""
    for card_status, swarm_status in (("archived", "failed"), ("blocked", "blocked"), ("triage", "blocked")):
        stopped = next((id_ for id_ in ids if details[id_]["status"] == card_status), None)
        if stopped:
            detail = details[stopped]
            output = detail["error"] or detail["summary"] or detail["last_failure_error"] or ""
            return swarm_status, f"Native Kanban card {stopped} is {card_status}.", output
    return "working", "Native Hermes Swarm submitted.", ""


def publish(fd, name, value, mode=0o644):
    tmp = "." + uuid.uuid4().hex + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(tmp, flags, 0o600, dir_fd=fd), "w", encoding="utf-8") as stream:
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass


def names(fd):
    return sorted(name for name in os.listdir(fd) if REQUEST_NAME.fullmatch(name))


def stage_inputs(request, request_id, waiting, owner, staging):
    names = request.get("input_names", [])
    if not names:
        return
    if not isinstance(names, list) or len(names) > 12 or not all(
        isinstance(name, str) and re.fullmatch(r"[^/\\\x00-\x1f]{1,180}", name) for name in names
    ):
        raise ValueError("Invalid input names")
    staging.mkdir(mode=0o700, exist_ok=True)
    filename = request_id + ".json"
    if (staging / filename).exists():
        return
    try:
        data = read_file(waiting, request_id + ".inputs.json", owner, MAX_INPUTS)
    except FileNotFoundError as exc:
        raise ValueError("The submitted input bundle is missing") from exc
    if not isinstance(data, dict) or set(data) != set(names) or not all(
        isinstance(text, str) and text.strip() for text in data.values()
    ):
        raise ValueError("Input bundle does not match the request")
    fd = os.open(staging, DIR_FLAGS)
    try:
        publish(fd, filename, data, mode=0o600)
    finally:
        os.close(fd)


def stage_output(request, request_id, staging):
    if request.get("output_file") is None:
        return
    output = "/".join(output_parts(request["output_file"]))
    staging.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(staging, DIR_FLAGS)
    try:
        publish(fd, request_id + ".output", output, mode=0o600)
    finally:
        os.close(fd)


def reply_task_id(request):
    task_id = request.get("reply_task_id")
    if task_id is not None:
        normalize_request({"from": "hermes", "to": "muse", "task_id": task_id, "text": "result"})
    return task_id


def archive_finished(value, name, waiting, working, archive):
    task_id = value.get("reply_task_id")
    if task_id:
        status = value["status"]
        label = status if status in {"done", "failed"} else "notification: cancelled"
        result_path = "FORMASTER/hermes-inbox/out/" + value["id"] + ".result.json"
        text = f"{label}: {value['summary']} {result_path}"
        if value.get("output_file") and status == "done":
            text += f"\n산출물: {value['output_file']}"
        try:
            reply(task_id, text, "swarm:" + value["id"])
        except (OSError, ValueError) as exc:
            print(f"{value['id']}: chat reply will retry ({exc})", flush=True)
            return
    archive_request(name, waiting, working, archive)


def cancel_requested(waiting, name, owner):
    try:
        control = read_file(waiting, name, owner)
    except FileNotFoundError:
        return False
    if control != {"id": name.removesuffix(".cancel.json"), "created_by": "muse"}:
        raise ValueError("Invalid Swarm cancellation")
    return True


def cancel_cards(hermes, receipt, details):
    # A downstream card could become ready when its parent is archived.
    active = [id_ for id_ in reversed(cards_for(receipt))
              if details[id_]["status"] not in {"done", "archived"}]
    for id_ in active:
        kanban(hermes, "archive", id_, json_output=False)


def archive_request(name, waiting, working, archive):
    request_id = name[:-5]
    for suffix in (".inputs.json", ".cancel.json"):
        sidecar = request_id + suffix
        try:
            os.rename(sidecar, sidecar, src_dir_fd=waiting, dst_dir_fd=archive)
        except FileNotFoundError:
            pass
    os.rename(name, name, src_dir_fd=working, dst_dir_fd=archive)


def process(inbox=INBOX, hermes=HERMES, lock=LOCK, owner=None, db=BOARD_DB, staging=STAGING):
    if owner is None:
        owner = pwd.getpwnam("muse").pw_uid
    with ExitStack() as stack:
        gate = stack.enter_context(lock.open("a", encoding="utf-8"))
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        root = open_directory(inbox)
        stack.callback(os.close, root)
        buckets = []
        for bucket in ("in", "processing", "out", "done"):
            fd = os.open(bucket, DIR_FLAGS, dir_fd=root)
            stack.callback(os.close, fd)
            buckets.append(fd)
        waiting, working, out, archive = buckets
        active = set(names(working))
        archived = set(names(archive))
        for name in names(waiting):
            if name in active or name in archived:
                continue
            os.rename(name, name, src_dir_fd=waiting, dst_dir_fd=working)
            active.add(name)
            break

        for name in sorted(active - archived):
            result_name = name[:-5] + ".result.json"
            receipt, details = None, {}
            old = None
            cancel_error = None
            task_id = artifact = None
            try:
                try:
                    old = read_file(out, result_name, os.geteuid(), limit=None)
                except FileNotFoundError:
                    pass
                if old and old["status"] in TERMINAL:
                    archive_finished(old, name, waiting, working, archive)
                    continue
                request_id = name[:-5]
                try:
                    cancelled = cancel_requested(waiting, request_id + ".cancel.json", owner)
                except (ValueError, OSError) as exc:
                    cancelled, cancel_error = False, f"Cancellation ignored: {exc}"
                if old:
                    receipt = old["swarm"]
                    task_id = old.get("reply_task_id")
                    artifact = old.get("output_file")
                if not receipt:
                    request = read_file(working, name, owner)
                    task_id = reply_task_id(request)
                    args = request_args(request, name)
                    if request.get("output_file") is not None:
                        artifact = "FORMASTER/" + "/".join(output_parts(request["output_file"]))
                    # A previous process may have submitted the graph before its receipt was published.
                    with reader(db) as conn:
                        prior = conn.execute(
                            "SELECT 1 FROM tasks WHERE tenant = 'muse' AND idempotency_key = ?",
                            (request_id,),
                        ).fetchone()
                    if not cancelled or prior:
                        stage_inputs(request, request_id, waiting, owner, staging)
                        stage_output(request, request_id, staging)
                        receipt = kanban(hermes, *args)
                if receipt:
                    details = get_details(receipt, db)
                    status, summary, output = current_status(receipt, details)
                    if status == "done" and artifact and not output_present(artifact):
                        status, summary, output = "failed", "The declared Swarm output was not created.", ""
                if cancelled and (not receipt or status != "done"):
                    if receipt:
                        cancel_cards(hermes, receipt, details)
                        details = get_details(receipt, db)
                    status, summary, output = "cancelled", "Muse cancelled this Swarm.", ""
            except (ValueError, OSError) as exc:
                status, summary, output = "failed", str(exc), ""
            except (RuntimeError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
                # A transient native CLI failure does not cancel actual Kanban work.
                print(f"{name[:-5]}: {exc}", flush=True)
                continue
            value = {"id": name[:-5], "status": status, "summary": summary, "output": output,
                     "board": BOARD, "swarm": receipt,
                     "cards": {id_: d["status"] for id_, d in details.items()}, "card_details": details}
            if cancel_error:
                value["control_error"] = cancel_error
            if task_id:
                value["reply_task_id"] = task_id
            if artifact:
                value["output_file"] = artifact
            if status in TERMINAL:
                value["finished_at"] = datetime.now(timezone.utc).isoformat()
            if value != old:
                publish(out, result_name, value)
                print(f"{value['id']} {status}", flush=True)
            if status in TERMINAL:
                archive_finished(value, name, waiting, working, archive)


if __name__ == "__main__":
    process()
