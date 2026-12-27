"""Submit an explicit Hermes Kanban Swarm from the Muse workspace."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path

MAX_INPUTS = 8 * 1024 * 1024
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def extract_text(path):
    suffix = path.suffix.lower()
    if suffix == ".docx":
        with zipfile.ZipFile(path) as docx, docx.open("word/document.xml") as stream:
            xml = stream.read(MAX_INPUTS + 1)
        if len(xml) > MAX_INPUTS:
            raise ValueError(f"{path.name} contains more than 8 MiB of document XML")
        document = ET.fromstring(xml)
        return "\n".join(
            "".join(node.text or "" for node in paragraph.iter(WORD + "t"))
            for paragraph in document.iter(WORD + "p")
        )
    if suffix == ".pdf":
        try:
            result = subprocess.run(["pdftotext", "-layout", str(path.resolve()), "-"],
                                    capture_output=True, check=True, timeout=30)
        except FileNotFoundError as exc:
            raise ValueError("PDF input requires pdftotext in the Muse environment") from exc
        return result.stdout.decode("utf-8")
    with path.open("rb") as stream:
        return stream.read(MAX_INPUTS + 1).decode("utf-8")


def write_message(destination, payload):
    with tempfile.NamedTemporaryFile(dir=destination.parent, mode="wb", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), 0o660)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inbox = Path(__file__).resolve().parent
    if sys.argv[1:2] == ["cancel"]:
        parser.add_argument("action", choices=["cancel"])
        parser.add_argument("request_id")
        args = parser.parse_args()
        request_id = args.request_id
        if not re.fullmatch(r"muse-swarm-[a-z0-9][a-z0-9-]{0,63}", request_id):
            parser.error("invalid Muse swarm ID")
        name = request_id + ".json"
        if (inbox / "done" / name).exists():
            parser.error("this swarm already has a terminal result")
        if not any((inbox / folder / name).exists() for folder in ("in", "processing")):
            parser.error("no queued or active request with that ID")
        write_message(inbox / "in" / (request_id + ".cancel.json"),
                      json_bytes({"id": request_id, "created_by": "muse"}))
        print(inbox / "out" / (request_id + ".result.json"))
        return

    parser.add_argument("--goal", required=True)
    parser.add_argument("--deliverable", required=True)
    parser.add_argument("--output-file", help="New text file in a FORMASTER project directory")
    parser.add_argument("--reply-task-id", help="Reply to this hermes-chat task when the swarm ends")
    parser.add_argument("--worker", nargs=3, action="append", required=True,
                        metavar=("PROFILE", "TITLE", "TASK"))
    parser.add_argument("--file", type=Path, action="append", default=[],
                        help="Add a UTF-8 text, DOCX, or text-based PDF input (repeatable)")
    args = parser.parse_args()
    if not args.goal.strip() or not args.deliverable.strip():
        parser.error("goal and deliverable must be non-empty")
    allowed = {"muse-researcher", "muse-analyst"}
    workers = []
    for profile, title, task in args.worker:
        if profile not in allowed or any(worker["profile"] == profile for worker in workers):
            parser.error("choose distinct worker profiles from muse-researcher and muse-analyst")
        if not title.strip() or len(title) > 100 or any(c in title for c in ":\r\n") or not task.strip():
            parser.error("each worker needs a task and a one-line title without colons")
        workers.append({"profile": profile, "title": title, "task": task})

    at = datetime.now(timezone.utc)
    task_id = "muse-swarm-" + at.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
    destination = inbox / "in" / (task_id + ".json")
    data = {
        "id": task_id, "created_by": "muse", "created_at": at.isoformat(),
        "prompt": args.goal, "deliverable": args.deliverable,
        "swarm": {"workers": workers, "verifier": "muse-reviewer", "synthesizer": "muse-writer"},
    }
    if args.output_file is not None:
        data["output_file"] = args.output_file
    if args.reply_task_id is not None:
        data["reply_task_id"] = args.reply_task_id
    if len(args.file) > 12:
        parser.error("submit at most twelve input files")
    inputs = {}
    for path in args.file:
        if path.name in inputs or not re.fullmatch(r"[^/\\\x00-\x1f]{1,180}", path.name):
            parser.error("input filenames must be distinct basenames no longer than 180 characters")
        try:
            contents = extract_text(path)
        except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
            parser.error(f"could not extract {path.name}: {exc}")
        if not contents.strip():
            parser.error(f"{path.name} contains no extractable text")
        inputs[path.name] = contents
    bundle = json_bytes(inputs)
    if len(bundle) > MAX_INPUTS:
        parser.error("combined extracted input exceeds 8 MiB")
    if inputs:
        data["input_names"] = list(inputs)
    payload = json_bytes(data)
    if len(payload) > 32768:
        parser.error("request exceeds 32 KiB; submit longer source text with --file")
    if inputs:
        sidecar = inbox / "in" / (task_id + ".inputs.json")
        write_message(sidecar, bundle)
    try:
        write_message(destination, payload)
    except OSError:
        if inputs:
            sidecar.unlink(missing_ok=True)
        raise
    print(inbox / "out" / (task_id + ".result.json"))


if __name__ == "__main__":
    main()
