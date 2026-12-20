"""Flask 라우트 (B 담당)

업로드 방식: 사진을 한 장씩 보내서 진행률을 보여준다.
  POST /batch                       → 업로드 묶음(batch) 만들기, batch_id 반환
  POST /batch/<batch_id>/photo      → 사진 한 장 분류, 결과 반환
  POST /batch/<batch_id>/finish     → 결과 모아서 result.json 저장
  GET  /classify/<batch_id>         → 분류 결과 + 보관 위치 선택 화면
  POST /batch/<batch_id>/save       → 고른 사진 저장 (storage.py → A의 함수)
  GET  /saved/<batch_id>            → 저장 완료 화면
POST /upload 는 자바스크립트가 꺼져 있을 때를 위한 예비 경로 (한 번에 전부 처리)

이후: /keep, /hold, /stats 는 A의 함수가 준비되면 연결
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from dotenv import load_dotenv

load_dotenv()  # .env를 먼저 읽어야 아래 모듈들이 설정값을 가져감

from flask import (Flask, abort, flash, jsonify, redirect, render_template,
                   request, send_from_directory, session, url_for)

import app_filters
import auth            # A: 로그인 화면
import classify
import db
import image_utils
import photo_actions   # A: 일괄 이동, 내려받기
import pipeline
import sqs_utils
import storage
import vault

app = Flask(__name__)


app.add_template_filter(app_filters.size_text, "size")   # 바이트 → "164.7 MB" / "1 GB"
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "dev-only-change-me")
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 요청 하나당 최대 200MB
auth.init_app(app)                        # A: 가입·로그인·로그아웃, 로그인 안 하면 로그인 화면으로
app.register_blueprint(photo_actions.bp)  # A: 일괄 이동(/photos/move), 내려받기(/photo/<id>/download)

# 브라우저가 한 번에 동시에 보내는 사진 수 (1이면 한 장씩 차례로, 시간 비교용)
UPLOAD_CONCURRENCY = max(1, int(os.environ.get("UPLOAD_CONCURRENCY", "3")))

db.init_db()  # A: photos 테이블이 없으면 만든다 (여러 번 불러도 괜찮음)

# 저장 설정 확인: 버킷이 비었는데 로컬 저장도 안 켰으면 시작할 때 경고 (A 요청)
if storage.problem():
    app.logger.warning("⚠ 저장 설정 오류: %s", storage.problem())
    print("\n⚠ 저장 설정 오류:", storage.problem(), "\n", flush=True)
if sqs_utils.problem():
    print("\n⚠ SQS 설정:", sqs_utils.problem(), "\n", flush=True)
elif sqs_utils.enabled():
    print("\nℹ USE_SQS=true: 분류는 worker.py가 합니다 (python worker.py 가 켜져 있어야 해요)\n", flush=True)
if storage.mode() == "local" and not storage.problem():
    print("\nℹ USE_LOCAL_STORAGE=true: S3 대신 tmp/_local_store에 저장합니다 (테스트용)\n", flush=True)


def _batch_path(batch_id: str) -> str:
    """업로드 묶음 폴더. 올린 사람만 열 수 있다 (batch_id를 알아도 남의 묶음은 404)"""
    path = pipeline.batch_dir(batch_id)   # 12자리 hex만 허용 (경로 조작 방지)
    if path is None:
        abort(404)
    try:
        with open(os.path.join(path, "meta.json"), encoding="utf-8") as fp:
            owner = json.load(fp).get("user_id")
    except (FileNotFoundError, ValueError):
        owner = None
    if owner is None or owner != auth.current_user_id():
        abort(404)
    return path


def _new_batch() -> tuple[str, str]:
    """새 업로드 묶음: 폴더를 만들고 meta.json에 올린 사람을 적는다"""
    batch_id, batch_path = image_utils.new_batch_dir()
    pipeline.write_json(os.path.join(batch_path, "meta.json"),
                        {"created_at": time.time(), "mode": "sqs" if _use_sqs() else "sync",
                         "user_id": auth.current_user_id()})
    return batch_id, batch_path


def _save_upload(file_storage, batch_path: str) -> dict:
    """올린 원본을 배치 폴더에 저장하고, 올린 기록을 남긴다 (절약 용량·하루 장수 계산용).
    기록은 분석 전에 남긴다: 하루 장수 제한이 Rekognition 요금을 막는 용도라서"""
    saved = image_utils.save_upload(file_storage, batch_path)
    uid = vault.current_uid()
    if uid and vault.available():
        try:
            db.record_upload(uid, os.path.getsize(saved["path"]),
                             image_utils.file_hash(saved["path"]))
        except Exception:   # 기록 실패로 업로드가 막히지 않게
            app.logger.exception("업로드 기록 실패: %s", saved["original_name"])
    return saved


def _upload_room() -> dict | None:
    """오늘 더 올릴 수 있는 장수. 보관함을 못 쓰는 설정(로컬 테스트)이면 제한 없음(None)"""
    if not vault.available():
        return None
    try:
        return vault.upload_room(vault.current_uid())
    except Exception:
        app.logger.exception("하루 업로드 장수를 확인하지 못했어요")
        return None


def _plan() -> dict | None:
    """저장 한도·요금 (고르기 화면의 '저장하면 한도를 넘어요' 안내용). 못 읽으면 None → 안내 없이 저장"""
    if not vault.available():
        return None
    try:
        return vault.plan(vault.current_uid())
    except Exception:
        app.logger.exception("저장 한도를 확인하지 못했어요")
        return None


def _process_one(file_storage, batch_path: str) -> dict:
    """사진 한 장: 저장 → 분류(HEIC 변환, 스크린샷 판별/라벨, 썸네일) → 결과 파일"""
    saved = _save_upload(file_storage, batch_path)
    return pipeline.classify_saved(batch_path, saved["photo_id"], saved["original_name"],
                                   saved["path"])


def _queue_one(file_storage, batch_path: str, batch_id: str) -> dict:
    """SQS 방식: 원본만 저장하고 분류는 워커에게 맡긴다. 큐에 못 보내면 바로 분류(안전장치)"""
    saved = _save_upload(file_storage, batch_path)
    job = {"batch_id": batch_id, "photo_id": saved["photo_id"],
           "file": os.path.basename(saved["path"]), "original_name": saved["original_name"]}
    try:
        pipeline.write_json(pipeline.job_path(batch_path, saved["photo_id"]), job)
        sqs_utils.send_job(job)
        return {"photo_id": saved["photo_id"], "queued": True}
    except Exception:
        app.logger.exception("SQS에 보내지 못해서 바로 분류합니다: %s", saved["original_name"])
        return pipeline.classify_saved(batch_path, saved["photo_id"], saved["original_name"],
                                       saved["path"])


def _use_sqs() -> bool:
    return sqs_utils.enabled() and bool(sqs_utils.queue_url())


def _save_results(batch_path: str, results: list) -> None:
    # /status(2초마다)와 /classify가 동시에 부를 수 있어서 임시 파일 → os.replace
    pipeline.write_json(os.path.join(batch_path, "result.json"), results)


@app.route("/")
def index():
    home = vault.home_summary()
    # 평생 보관한 사진이 아직 없으면 그 자리에 기본 사진을 보여준다
    film = [] if home and home["bundles"] else _film_photos(6)
    return render_template("index.html", home=home, film=film, banner=vault.old_hold_banner(),
                           concurrency=UPLOAD_CONCURRENCY, use_sqs=_use_sqs(),
                           room=_upload_room())


def _period_label(period) -> str:
    """timedelta → '90일' / '3분' (시연 모드면 분 단위)"""
    if period.total_seconds() < 86400:
        return f"{period.total_seconds() / 60:g}분"
    return f"{period.total_seconds() / 86400:g}일"


def _info_values() -> dict:
    """서비스 소개·개인정보 처리방침에 쓰는 숫자 (.env 설정을 그대로 보여줌)"""
    return {"hold_period": db.hold_period_label(), "keep_period": _period_label(db.keep_period()),
            "limit": db.storage_limit(), "daily": db.daily_upload_limit(), "price": vault.price_for(0)}


@app.route("/about")
def about():
    """첫 화면 아래 링크: 서비스 소개"""
    return render_template("about.html", **_info_values())


@app.route("/faq")
def faq():
    """첫 화면 아래 링크: 자주 묻는 질문"""
    return render_template("faq.html", **_info_values())


@app.route("/privacy")
def privacy():
    """첫 화면 아래 링크: 개인정보 처리방침"""
    return render_template("privacy.html", **_info_values())


SAMPLE_DIR = os.path.join(app.static_folder, "sample")


def _sample_sets() -> list[list[str]]:
    """기본 사진 묶음 목록. static/sample/ 아래 폴더 하나가 한 묶음 (예: sample/city, sample/warm)"""
    if not os.path.isdir(SAMPLE_DIR):
        return []
    sets = []
    for d in sorted(os.listdir(SAMPLE_DIR)):
        folder = os.path.join(SAMPLE_DIR, d)
        if os.path.isdir(folder):
            files = sorted(f for f in os.listdir(folder) if image_utils.is_allowed(f))
            if files:
                sets.append([f"sample/{d}/{f}" for f in files])
    return sets


def _film_photos(n: int) -> list[dict]:
    """기본 사진 n장(static/sample): 평생 보관한 사진이 아직 없을 때 첫 화면 묶음 자리에 보여준다.
    기본 사진 묶음이 여러 개면 첫 화면을 열 때마다 번갈아 보여준다 (session에 순번 저장)"""
    sets = _sample_sets()
    if not sets:
        return []
    turn = session.get("film_set", -1) + 1
    session["film_set"] = turn
    return [{"url": url_for("static", filename=path), "name": "기본 사진"}
            for path in sets[turn % len(sets)][:n]]


# ---------- 한 장씩 업로드 (진행률 표시용) ----------
@app.route("/batch", methods=["POST"])
def create_batch():
    batch_id, _ = _new_batch()
    return jsonify(batch_id=batch_id)


@app.route("/batch/<batch_id>/photo", methods=["POST"])
def upload_one(batch_id):
    batch_path = _batch_path(batch_id)
    f = request.files.get("photo")
    if not f or not f.filename:
        return jsonify(error="사진이 없어요."), 400
    if not image_utils.is_allowed(f.filename):
        return jsonify(error="지원하지 않는 형식", skipped=f.filename), 415
    room = _upload_room()
    if room and room["left"] <= 0:
        return jsonify(error="오늘 올릴 수 있는 장수를 다 썼어요", limited=True), 429
    if _use_sqs():
        result = _queue_one(f, batch_path, batch_id)
    else:
        result = _process_one(f, batch_path)
    return jsonify(photo_id=result["photo_id"], queued=bool(result.get("queued")),
                   error=result.get("error"))


@app.route("/batch/<batch_id>/finish", methods=["POST"])
def finish_batch(batch_id):
    """업로드가 끝나면 브라우저가 보낸 순서(photo_ids)를 저장. 결과가 다 모이면 result.json으로 묶는다.
    SQS 방식이면 아직 분류 중일 수 있어서, /classify가 처리 중 화면을 보여준다."""
    batch_path = _batch_path(batch_id)
    body = request.get_json(silent=True) or {}
    ids = [pid for pid in body.get("photo_ids", []) if pipeline.is_id(pid)]
    pipeline.write_json(os.path.join(batch_path, "order.json"), ids)

    meta = _read_meta(batch_path)
    try:   # 업로드에 걸린 시간 (브라우저가 잰 값)
        meta.update(upload_ms=int(body.get("elapsed_ms") or 0),
                    concurrency=int(body.get("concurrency") or 1))
    except (TypeError, ValueError):
        pass
    meta["finished_upload_at"] = time.time()
    pipeline.write_json(os.path.join(batch_path, "meta.json"), meta)

    _collect_if_ready(batch_path)
    skipped = body.get("skipped") or []
    if skipped:
        flash(f"지원하지 않는 형식이라 제외했어요: {', '.join(skipped)}")
    limited = int(body.get("limited") or 0) if str(body.get("limited") or 0).isdigit() else 0
    if limited:
        flash(f"하루에 {db.daily_upload_limit()}장까지 올릴 수 있어서 {limited}장은 빼고 분류했어요. "
              "내일 다시 올려 주세요.")
    return jsonify(redirect=url_for("classify_view", batch_id=batch_id))


def _read_meta(batch_path: str) -> dict:
    try:
        with open(os.path.join(batch_path, "meta.json"), encoding="utf-8") as fp:
            return json.load(fp)
    except (FileNotFoundError, ValueError):
        return {}


def _batch_status(batch_path: str) -> dict:
    """{"total", "done", "ids", "results"}: 순서 파일 기준으로 결과 파일이 몇 개 생겼는지"""
    try:
        with open(os.path.join(batch_path, "order.json"), encoding="utf-8") as fp:
            ids = json.load(fp)
    except (FileNotFoundError, ValueError):
        return {"total": 0, "done": 0, "ids": [], "results": {}}
    results = {}
    for pid in ids:
        p = pipeline.result_path(batch_path, pid)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as fp:
                results[pid] = json.load(fp)
    return {"total": len(ids), "done": len(results), "ids": ids, "results": results}


def _collect_if_ready(batch_path: str) -> bool:
    """모든 사진의 결과가 있으면 순서대로 묶어 result.json 저장"""
    if os.path.exists(os.path.join(batch_path, "result.json")):
        return True
    st = _batch_status(batch_path)
    if not st["total"] or st["done"] < st["total"]:
        return False
    _save_results(batch_path, [st["results"][pid] for pid in st["ids"]])
    meta = _read_meta(batch_path)   # 업로드 시작부터 마지막 사진 분류까지 걸린 시간
    if meta.get("created_at"):
        last = max((r.get("done_at") or 0) for r in st["results"].values())
        meta["elapsed_ms"] = int((max(last, meta.get("finished_upload_at", 0)) - meta["created_at"]) * 1000)
        pipeline.write_json(os.path.join(batch_path, "meta.json"), meta)
    return True


@app.route("/batch/<batch_id>/run-now", methods=["POST"])
def run_now(batch_id):
    """안전장치: 워커가 꺼져 있어 오래 멈춰 있으면, 남은 사진을 웹 서버에서 바로 분류.
    (워커가 나중에 같은 메시지를 받아도 결과 파일이 있으면 건너뛴다)"""
    batch_path = _batch_path(batch_id)
    st = _batch_status(batch_path)
    jobs = []
    for pid in st["ids"]:
        if pid in st["results"]:
            continue
        try:
            with open(pipeline.job_path(batch_path, pid), encoding="utf-8") as fp:
                job = json.load(fp)
        except (FileNotFoundError, ValueError):
            continue
        jobs.append((pid, job["original_name"], os.path.join(batch_path, os.path.basename(job["file"]))))
    # 여러 장이면 동시에 4장씩 (gunicorn 120초 제한에 걸리지 않게)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda j: pipeline.classify_saved(batch_path, *j), jobs))
    _collect_if_ready(batch_path)
    return jsonify(redirect=url_for("classify_view", batch_id=batch_id))


@app.route("/batch/<batch_id>/status")
def batch_status(batch_id):
    """처리 중 화면이 2초마다 확인 (SQS)"""
    batch_path = _batch_path(batch_id)
    ready = _collect_if_ready(batch_path)
    st = _batch_status(batch_path)
    done = [{"thumb": r.get("thumb"), "name": r.get("original_name"),
             "screenshot": bool(r.get("is_screenshot")), "error": r.get("error")}
            for pid in st["ids"] if (r := st["results"].get(pid))]
    return jsonify(total=st["total"], done=st["done"], ready=ready, photos=done)


# ---------- 예비 경로: 한 번에 전부 (자바스크립트가 꺼져 있을 때) ----------
@app.route("/upload", methods=["POST"])
def upload():
    files = [f for f in request.files.getlist("photos") if f and f.filename]
    if not files:
        flash("사진을 선택해 주세요.")
        return redirect(url_for("index"))

    room = _upload_room()
    if room and room["left"] <= 0:
        flash(f"오늘은 더 올릴 수 없어요. 하루에 {room['limit']}장까지 올릴 수 있어요.")
        return redirect(url_for("index"))

    batch_id, batch_path = _new_batch()
    results, skipped, limited = [], [], 0
    for f in files:
        if not image_utils.is_allowed(f.filename):
            skipped.append(f.filename)
            continue
        if room and len(results) >= room["left"]:
            limited += 1
            continue
        results.append(_process_one(f, batch_path))
    _save_results(batch_path, results)

    if skipped:
        flash(f"지원하지 않는 형식이라 제외했어요: {', '.join(skipped)}")
    if limited:
        flash(f"하루에 {room['limit']}장까지 올릴 수 있어서 {limited}장은 빼고 분류했어요.")
    return redirect(url_for("classify_view", batch_id=batch_id))


@app.route("/classify/<batch_id>")
def classify_view(batch_id):
    path = _batch_path(batch_id)
    result_file = os.path.join(path, "result.json")
    if not _collect_if_ready(path):
        if not os.path.exists(os.path.join(path, "order.json")):
            abort(404)
        st = _batch_status(path)
        return render_template("processing.html", batch_id=batch_id, total=st["total"],
                               done=st["done"], waited=time.time() - _read_meta(path).get(
                                   "finished_upload_at", time.time()))
    with open(result_file, encoding="utf-8") as fp:
        results = json.load(fp)
    screenshots = [r for r in results if r.get("is_screenshot")]
    reviews = [r for r in results if r.get("review")]
    groups = classify.group_photos(results)
    photo_count = sum(len(g["photos"]) for g in groups)
    # 그룹 바꾸기 목록: 9개 그룹 + 스크린샷
    group_options = [(k, classify.GROUP_INFO[k]) for k in classify.GROUP_ORDER]
    group_options.append(("screenshot", {"name": "스크린샷", "emoji": "📱"}))
    # Rekognition 호출 수 (캐시 효과 확인용)
    api = {"calls": sum(r.get("api_calls", 0) for r in results),
           "hits": sum(r.get("cache_hits", 0) for r in results),
           "seconds": round(sum(r.get("seconds", 0) for r in results), 1)}
    api.update(_read_meta(path))
    aws_key_error = any(r.get("error_kind") == "aws_key" for r in results)
    return render_template("classify.html", batch_id=batch_id, groups=groups, api=api,
                           aws_key_error=aws_key_error,
                           photo_count=photo_count, screenshots=screenshots,
                           reviews=reviews, group_info=classify.GROUP_INFO,
                           group_options=group_options, all_results=results,
                           storage_mode=storage.mode(), storage_problem=storage.problem(),
                           plan=_plan())


VALID_DEST = {"keep", "hold", "skip"}


@app.route("/batch/<batch_id>/save", methods=["POST"])
def save_batch(batch_id):
    """화면에서 고른 결과를 받아 keep/hold 사진만 저장한다.
    받는 값: {"decisions": [{"photo_id", "group", "dest", "changed"}, ...]}"""
    batch_path = _batch_path(batch_id)
    with open(os.path.join(batch_path, "result.json"), encoding="utf-8") as fp:
        results = {r["photo_id"]: r for r in json.load(fp)}

    valid_groups = set(classify.GROUP_ORDER) | {"screenshot"}
    decisions = (request.get_json(silent=True) or {}).get("decisions", [])
    summary = {"keep": 0, "hold": 0, "skip": 0, "duplicate": 0, "failed": 0,
               "saved_size": 0, "changed": 0, "classified": 0, "mode": storage.mode()}

    for d in decisions:
        r = results.get(d.get("photo_id"))
        dest, group = d.get("dest"), d.get("group")
        if not r or dest not in VALID_DEST or group not in valid_groups:
            continue
        r["final_group"], r["dest"], r["user_changed"] = group, dest, bool(d.get("changed"))

        # AI가 분류한 사진 중 사용자가 그룹을 바꾼 수 → 실제 사용 정확도
        # (확인 필요 사진은 AI가 정하지 않았으므로 빼고 센다)
        if not r.get("error") and not d.get("review"):
            summary["classified"] += 1
            summary["changed"] += r["user_changed"]

        if dest == "skip":
            summary["skip"] += 1
            continue
        try:
            out = storage.save_photo(r, dest, auth.current_user_id())
        except Exception:
            app.logger.exception("저장 실패: %s", r["original_name"])
            summary["failed"] += 1
            r["save_status"] = "failed"
            continue
        r["save_status"] = out["status"]
        if out["status"] == "duplicate":
            summary["duplicate"] += 1
        else:
            summary[dest] += 1
            summary["saved_size"] += r["size"]

    with open(os.path.join(batch_path, "saved.json"), "w", encoding="utf-8") as fp:
        json.dump({"summary": summary, "results": list(results.values())}, fp,
                  ensure_ascii=False, indent=2)
    return jsonify(redirect=url_for("saved_view", batch_id=batch_id))


@app.route("/saved/<batch_id>")
def saved_view(batch_id):
    path = os.path.join(_batch_path(batch_id), "saved.json")
    if not os.path.exists(path):
        return redirect(url_for("classify_view", batch_id=batch_id))
    with open(path, encoding="utf-8") as fp:
        data = json.load(fp)
    return render_template("saved.html", s=data["summary"])


@app.route("/tmp/<batch_id>/<filename>")
def tmp_image(batch_id, filename):
    """분류 결과 화면에 썸네일을 보여주기 위한 경로 (S3 저장 전 임시 사진)"""
    return send_from_directory(os.path.abspath(_batch_path(batch_id)), filename)


# ---------- 보관함 (평생 보관함, 보류함, 크게 보기, 확보 용량) ----------

@app.context_processor
def _nav():
    return {"vault_on": vault.available()}


def _need_vault():
    if not vault.available():
        flash("보관함은 S3 버킷이 설정돼야 볼 수 있어요. .env의 S3_BUCKET_NAME을 확인해 주세요.")
        return redirect(url_for("index"))
    return None


@app.route("/keep")
@app.route("/hold")
def vault_list():
    if (r := _need_vault()):
        return r
    folder = request.path.strip("/")
    only_old = folder == "hold" and request.args.get("old") == "1"
    photos = vault.list_photos(folder)
    if only_old:
        photos = [p for p in photos if p["remain"]["old"]]
    groups = vault.group_photos(photos)
    # 보기 방식: folders = 묶음을 폴더처럼 (기본) / group = 묶음 하나의 사진 / all = 묶음을 나누지 않고 전부
    group = request.args.get("group", "")
    if only_old or group == "all":
        view = "all"
    elif group in vault.GROUP_NAME:
        view = "group"
        groups = [g for g in groups if g["key"] == group]
        if not groups:                      # 그 묶음이 비었으면(전부 옮기거나 지운 뒤) 폴더 목록으로
            return redirect("/" + folder)
        photos = groups[0]["photos"]
    else:
        view = "folders"
    return render_template("vault.html", folder=folder, folder_name=vault.FOLDER_NAME[folder],
                           photos=photos, groups=groups, view=view,
                           only_old=only_old, period=db.hold_period_label())


@app.route("/search")
def search_view():
    """AI로 사진 찾기: 업로드 때 Rekognition이 붙인 라벨(바다, 강아지 …)로 내 사진을 찾는다 (B)"""
    if (r := _need_vault()):
        return r
    q = request.args.get("q", "").strip()[:30]
    photos = vault.search(q) if q else []
    return render_template("search.html", q=q, photos=photos, suggestions=vault.search_suggestions(8))


@app.route("/photo/<int:photo_id>")
def photo_view(photo_id):
    """사진 크게 보기. 여기서만 열람 시각이 기록된다 (보류함 알림 기간이 다시 시작됨)"""
    if (r := _need_vault()):
        return r
    p = vault.open_photo(photo_id)
    if p is None:
        abort(404)
    return render_template("photo.html", p=p, folder_name=vault.FOLDER_NAME[p["folder"]],
                           period=db.hold_period_label(), group_options=vault.group_options())


@app.route("/photo/<int:photo_id>/<action>", methods=["POST"])
def photo_action(photo_id, action):
    """보류함 버튼: delete(삭제), extend(기간 연장), keep(평생 보관함으로) + group(그룹 바꾸기)"""
    if (r := _need_vault()):
        return r
    if action == "group":
        key = request.form.get("group", "")
        if key not in vault.GROUP_NAME:
            abort(400)
        p = vault.change_group(photo_id, key)
        if p is None:          # 없는 사진이거나 남의 사진
            abort(404)
        flash(f"{p['filename']}을(를) '{p['new_group']}' 그룹으로 옮겼어요.")
        return redirect(f"/photo/{photo_id}")
    do = {"delete": vault.delete, "extend": vault.extend, "keep": vault.move_to_keep}.get(action)
    if do is None:
        abort(404)
    p = do(photo_id)
    if p is None:
        abort(404)
    name = p["filename"]
    if action == "delete":
        flash(f"{name}을(를) 휴지통으로 옮겼어요. {db.trash_period_label()} 뒤에 완전히 지워져요.")
        back = request.form.get("back", "")
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/" + p["folder"])
    if action == "extend":
        flash(f"{name}의 보관 기간을 {db.hold_period_label()} 늘렸어요.")
    else:
        flash(f"{name}을(를) 평생 보관함으로 옮겼어요.")
    back = request.form.get("back", "")
    return redirect(back if back.startswith("/") and not back.startswith("//") else f"/photo/{photo_id}")


@app.route("/stats")
def stats_view():
    if (r := _need_vault()):
        return r
    return render_template("stats.html", s=vault.stats())


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
