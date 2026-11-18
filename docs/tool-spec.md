# 영화 관람 플래너 Tool 정의서

## API 키 설정 및 연결 확인

1. 프로젝트 폴더의 `.env`에 발급받은 키를 입력한다. 파일이 없으면 `.env.example`을 `.env`로 복사한다.
   - `KOBIS_API_KEY`에는 KOBIS 로그인 후 **키 발급/관리**에서 발급받은 키를 넣는다. [KOBIS 키 발급/관리](https://www.kobis.or.kr/kobisopenapi/homepg/apikey/ckUser/findApikeyList.do)
   - `KAKAO_REST_API_KEY`에는 카카오디벨로퍼스 **앱 → 플랫폼 키 → REST API 키**의 값을 넣는다. 같은 앱에서 **카카오맵 → 사용 설정 → 상태**를 **ON**으로 설정한다. [카카오 앱 설정](https://developers.kakao.com/docs/ko/app-setting/app#rest-api-key) · [카카오맵 사용 설정](https://developers.kakao.com/docs/ko/kakaomap/common)
2. `python -m pip install -r requirements.txt`로 프로젝트 의존성을 설치한다.
3. `python tools.py --check-apis`로 박스오피스, 해당 후보의 영화 상세, 서울 강남구 영화관 검색을 확인한다. 정상은 `OK`로 표시되며, 키 값은 출력되지 않는다.

Tool 모듈은 프로젝트 루트의 `.env`를 읽는다. 실행 환경에 이미 같은 이름의 환경변수가 있으면 그 값이 우선한다. `.env`는 Git에서 제외한다.

## F3001 Tool 명세 정의 및 등록

| Tool 이름 | 유형·출처 | 호출 시점 | 입력 | 성공 시 `data` |
| --- | --- | --- | --- | --- |
| `get_box_office` | 외부 API · KOBIS 일별 박스오피스 | 영화 후보를 찾을 때 | `target_date` (선택, `YYYY-MM-DD`) | `requested_date` (미지정 시 `null`), `queried_date`, `movies` (각 항목에 `movie_code`, `title`), `date_notice` (조회일이 요청일과 다를 때 안내) |
| `get_movie_details` | 외부 API · KOBIS 영화 상세 | 후보의 러닝타임과 관람 정보를 확인할 때 | `movie_code` (필수) | `movie_code`, `title`, `runtime_minutes` (양의 정수), `genres`, `age_rating` (미확인 시 `null`) |
| `search_theaters` | 외부 API · 카카오 로컬 | 지정 지역에서 이용 가능한 영화관 위치를 찾을 때 | `region` (필수) | `theaters` (각 항목에 `name`, `address`, `url`) |

박스오피스에서 받은 `movie_code`를 영화 상세 조회에 전달한다. `requested_date`와 `queried_date`를 함께 보관해 요청 기준과 실제 조회 기준이 다른 경우 응답에서 설명할 수 있게 한다. 영화관 검색 결과는 위치 안내에 사용하며, 특정 영화의 상영 여부나 상영 시각은 별도 근거가 있어야 확인할 수 있다.

외부 서비스를 감싸는 Tool은 `external_api`로 분류한다. 프로젝트 서버의 검색·일정 기능을 감싸는 Tool은 `local_server_api`로 분류한다. 현재 등록한 세 개는 모두 외부 API Tool이다.

## 공통 반환 형식

- 성공은 `{"ok": true, "data": {...}}`로 반환한다.
- 실패는 `{"ok": false, "error": {"code": "BAD_ARGUMENT", "message": "입력값이 Tool 명세와 다릅니다."}}` 형식으로 반환한다.

| 실패 코드 | 반환 조건 |
| --- | --- |
| `BAD_ARGUMENT` | 잘못된 날짜나 타입, 필수 입력 누락, 빈 문자열, 정의되지 않은 인자 |
| `NOT_IMPLEMENTED` | 등록된 Tool의 호출 구현을 아직 연결하지 않은 상태 |
| `INVALID_KEY` | API 키 누락 또는 인증 실패 |
| `NOT_FOUND` | 요청한 식별자에 해당하는 영화 없음 |
| `NO_DATA` | 조회 결과 목록이 비어 있음 |
| `NO_RUNTIME` | 영화의 러닝타임을 확인할 수 없음 |
| `UPSTREAM_ERROR` | 외부 API 호출 실패 또는 Tool 응답 처리 실패 |

화면 및 로그로 나갈 오류 메시지에는 인증 키나 예외 원문을 포함하지 않는다.

## 등록과 확인

`tools.py`에서 입력·출력 모델과 `Tool`을 정의하고 `TOOLS`에 등록한다. 외부 API 구현은 해당 `Tool`의 `handler`로 연결한다. Handler는 검증된 입력을 받아 공통 형식으로 답하고, 호출자는 `TOOLS[tool_name].run(**arguments)`로 실행한다. `catalog()`는 모델에 제공하는 함수 호출 명세를 반환한다.

`python tools.py`로 등록 목록의 이름, 설명, 입력 스키마를 확인한다.

## F3002 후보 조회

- `KOBIS_API_KEY` 환경변수에 발급 키를 설정한다.
- 기준일이 없으면 한국 시간 기준 어제의 집계를 요청한다. 오늘이나 미래를 지정한 경우 어제 집계를 요청하고 `date_notice`에 날짜 대체와 후보 추정 여부를 명시한다. 과거 날짜는 지정한 그대로 조회한다.
- `dailyBoxOfficeList`의 순서를 유지하며 `movieCd`와 `movieNm`을 각각 `movie_code`와 `title`로 반환한다. 집계가 비어 있으면 `NO_DATA`를 반환한다.
- 출처는 [영화진흥위원회 KOBIS 오픈 API](https://www.kobis.or.kr/kobisopenapi/homepg/apiservice/searchServiceInfo.do)다. [이용약관](https://www.kobis.or.kr/kobisopenapi/homepg/board/findProvisionInfo.do)에 따라 출처를 명시하고, 발급 키의 호출 한도는 키 관리 화면에서 확인한다.

```powershell
@'
from tools import TOOLS
print(TOOLS["get_box_office"].run())
'@ | python -
```

## F3003 영화 상세 조회

- 박스오피스 결과의 `movie_code`를 `get_movie_details`에 넘긴다. KOBIS 영화 상세 API에 `movieCd`로 전달하며 F3002와 같은 `KOBIS_API_KEY`를 사용한다.
- `showTm`에서 양의 정수 분을 확인하면 `runtime_minutes`로 반환한다. 확인할 수 없으면 `NO_RUNTIME`을 반환하므로 해당 후보의 시간 제약은 판단 보류로 처리할 수 있다.
- `genres`에는 확인된 장르명만 반환한다. 확인된 관람 등급이 하나면 `age_rating`에 넣고, 없거나 서로 다른 등급이 있으면 `null`을 반환한다.
- 상세 레코드가 없으면 `NOT_FOUND`, 인증 문제는 `INVALID_KEY`, 통신이나 응답 형식 문제는 `UPSTREAM_ERROR`를 반환한다.
- 출처는 [영화진흥위원회 KOBIS 영화 상세정보](https://www.kobis.or.kr/kobisopenapi/homepg/apiservice/searchServiceInfo.do?serviceId=searchMovieInfo)다.

```powershell
@'
from tools import TOOLS

box_office = TOOLS["get_box_office"].run()
if box_office["ok"]:
    movie_code = box_office["data"]["movies"][0]["movie_code"]
    print(TOOLS["get_movie_details"].run(movie_code=movie_code))
else:
    print(box_office)
'@ | python -
```

## F3004 영화관 검색

- `KAKAO_REST_API_KEY` 환경변수에 카카오 앱의 REST API 키를 설정한다. 키는 `Authorization` 헤더로 전달한다.
- `지역명 영화관`을 문화시설(`CT1`) 키워드 검색에 사용한다. 첫 페이지에서 카테고리 경로에 `영화관`이 있는 결과를 검색 순서대로 반환한다. 도로명 주소가 비어 있으면 지번 주소를 사용한다.
- 첫 페이지에 영화관이 없으면 `NO_DATA`, 키 누락·인증·권한 문제는 `INVALID_KEY`, 호출 한도·통신·응답 형식 문제는 `UPSTREAM_ERROR`를 반환한다. 앞서 조회한 영화 후보와는 별도로 위치를 안내한다.
- 출처는 [카카오 로컬 키워드 장소 검색](https://developers.kakao.com/docs/ko/local/dev-guide#search-by-keyword)이다. 문서 기준 무료 일간 쿼터는 키워드 장소 검색 100,000건이며, 앱 관리 화면에서 실제 사용량을 확인한다. [쿼터](https://developers.kakao.com/docs/ko/getting-started/quota) · [서비스 약관](https://developers.kakao.com/terms/latest/ko/site-terms)

```powershell
@'
from tools import TOOLS
print(TOOLS["search_theaters"].run(region="서울 강남구"))
'@ | python -
```
