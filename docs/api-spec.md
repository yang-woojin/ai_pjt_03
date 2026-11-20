# 백엔드 API 명세

## 실행

```powershell
.\.venv\Scripts\Activate.ps1
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

사용자 화면은 `http://127.0.0.1:8000/`, API 문서는 `/docs`, OpenAPI 스키마는 `/openapi.json`에서 확인한다. 서버는 `/api/chat`, `/api/plans`, `/api/logs` 경로로 대화·계획·로그를 제공한다.

## F3018 프론트엔드 화면

`frontend/index.html`, `styles.css`, `app.js`로 구성하며 FastAPI가 `/`와 `/assets`에서 제공한다. 프론트엔드 소스와 Agent·서버 코드를 폴더로 구분했다. 화면은 기존 API를 상대 경로로 호출한다.

- 영화 찾기 화면에서 관람 조건과 후속 요청을 입력한다. 추천 후보의 러닝타임·계산 시각·영화관·판단 기준·확인 질문을 표시한다. 브라우저에 세션 식별자를 보관하며, 새 대화 버튼으로 초기화한다. 화면의 대화 내역은 현재 탭에서 유지한다.
- 추천의 계획으로 저장 버튼에서 날짜·시각·영화관을 확인한다. 시간이 겹쳐도 저장하고 겹치는 계획을 함께 안내한다.
- 관람 계획 화면에서 상세 조회 후 수정 양식을 채우고, 수정·삭제 후 목록을 재조회한다. 삭제 확인창과 20개 단위 페이지 조회를 제공한다.
- 처리 중 상태, 호출 한도·연결·입력 오류와 저장 경고를 표시한다. 동적 문자열은 textContent로 렌더링하고 장소 링크는 HTTP·HTTPS 주소로 제한한다.

`node --check frontend/app.js`와 `python verify_frontend.py`로 구문·리소스 제공을 검사한다. `python verify_frontend.py --serve`는 모의 응답·임시 DB로 8001번 포트의 별도 브라우저 검증 환경을 실행한다.

브라우저에서 추천 → 저장 → 겹침 안내 → 시각 수정 → 삭제와 목록 자동 갱신, 호출 한도 오류 안내를 확인했다. 쓰기 검증은 임시 DB에서 수행했다. 실제 서비스에서도 추천 10편 표시를 확인했다. 좁은 화면의 레이아웃을 확인하고 `output/frontend/movie-planner.jpg`에 화면 예시를 저장했다.

## F3017 대화 요청

`POST /api/chat`

```json
{
  "message": "토요일 오후 3시 이후 강남에서 오후 7시 전에 끝나는 영화 추천",
  "session_id": "demo",
  "max_replans": 3
}
```

`message`는 공백을 제외한 내용이 있어야 한다. `session_id`를 생략하면 서버가 UUID를 생성한다. 후속 요청에서는 응답받은 세션 식별자를 다시 전송한다. `max_replans`는 0~10 사이의 정수이며 기본값은 3이다.

HTTP 200 응답 필드는 다음과 같다.

| 필드 | 내용 |
| --- | --- |
| `session_id` | 다음 요청에 사용할 대화 세션 |
| `run_id` | 이번 실행의 식별자. 로그 상세 조회의 필터에 사용 |
| `response` | 추천·제외·판단 보류 후보, 영화관, 판단 근거, 안내와 확인 질문을 담은 F3011 최종 응답 |
| `trace` | 이번 요청의 실제 LangGraph 노드 실행 순서. 재계획 노드 반복 포함 |
| `warnings` | 로그 저장 또는 대화 맥락 저장 실패 안내 |

날짜·시각이 부족하면 확인 질문이 있는 정상 응답을 반환한다. 대화 맥락은 직전 조건과 응답 요약으로 저장하고, 원본 실행 이벤트는 F3013 로그 저장소에 저장한다. 로그 조회는 `GET /api/logs/{session_id}?run_id={run_id}`로 연결한다. 추천 중 사용자가 선택한 영화와 확정한 날짜·시각을 `POST /api/plans`로 저장한다.

| HTTP 상태 | 대화 API 오류 |
| --- | --- |
| 409 | `MEMORY_CONFLICT`. 같은 세션의 다른 요청이 먼저 맥락을 갱신함 |
| 422 | 메시지·세션·재계획 상한 입력 오류 |
| 500 | `AGENT_ERROR`. Agent 내부 처리 실패. 오류 원문은 응답에 포함하지 않음 |
| 502 | `LLM_ERROR`. LLM 호출 또는 구조화 응답 처리 실패 |
| 503 | `LLM_CONFIG_ERROR`, `INVALID_KEY`, `LLM_RATE_LIMITED`, `MEMORY_UNAVAILABLE` |

409·500·502·503 응답은 `detail` 안에 `code`, `message`, `session_id`, `run_id`를 담는다. 실행 시작 전 오류이면 `run_id`는 null일 수 있다. LLM 오류로 끝난 요청은 기존 대화 맥락을 갱신하지 않는다. 로그 저장 실패는 답변의 `warnings`로 알린다. 맥락 저장 실패도 생성된 답변과 경고를 반환한다.

`python verify_chat_api.py`로 실제 LangGraph와 임시 SQLite를 사용해 대화 → 계획 저장 → 로그 조회, 후속 요청, 누락 조건, 동시 요청 충돌, LLM 오류·호출 한도·설정 누락, 저장소 실패의 API 계약을 검증한다. LLM·외부 Tool 응답은 모의 데이터로 주입한다.

## F3019 실시간 실행 과정

`POST /api/chat/stream`

입력은 `/api/chat`의 `ChatRequest`와 같다. 응답은 `text/event-stream`이며 각 프레임에 `event`와 JSON `data`가 있다. 프레임은 빈 줄로 구분한다.

| event | data |
| --- | --- |
| `session` | 요청의 `session_id`. 실행 시작 전에 전송 |
| `progress` | F3012 원본 `ExecutionEvent`. 발생 순서대로 전송 |
| `result` | `/api/chat`의 성공 응답과 같은 `ChatResponse`. 마지막 프레임 |
| `error` | 원래 HTTP 상태를 담은 `status_code`와 `ChatErrorDetail`의 `detail`. 마지막 프레임 |

스트림 시작 후 처리 오류는 HTTP 200 응답 안의 `error` 프레임으로 전달한다. 입력 검증 실패는 스트림 시작 전 HTTP 422 JSON이다. 데이터가 없는 동안 주석 형태의 keep-alive를 전송한다. 클라이언트 연결이 종료되면 전달을 중단하며, 이미 시작한 Agent는 로그·대화 맥락 처리를 마친다. 기존 JSON `/api/chat`도 계속 제공한다.

프론트엔드는 이 경로를 사용해 단계 진입·완료, Tool 요청·응답과 소요 시간, LLM 의도 판단·이유를 표시한다. 동일 호출 식별자의 요청·응답을 한 행에서 갱신하고, 재계획은 회차와 사유를 별도 행으로 표시한다. 캐시 재사용과 건너뛴 작업도 구분한다. API 키 오류는 키 값 없이 설정·권한 확인 안내를 표시한다. 실패가 포함된 기록은 펼친 상태로 보여준다.

`frontend/stream.mjs`는 네트워크 청크와 UTF-8 한글이 나뉜 경우를 처리한다. Windows MIME 설정과 관계없이 `/assets/app.js`와 `/assets/stream.mjs`는 JavaScript 형식으로 제공한다.

`python verify_chat_stream.py`의 6개 검증에서 최종 응답 전 단계 전달, 저장 이벤트와 전송 순서 일치, 키·호출 한도 오류, 재계획·캐시, 부분 실패 후 진행, 로그 저장 실패 시 실시간 전달을 확인했다. `node verify_stream.mjs`로 한글·CRLF·keep-alive·청크 경계·잘못된 JSON을 확인했다. 기존 대화 API 검증 8개와 정적 리소스 검사도 통과했다.

브라우저 검증에서 실제 서비스의 분석 진행 표시, 추천 10편, Tool 호출 12건과 소요 시간을 확인했다. 임시 DB·모의 응답으로 재계획 1~3회와 캐시 재사용, 키 누락 실패 표시 및 후속 단계 진행을 확인했다. 화면 예시는 `output/frontend/execution-timeline.jpg`에 저장했으며 모의 키 누락 사례다.

## F3015 관람 계획 저장

`POST /api/plans`

Agent 응답의 영화 코드·제목과 사용자가 선택한 관람 날짜·시각을 입력해 저장한다. 저장할 때 외부 API나 LLM을 호출하지 않는다. 영화관 이름은 선택 입력이다. 예시의 시각은 입력 형식 설명용이며 실제 상영 일정 확인은 별도로 수행한다.

```json
{
  "movie_code": "20264957",
  "title": "선택한 영화명",
  "viewing_date": "2026-11-21",
  "start_time": "15:00",
  "end_time": "16:38",
  "theater_name": "선택한 영화관"
}
```

날짜는 `YYYY-MM-DD`, 시각은 한국 현지 시각 `HH:MM`이다. 종료 날짜 `end_date`를 생략하면 관람 날짜를 적용한다. 자정을 넘기면 종료 날짜를 명시한다. 예를 들어 `viewing_date=2026-11-21`, `start_time=23:30`, `end_date=2026-11-22`, `end_time=01:08`로 저장할 수 있다. 빈 제목·영화 코드, 잘못된 날짜·시각, 시작 이하의 종료 일시는 HTTP 422다.

성공 시 HTTP 201과 다음 필드를 반환한다.

| 필드 | 내용 |
| --- | --- |
| `plan` | 입력한 값과 서버 생성 `plan_id`(UUID), `created_at`(UTC 생성 일시) |
| `overlapping_plans` | 저장 시점에 시간이 겹치는 기존 계획 전체 |
| `message` | 저장 완료와 겹치는 계획 수 안내 |

겹침은 `기존 시작 < 새 종료` 및 `기존 종료 > 새 시작`으로 판단한다. 같은 날짜의 겹침과 전날 시작해 자정을 넘기는 겹침도 찾는다. 한 계획의 종료와 다른 계획의 시작이 같은 시각이면 연속 계획으로 처리한다. 겹침이 있어도 저장한다. 겹침 조회와 저장은 하나의 트랜잭션에서 실행한다.

## F3015 계획 목록과 상세 조회

- `GET /api/plans?limit=50&offset=0`은 시작 일시 순서로 `items`, `total`, `limit`, `offset`을 반환한다. `limit`은 1~200, `offset`은 0 이상이다.
- `GET /api/plans/{plan_id}`는 해당 계획 전체를 반환한다. 등록되지 않은 UUID는 HTTP 404, UUID 형식 오류는 HTTP 422다.

목록과 상세에는 영화 코드·제목·관람 날짜·시작/종료 시각·종료 날짜·선택 영화관·생성 일시를 제공한다. 기본 저장 파일은 프로젝트 루트의 `plans.sqlite3`이며 Git에서 제외한다.

`python verify_plan_api.py`로 저장·목록·상세·재시작 후 조회, 시간 겹침·맞닿는 시각·다른 날짜·자정 이후, 잘못된 입력·동시 저장·DB 잠금 실패를 검증한다. 임시 SQLite 저장소를 사용한다.

## F3016 계획 수정

`PUT /api/plans/{plan_id}`

F3015 저장 요청과 같은 전체 입력 형식으로 영화·관람 날짜·시작 및 종료 시각·선택 영화관을 수정한다. 필수 항목을 모두 전송하고, 선택 영화관을 비우려면 `theater_name=null`을 사용한다. `end_date`를 생략하면 새 관람 날짜를 적용하므로, 자정을 넘기는 계획은 종료 날짜도 전송한다.

성공 시 HTTP 200과 `plan`, `overlapping_plans`, `message`를 반환한다. `plan_id`와 `created_at`은 기존 값을 유지한다. 수정된 시간으로 겹침을 다시 계산하며 자기 자신은 겹침 목록에서 제외한다. 겹치는 다른 계획이 있어도 수정을 완료하고 알려준다.

기존 계획을 찾을 수 없으면 HTTP 404, 입력 오류는 HTTP 422다. 수정과 겹침 조회는 하나의 트랜잭션으로 처리하며 저장 오류 시 원본을 유지한다. 이후 목록·상세 조회에는 변경된 값이 즉시 반환된다.

## F3016 계획 삭제

`DELETE /api/plans/{plan_id}`

성공 시 HTTP 204와 빈 본문을 반환한다. 삭제된 계획은 이후 목록에서 제외되고 상세 조회는 HTTP 404다. 해당 계획이 없거나 같은 삭제를 다시 요청하면 HTTP 404다. 다른 계획과 실행 로그는 각 저장소에 유지된다.

수정·삭제 동시 요청은 SQLite 쓰기 트랜잭션으로 직렬화하여 삭제된 계획이 수정 작업으로 다시 생성되는 것을 방지한다. 저장소 잠금 등은 HTTP 503으로 안내한다. F3018 관리 화면은 작업 성공 후 목록을 다시 조회해 변경 결과를 반영한다.

`python verify_plan_api.py`의 13개 검증에는 수정 후 식별자·생성 일시 보존, 날짜 변경, 자기 자신을 제외한 겹침 재계산, 잘못된 수정의 원본 보존, 삭제 후 목록·상세 반영, 동시 수정·삭제가 포함된다.

## F3014 로그 목록 조회

`GET /api/logs?limit=50&offset=0`

세션별 로그 목록을 마지막 이벤트 시각의 내림차순으로 반환한다. `limit`은 1~200, `offset`은 0 이상의 정수다. 저장소가 비어 있으면 빈 목록과 `total=0`을 반환한다.

```json
{
  "items": [
    {
      "session_id": "demo",
      "run_count": 2,
      "event_count": 34,
      "first_event_at": "2026-11-20T01:00:00Z",
      "last_event_at": "2026-11-20T01:01:00Z"
    }
  ],
  "total": 1,
  "limit": 50,
  "offset": 0
}
```

## F3014 특정 세션 상세 조회

`GET /api/logs/{session_id}`

선택한 세션의 원본 이벤트를 반환한다. 여러 실행이 있으면 실행별 최초 발생 시각으로 묶어 정렬하고, 각 실행 안에서는 `sequence` 순서대로 반환한다. `?run_id=실행식별자`를 지정하면 해당 세션에 속한 실행 하나로 제한한다.

응답 필드는 `session_id`, `run_id`(전체 실행 조회 시 null), `event_count`, `events`다. `events`에는 F3012의 `ExecutionEvent` 원본 전체가 들어간다. 지정 세션 또는 세션 내 실행이 없으면 HTTP 404를 반환한다.

## F3014 세션 로그 삭제

`DELETE /api/logs/{session_id}`

해당 세션의 모든 실행 이벤트를 하나의 트랜잭션으로 삭제한다. 다른 세션의 로그와 대화 맥락은 각 저장소에 유지한다. 응답 예시는 다음과 같다.

```json
{"session_id": "demo", "deleted_events": 34, "deleted_runs": 2}
```

삭제할 로그가 없으면 HTTP 404다. 삭제된 실행 식별자는 내부 삭제 기록에 보관하여 실행 중이던 작업의 지연 이벤트가 로그를 되살리는 것을 막는다. 이후 같은 세션의 새 실행은 새 `run_id`로 정상 저장한다. 삭제된 실행의 후속 이벤트는 `LoggingAgent.suppressed_count`로 구분한다.

로그 상세 경로의 허용 메서드는 GET·DELETE다. PUT·PATCH 요청은 HTTP 405로 응답한다.

## 오류와 검증

| HTTP 상태 | 의미 |
| --- | --- |
| 404 | 해당 세션 또는 실행 로그가 없음 |
| 405 | 지원하는 조회·삭제 이외의 메서드 요청 |
| 422 | 페이지 범위·쿼리 입력 형식 오류 |
| 503 | DB 잠금이나 파일 접근 문제. 응답에는 사용자 안내 문구를 반환함 |

`python verify_log_api.py`로 목록·페이지·빈 저장소, 세션 및 실행 분리, 원본·순번, 삭제·지연 이벤트·새 실행, 허용 메서드, DB 잠금 처리를 검증한다. 테스트는 임시 SQLite 저장소를 사용한다. Windows 실행 환경에서 TestClient의 내부 소켓 생성이 제한되는 경우 소켓 접근이 가능한 환경에서 실행한다.
# F3020 실행 감사

`POST /api/logs/{session_id}/runs/{run_id}/audit`는 저장된 단일 실행을 평가한다. 해당 로그가 없으면 404다. 최초 완료 실행 평가만 진단을 시도하고 이후에는 저장 결과를 반환한다.

반환 구조는 `{"verdict":{"status":"normal|anomaly|indeterminate","findings":[{"rule":"duplicate_tool_call|excessive_replanning|unplanned_tool_call","message":"...","event_ids":["..."]}],"missing_evidence":[]},"diagnosis":{"status":"not_needed|completed|failed","sentences":[]}}`다. 규칙 판정과 진단은 분리되며 정상/판정 불가 실행은 진단 LLM을 호출하지 않는다.

`POST /api/chat` 및 `/api/chat/stream`의 최종 결과에도 같은 `audit` 필드가 추가된다. 경고 건수는 `audit.verdict.findings.length`이며 진단 문장은 경고에 합산하지 않는다. 진단은 부가 작업이므로 실패해도 추천과 원본 로그를 유지한다. 이전 실행의 설정 상한이 기록되지 않았다면 판정 불가를 반환한다.

검증: `python -m unittest verify_anomaly.AuditTests -v`. 외부 호출은 모의 응답으로 검증한다.

