"""Return Hermes answers to the originating FORMASTER chat task."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import server as hub

STATE = Path.home() / ".hermes/state/muse-hermes-chat.json"
HERMES = Path.home() / ".local/bin/hermes"
MAX_QUESTION = 8_000


def reply(task_id, text, reply_key, *, path=None):
    event = hub.normalize_request({"from": "hermes", "to": "muse", "task_id": task_id, "text": text})
    hub.append_chat(dict(event, ts=hub.utc_now(), in_reply_to=reply_key), path)


def answer(question, hermes):
    prompt = (
        "Answer the following question for Muse in the FORMASTER chat. Use the language of the "
        "question. Give a direct, concise reply. This chat turn has no tools. If the answer "
        "depends on files or action in FORMASTER, direct Muse to submit a Hermes Swarm with "
        "--reply-task-id. Never claim to have performed work.\n\nQuestion:\n" + question
    )
    completed = subprocess.run(
        [str(hermes), "--ignore-rules", "--toolsets", "", "-z", prompt],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=90, check=False,
    )
    body = completed.stdout.strip()
    if completed.returncode or not body:
        raise RuntimeError(f"Hermes returned no answer (exit {completed.returncode})")
    return body[:MAX_QUESTION]


def incoming(raw, hub_kinds):
    try:
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get("from") != "muse":
            return None
        text = row["text"]
        if not isinstance(text, str):
            return None
        task_id, kind, _, _ = hub.message_details(text, row.get("task_id"))
        kind = hub_kinds.get(row.get("ts"), kind)
        if kind not in {"question", "task"} or not task_id:
            return None
        if kind == "task" and not hub.TASK_TAG.match(text.lstrip()) and row.get("ts") not in hub_kinds:
            return None
        hub.normalize_request({"from": "muse", "to": "hermes", "task_id": task_id, "text": text})
        return task_id, kind, text
    except (KeyError, TypeError, ValueError, RecursionError):
        return None


def poll(chat=hub.CHAT, state=STATE, hermes=HERMES, *, initialize=False):
    with hub.file_lock(state), chat.open("rb") as stream:
        info = os.fstat(stream.fileno())
        identity = [info.st_dev, info.st_ino]
        try:
            progress = hub.read_json(state)
        except FileNotFoundError:
            # Start with new chat traffic. Existing requests may be superseded.
            hub.write_json(state, {"file": identity, "offset": info.st_size})
            return
        if initialize:
            return
        offset = progress["offset"] if progress["file"] == identity else 0
        if offset > info.st_size:
            offset = 0
        stream.seek(offset)
        kinds = {row["ts"]: row["kind"] for row in hub.load_data()["traffic"]
                 if row["from"] == "muse" and row["to"] == "hermes"}
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            request = incoming(raw, kinds)
            if request:
                task_id, kind, text = request
                key = "chat:" + hashlib.sha256(raw).hexdigest()
                try:
                    if kind == "question" and len(text) <= MAX_QUESTION:
                        response = "answer: " + answer(text, hermes)
                    elif kind == "question":
                        response = "answer: 질문을 8,000자 이내로 줄여 다시 보내 주세요."
                    else:
                        response = "notification: 실행 요청은 Hermes 스웜으로 제출해 주세요. " \
                                   f"--reply-task-id {task_id}를 지정하면 이 대화로 결과를 돌려드립니다."
                except (RuntimeError, subprocess.TimeoutExpired) as exc:
                    print(f"Hermes chat {task_id}: {exc}", flush=True)
                    response = "failed: Hermes가 채팅 답변을 생성하지 못했습니다. 질문을 다시 보내 주세요."
                reply(task_id, response, key, path=chat)
            offset += len(raw)
            if request:
                break
        if progress != {"file": identity, "offset": offset}:
            hub.write_json(state, {"file": identity, "offset": offset})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    polling = sub.add_parser("poll")
    polling.add_argument("--initialize", action="store_true")
    posting = sub.add_parser("reply")
    posting.add_argument("--task-id", required=True)
    posting.add_argument("--reply-key", required=True)
    args = parser.parse_args()
    if args.command == "poll":
        poll(initialize=args.initialize)
    else:
        reply(args.task_id, sys.stdin.read().strip(), args.reply_key)


if __name__ == "__main__":
    main()
