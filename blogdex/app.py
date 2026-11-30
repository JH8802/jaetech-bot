"""블로그 원고 생성 웹 서버 (개인용).

실행:  python blogdex/app.py   →  http://127.0.0.1:5000
API 키는 서버(.env)에만 두고, 브라우저에는 내려보내지 않습니다.
"""
import json
import os
import random
import re
import subprocess

import anthropic
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context
from werkzeug.exceptions import HTTPException

import eval_style
import invest_guard
import llm
import market
import news
import postprocess
import place_info
import prompts
import register as reg
import storage

MAX_TITLE = 200
MAX_MEMO = 4000
MAX_MEMO_BY_KIND = {"invest": 20000}  # 투자 생각: 못 읽은 기사 원문을 메모에 붙여 넣을 수 있게 넉넉히
MAX_KEYWORDS = 8
MAX_BODY = 60000
EXPAND_MIN = {"food": 1300, "hotel": 1300}  # 맛집글·호텔·여행 후기가 공백 포함 이 글자수에 못 미치면 사진·메모 안에서 한 번 더 풀어 씁니다(홈판 규칙 1,500자 안팎)
EXPAND_TARGET_EXTRA = 200  # 보강 목표 = 기준 + 200(공백 포함 1,500자)
EVIDENCE_MODES = {"strict", "template"}

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024  # 사진 최대 30장(브라우저에서 줄인 JPEG) + 본문
MAX_PHOTOS = 30  # 가장 큰 한도(요청 크기 계산용)
PHOTO_LIMITS = {"info": 20, "food": 20, "hotel": 40, "invest": 10}  # 글 종류별 사진 한도(투자 생각: 그래프·리포트·캡처)
VISION_BATCH = 10  # 사진 분석은 10장씩 나누어 호출(출력이 잘리거나 오래 걸리는 것을 막음)
MAX_PHOTO_BYTES = 3 * 1024 * 1024
PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def _code_version() -> str:
    """서버가 켜질 때의 코드 버전(git 커밋 앞 7자리). 업데이트 후 서버를 다시 켰는지 확인하는 용도입니다."""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=os.path.dirname(os.path.abspath(__file__)),
                           capture_output=True, text=True, timeout=3)
        if r.stdout.strip():
            return r.stdout.strip()
    except Exception:
        pass
    try:  # git 없이 압축 파일로 받은 경우: 압축할 때 적어 둔 VERSION 파일
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION"), encoding="utf-8") as f:
            return f.read().strip() or "?"
    except OSError:
        return "?"


APP_VERSION = _code_version()


# ---------- 공통 ----------
def friendly_error(e: Exception) -> tuple[str, int]:
    if isinstance(e, (llm.RefusedError, llm.TruncatedError)):
        return str(e), 422
    if isinstance(e, ValueError):
        return str(e), 400
    if isinstance(e, anthropic.AuthenticationError):
        return "API 키가 올바르지 않아요. .env 의 ANTHROPIC_API_KEY를 확인하세요.", 500
    if isinstance(e, anthropic.RateLimitError):
        return "요청이 너무 많아요. 잠시 후 다시 시도해 주세요.", 429
    if isinstance(e, anthropic.APIConnectionError):
        return "Claude 서버에 연결하지 못했어요. 네트워크를 확인하세요.", 502
    if isinstance(e, anthropic.APIStatusError):
        return f"Claude API 오류({e.status_code}): {e.message}", 502
    if isinstance(e, RuntimeError):
        return str(e), 500
    return "서버 오류가 발생했어요.", 500


@app.errorhandler(Exception)
def handle_error(e):
    if isinstance(e, HTTPException):
        msg = "요청이 너무 커요." if e.code == 413 else e.description
        return jsonify(error=msg), e.code
    msg, code = friendly_error(e)
    if code == 500 and not isinstance(e, RuntimeError):
        app.logger.exception("unexpected error")
    return jsonify(error=msg), code


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def sse_response(gen) -> Response:
    return Response(stream_with_context(gen), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def read_place(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {k: str(raw.get(k, "")).strip()[:200] for k in ("name", "category", "address", "phone")}
    link = place_info.clean_link(raw.get("link"))
    if str(raw.get("link") or "").strip() and not link:
        raise ValueError("플레이스 링크는 네이버 지도에서 [공유] → [링크 복사]로 받은 주소(naver.me 또는 map.naver.com)를 넣어 주세요.")
    details = str(raw.get("details") or "").replace("\r\n", "\n").strip()
    if len(details) > place_info.MAX_DETAILS:
        raise ValueError(f"매장 정보는 {place_info.MAX_DETAILS:,}자 이내로 줄여 주세요.")
    out.update(link=link, details=details)
    return out


def read_common(data: dict) -> dict:
    kind = data.get("kind", "info")
    if kind not in prompts.KINDS:
        raise ValueError("알 수 없는 글 종류입니다.")
    memo = str(data.get("memo", "")).strip()
    if kind in prompts.PLACE_KINDS:
        memo = prompts.clean_kid_memo(memo)  # 아이와 방문 체크 양식의 빈 칸은 지움(추측해서 채우지 않게)
    limit = MAX_MEMO_BY_KIND.get(kind, MAX_MEMO)
    if len(memo) > limit:
        raise ValueError(f"메모는 {limit:,}자 이내로 입력해 주세요.")
    evidence = data.get("evidence_mode", "strict")
    if evidence not in EVIDENCE_MODES:
        raise ValueError("경험 서술 모드가 올바르지 않아요.")
    return {
        "kind": kind,
        "memo": memo,
        "place": read_place(data.get("place")) if kind in prompts.PLACE_KINDS else {},
        "guardrail": True if kind == "invest" else bool(data.get("guardrail", False)),  # 투자 글 가드레일은 끌 수 없음
        "evidence_mode": evidence,
    }


def read_series(data: dict, kind: str) -> dict | None:
    """시리즈 글 정보 {name, part}. 투자 생각 글에는 쓰지 않습니다. 이름이 없으면 None."""
    raw = data.get("series") if kind != "invest" else None
    if not isinstance(raw, dict):
        return None
    name = re.sub(r"\s+", " ", str(raw.get("name", ""))).strip()[:40]
    if not name:
        return None
    try:
        part = int(raw.get("part") or 0)
    except (TypeError, ValueError):
        part = 0
    return {"name": name, "part": part if 1 <= part <= 99 else 0, "prev_link": bool(raw.get("prev_link"))}


def series_others(series: dict | None) -> list[dict]:
    """같은 시리즈로 이미 쓴 다른 편 [{part, title}] (편마다 가장 최근 원고, 편 순서). 인트로 뒤 '다른 편' 목록용."""
    if not series:
        return []
    by_part: dict = {}
    for a in storage.list_articles():  # 최신 글부터
        ser = a.get("series") or {}
        if ser.get("name") != series["name"]:
            continue
        part = int(ser.get("part") or 0)
        if part and part == series.get("part"):
            continue
        key = part or a["title"]
        if key not in by_part:
            by_part[key] = {"part": part, "title": re.sub(r"\s*\(\s*\d+\s*편\s*\)\s*$", "", a["title"])}
    return sorted(by_part.values(), key=lambda o: (o["part"] or 99, o["title"]))[:10]


def series_title(title: str, series: dict | None) -> str:
    """시리즈 편 번호가 있으면 제목 끝에 '(N편)'을 붙입니다(이미 있으면 그대로)."""
    if series and series.get("part") and not re.search(r"\(\s*\d+\s*편\s*\)\s*$", title):
        return f"{title} ({series['part']}편)"
    return title


def read_ratings(data: dict, kind: str) -> list[dict]:
    """항목별 별점 [{label, score(1~5)}]. 맛집글·호텔·여행 후기만 쓰고, 점수가 없는 항목은 뺍니다."""
    if kind not in prompts.PLACE_KINDS:
        return []
    raw = data.get("ratings") or []
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("별점 항목은 최대 8개까지 넣을 수 있어요.")
    out = []
    for r in raw:
        if not isinstance(r, dict):
            continue
        label = re.sub(r"\s+", " ", str(r.get("label", ""))).strip()[:12]
        try:
            score = int(r.get("score"))
        except (TypeError, ValueError):
            continue
        if not label:
            continue
        if not 1 <= score <= 5:
            raise ValueError("별점은 1~5점으로 입력해 주세요.")
        out.append({"label": label, "score": score})
    return out


def read_photo_names(data: dict) -> list[str]:
    """브라우저가 보낸 사진 파일명(사진 순서와 같음). 화면에서 '사진 3 (IMG_0123.jpg)'로 보여 주는 용도입니다."""
    raw = data.get("photo_names") or []
    if not isinstance(raw, list):
        return []
    return [str(x)[:120] for x in raw]


def read_photos(data: dict, kind: str = "food") -> list[dict]:
    """브라우저가 줄여서 보낸 사진(data URL)을 읽어 [{'media_type','data'}] 로 돌려줍니다."""
    raw = data.get("photos") or []
    if not isinstance(raw, list):
        raise ValueError("사진 형식이 올바르지 않아요.")
    limit = PHOTO_LIMITS.get(kind, 20)
    if len(raw) > limit:
        raise ValueError(f"{prompts.KINDS[kind]['label']}은 사진을 최대 {limit}장까지 올릴 수 있어요. ({len(raw)}장 선택됨)")
    out = []
    for i, item in enumerate(raw, 1):
        m = re.match(r"^data:([\w/+.-]+);base64,([A-Za-z0-9+/=\s]+)$", item if isinstance(item, str) else "")
        if not m or m.group(1) not in PHOTO_TYPES:
            raise ValueError(f"사진 {i}번 형식을 읽을 수 없어요. JPG, PNG, WEBP 사진을 올려 주세요.")
        b64 = re.sub(r"\s", "", m.group(2))
        if len(b64) * 3 // 4 > MAX_PHOTO_BYTES:
            raise ValueError(f"사진 {i}번이 너무 커요. 다시 올려 주세요.")
        out.append({"media_type": m.group(1), "data": b64})
    return out


MAX_VIDEOS = 10  # 글 하나에 올릴 수 있는 동영상 수(파일은 서버로 보내지 않고 대표 장면 한 장만)


def read_videos(data: dict, kind: str) -> list[dict]:
    """동영상 목록 [{'image': {'media_type','data'} 또는 None, 'name', 'duration'}]. 투자 생각 글에는 쓰지 않습니다."""
    raw = data.get("videos") or []
    if kind == "invest" or not isinstance(raw, list):
        return []
    if len(raw) > MAX_VIDEOS:
        raise ValueError(f"동영상은 최대 {MAX_VIDEOS}개까지 올릴 수 있어요. ({len(raw)}개 선택됨)")
    out = []
    for i, item in enumerate(raw, 1):
        item = item if isinstance(item, dict) else {}
        image = None
        m = re.match(r"^data:([\w/+.-]+);base64,([A-Za-z0-9+/=\s]+)$", str(item.get("frame") or ""))
        if m and m.group(1) in PHOTO_TYPES:
            b64 = re.sub(r"\s", "", m.group(2))
            if len(b64) * 3 // 4 <= MAX_PHOTO_BYTES:
                image = {"media_type": m.group(1), "data": b64}
        try:
            duration = max(0.0, float(item.get("duration") or 0))
        except (TypeError, ValueError):
            duration = 0.0
        out.append({"image": image, "name": str(item.get("name") or f"동영상 {i}")[:120], "duration": round(duration, 1)})
    return out


def analyze_videos(videos: list[dict], kind: str, title: str, place: dict, usage: dict) -> list[dict]:
    """대표 장면이 있는 동영상만 AI가 보고 설명을 붙입니다. 장면이 없거나 분석이 실패하면 파일명·길이만 남깁니다."""
    notes = [{"n": i, "name": v["name"], "duration": v["duration"], "category": "", "desc": "", "caption": ""} for i, v in enumerate(videos, 1)]
    framed = [(i, v["image"]) for i, v in enumerate(videos) if v["image"]]
    for start in range(0, len(framed), VISION_BATCH):
        chunk = framed[start:start + VISION_BATCH]
        try:
            part = {}
            raw = llm.ask_vision(prompts.VISION_SYSTEM, prompts.build_video_analysis_prompt(kind, title, place, len(chunk)),
                                 [img for _, img in chunk], usage=part, start=1)
            usage.update(llm.merge_usage(usage, part))
            for j, parsed in enumerate(llm.parse_photo_notes(raw, len(chunk), 1)):
                idx = chunk[j][0]
                notes[idx].update(category=parsed.get("category", ""), desc=parsed.get("desc", ""), caption=parsed.get("caption", ""))
        except Exception:
            app.logger.exception("video frame analysis failed")
    return notes


# ---------- 화면 / 매장 검색 ----------
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/version")
def version():
    return jsonify(version=APP_VERSION)


STYLE_SCOPES = ["common", *prompts.KINDS]  # common: 모든 글 공통, 그 밖: 글 종류별(비어 있으면 공통을 씀)


def _style_key(scope: str) -> str:
    return "style_sample" if scope == "common" else f"style_sample:{scope}"


def style_for(kind: str) -> str:
    """글 종류별 말투 샘플이 있으면 그것을, 없으면 공통 샘플을 씁니다."""
    own = storage.get_setting(_style_key(kind))[0]
    return own if own.strip() else storage.get_setting("style_sample")[0]


@app.get("/api/style")
def style_get():
    samples = {}
    for scope in STYLE_SCOPES:
        text, updated = storage.get_setting(_style_key(scope))
        samples[scope] = {"text": text, "updated_at": updated}
    return jsonify(samples=samples, style_sample=samples["common"]["text"], updated_at=samples["common"]["updated_at"],
                   max_chars=prompts.MAX_STYLE_SAMPLE)


@app.put("/api/style")
def style_put():
    """말투 샘플을 저장합니다. scope 가 common 이면 모든 글 공통, 글 종류면 그 종류에만 쓰입니다(비우면 공통으로 돌아감)."""
    data = request.get_json(silent=True) or {}
    scope = data.get("scope") or "common"
    if scope not in STYLE_SCOPES:
        raise ValueError("말투를 저장할 글 종류가 올바르지 않아요.")
    text = str(data.get("style_sample", "")).replace("\r\n", "\n").strip()
    if len(text) > prompts.MAX_STYLE_SAMPLE:
        raise ValueError(f"말투 샘플은 {prompts.MAX_STYLE_SAMPLE:,}자 이내로 적어 주세요.")
    updated = storage.set_setting(_style_key(scope), text)
    return jsonify(scope=scope, style_sample=text, updated_at=updated)


BLOG_INTRO_RATE = 0.35  # 블로그 소개(정체성)를 원고에 드러내는 비율(약 3편에 1편)


@app.get("/api/blog-intro")
def blog_intro_get():
    text, updated = storage.get_setting("blog_intro")
    return jsonify(blog_intro=text, updated_at=updated, max_chars=prompts.MAX_BLOG_INTRO)


@app.put("/api/blog-intro")
def blog_intro_put():
    """블로그 소개 한 줄(정체성). 맛집·호텔·여행·정보글 원고에 가끔(약 3편에 1편) 자연스럽게 드러납니다. 투자 생각 글에는 안 씀."""
    text = re.sub(r"\s+", " ", str((request.get_json(silent=True) or {}).get("blog_intro", ""))).strip()
    if len(text) > prompts.MAX_BLOG_INTRO:
        raise ValueError(f"블로그 소개는 {prompts.MAX_BLOG_INTRO}자 이내로 적어 주세요.")
    return jsonify(blog_intro=text, updated_at=storage.set_setting("blog_intro", text))


MAX_DRAFT_BYTES = 30 * 1024 * 1024  # 임시저장 한도(사진 포함)


@app.get("/api/draft")
def draft_get():
    """원고 생성 전 입력 재료의 임시저장본(하나만 보관)."""
    raw, saved_at = storage.get_setting("draft")
    try:
        draft = json.loads(raw) if raw else None
    except ValueError:
        draft = None
    return jsonify(draft=draft, saved_at=saved_at)


@app.put("/api/draft")
def draft_put():
    """입력 중인 제목·메모·참고 기사·사진 등을 내 컴퓨터의 원고 DB 에 임시저장합니다(새로고침·창 닫기 대비)."""
    draft = (request.get_json(silent=True) or {}).get("draft")
    if not isinstance(draft, dict) or draft.get("kind") not in prompts.KINDS:
        raise ValueError("임시저장할 내용이 올바르지 않아요.")
    raw = json.dumps(draft, ensure_ascii=False)
    if len(raw.encode("utf-8")) > MAX_DRAFT_BYTES:
        raise ValueError("임시저장하기에 너무 커요(사진이 많을 수 있어요). 사진 몇 장을 빼고 다시 시도해 주세요.")
    return jsonify(saved_at=storage.set_setting("draft", raw))


@app.delete("/api/draft")
def draft_delete():
    storage.set_setting("draft", "")
    return jsonify(ok=True)


@app.post("/api/news/preview")
def news_preview():
    """기사 주소를 읽어 제목·언론사·날짜·본문 앞부분을 돌려줍니다. 화면에서 확인한 뒤 원고 생성에 함께 보냅니다."""
    url = str((request.get_json(silent=True) or {}).get("url", "")).strip()[:1000]
    if llm.is_mock():
        return jsonify(article={"url": url, "title": "샘플 기사 제목", "source": "샘플일보", "published": "2026-10-20",
                                "text": "샘플 기사 본문입니다. 지수가 1% 올랐다고 보도했습니다."})
    try:
        return jsonify(article=news.fetch_article(url))
    except news.FetchError as e:
        raise ValueError(str(e))


@app.post("/api/place-info")
def place_info_read():
    """네이버 지도에서 복사한 글·화면 캡처를 AI가 읽어 매장 정보로 정리합니다(네이버 지도를 직접 긁어오지 않음)."""
    data = request.get_json(silent=True) or {}
    kind = data.get("kind") if data.get("kind") in prompts.PLACE_KINDS else "food"
    name = str(data.get("name", "")).strip()[:100]
    text = str(data.get("text", "")).replace("\r\n", "\n").strip()
    if len(text) > place_info.MAX_PASTE:
        raise ValueError(f"붙여넣은 글은 {place_info.MAX_PASTE:,}자 이내로 줄여 주세요.")
    raw_imgs = data.get("images") or []
    if not isinstance(raw_imgs, list) or len(raw_imgs) > place_info.MAX_CAPTURES:
        raise ValueError(f"캡처는 최대 {place_info.MAX_CAPTURES}장까지 올릴 수 있어요.")
    images = []
    for i, item in enumerate(raw_imgs, 1):
        m = re.match(r"^data:([\w/+.-]+);base64,([A-Za-z0-9+/=\s]+)$", item if isinstance(item, str) else "")
        b64 = re.sub(r"\s", "", m.group(2)) if m else ""
        if not m or m.group(1) not in PHOTO_TYPES or len(b64) * 3 // 4 > MAX_PHOTO_BYTES:
            raise ValueError(f"캡처 {i}번을 읽을 수 없어요. JPG, PNG 캡처를 올려 주세요.")
        images.append({"media_type": m.group(1), "data": b64})
    if not text and not images:
        raise ValueError("네이버 지도에서 복사한 글을 붙여넣거나 화면 캡처를 올려 주세요.")
    user = place_info.build_prompt(kind, name, text, len(images))
    usage: dict = {}
    if llm.is_mock():
        raw = place_info.MOCK_JSON
    elif images:
        raw = llm.ask_vision(place_info.SYSTEM, user, images, max_tokens=6000, usage=usage)
    else:
        raw = llm.ask_text(place_info.SYSTEM, user, max_tokens=6000, effort="low", usage=usage)
    info = place_info.parse(raw)
    if not any(info.values()):
        raise ValueError("매장 정보를 찾지 못했어요. 네이버 지도의 홈 탭(주소·영업시간)과 메뉴 탭이 보이게 캡처해 주세요.")
    return jsonify(info=info, details=place_info.to_details(info), usage=usage)


@app.get("/api/market")
def market_snapshot():
    """오늘 시황(주요 지수·환율·원자재·비트코인)을 불러와 메모에 넣을 글로 돌려줍니다."""
    if llm.is_mock():
        snap = {"items": [{"name": "코스피", "close": 2600.0, "pct": 0.5, "label": "10/20 종가", "digits": 2, "unit": "", "source": "샘플"}],
                "failed": [], "fetched_at": "2026-10-20 09:00", "source": "샘플"}
    else:
        snap = market.fetch_snapshot()
    if not snap["items"]:
        raise ValueError("시황을 불러오지 못했어요(인터넷 연결이나 데이터 제공 사이트 사정일 수 있어요). 잠시 뒤 다시 시도하거나 직접 적어 주세요.")
    return jsonify(memo=market.to_memo(snap), **snap)


@app.get("/api/rating-labels")
def rating_labels_get():
    raw, _ = storage.get_setting("rating_labels", "{}")
    try:
        return jsonify(labels=json.loads(raw))
    except ValueError:
        return jsonify(labels={})


@app.put("/api/rating-labels")
def rating_labels_put():
    """종류별 별점 항목 이름(예: 맛집글 [맛, 가격, …])을 저장합니다. 언제든 바꿀 수 있습니다."""
    labels = (request.get_json(silent=True) or {}).get("labels") or {}
    clean = {}
    for kind in prompts.PLACE_KINDS:
        items = labels.get(kind)
        if isinstance(items, list):
            clean[kind] = [re.sub(r"\s+", " ", str(x)).strip()[:12] for x in items[:8]]
    storage.set_setting("rating_labels", json.dumps(clean, ensure_ascii=False))
    return jsonify(labels=clean)


@app.get("/favicon.ico")
def favicon():
    return "", 204


# ---------- 제목 ----------
def clean_title(line: str) -> str:
    line = re.sub(r"^\s*(?:\d+[.)]|[-•*])\s*", "", line)
    return line.strip().strip("\"'“”‘’")


@app.post("/api/titles")
def titles():
    data = request.get_json(silent=True) or {}
    c = read_common(data)
    keyword = str(data.get("keyword", "")).strip()
    if not keyword and not (c["kind"] == "invest" and c["memo"]):  # 투자 생각은 제목 칸이 비어도 메모로 제목을 지음
        raise ValueError("제목 칸에 주제를 쓰거나 메모를 먼저 적어 주세요." if c["kind"] == "invest" else "주제나 키워드를 먼저 입력해 주세요.")
    if len(keyword) > MAX_TITLE:
        raise ValueError(f"주제는 {MAX_TITLE}자 이내로 입력해 주세요.")
    exclude = [str(x)[:MAX_TITLE] for x in (data.get("exclude") or [])][:15]
    system = prompts.INVEST_ROLE + "\n\n" + prompts.INVEST_PRINCIPLES if c["kind"] == "invest" else prompts.BASE_ROLE
    user = prompts.build_title_prompt(c["kind"], keyword, c["memo"], c["place"], exclude, c["guardrail"])
    # 모델이 답하기 전에 생각(thinking)하는 토큰도 max_tokens 에 포함되므로 넉넉히(작으면 생각만 하다 잘림)
    text = llm.ask_text(system, user, max_tokens=8000, effort="low")
    lines, plan = prompts.split_title_plan(text) if c["kind"] != "invest" else (text.splitlines(), {"main": "", "subs": [], "needs": ""})
    result = [t for t in (clean_title(l) for l in lines) if t]
    if c["kind"] == "invest":  # 권유·보장·단정 표현이 든 제목 후보는 버림(7개를 받아 5개까지 남김)
        result = [t for t in result if not invest_guard.violations("", t)]
        if not result:
            raise ValueError("투자 글 원칙(권유·보장·단정 금지)에 맞는 제목 후보를 만들지 못했어요. 제목 다시 생성(⟳)을 눌러 주세요.")
    result = result[:5]
    base = prompts.derive_keywords(c["kind"], keyword, c["place"])
    planned = [plan["main"], *plan["subs"]]
    # 맛집·호텔은 장소 이름이 먼저(검색 노출 핵심), 정보글은 AI가 정한 메인 키워드가 먼저
    order = (base[:2] + planned + base[2:]) if c["kind"] in prompts.PLACE_KINDS else (planned + base)
    keywords = list(dict.fromkeys(k.strip() for k in order if k and k.strip()))[:MAX_KEYWORDS]
    return jsonify(titles=result, keywords=keywords, plan=plan if (plan["main"] or plan["needs"]) else None)


# ---------- 원고 ----------
def pick_invest_flow(requested: str) -> str:
    """투자 생각 글의 흐름. 직접 고르면 그것을, '무작위'면 직전 글과 다른 흐름을 고르고,
    '자동'(기본)이면 'ai' 를 돌려줘 원고를 쓰기 직전에 AI가 메모를 읽고 고르게 합니다(choose_flow_by_memo)."""
    if requested in prompts.INVEST_FLOWS:
        flow = requested
    elif requested == "random":
        last = storage.get_setting("invest_last_flow")[0]
        flow = random.choice([f for f in prompts.INVEST_FLOWS if f != last])
    else:
        return "ai"
    storage.set_setting("invest_last_flow", flow)
    return flow


def choose_flow_by_memo(memo: str, news_list, photo_notes, usage: dict) -> tuple[str, bool]:
    """AI가 메모(·기사 제목·이미지 설명)를 읽고 흐름을 고릅니다. 실패하면 직전과 다른 흐름을 무작위로. (흐름, AI가 골랐는지)"""
    last = storage.get_setting("invest_last_flow")[0]
    flow = ""
    try:
        text = llm.ask_text(prompts.FLOW_PICK_SYSTEM, prompts.build_flow_pick_prompt(memo, news_list, photo_notes, last),
                            max_tokens=4000, effort="low", usage=usage)  # 생각 토큰 포함이라 넉넉히
        flow = prompts.parse_flow_pick(text)
    except Exception:
        app.logger.exception("flow pick failed")
    by_ai = bool(flow)
    if not flow:
        flow = random.choice([f for f in prompts.INVEST_FLOWS if f != last])
    storage.set_setting("invest_last_flow", flow)
    return flow, by_ai


KEYWORD_MIN_DENSITY = 4.0


def _enforce_keywords(fin, system, usage, kind, place, keywords, title, ratings, news_list, series, photo_notes, video_count=0):
    """키워드 밀도가 기준(1,000자당 4회)보다 낮으면 AI에게 키워드만 보강하게 한 번 요청합니다. fin 을 고쳐 씁니다."""
    dens = eval_style.keyword_density(fin["body"], keywords, kind)
    if dens is not None and dens < KEYWORD_MIN_DENSITY:
        yield sse("status", {"text": f"핵심 키워드가 1,000자당 {dens:.1f}회로 적어서 자연스럽게 보강하고 있어요."})
        try:
            k_usage = {}
            plain = postprocess.strip_tags(fin["body"])
            counts = {k: plain.count(k) for k in keywords[:2]}
            raw = llm.ask_text(system, prompts.build_keyword_fix_prompt(fin["body"], keywords, fin["chars"], counts, kind),
                               max_tokens=12000, effort="low", usage=k_usage)
            fixed = postprocess.finalize(kind, raw, place, keywords, title, len(photo_notes or []), ratings, news_list, series, video_count)
            usage = llm.merge_usage(usage, k_usage)
            new = eval_style.keyword_density(fixed["body"], keywords, kind) or 0
            if fixed["chars"] >= fin["chars"] * 0.95 and new > dens:  # 엉뚱하거나 줄어든 응답은 받지 않음
                fin["body"], fin["chars"] = fixed["body"], fixed["chars"]
                fin["notes"].append(f"핵심 키워드를 보강했어요(1,000자당 {dens:.1f}회 → {new:.1f}회).")
            else:
                fin["notes"].append(f"핵심 키워드 보강을 시도했지만 나아지지 않아 처음 글을 썼어요(1,000자당 {dens:.1f}회).")
        except Exception:
            app.logger.exception("keyword fix failed")
    fin["_usage"] = usage


def _enforce_register(fin, system, usage, kind, place, keywords, title, ratings, news_list, register):
    """말투 샘플 어미 일치율이 90% 미만이면 AI에게 어미만 고치게 한 번 요청합니다. fin 을 고쳐 씁니다."""
    share, wrong = reg.match_ratio(fin["body"], register)
    if share < 0.9:
        yield sse("status", {"text": f"말투 샘플 어미({reg.LABELS[register]})에 맞게 문장 끝을 고치고 있어요."})
        try:
            r_usage = {}
            raw = llm.ask_text(system, prompts.build_register_fix_prompt(fin["body"], register, wrong), max_tokens=12000,
                               effort="low", usage=r_usage)
            fixed = postprocess.finalize(kind, raw, place, keywords, title, 0, ratings, news_list)  # 투자 생각 전용(시리즈 없음)
            usage = llm.merge_usage(usage, r_usage)
            new_share, _ = reg.match_ratio(fixed["body"], register)
            if fixed["chars"] >= fin["chars"] * 0.8 and new_share > share:  # 엉뚱한 응답은 받지 않음
                fin["body"], fin["chars"] = fixed["body"], fixed["chars"]
                share = new_share
        except Exception:
            app.logger.exception("register fix failed")
    fin["notes"].append(f"말투 샘플 어미({reg.LABELS[register]}) 일치율 {share:.0%}")
    fin["_usage"] = usage


def _enforce_invest_guard(fin, system, usage, kind, place, keywords, title, ratings, news_list, register=""):
    """투자 글 가드레일 강제(invest_guard.py 참고): AI 수정 1번 → 남은 위반 문장 삭제 → 안내 문장 보장. fin 을 고쳐 씁니다."""
    hits = invest_guard.violations(fin["body"])
    if hits:
        yield sse("status", {"text": f"투자 글 원칙에 어긋난 표현 {len(hits)}곳을 고치고 있어요."})
        try:
            g_usage = {}
            raw = llm.ask_text(system, prompts.build_guard_fix_prompt(fin["body"], hits), max_tokens=9000, effort=llm.EFFORT, usage=g_usage)
            fixed = postprocess.finalize(kind, raw, place, keywords, title, 0, ratings, news_list)  # 투자 생각 전용(시리즈 없음)
            usage = llm.merge_usage(usage, g_usage)
            # 고친 글이 원래 글의 70% 이상 분량이고 위반이 줄었을 때만 받음(엉뚱한 응답 방지)
            if fixed["chars"] >= fin["chars"] * 0.7 and len(invest_guard.violations(fixed["body"])) < len(hits):
                fin["body"], fin["chars"] = fixed["body"], fixed["chars"]
                fin["notes"].append(f"투자 글 원칙에 어긋난 표현 {len(hits)}곳을 AI가 고쳤어요.")
        except Exception:
            app.logger.exception("guard fix failed")
    body, removed = invest_guard.remove_violations(fin["body"])
    if removed:
        fin["notes"].append(f"원칙에 어긋난 문장 {len(removed)}개를 지웠어요: " + " / ".join(r[:40] for r in removed[:3]))
        yield sse("status", {"text": "지운 문장 앞뒤가 자연스럽게 이어지도록 다듬고 있어요."})
        try:  # 지운 자리 앞뒤 연결만 한 번 다듬음. 위반이 새로 생기거나 분량이 크게 줄면 버림
            s_usage = {}
            raw = llm.ask_text(system, prompts.build_smooth_prompt(body, removed), max_tokens=9000, effort=llm.EFFORT, usage=s_usage)
            smooth = postprocess.finalize(kind, raw, place, keywords, title, 0, ratings, news_list)
            usage = llm.merge_usage(usage, s_usage)
            if not invest_guard.violations(smooth["body"]) and smooth["chars"] >= postprocess.count_chars(body) * 0.9:
                body = smooth["body"]
                fin["notes"].append("지운 자리 앞뒤 연결을 다듬었어요.")
        except Exception:
            app.logger.exception("smooth failed")
    body, added = invest_guard.ensure_disclaimer(body, register)
    if added:
        fin["notes"].append("개인 의견 안내 문장(투자 판단과 책임은 각자에게 있어요)을 넣었어요.")
    if body != fin["body"]:
        fin["body"], fin["chars"] = body, postprocess.count_chars(body)
        yield sse("replace", {"text": body})
    fin["_usage"] = usage


def _generate_events(*, kind, title, keywords, memo, place, guardrail, evidence_mode, build_prompt,
                     photos=None, photo_notes=None, parent_id=None, title_input=None, ratings=None, photo_names=None, news_list=None,
                     flow="", series=None, videos=None, video_notes=None, plan=None):
    """원고를 스트리밍으로 만들고, 후처리·점검·저장 후 SSE 이벤트를 흘려보냅니다.
    photos(사진 원본)가 있으면 먼저 사진을 살펴보고, photo_notes(이미 분석된 결과)가 있으면 그대로 씁니다."""
    parts, usage, photo_usage = [], {}, {}
    try:
        if photos and not photo_notes:
            photo_notes = []
            for start in range(0, len(photos), VISION_BATCH):
                chunk = photos[start:start + VISION_BATCH]
                yield sse("status", {"text": f"사진 {start + 1}~{start + len(chunk)}번째를 살펴보고 있어요(총 {len(photos)}장)."})
                part_usage = {}
                raw = llm.ask_vision(prompts.vision_system(kind), prompts.build_photo_analysis_prompt(kind, title, place, len(chunk), start + 1),
                                     chunk, usage=part_usage, start=start + 1)
                photo_usage = llm.merge_usage(photo_usage, part_usage)
                photo_notes += llm.parse_photo_notes(raw, len(chunk), start + 1, text_max=400)
        for note in photo_notes or []:
            idx = note.get("n", 0) - 1
            if photo_names and 0 <= idx < len(photo_names) and photo_names[idx]:
                note["name"] = photo_names[idx]
        if photo_notes:
            yield sse("photos", {"notes": photo_notes})
        if videos and not video_notes:
            yield sse("status", {"text": f"동영상 {len(videos)}개의 대표 장면을 살펴보고 있어요."})
            v_usage = {}
            video_notes = analyze_videos(videos, kind, title, place, v_usage)
            photo_usage = llm.merge_usage(photo_usage, v_usage)
        video_notes = video_notes or []
        style_sample = style_for(kind)
        intro = storage.get_setting("blog_intro")[0].strip() if kind != "invest" else ""
        use_intro = bool(intro) and random.random() < BLOG_INTRO_RATE  # 매번 넣으면 틀에 박혀 보여서 가끔만
        register = "plain" if kind == "invest" else ""  # 투자 생각: 고정 문체(분석 칼럼형)는 한다체
        system = prompts.build_system(kind, guardrail, evidence_mode, len(photo_notes or []),
                                      style_sample=style_sample, has_news=bool(news_list), register=register,
                                      video_count=len(video_notes), blog_intro=intro if use_intro else "")
        flow_by_ai = False
        if flow == "ai":
            yield sse("status", {"text": "메모를 읽고 어울리는 글 흐름을 고르고 있어요."})
            pick_usage = {}
            flow, flow_by_ai = choose_flow_by_memo(memo, news_list, photo_notes, pick_usage)
            photo_usage = llm.merge_usage(photo_usage, pick_usage)
        user_prompt = build_prompt(photo_notes, flow, video_notes)
        yield sse("status", {"text": "원고를 쓰고 있어요."})
        for chunk in llm.stream_text(system, user_prompt, max_tokens=16000, usage=usage):
            parts.append(chunk)
            yield sse("chunk", {"text": chunk})
        usage = llm.merge_usage(photo_usage, usage)
        yield sse("status", {"text": "태그와 해시태그를 정리하고 품질을 점검하고 있어요."})
        fin = postprocess.finalize(kind, "".join(parts), place, keywords, title, len(photo_notes or []), ratings, news_list, series,
                                                 len(video_notes or []))
        floor = EXPAND_MIN.get(kind)
        enough_material = len(re.sub(r"\s", "", memo or "")) >= 150 or bool(photo_notes)
        if floor and fin["chars_ws"] < floor and enough_material:  # 맛집·호텔: 공백 포함 기준
            yield sse("status", {"text": f"분량이 공백 포함 {fin['chars_ws']:,}자로 짧아서 메모와 사진을 더 풀어 쓰고 있어요."})
            try:
                ex_usage = {}
                raw2 = llm.ask_text(system, prompts.build_expand_prompt(kind, fin["body"], fin["chars_ws"], floor + EXPAND_TARGET_EXTRA, memo, photo_notes, keywords, ratings,
                                                                   with_spaces=True),
                                    max_tokens=9000, effort=llm.EFFORT, usage=ex_usage)
                fin2 = postprocess.finalize(kind, raw2, place, keywords, title, len(photo_notes or []), ratings, news_list, series,
                                                 len(video_notes or []))
                usage = llm.merge_usage(usage, ex_usage)
                if fin2["chars_ws"] > fin["chars_ws"]:
                    fin2["notes"].append(f"분량이 짧아 한 번 보강했어요(공백 포함 {fin['chars_ws']:,}자 → {fin2['chars_ws']:,}자).")
                    fin = fin2
                else:
                    fin["notes"].append("분량 보강을 시도했지만 늘지 않아 처음 글을 그대로 썼어요.")
            except Exception:  # 보강 실패가 원고 생성 전체를 막으면 안 됩니다
                app.logger.exception("expand failed")
                fin["notes"].append("분량 보강에 실패해 처음 글을 그대로 썼어요.")
        if kind != "invest" and keywords:  # 핵심 키워드가 1,000자당 4회에 못 미치면 키워드만 한 번 보강
            for ev in _enforce_keywords(fin, system, usage, kind, place, keywords, title, ratings, news_list, series, photo_notes,
                                       len(video_notes)):
                yield ev
            usage = fin.pop("_usage", usage)
        if kind == "invest":
            if register:
                for ev in _enforce_register(fin, system, usage, kind, place, keywords, title, ratings, news_list, register):
                    yield ev
                usage = fin.pop("_usage", usage)
            for ev in _enforce_invest_guard(fin, system, usage, kind, place, keywords, title, ratings, news_list, register):
                yield ev
            usage = fin.pop("_usage", usage)
            if flow in prompts.INVEST_FLOWS:
                fin["notes"].insert(0, f"이번 글 흐름: {prompts.INVEST_FLOWS[flow][0]}" + (" (메모를 보고 AI가 고름)" if flow_by_ai else ""))
        if plan:  # 결과 화면 맨 위 안내: 이번 글이 무엇을 기준으로 구성됐는지
            n_heads = sum(1 for p in postprocess.split_paragraphs(fin["body"]) if postprocess.HEADING_RE.match(postprocess.strip_tags(p)))
            fin["notes"].insert(0, f"이번 글 구성: 소제목 {n_heads}개" + (f" · 검색자 니즈: {plan['needs']}" if plan.get("needs") else "")
                                + (f" · 메인 키워드: {plan['main']}" if plan.get("main") else ""))
        quality = eval_style.evaluate(kind, fin["body"], keywords, memo, title=title, ad_check=guardrail, register=register)
        yield sse("replace", {"text": fin["body"]})
        article_id = storage.save_article(
            kind=kind, title_input=title_input or title, title_final=title, memo=memo, place=place, keywords=keywords,
            options={"guardrail": guardrail, "evidence_mode": evidence_mode, "usage": usage, "photos": photo_notes or [], "videos": video_notes, "ratings": ratings or [],
                     "news": news_list or [], "flow": flow, "register": register, "series": series,
                     "plan": plan},
            body=fin["body"], chars=fin["chars"],
            quality=quality, model=usage.get("model") or llm.MODEL, parent_id=parent_id)
        yield sse("done", {"article_id": article_id, "title": title, "body": fin["body"], "chars": fin["chars"],
                           "chars_ws": postprocess.count_chars_ws(fin["body"]),
                           "quality": quality, "notes": fin["notes"], "usage": usage, "photos": photo_notes or [],
                           "videos": video_notes})
    except Exception as e:  # 스트림 중 오류는 SSE 로 알려 줍니다.
        msg, _ = friendly_error(e)
        if not isinstance(e, (ValueError, RuntimeError, llm.RefusedError, llm.TruncatedError)):
            app.logger.exception("stream error")
        yield sse("error", {"message": msg})


@app.post("/api/articles/stream")
def article_stream():
    data = request.get_json(silent=True) or {}
    c = read_common(data)
    title = str(data.get("title", "")).strip()
    if not title:
        raise ValueError("원고 제목을 입력해 주세요.")
    if len(title) > MAX_TITLE:
        raise ValueError(f"제목은 {MAX_TITLE}자 이내로 입력해 주세요.")
    keywords = [str(k).strip()[:40] for k in (data.get("keywords") or []) if str(k).strip()][:MAX_KEYWORDS]
    if c["kind"] == "invest":
        keywords = []  # 투자 생각 글은 검색 키워드를 쓰지 않음(제목을 해시태그로 억지로 넣지 않게)
    elif not keywords:
        keywords = prompts.derive_keywords(c["kind"], title, c["place"])
    photos = read_photos(data, c["kind"])
    videos = read_videos(data, c["kind"])
    ratings = read_ratings(data, c["kind"])
    news_list = news.read_news_list(data.get("news")) if c["kind"] == "invest" else []  # 참고 기사는 투자 생각 글 전용
    flow = pick_invest_flow(str(data.get("invest_flow", "auto"))) if c["kind"] == "invest" else ""
    series = read_series(data, c["kind"])
    others = series_others(series)
    if others:  # 이미 쓴 다른 편이 있을 때만(인트로 뒤 '다른 편' 목록)
        series["others"] = others
    title = series_title(title, series)
    plan = prompts.read_plan(data.get("plan")) if c["kind"] != "invest" else None
    if c["kind"] == "invest":
        bad = invest_guard.violations("", title)
        if bad:
            raise ValueError(f"제목에 투자 권유·보장·단정 표현({', '.join(dict.fromkeys(h['match'] for h in bad))})이 있어요. 제목을 바꿔 주세요.")
    return sse_response(_generate_events(
        kind=c["kind"], title=title, keywords=keywords, memo=c["memo"], place=c["place"],
        guardrail=c["guardrail"], evidence_mode=c["evidence_mode"], photos=photos, ratings=ratings,
        photo_names=read_photo_names(data), news_list=news_list, flow=flow, series=series, videos=videos, plan=plan,
        build_prompt=lambda notes, fl, vn: prompts.build_article_prompt(c["kind"], title, keywords, c["memo"], c["place"], notes, ratings, news_list,
                                                                        fl, series, vn, plan)))


@app.post("/api/hub/stream")
def hub_stream():
    """총정리 글: 이미 쓴 원고 여러 편(선택한 순서)을 한 편으로 묶는 안내 글을 만듭니다. 섹션마다 그 편 링크 자리가 들어갑니다."""
    data = request.get_json(silent=True) or {}
    try:
        ids = [int(x) for x in (data.get("ids") or [])]
    except (TypeError, ValueError):
        ids = []
    ids = list(dict.fromkeys(ids))
    if not 2 <= len(ids) <= prompts.MAX_HUB_ITEMS:
        raise ValueError(f"총정리할 글을 2~{prompts.MAX_HUB_ITEMS}편 골라 주세요.")
    arts = [storage.get_article(i) for i in ids]
    if any(a is None for a in arts):
        raise ValueError("고른 원고 중 찾을 수 없는 글이 있어요. 목록을 새로고침해 주세요.")
    if any(a["kind"] == "invest" for a in arts):
        raise ValueError("투자 생각 글은 총정리에 넣을 수 없어요.")
    items = []
    for a in arts:
        ser = (a["options"] or {}).get("series") or {}
        items.append({"title": re.sub(r"\s*\(\s*\d+\s*편\s*\)\s*$", "", a["title"]), "part": ser.get("part") or 0,
                      "series": ser.get("name", ""), "place": a["place"] or {}, "body": a["body"], "kind": a["kind"]})
    kinds = [it["kind"] for it in items]
    kind = max(set(kinds), key=kinds.count)  # 가장 많은 글 종류의 규칙으로
    names = {it["series"] for it in items}
    common = names.pop() if len(names) == 1 else ""
    title = str(data.get("title", "")).strip()[:MAX_TITLE] or (f"{common} 총정리" if common else "")
    if not title:
        raise ValueError("총정리 글 제목을 입력해 주세요.")
    keywords = [str(k).strip()[:40] for k in (data.get("keywords") or []) if str(k).strip()][:MAX_KEYWORDS]
    if not keywords:
        keywords = list(dict.fromkeys(([common] if common else []) + prompts.derive_keywords(kind, title, None)))[:MAX_KEYWORDS]
    series = {"name": common, "hub": True, "hub_titles": [it["title"] for it in items]}
    memo = "\n".join(f"- {it['title']}" for it in items)  # 저장용(어떤 글을 묶었는지)
    return sse_response(_generate_events(
        kind=kind, title=title, keywords=keywords, memo=memo, place={}, guardrail=bool(data.get("guardrail", False)),
        evidence_mode="strict", photos=[], ratings=[], series=series,
        build_prompt=lambda notes, fl, vn: prompts.build_hub_prompt(title, keywords, items)))


@app.post("/api/articles/<int:article_id>/rewrite")
def article_rewrite(article_id: int):
    art = storage.get_article(article_id)
    if not art:
        raise ValueError("원고를 찾을 수 없어요.")
    issues = (art["quality"] or {}).get("issues", [])
    if not issues:
        raise ValueError("품질 점검에서 고칠 점이 없어요.")
    opts = art["options"] or {}
    notes = opts.get("photos") or []
    return sse_response(_generate_events(
        kind=art["kind"], title=art["title"], keywords=art["keywords"], memo=art["memo"], place=art["place"],
        guardrail=bool(opts.get("guardrail")), evidence_mode=opts.get("evidence_mode", "strict"),
        photo_notes=notes, parent_id=article_id, title_input=art["title_input"], ratings=opts.get("ratings") or [],
        news_list=opts.get("news") or [], flow=opts.get("flow", ""), series=opts.get("series"), video_notes=opts.get("videos") or [],
        plan=opts.get("plan"),
        build_prompt=lambda n, fl, vn: prompts.build_rewrite_prompt(art["kind"], art["body"], issues, art["keywords"], n, opts.get("ratings") or [],
                                                                opts.get("news") or [], vn, opts.get("plan"))))


@app.get("/api/articles")
def articles_list():
    return jsonify(articles=storage.list_articles())


@app.get("/api/articles/<int:article_id>")
def articles_get(article_id: int):
    art = storage.get_article(article_id)
    if not art:
        return jsonify(error="원고를 찾을 수 없어요."), 404
    return jsonify(article=art)


@app.put("/api/articles/<int:article_id>/body")
def articles_update_body(article_id: int):
    """[확인 필요] 채우기처럼 사용자가 고친 본문을 저장하고 글자수·품질 점검을 다시 계산합니다."""
    art = storage.get_article(article_id)
    if not art:
        raise ValueError("원고를 찾을 수 없어요.")
    body = str((request.get_json(silent=True) or {}).get("body", "")).replace("\r\n", "\n").strip()
    if not body:
        raise ValueError("본문이 비어 있어요.")
    if len(body) > MAX_BODY:
        raise ValueError("본문이 너무 길어요.")
    quality = eval_style.evaluate(art["kind"], body, art["keywords"], art["memo"], title=art["title"],
                                  ad_check=bool((art["options"] or {}).get("guardrail")),
                                  register=(art["options"] or {}).get("register", ""))
    chars = postprocess.count_chars(body)
    storage.update_body(article_id, body, chars, quality)
    return jsonify(chars=chars, quality=quality)


@app.delete("/api/articles")
def articles_delete():
    ids = [int(i) for i in (request.get_json(silent=True) or {}).get("ids", []) if str(i).isdigit()]
    return jsonify(deleted=storage.delete_articles(ids))


def _open_browser_later(port: int) -> None:
    """run_blogdex.bat 로 실행하면(BLOGDEX_OPEN_BROWSER=1) 서버가 켜진 뒤 브라우저를 엽니다."""
    import threading
    import webbrowser
    threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()


if __name__ == "__main__":
    if os.getenv("BLOGDEX_OPEN_BROWSER") == "1":
        _open_browser_later(int(os.getenv("PORT", "5000")))
    # 본인 PC에서만 접속되도록 127.0.0.1 로 고정 (외부 공개 시 로그인/사용량 제한을 먼저 붙여야 합니다)
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False, threaded=True)
