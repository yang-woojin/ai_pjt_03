"""영화 관람 플래너의 Tool 명세와 등록 목록."""

import argparse
import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Annotated, Callable

import requests
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, ValidationError


load_dotenv(Path(__file__).with_name(".env"), override=False)

NonBlankString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
KOBIS_BOX_OFFICE_URL = (
    "https://www.kobis.or.kr/kobisopenapi/webservice/rest/boxoffice/"
    "searchDailyBoxOfficeList.json"
)
KOBIS_MOVIE_DETAILS_URL = (
    "https://www.kobis.or.kr/kobisopenapi/webservice/rest/movie/searchMovieInfo.json"
)
KAKAO_KEYWORD_SEARCH_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KOREA_TIME = timezone(timedelta(hours=9))


class ToolKind(str, Enum):
    EXTERNAL_API = "external_api"
    LOCAL_SERVER_API = "local_server_api"


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class BoxOfficeInput(ToolInput):
    target_date: date | None = Field(
        default=None, description="조회 기준일(YYYY-MM-DD). 생략하면 한국 시간 기준 어제로 조회한다."
    )


class MovieDetailsInput(ToolInput):
    movie_code: NonBlankString = Field(description="박스오피스에서 반환한 KOBIS 영화 코드")


class TheaterSearchInput(ToolInput):
    region: NonBlankString = Field(description="영화관을 찾을 지역명")


class MovieCandidate(BaseModel):
    movie_code: NonBlankString
    title: NonBlankString


class BoxOfficeData(BaseModel):
    requested_date: date | None
    queried_date: date
    movies: list[MovieCandidate] = Field(min_length=1)
    date_notice: str | None = None


class MovieDetailsData(MovieCandidate):
    runtime_minutes: int = Field(gt=0)
    genres: list[str]
    age_rating: str | None


class Theater(BaseModel):
    name: NonBlankString
    address: NonBlankString
    url: HttpUrl


class TheaterSearchData(BaseModel):
    theaters: list[Theater] = Field(min_length=1)


def ok(data: BaseModel) -> dict:
    return {"ok": True, "data": data.model_dump(mode="json")}


def fail(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _request_kobis(url: str, params: dict[str, str]) -> dict:
    key = os.getenv("KOBIS_API_KEY", "").strip()
    if not key:
        return fail("INVALID_KEY", "KOBIS_API_KEY 환경변수를 설정해 주세요.")

    try:
        response = requests.get(
            url,
            params={"key": key, **params},
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code in (401, 403):
            return fail("INVALID_KEY", "KOBIS API 인증에 실패했습니다.")
        if response.status_code != 200:
            return fail("UPSTREAM_ERROR", "KOBIS API 조회에 실패했습니다.")
        body = response.json()
        fault = body.get("faultInfo")
        if fault is not None:
            if str(fault.get("errorCode")) == "320011":
                return fail("INVALID_KEY", "KOBIS API 인증에 실패했습니다.")
            return fail("UPSTREAM_ERROR", "KOBIS가 조회 오류를 반환했습니다.")
    except (requests.RequestException, ValueError, AttributeError):
        return fail("UPSTREAM_ERROR", "KOBIS API 응답을 처리하지 못했습니다.")
    return {"ok": True, "data": body}


def get_box_office(target_date: date | None = None) -> dict:
    yesterday = datetime.now(KOREA_TIME).date() - timedelta(days=1)
    queried_date = min(target_date, yesterday) if target_date is not None else yesterday
    date_notice = None
    if target_date is not None and queried_date != target_date:
        date_notice = (
            f"요청일({target_date})의 집계 대신 {queried_date} 박스오피스를 조회했습니다. "
            "요청일 관람 후보를 추정하는 데 사용한 자료입니다."
        )

    result = _request_kobis(KOBIS_BOX_OFFICE_URL, {"targetDt": queried_date.strftime("%Y%m%d")})
    if not result["ok"]:
        return result
    body = result["data"]
    try:
        rows = body["boxOfficeResult"]["dailyBoxOfficeList"]
        if rows == []:
            return fail("NO_DATA", f"{queried_date} 일별 박스오피스 집계가 없습니다.")
        if not isinstance(rows, list):
            return fail("UPSTREAM_ERROR", "KOBIS 박스오피스 응답 형식이 올바르지 않습니다.")
        movies = [MovieCandidate(movie_code=row["movieCd"], title=row["movieNm"]) for row in rows]
    except (ValueError, KeyError, TypeError):
        return fail("UPSTREAM_ERROR", "KOBIS 박스오피스 응답을 처리하지 못했습니다.")

    return ok(BoxOfficeData(
        requested_date=target_date,
        queried_date=queried_date,
        movies=movies,
        date_notice=date_notice,
    ))


def _read_kobis_labels(movie: dict, collection: str, field: str) -> list[str]:
    items = movie.get(collection)
    if not isinstance(items, list):
        return []
    return [
        label.strip()
        for item in items
        if isinstance(item, dict)
        and isinstance(label := item.get(field), str)
        and label.strip()
    ]


def get_movie_details(movie_code: str) -> dict:
    result = _request_kobis(KOBIS_MOVIE_DETAILS_URL, {"movieCd": movie_code})
    if not result["ok"]:
        return result

    wrapper = result["data"].get("movieInfoResult")
    if not isinstance(wrapper, dict):
        return fail("UPSTREAM_ERROR", "KOBIS 영화 상세 응답 형식이 올바르지 않습니다.")
    movie = wrapper.get("movieInfo")
    if movie is None or movie == {}:
        return fail("NOT_FOUND", "해당 영화 코드의 상세정보가 없습니다.")
    if not isinstance(movie, dict) or movie.get("movieCd") != movie_code:
        return fail("UPSTREAM_ERROR", "KOBIS 영화 상세 응답에서 요청한 영화 코드를 확인하지 못했습니다.")

    runtime_text = str(movie.get("showTm", "")).strip()
    try:
        runtime = int(runtime_text) if runtime_text.isascii() and runtime_text.isdecimal() else 0
    except ValueError:
        runtime = 0
    if runtime <= 0:
        return fail("NO_RUNTIME", "영화 러닝타임을 확인할 수 없습니다.")

    ratings = set(_read_kobis_labels(movie, "audits", "watchGradeNm"))
    return ok(MovieDetailsData(
        movie_code=movie_code,
        title=movie.get("movieNm"),
        runtime_minutes=runtime,
        genres=_read_kobis_labels(movie, "genres", "genreNm"),
        age_rating=next(iter(ratings)) if len(ratings) == 1 else None,
    ))


def search_theaters(region: str) -> dict:
    key = os.getenv("KAKAO_REST_API_KEY", "").strip()
    if not key:
        return fail("INVALID_KEY", "KAKAO_REST_API_KEY 환경변수를 설정해 주세요.")

    try:
        response = requests.get(
            KAKAO_KEYWORD_SEARCH_URL,
            headers={"Authorization": f"KakaoAK {key}"},
            params={"query": f"{region} 영화관", "category_group_code": "CT1"},
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code in (401, 403):
            return fail("INVALID_KEY", "카카오 REST API 키와 호출 권한을 확인해 주세요.")
        if response.status_code == 429:
            return fail("UPSTREAM_ERROR", "카카오 로컬 API 호출 한도에 도달했습니다.")
        if response.status_code != 200:
            return fail("UPSTREAM_ERROR", "카카오 로컬 API 조회에 실패했습니다.")
        documents = response.json()["documents"]
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return fail("UPSTREAM_ERROR", "카카오 로컬 API 응답을 처리하지 못했습니다.")

    if not isinstance(documents, list):
        return fail("UPSTREAM_ERROR", "카카오 장소 검색 응답 형식이 올바르지 않습니다.")

    theaters = []
    incomplete = False
    for document in documents:
        if not isinstance(document, dict) or not isinstance(document.get("category_name"), str):
            incomplete = True
            continue
        categories = [category.strip() for category in document["category_name"].split(">")]
        if "영화관" not in categories:
            continue

        road_address = document.get("road_address_name")
        address = road_address.strip() if isinstance(road_address, str) else ""
        try:
            theaters.append(Theater(
                name=document.get("place_name"),
                address=address or document.get("address_name"),
                url=document.get("place_url"),
            ))
        except ValidationError:
            incomplete = True

    if theaters:
        return ok(TheaterSearchData(theaters=theaters))
    if incomplete:
        return fail("UPSTREAM_ERROR", "카카오 응답에서 영화관 정보를 확인하지 못했습니다.")
    return fail("NO_DATA", "검색 결과에 영화관이 없습니다.")


@dataclass(frozen=True)
class Tool:
    name: str
    kind: ToolKind
    description: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: Callable[..., dict] | None = None

    def run(self, **arguments: object) -> dict:
        try:
            inputs = self.input_model.model_validate_json(json.dumps(arguments))
        except (TypeError, ValueError):
            return fail("BAD_ARGUMENT", "입력값이 Tool 명세와 다릅니다.")

        if self.handler is None:
            return fail("NOT_IMPLEMENTED", "외부 API 연동을 준비 중입니다.")

        try:
            result = self.handler(**inputs.model_dump())
            if result["ok"] is True:
                return ok(self.output_model.model_validate(result["data"]))
            return fail(result["error"]["code"], result["error"]["message"])
        except ValidationError:
            return fail("UPSTREAM_ERROR", "Tool 응답이 명세와 다릅니다.")
        except Exception:
            return fail("UPSTREAM_ERROR", "Tool 실행 중 오류가 발생했습니다.")


TOOLS = {
    tool.name: tool
    for tool in (
        Tool(
            name="get_box_office",
            kind=ToolKind.EXTERNAL_API,
            description="볼 영화가 정해지지 않아 일별 박스오피스에서 후보를 찾을 때 사용한다.",
            input_model=BoxOfficeInput,
            output_model=BoxOfficeData,
            handler=get_box_office,
        ),
        Tool(
            name="get_movie_details",
            kind=ToolKind.EXTERNAL_API,
            description="후보의 KOBIS 영화 코드로 러닝타임, 장르, 관람 등급을 확인할 때 사용한다.",
            input_model=MovieDetailsInput,
            output_model=MovieDetailsData,
            handler=get_movie_details,
        ),
        Tool(
            name="search_theaters",
            kind=ToolKind.EXTERNAL_API,
            description="사용자가 지정한 지역의 영화관 위치와 링크가 필요할 때 사용한다.",
            input_model=TheaterSearchInput,
            output_model=TheaterSearchData,
            handler=search_theaters,
        ),
    )
}


def catalog() -> list[dict]:
    """모델의 함수 호출에 전달할 Tool 이름, 설명과 입력 스키마."""
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.input_model.model_json_schema(),
            },
        }
        for tool in TOOLS.values()
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="영화 관람 플래너 Tool")
    parser.add_argument("--check-apis", action="store_true", help="실제 외부 API 연결을 확인한다.")
    args = parser.parse_args()
    if not args.check_apis:
        print(json.dumps(catalog(), ensure_ascii=False, indent=2))
    else:
        box_office = TOOLS["get_box_office"].run()
        results = {"get_box_office": box_office, "get_movie_details": None}
        if box_office["ok"]:
            movie_code = box_office["data"]["movies"][0]["movie_code"]
            results["get_movie_details"] = TOOLS["get_movie_details"].run(movie_code=movie_code)
        results["search_theaters"] = TOOLS["search_theaters"].run(region="서울 강남구")

        for name, result in results.items():
            if result is None:
                print(f"{name}: SKIPPED (get_box_office failed)")
            elif result["ok"]:
                print(f"{name}: OK")
            else:
                print(f"{name}: {result['error']['code']} - {result['error']['message']}")

        raise SystemExit(0 if all(result and result["ok"] for result in results.values()) else 1)
