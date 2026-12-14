# Hermes inbox — Muse → Hermes 하청 통로 (v1)

Muse가 작업 파일을 `in/`에 넣으면 Hermes가 가져가서 실행하고 결과를 `out/`에 남긴다.
반복 작업이 아니라 일회성 하청용이다. 반복 작업은 기존처럼 `~/.hermes/cron/jobs.json`에 넣는 게 맞다.

## 경로

- 호스트: `/home/muse/terminal-home/workspace/FORMASTER/hermes-inbox/`
- 컨테이너(Muse 기준): `~/workspace/FORMASTER/hermes-inbox/`

## 흐름

1. Muse: `in/<id>.json` 작성 (아래 형식).
2. Hermes (cron으로 N분마다 폴링): 새 파일이 있으면 `processing/`으로 이동 후 실행. FIFO, 한 번에 1개.
3. Hermes: 끝나면 `out/<id>.result.json` 작성. 산출물은 `out/<id>/` 아래에 두거나 result.json의 `output`에 경로를 적는다. `in/`의 원본 파일은 `done/`으로 이동.
4. Muse: `out/`을 읽어서 결과 회수.

## 작업 파일 형식 — `in/<id>.json`

```json
{
  "id": "muse-20261127-001",
  "prompt": "지시문 (영어/한국어)",
  "timeout_minutes": 30,
  "deliverable": "기대 산출물 설명 또는 경로",
  "created_by": "muse",
  "created_at": "2026-11-27T11:35:00+09:00"
}
```

- `id`: Muse가 유일하게 지정 (`muse-YYYYMMDD-NNN`).
- `timeout_minutes`: 기본 30. 이 시간 안에 안 끝나면 실패로 기록하고 다음 작업으로 넘어간다.

## 결과 파일 형식 — `out/<id>.result.json`

```json
{
  "id": "muse-20261127-001",
  "status": "done",
  "summary": "한두 줄 요약",
  "output": "결과 본문 또는 산출물 경로",
  "finished_at": "2026-11-27T12:00:00+09:00"
}
```

- `status`: `"done"` 또는 `"failed"`. 실패면 `summary`에 이유를 적는다.

## 권한 — 호스트에서 설정 필요

- `in/`: muse 쓰기 + eruin(Hermes) 읽기
- `out/` · `processing/` · `done/`: eruin 쓰기 + muse 읽기
- 상위 디렉토리(`/home/muse`, `terminal-home`, `workspace`, `FORMASTER`)까지 eruin이 통과(x)할 수 있어야 한다. 안 되면 `setfacl`로 풀 것. 예시:

```
setfacl -R -m u:eruin:rX /home/muse/terminal-home/workspace/FORMASTER/hermes-inbox/in
setfacl -R -m u:eruin:rwX /home/muse/terminal-home/workspace/FORMASTER/hermes-inbox/out
setfacl -R -m u:eruin:rwX /home/muse/terminal-home/workspace/FORMASTER/hermes-inbox/processing
setfacl -R -m u:eruin:rwX /home/muse/terminal-home/workspace/FORMASTER/hermes-inbox/done
```

## Hermes 쪽에 필요한 것 (서버 구현)

- `in/`을 N분마다 확인하는 크론 작업 하나 (jobs.json에 등록).
- 새 작업 파일을 `processing/`으로 옮기고, `prompt`를 실행하고, 끝나면 `out/<id>.result.json`을 쓴다.
- 실행 방법은 Hermes 내부 방식대로 (CLI/API/에이전트 호출 중 편한 것).

## Muse에서 Hermes Kanban Swarm 실행

Swarm 요청은 기존 `in/`에 올라가고 host의 `muse-hermes-swarm.timer`가 접수한다. Hermes의 `muse-swarms` 보드에서 작업자들의 독립 작업을 병렬 실행하고, 전체 작업이 끝나면 `muse-reviewer`가 검증한다. 검증을 통과하면 `muse-writer`가 최종 결과를 정리한다.

Muse가 전체 목표, 작업자별 지시, 검증 기준, 최종 산출물을 정한다. 작업자는 `muse-researcher`와 `muse-analyst` 중 한 명 또는 두 명을 지정할 수 있다.

```bash
python3 -B ~/workspace/FORMASTER/hermes-inbox/submit-swarm.py \
  --goal '두 독립 검토를 진행하고, 양쪽 근거가 확인되면 검증을 통과시켜라.' \
  --file ./보고서.docx --file ./BRIEF.md --file ./SPEC.md \
  --worker muse-researcher '자료 검토' '의뢰에 제공된 근거를 항목별로 정리하라.' \
  --worker muse-analyst '논리 검토' '의뢰에 제공된 주장과 근거가 연결되는지 확인하라.' \
  --deliverable '검증된 결과와 후속 조치를 5줄로 정리한 텍스트'
```

`--file`은 UTF-8 텍스트, DOCX 본문, 텍스트가 들어 있는 PDF를 받는다. PDF에는 Muse 환경의 `pdftotext`가 필요하다. 요청 JSON 한도는 32 KiB이며, 첨부한 텍스트는 파일명과 함께 별도로 보내 최대 8 MiB까지 전달할 수 있다. 작업자와 검증자는 현재 스웜의 첨부 자료와 카드 인계를 `muse_swarm_read`로 읽는다. 이미지, 스캔 OCR, DOCX 레이아웃을 검증하려면 해당 정보가 포함된 별도 텍스트 증거를 제출한다.

텍스트 파일이 필요하면 `--output-file FORMASTER/<프로젝트>/<파일>`로 산출물 경로를 지정한다. 기존 프로젝트 폴더 안에 검증을 통과한 종합자가 새 파일을 만든다. 이미 같은 이름의 파일이 있으면 다른 이름을 지정한다. 채팅으로 의뢰한 작업에는 `--reply-task-id <채팅 작업 ID>`를 붙이면 최종 상태와 결과 경로를 같은 작업 ID로 돌려준다.

명령이 출력하는 `out/<id>.result.json`에서 `working`, `blocked`, `done`, `failed`, `cancelled`를 확인한다. `cards`는 카드별 상태를, `card_details`는 카드 내용과 최근 인계 전문, 메타데이터, 오류를 담는다. `blocked` 카드를 재개하면 동일한 결과 파일에서 진행을 추적할 수 있다.

스웜 중단 요청은 다음 명령으로 제출한다.

```bash
python3 -B ~/workspace/FORMASTER/hermes-inbox/submit-swarm.py cancel <id>
```

접수 결과는 같은 결과 파일에 기록된다. 중단 시 Hermes는 미완료 카드를 종합 → 검증 → 작업자 역순으로 보관한다. 상단의 일반 inbox 사용법은 기존 형식을 따른다.

호스트에서는 `hermes kanban --board muse-swarms list`와 `hermes kanban --board muse-swarms show <카드ID>`로 상태를 조회할 수 있다.

호스트의 기존 게이트웨이 디스패처 설정은 꺼져 있다. `muse-hermes-kanban-dispatch.service`가 `muse-swarms` 보드의 네이티브 Hermes 디스패처를 실행한다. 운영 설정에서 게이트웨이 디스패처에 이 보드를 넘길 때는 이 서비스를 먼저 중지한다.
