"""보관함 화면(평생 보관함, 보류함, 크게 보기, 확보 용량)에서 쓰는 도우미 (B 담당)

A의 db.py, aws_utils.py를 여기서만 부른다. 지켜야 할 약속 (A 전달 문서):
  - 목록은 get_thumb_url(p) (작은 썸네일, 예전 사진은 원본) → 목록만 봐서는 '열람'이 아님
  - 크게 보기(/photo/<id>)에서만 get_photo_url(key)       → 이때만 열람 시각 갱신
  - 화면끼리는 s3_key 대신 id를 넘긴다 (보류 → 평생으로 옮기면 s3_key가 바뀜)
  - 배너는 get_old_hold_photos(user_id=...)로 days 없이 (시연 모드 2분도 따라감)
  - 로그인 후: A 함수에는 항상 user_id=current_uid()를 넘긴다. 사진 하나를 다룰 때는
    get_photo(id, uid)가 None이면 남의 사진 → 화면에서 404 (주소 번호만 바꿔서 남의 사진을 못 봄)
"""
import math
import os
from datetime import datetime, timedelta, timezone

import aws_utils
import classify
import db
import search_terms
import storage

KST = timezone(timedelta(hours=9))
FOLDER_NAME = {"keep": "평생 보관함", "hold": "보류함"}

# 그룹: 고르기 화면과 같은 순서 + 스크린샷. DB category는 영문 키 (A와 약속)
GROUP_KEYS = classify.GROUP_ORDER + ["screenshot"]
GROUP_NAME = {k: v["name"] for k, v in classify.GROUP_INFO.items()} | {"screenshot": "스크린샷"}


def group_of(p: dict) -> str:
    """사진의 그룹 키. category가 없는 예전 사진은 저장된 AI 라벨로 다시 계산한다
    (화면에만 보여줄 뿐 DB는 바꾸지 않음. 라벨도 없으면 '기타')"""
    if p.get("category") in GROUP_NAME:
        return p["category"]
    if p.get("labels"):
        key, _ = classify.pick_group(p["labels"])
        if key in GROUP_NAME:
            return key
    return "etc"


def group_photos(photos: list[dict]) -> list[dict]:
    """[{"key", "name", "photos"}] 그룹 순서대로, 빈 그룹은 뺌"""
    by = {}
    for p in photos:
        by.setdefault(group_of(p), []).append(p)
    return [{"key": k, "name": GROUP_NAME[k], "photos": by[k]} for k in GROUP_KEYS if k in by]


def group_options() -> list[tuple[str, str]]:
    return [(k, GROUP_NAME[k]) for k in GROUP_KEYS]


def available() -> bool:
    """S3 버킷이 설정돼 있어야 보관함을 볼 수 있다 (로컬 저장 모드나 설정 오류면 False)"""
    return storage.mode() == "aws" and storage.problem() is None


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def kst_date(iso: str | None) -> str:
    """'2026-11-22T09:00:00+00:00' → '2026.11.22' (한국 시간)"""
    t = _parse(iso)
    return t.astimezone(KST).strftime("%Y.%m.%d") if t else ""


def _remaining(p: dict) -> dict:
    """보류함 사진의 남은 기간. {"old": bool, "text": "58일 남음" | "1분 남음" | "오래 안 봤어요"}"""
    last = _parse(p.get("last_viewed"))
    if last is None:
        return {"old": False, "text": ""}
    left = last + db.hold_period() - datetime.now(timezone.utc)
    if left.total_seconds() <= 0:
        return {"old": True, "text": "오래 안 봤어요"}
    if db.hold_period() < timedelta(days=1):           # 시연 모드: 분 단위
        return {"old": False, "text": f"{max(1, round(left.total_seconds() / 60))}분 남음"}
    return {"old": False, "text": f"{max(1, left.days + (1 if left.seconds else 0))}일 남음"}


def _top_labels(p: dict, n: int = 3) -> list[str]:
    labels = sorted(p.get("labels") or [], key=lambda l: -l.get("confidence", 0))
    return [l["name"] for l in labels[:n]]


def list_photos(folder: str) -> list[dict]:
    """목록용 사진들. url은 mark_viewed=False (목록만 봐서는 열람 아님)"""
    photos = db.get_photos(folder, current_uid())
    for p in photos:
        p["url"] = aws_utils.get_thumb_url(p)
        p["date"] = kst_date(p.get("uploaded_at"))
        p["top_labels"] = _top_labels(p)
        if folder == "hold":
            p["remain"] = _remaining(p)
    return photos


# ---------------- AI로 사진 찾기 ----------------
SEARCH_MIN_CONF = 75      # 이보다 확신이 낮은 라벨로는 찾지 않는다 (엉뚱한 사진 방지)


def _group_keys_for(q: str) -> set[str]:
    """검색어가 묶음 이름이면 그 묶음 키 (음식 → food, 풍경·자연·자연·풍경 → nature)"""
    q = search_terms.normalize(q)
    if not q:
        return set()
    keys = set()
    for key, name in GROUP_NAME.items():
        parts = {name.lower(), *name.lower().replace("·", " ").split()}
        if q in parts or q == key:
            keys.add(key)
    return keys


def _hit(p: dict, q: str) -> tuple[bool, dict | None]:
    """사진 한 장이 검색어 하나와 맞는지. (맞음, 가장 확신 높은 라벨 또는 None=묶음으로 맞음)"""
    wanted = search_terms.labels_for(q)
    best = None
    for l in p.get("labels") or []:
        if l.get("name", "").lower() in wanted and l.get("confidence", 0) >= SEARCH_MIN_CONF:
            if best is None or l["confidence"] > best["confidence"]:
                best = l
    if best:
        return True, best
    return group_of(p) in _group_keys_for(q), None


def _terms(q: str) -> list[str]:
    """'바다 노을'처럼 띄어 쓴 여러 말은 따로 찾아서 모두 맞는 사진만 (사전에 있는 '인물 사진'은 한 말)"""
    q = search_terms.normalize(q)
    if not q:
        return []
    return [q] if q in search_terms.KO or " " not in q else q.split()


def _match(photos: list[dict], q: str) -> list[dict]:
    """photos 중 AI 라벨이나 묶음 이름이 검색어와 맞는 사진 (확신 높은 순 → 최근 순).
    각 사진에 match(한국어 이름)와 confidence를 붙인다. 주소(url)는 아직 안 만듦."""
    terms = _terms(q)
    if not terms:
        return []
    found = []
    for p in photos:
        names, confs = [], []
        for t in terms:
            ok, best = _hit(p, t)
            if not ok:
                break
            if best:   # 사전에 있는 말로 찾았으면 그 말 그대로 (풍경 → '풍경'), 아니면 라벨의 한국어 이름
                names.append(t if t in search_terms.KO else search_terms.ko_name(best["name"]))
                confs.append(best["confidence"])
            else:
                names.append(GROUP_NAME[group_of(p)])
        else:
            p["folder_name"] = FOLDER_NAME.get(p.get("folder"), "")
            p["match"] = " · ".join(dict.fromkeys(names))
            p["confidence"] = round(min(confs)) if len(confs) == len(terms) else None
            found.append(p)
    found.sort(key=lambda p: p.get("uploaded_at") or "", reverse=True)   # 같은 확신이면 최근 사진 먼저
    found.sort(key=lambda p: -(p["confidence"] or 0))
    return found


def _my_photos() -> list[dict]:
    return db.get_photos("keep", current_uid()) + db.get_photos("hold", current_uid())


def search(q: str) -> list[dict]:
    """내 평생 보관함·보류함에서 검색어(바다, 강아지 …)가 보이는 사진"""
    found = _match(_my_photos(), (q or "").strip())
    for p in found:
        p["url"] = aws_utils.get_thumb_url(p)
        p["date"] = kst_date(p.get("uploaded_at"))
    return found


# 너무 넓은 말(묶음 이름과 같은 말)보다 구체적인 말을 먼저 추천
_BROAD = {"사람", "자연", "풍경", "동물", "음식", "실내", "물건", "도시", "건물", "얼굴", "물", "반려동물", "식물", "문서", "글자"}


def _suggest(photos: list[dict], n: int) -> list[str]:
    """내 사진에 가장 많이 붙은 라벨의 한국어 이름 (사전에 있는 것만, 확신 85% 이상)"""
    count = {}
    for p in photos:
        names = {search_terms.EN_TO_KO.get(l.get("name", "").lower())
                 for l in p.get("labels") or [] if l.get("confidence", 0) >= 85}
        for name in names - {None}:
            count[name] = count.get(name, 0) + 1
    return sorted(count, key=lambda k: (k in _BROAD, -count[k]))[:n]


def search_suggestions(n: int = 8) -> list[str]:
    try:
        return _suggest(_my_photos(), n)
    except Exception:
        return []


def search_card(photos: list[dict], n_thumbs: int = 4) -> dict:
    """첫 화면 왼쪽 'AI로 사진 찾기' 카드: 추천 말 + 첫 번째 말로 찾은 사진 미리보기"""
    words = _suggest(photos, 6)
    card = {"words": words or ["바다", "강아지", "노을", "음식"], "q": None, "count": 0, "thumbs": []}
    if words:
        found = _match([dict(p) for p in photos], words[0])
        card.update(q=words[0], count=len(found))
        for p in found[:n_thumbs]:
            card["thumbs"].append({"id": p["id"], "url": aws_utils.get_thumb_url(p)})
    return card


def open_photo(photo_id: int) -> dict | None:
    """크게 보기용 사진 한 장. 여기서만 열람 시각이 기록된다."""
    p = db.get_photo(photo_id, current_uid())
    if p is None:
        return None
    url = aws_utils.get_photo_url(p["s3_key"])           # mark_viewed=True (기본값)
    p = db.get_photo(photo_id, current_uid())                           # 갱신된 last_viewed로 다시 읽기
    p["url"] = url
    p["date"] = kst_date(p.get("uploaded_at"))
    p["viewed"] = kst_date(p.get("last_viewed"))
    p["labels"] = sorted(p.get("labels") or [], key=lambda l: -l.get("confidence", 0))
    for l in p["labels"]:                     # 화면에는 한국어 이름 (누르면 그 말로 찾기)
        l["ko"] = search_terms.ko_name(l.get("name", ""))
    if p["folder"] == "hold":
        p["remain"] = _remaining(p)
    p["group"] = group_of(p)
    return p


def change_group(photo_id: int, key: str) -> dict | None:
    """보관함에서 그룹 바꾸기 (열람으로 치지 않음)"""
    if key not in GROUP_NAME:
        return None
    p = db.get_photo(photo_id, current_uid())
    if p and db.update_category(photo_id, key):
        p["new_group"] = GROUP_NAME[key]
        return p
    return None


# ---------- 보류함 버튼 3개 (+ 평생 보관함 삭제) ----------

def delete(photo_id: int) -> dict | None:
    """삭제 = 휴지통으로 (A의 trash_photo가 S3 이동 + DB까지 처리). 휴지통에서 되살릴 수 있다"""
    p = db.get_photo(photo_id, current_uid())
    if p:
        aws_utils.trash_photo(p["s3_key"])
    return p


def extend(photo_id: int) -> dict | None:
    p = db.get_photo(photo_id, current_uid())
    if p:
        db.update_last_viewed(p["s3_key"])
    return p


def move_to_keep(photo_id: int) -> dict | None:
    p = db.get_photo(photo_id, current_uid())
    if p and p["folder"] == "hold":
        aws_utils.move_photo(p["s3_key"], "keep")       # S3 이동 + DB 갱신까지 A 함수가 처리
    return p


# ---------- 첫 화면 배너, 확보 용량 ----------

def old_hold_banner() -> str | None:
    """'60일 동안 안 본 사진이 3장 있어요' 또는 None. 실패해도 첫 화면은 떠야 함"""
    if not available():
        return None
    try:
        old = db.get_old_hold_photos(user_id=current_uid())   # 기간은 .env를 따름 (days는 넘기지 않음)
    except Exception:
        return None
    return f"보류함에 {db.hold_period_label()} 동안 안 본 사진이 {len(old)}장 있어요" if old else None


def cleanup_candidates(hold: list[dict], n: int = 6) -> list[dict]:
    """정리할 사진: 보류함에서 가장 오래 안 본 순서로 n장 (목록용이라 mark_viewed=False)"""
    picks = sorted(hold, key=lambda p: p.get("last_viewed") or "")[:n]
    for p in picks:
        p["url"] = aws_utils.get_thumb_url(p)
        p["remain"] = _remaining(p)
    return picks


def home_summary(thumbs: int = 3) -> dict | None:
    """첫 화면용 요약: 보관 현황 숫자 + 평생 보관함 그룹 묶음(그룹마다 썸네일 몇 장).
    보관함을 못 쓰거나 DB를 못 읽으면 None (첫 화면은 그래도 떠야 함)"""
    if not available():
        return None
    try:
        keep, hold = db.get_photos("keep", current_uid()), db.get_photos("hold", current_uid())
    except Exception:
        return None
    keep_size = sum(p["size"] or 0 for p in keep)
    hold_size = sum(p["size"] or 0 for p in hold)
    total = keep_size + hold_size
    hold_by_group = {}
    for p in hold:
        key = group_of(p)
        hold_by_group[key] = hold_by_group.get(key, 0) + 1
    bundles = []
    for g in group_photos(keep):
        picks = g["photos"][:thumbs]
        for p in picks:                                   # 목록용이라 열람 시각 안 바꿈
            p["url"] = aws_utils.get_thumb_url(p)
        bundles.append({"key": g["key"], "name": g["name"], "count": len(g["photos"]),
                        "hold": hold_by_group.get(g["key"], 0), "thumbs": picks})
    bundles.sort(key=lambda b: -b["count"])               # 사진 많은 묶음부터
    # 첫 화면 오른쪽 동그라미: 최근에 평생 보관한 사진 3장 / 보류함 카드 사진 1장
    recent = sorted(keep, key=lambda p: p.get("kept_at") or p.get("uploaded_at") or "", reverse=True)[:3]
    for p in recent:
        p["url"] = aws_utils.get_thumb_url(p)
    hold_pick = sorted(hold, key=lambda p: p.get("uploaded_at") or "", reverse=True)[:1]
    for p in hold_pick:
        p["url"] = aws_utils.get_thumb_url(p)
    return {
        "keep": len(keep), "hold": len(hold),
        "keep_size": keep_size, "hold_size": hold_size, "total_size": total,
        "keep_pct": round(keep_size / total * 100) if total else 0,
        "bundles": bundles,
        "recent": recent,
        "hold_thumb": hold_pick[0]["url"] if hold_pick else None,
        "hold_period": db.hold_period_label(),
        "plan": plan(current_uid()),
        "search": search_card(keep + hold),
    }


# ---------- 한도·요금 ----------
GB = 1024 ** 3


def current_uid() -> int | None:
    """로그인한 사람의 id (A의 auth). A 함수에 user_id=로 넘겨서 내 사진만 다룬다"""
    import auth
    return auth.current_user_id()


def _env_number(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, "").strip())
        return value if value > 0 else default
    except ValueError:
        return default


def price_for(over_bytes: int) -> dict:
    """한도를 넘은 크기 → 이번 달 예상 요금. 묶음 단위(.env PRICE_BUNDLE_GB, 기본 50GB)로 올림"""
    bundle_gb = _env_number("PRICE_BUNDLE_GB", 50)
    per_bundle = int(_env_number("PRICE_PER_BUNDLE_KRW", 1000))
    bundles = math.ceil(over_bytes / (bundle_gb * GB)) if over_bytes > 0 else 0
    return {"bundles": bundles, "won": bundles * per_bundle,
            "bundle_gb": f"{bundle_gb:g}", "per_bundle": per_bundle,
            "per_gb": per_bundle / bundle_gb}          # 1GB당 원 (절약 금액 계산용)


def _plan_message(state: str, u: dict, over_bytes: int, price: dict) -> str:
    """홈 카드 아래 한 줄 안내. 돈보다 보류함 정리를 먼저 권한다"""
    from app_filters import size_text
    if state == "near":
        if u["hold"]:
            return f"보류함 사진 {size_text(u['hold'])}를 정리하면 무료로 계속 쓸 수 있어요."
        return f"무료 한도까지 {size_text(u['left'])} 남았어요."
    if state == "over":
        text = (f"넘은 {size_text(over_bytes)} 때문에 이번 달 예상 요금은 {price['won']:,}원이에요 "
                f"({price['bundle_gb']} GB마다 월 {price['per_bundle']:,}원).")
        if u["hold"] >= over_bytes:
            text += " 보류함을 정리하면 요금이 없어져요."
        return text
    return ""


def plan(uid: int | None = None) -> dict:
    """저장 한도·예상 요금·절약 용량. 한도는 평생 보관함 + 보류함 합계 (A와 약속)"""
    u = db.get_usage(uid)
    limit = u["limit"] or 1
    over_bytes = max(0, u["total"] - u["limit"])
    price = price_for(over_bytes)
    uploaded = db.get_uploaded_size(uid)
    # 올린 것보다 저장한 게 많으면(기록 시작 전 사진) 절약 용량은 보여주지 않는다
    saved_by_picking = uploaded - u["total"] if uploaded > u["total"] else 0
    near = not u["over"] and u["left"] < limit * 0.1                # 남은 공간 10% 미만
    state = "over" if u["over"] else "near" if near else "ok"
    return {
        **u,
        "over_bytes": over_bytes,
        # 막대 끝은 항상 무료 한도. 넘으면 꽉 차고 빨간색으로 (화면에서 state로 색을 바꿈)
        "keep_pct": min(100, u["keep"] / limit * 100),
        "hold_pct": min(100 - min(100, u["keep"] / limit * 100), u["hold"] / limit * 100),
        # 확보 용량 화면 막대: 넘으면 전체 기준으로 그리고 한도 자리에 빨간 선 (limit_pct)
        "keep_pct_all": u["keep"] / max(limit, u["total"]) * 100,
        "hold_pct_all": u["hold"] / max(limit, u["total"]) * 100,
        "limit_pct": limit / max(limit, u["total"]) * 100,
        "near": near,
        "state": state,
        "state_text": {"ok": "여유 있음", "near": "거의 가득 참", "over": "한도를 넘었어요"}[state],
        "message": _plan_message(state, u, over_bytes, price),
        "price": price,
        "uploaded": uploaded,
        "uploaded_count": db.count_uploads(uid),   # 올린 사진 수 (첫 화면 '골라낸 결과' 카드)
        "saved_by_picking": saved_by_picking,
        "saved_won": round(saved_by_picking / GB * price["per_gb"]),
    }


def upload_room(uid: int | None = None) -> dict:
    """오늘 더 올릴 수 있는 장수 (Rekognition은 사진 수만큼 요금이 나와서 하루 장수 제한)"""
    limit = db.daily_upload_limit()
    return {"limit": limit, "left": max(0, limit - db.count_uploads_today(uid))}


def stats() -> dict:
    keep, hold = db.get_photos("keep", current_uid()), db.get_photos("hold", current_uid())
    keep_size = sum(p["size"] or 0 for p in keep)
    hold_size = sum(p["size"] or 0 for p in hold)
    total = keep_size + hold_size
    return {
        "keep_pct": round(keep_size / total * 100) if total else 0,
        "hold_pct": 100 - round(keep_size / total * 100) if total else 0,
        "cleanup": cleanup_candidates(hold),
        "keep": len(keep), "hold": len(hold),
        "keep_size": sum(p["size"] or 0 for p in keep),
        "hold_size": sum(p["size"] or 0 for p in hold),
        "total_size": db.get_saved_size(current_uid()),
        "old": len(db.get_old_hold_photos(user_id=current_uid())),
        "period": db.hold_period_label(),
        "plan": plan(current_uid()),
    }
