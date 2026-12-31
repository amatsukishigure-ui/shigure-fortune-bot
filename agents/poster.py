"""
ポスターエージェント

キューから投稿を取り出してThreads APIで投稿する。
アフィリエイトリンクはコメント欄に自動配置する。

Threads API: https://developers.facebook.com/docs/threads
"""

import json
import time
import random
import requests
from datetime import datetime, timedelta, timezone
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from config import (
    coconala_url, LINE_URL, new_year_campaign,
    THREADS_ACCESS_TOKEN, THREADS_USER_ID,
    DAILY_POST_LIMIT, MIN_POST_INTERVAL_HOURS,
    MAX_CONSECUTIVE_ERRORS,
    IMAGE_MAP_FILE, IMAGE_ASSETS_DIR, GITHUB_RAW_BASE,
    POST_PATTERNS_FILE,
)
from core.state import (
    dequeue_post, dequeue_by_pattern, load_history, add_to_history,
    is_killed, log_error, clear_errors, activate_kill_switch,
    load_json, clean_expired_queue,
)


THREADS_API_BASE = "https://graph.threads.net/v1.0"


def _select_image(post: dict) -> str | None:
    """
    投稿のテーマ・パターン・テキストに合わせた画像URLを返す。
    ファイルが存在しない場合や確率外の場合は None を返す（テキストのみ投稿）。
    """
    image_map = load_json(IMAGE_MAP_FILE, default={})
    if not image_map:
        return None

    # 確率判定
    prob = image_map.get("image_post_probability", 0.4)
    if random.random() > prob:
        return None

    pattern_id = post.get("pattern_id", "")
    theme = post.get("theme", "")
    # スレッド投稿は全投稿テキストを結合してキーワードマッチング（hookのみだと情報不足）
    _thread_posts = post.get("thread_posts") or []
    text = "\n".join(_thread_posts) if len(_thread_posts) > 1 else post.get("text", "")
    # 絵文字プレフィックスを除去（例: "♌獅子座" → "獅子座"）
    _raw_boost = post.get("zodiac_boost", "")
    zodiac_boost = _raw_boost.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip() if _raw_boost else ""

    def resolve(filename: str | None) -> str | None:
        """ファイルが assets/images/ に実在すればGitHub Raw URLを返す"""
        if not filename:
            return None
        local = IMAGE_ASSETS_DIR / filename
        if local.exists():
            return f"{GITHUB_RAW_BASE}/{filename}"
        return None

    # 優先1: zodiac_boost — ただしテキストに星座名が実際に登場する場合のみ使用
    #   zodiac_boost はライターの「文体調整ヒント」を兼ねるため、
    #   テキストに星座名が出ていない投稿（list/trivia等のさりげないターゲット）に
    #   星座画像を貼るのは内容と合わないため除外する。
    if zodiac_boost and (zodiac_boost in text or zodiac_boost in theme):
        url = resolve(image_map.get("zodiac", {}).get(zodiac_boost))
        if url:
            return url

    # 優先2: パターンIDのデフォルト画像
    #   投稿タイプ（方位・風水・メニューなど）が最も確実な指標。
    #   例: fuusui_tip（風水投稿）が「蟹座の方は…」と書いても
    #       パターンに紐づく方位画像を優先する。
    fname = image_map.get("pattern_defaults", {}).get(pattern_id)
    url = resolve(fname)
    if url:
        return url

    # 優先3: 星座キーワード
    #   パターンデフォルトがない投稿でのみ発動（汎用・共感系など）
    for kw, fname in image_map.get("zodiac", {}).items():
        if kw in text or kw in theme:
            url = resolve(fname)
            if url:
                return url

    # 優先4: 方位キーワード（複合語のみ — 「東京」「関西」には反応しない）
    for kw, fname in image_map.get("direction", {}).items():
        if kw.startswith("_"):   # _comment などのメタキーを無視
            continue
        if kw in text or kw in theme:
            url = resolve(fname)
            if url:
                return url

    # 優先5: 季節キーワード
    for kw, fname in image_map.get("season", {}).items():
        if kw in text or kw in theme:
            url = resolve(fname)
            if url:
                return url

    # 優先6: グローバルデフォルト（存在するものからランダム）
    available = [f for f in image_map.get("defaults", []) if resolve(f)]
    if available:
        return resolve(random.choice(available))

    return None


def _count_today_posts(history: list) -> int:
    jst = timezone(timedelta(hours=9))
    today = datetime.now(jst).date()
    n = 0
    for h in history:
        try:
            t = datetime.fromisoformat(h["posted_at"])
        except (KeyError, ValueError):
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        n += t.astimezone(jst).date() == today
    return n


def _get_last_post_time(history: list) -> datetime | None:
    posted = [h for h in history if h.get("posted_at")]
    if not posted:
        return None
    last = max(posted, key=lambda x: x["posted_at"])
    return datetime.fromisoformat(last["posted_at"])


def _can_post(history: list) -> tuple[bool, str]:
    """投稿可能かチェック"""
    if 1 <= datetime.now(timezone(timedelta(hours=9))).hour <= 5:
        return False, "深夜(JST 1〜5時)は投稿しません"
    today_count = _count_today_posts(history)
    if today_count >= DAILY_POST_LIMIT:
        return False, f"本日の上限({DAILY_POST_LIMIT}件)に達しています"

    last_time = _get_last_post_time(history)
    if last_time:
        elapsed = datetime.now(timezone.utc).replace(tzinfo=None) - last_time.replace(tzinfo=None)
        min_interval = timedelta(hours=MIN_POST_INTERVAL_HOURS)
        if elapsed < min_interval:
            wait = (min_interval - elapsed).seconds // 60
            return False, f"最小投稿間隔未満です（あと{wait}分）"

    return True, ""


def _post_to_threads(text: str, image_url: str = None) -> dict:
    """
    Threads APIに投稿する（テキスト or 画像付きテキスト）。

    APIキーが未設定の場合はモックとして動作する。

    Returns:
        {"success": bool, "post_id": str, "has_image": bool, "error": str}
    """
    if not THREADS_ACCESS_TOKEN or not THREADS_USER_ID:
        mock_id = f"mock_{int(time.time())}"
        img_mark = " 🖼" if image_url else ""
        print(f"  [MOCK投稿{img_mark}] {text[:50]}...")
        return {"success": True, "post_id": mock_id, "has_image": bool(image_url), "mock": True}

    # Step 1: メディアコンテナ作成
    container_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads"
    data = {"text": text, "access_token": THREADS_ACCESS_TOKEN}

    if image_url:
        data["media_type"] = "IMAGE"
        data["image_url"] = image_url
    else:
        data["media_type"] = "TEXT"

    resp = requests.post(container_url, data=data)

    # 画像URLが使えない場合はテキストのみにフォールバック
    if not resp.ok and image_url:
        print(f"  ⚠️ 画像投稿失敗（{resp.status_code}）→ テキストのみで再試行")
        data = {"media_type": "TEXT", "text": text, "access_token": THREADS_ACCESS_TOKEN}
        resp = requests.post(container_url, data=data)
        image_url = None  # フォールバック成功後は画像なし扱い

    resp.raise_for_status()
    container_id = resp.json().get("id")

    # Step 2: 公開
    publish_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads_publish"
    resp = requests.post(publish_url, data={
        "creation_id": container_id,
        "access_token": THREADS_ACCESS_TOKEN,
    })
    resp.raise_for_status()
    post_id = resp.json().get("id")

    return {"success": True, "post_id": post_id, "has_image": bool(image_url), "mock": False}


def _post_thread(texts: list, lead_image_url: str = None) -> dict:
    """
    複数テキストをツリー形式（返信チェーン）で投稿する。
    lead_image_url が指定された場合、1枚目の投稿に画像を添付する。

    Returns:
        {"success": bool, "post_ids": [str, ...], "has_image": bool, "error": str}
    """
    if not texts:
        return {"success": False, "post_ids": [], "has_image": False, "error": "empty texts"}

    post_ids = []
    reply_to = None
    has_image = False

    for i, text in enumerate(texts):
        if not THREADS_ACCESS_TOKEN or not THREADS_USER_ID:
            mock_id = f"mock_thread_{int(time.time())}_{i}"
            img_mark = " 🖼" if (i == 0 and lead_image_url) else ""
            print(f"  [MOCKツリー {i+1}/{len(texts)}{img_mark}] {text[:40]}...")
            post_ids.append(mock_id)
            reply_to = mock_id
            if i == 0 and lead_image_url:
                has_image = True
            continue

        # コンテナ作成
        container_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads"
        data = {"text": text, "access_token": THREADS_ACCESS_TOKEN}
        if reply_to:
            data["reply_to_id"] = reply_to

        # 1枚目のみ画像付き
        if i == 0 and lead_image_url:
            data["media_type"] = "IMAGE"
            data["image_url"] = lead_image_url
        else:
            data["media_type"] = "TEXT"

        resp = requests.post(container_url, data=data)

        # 1枚目の画像投稿失敗 → テキストにフォールバック
        if not resp.ok and i == 0 and lead_image_url:
            print(f"  ⚠️ ツリー1枚目の画像投稿失敗 → テキストで再試行")
            data["media_type"] = "TEXT"
            del data["image_url"]
            resp = requests.post(container_url, data=data)
            lead_image_url = None

        # コンテナ作成失敗時はリトライ（最大3回）
        if not resp.ok:
            for retry in range(2):
                time.sleep(5)
                resp = requests.post(container_url, data=data)
                if resp.ok:
                    break
            else:
                print(f"  ❌ ツリー {i+1}投稿目のコンテナ作成失敗（{resp.status_code}）")
                return {"success": len(post_ids) > 0, "post_ids": post_ids,
                        "has_image": has_image, "error": f"container failed at post {i+1}",
                        "partial": True}

        resp.raise_for_status()
        container_id = resp.json().get("id")

        # 公開（リトライあり）
        publish_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads_publish"
        pub_data = {"creation_id": container_id, "access_token": THREADS_ACCESS_TOKEN}
        resp = requests.post(publish_url, data=pub_data)
        if not resp.ok:
            for retry in range(2):
                time.sleep(5)
                resp = requests.post(publish_url, data=pub_data)
                if resp.ok:
                    break
            else:
                print(f"  ❌ ツリー {i+1}投稿目の公開失敗（{resp.status_code}）")
                return {"success": len(post_ids) > 0, "post_ids": post_ids,
                        "has_image": has_image, "error": f"publish failed at post {i+1}",
                        "partial": True}

        resp.raise_for_status()
        post_id = resp.json().get("id")
        post_ids.append(post_id)
        reply_to = post_id
        if i == 0 and lead_image_url:
            has_image = True

        if i < len(texts) - 1:
            time.sleep(5)  # ツリー投稿間隔: 2s→5s（API安定性のため）

    return {"success": True, "post_ids": post_ids, "has_image": has_image, "mock": not THREADS_ACCESS_TOKEN}


def _post_comment(post_id: str, text: str) -> dict:
    """投稿のコメント欄に返信する（アフィリエイトリンク配置に使用）"""
    if not THREADS_ACCESS_TOKEN:
        print(f"  [MOCKコメント] {text[:50]}...")
        return {"success": True, "comment_id": f"mock_comment_{int(time.time())}"}

    # コメントもThreads APIで投稿（返信として）
    def _post_with_retry(path: str, data: dict) -> str:
        # 投稿・コンテナの準備が整う前は失敗するため待って再試行
        for _ in range(3):
            time.sleep(5)
            resp = requests.post(f"{THREADS_API_BASE}/{THREADS_USER_ID}/{path}", data=data)
            if resp.ok:
                return resp.json().get("id")
            print(f"  ⚠️ コメント{path}失敗 HTTP{resp.status_code}: {resp.text[:200]}")
        resp.raise_for_status()

    container_id = _post_with_retry("threads", {
        "media_type": "TEXT",
        "text": text,
        "reply_to_id": post_id,
        "access_token": THREADS_ACCESS_TOKEN,
    })
    comment_id = _post_with_retry("threads_publish", {
        "creation_id": container_id,
        "access_token": THREADS_ACCESS_TOKEN,
    })
    return {"success": True, "comment_id": comment_id}


_ZODIAC_MARKS = {"♈": "牡羊座", "♉": "牡牛座", "♊": "双子座", "♋": "蟹座", "♌": "獅子座", "♍": "乙女座",
                 "♎": "天秤座", "♏": "蠍座", "♐": "射手座", "♑": "山羊座", "♒": "水瓶座", "♓": "魚座"}


def _detect_zodiac(text: str) -> str:
    """投稿の冒頭にある星座名（なければ空文字）"""
    head = text[:60]
    for mark, name in _ZODIAC_MARKS.items():
        if mark in head:
            return name
    return ""


def _build_self_reply(text: str, pattern_id: str) -> str:
    """投稿に合わせた告知リプライ。返信募集型はコメントを邪魔しないようリンクなし"""
    if pattern_id == "reply_magnet":
        return "コメントに質問があれば返信するよ 🔮"
    url = coconala_url("threads_cta")
    sign = _detect_zodiac(text)
    year = new_year_campaign(datetime.now(timezone(timedelta(hours=9))))
    topic = f"{year}年の流れと吉方位" if year else "今の吉方位と気の流れ"
    sign_variant = (
        f"{sign}さんの{topic}、1,000円のモニターで読みます 🔮\n▷ {url}"
        if sign else
        f"{topic}を、1,000円のモニターで読みます 🔮\n▷ {url}"
    )
    variants = [
        (4, sign_variant),
        (1, f"鑑定に興味が出てきた方へ 🐉\n▷ 1,000円モニターで試せます {url}"),
        (2, f"気になった方へ 🔮\n\nまず話したい → LINE {LINE_URL}\nすぐ試したい → Coconala {url}"),
        (1, f"質問・相談はいつでも 🌿\n気軽にLINEへ → {LINE_URL}"),
        (2, "コメントに質問があれば返信するよ 🔮"),
    ]
    return random.choices([v for _, v in variants], weights=[w for w, _ in variants])[0]


def _add_self_reply_cta(post_id: str, category: str, text: str = "", pattern_id: str = "") -> bool:
    """
    投稿後の自己リプライを投稿する。

    - reach / engage パターン: ランダムCTAを自己リプライとして投稿
      → 「会話が始まった」シグナルでアルゴリズム評価向上
    - convert パターン: 本文にURLが含まれるためスキップ（二重CTA防止）
    """
    if category == "convert":
        return False

    cta = _build_self_reply(text, pattern_id)
    try:
        result = _post_comment(post_id, cta)
        return result.get("success", False)
    except Exception as e:
        print(f"  ⚠️ 自己リプライ失敗: {e}")
        return False


def run() -> dict:
    """
    ポスターエージェントのメイン処理（1投稿スロット分）。

    Returns:
        {"posted": bool, "post_id": str, "reason": str}
    """
    if is_killed():
        return {"posted": False, "reason": "Kill switch active"}

    clean_expired_queue()  # 期限切れキューを除去してから投稿判断

    history = load_history(limit=100)
    can_post, reason = _can_post(history)
    if not can_post:
        print(f"⏸ ポスター: {reason}")
        return {"posted": False, "reason": reason}

    # スロット別優先パターン選択
    _jst_now = datetime.now(timezone(timedelta(hours=9)))
    _jst_hour = _jst_now.hour
    _jst_weekday = _jst_now.weekday()  # 0=月曜
    _today_str = _jst_now.date().isoformat()
    post = None

    # 21:00 JST アンカー枠: zodiac_ranking を優先デキュー（本日未投稿の場合）
    _ANCHOR_PID = "zodiac_ranking"
    _ANCHOR_JST_HOUR = 21
    if _jst_hour == _ANCHOR_JST_HOUR:
        _posted_today = any(
            h.get("pattern_id") == _ANCHOR_PID and h.get("posted_at", "")[:10] == _today_str
            for h in history
        )
        if not _posted_today:
            post = dequeue_by_pattern(_ANCHOR_PID)
            if post:
                print(f"📌 アンカー投稿: {_ANCHOR_PID} を21時枠で優先デキュー")

    # 返信募集型は1日1本: 11時以降の最初の枠で優先（daily_limitで2本目は出ない）
    if post is None and _jst_hour >= 11:
        post = dequeue_by_pattern("reply_magnet")
        if post:
            print("📌 返信募集枠: reply_magnet を優先デキュー")

    # 16時以降: 表示の多い zodiac_deep / caligula で今日まだ出ていない型を優先
    # （実行が遅れるので「16時ちょうど」では判定しない）
    if post is None and _jst_hour >= 16:
        _today_pids = {
            h.get("pattern_id") for h in history
            if h.get("posted_at") and datetime.fromisoformat(h["posted_at"]).astimezone(_jst_now.tzinfo).date() == _jst_now.date()
        }
        for _pref_pid in ["zodiac_deep", "caligula"]:
            if _pref_pid in _today_pids:
                continue
            post = dequeue_by_pattern(_pref_pid)
            if post:
                print(f"📌 夕方の優先枠: {_pref_pid} を優先デキュー")
                break

    # 月曜日プレミアム枠: zodiac_deep > caligula > zodiac_ranking を優先選択（月曜 avg_eng=28.2 最高）
    # 16時と重複した場合は16時優先のため、post is None のときのみ発動
    if post is None and _jst_weekday == 0:
        _mon_already_premium = any(
            h.get("pattern_id") in ("zodiac_deep", "caligula", "zodiac_ranking")
            and h.get("posted_at", "")[:10] == _today_str
            for h in history
        )
        if not _mon_already_premium:
            for _mon_pid in ["zodiac_deep", "caligula", "zodiac_ranking"]:
                post = dequeue_by_pattern(_mon_pid)
                if post:
                    print(f"📌 月曜プレミアム枠: {_mon_pid} を優先デキュー")
                    break

    if post is None:
        post = dequeue_post()
    if not post:
        print("⏸ ポスター: キューが空です")
        return {"posted": False, "reason": "Queue empty"}

    # menu_guide 週次上限: 週2件まで（広告連続投稿防止）
    _MENU_GUIDE_WEEKLY_LIMIT = 2
    if post and post.get("pattern_id") == "menu_guide":
        _week_start = (_jst_now - timedelta(days=_jst_now.weekday())).date().isoformat()
        _menu_this_week = sum(
            1 for h in history
            if h.get("pattern_id") == "menu_guide"
            and h.get("posted_at", "")[:10] >= _week_start
        )
        if _menu_this_week >= _MENU_GUIDE_WEEKLY_LIMIT:
            print(f"⏭ menu_guide 週次上限({_menu_this_week}/{_MENU_GUIDE_WEEKLY_LIMIT}件)→キュー末尾へ戻す")
            from core.state import load_queue, save_queue as _sq
            _q = load_queue()
            _q.append(post)
            _sq(_q)
            post = dequeue_post()
    if not post:
        print("⏸ ポスター: menu_guide除外後にキューが空です")
        return {"posted": False, "reason": "Queue empty after menu_guide skip"}

    # 同パターン連続投稿スキップ（最大3連続まで、超えたらキュー末尾へ戻す）
    # zodiac_deep は同パターン内でも星座が同じ場合は連続2回まで
    _MAX_CONSECUTIVE = 3
    _recent_sorted = sorted(
        [h for h in history if h.get("posted_at")],
        key=lambda x: x["posted_at"], reverse=True
    )
    _consecutive_same = 0
    for _ph in _recent_sorted[:_MAX_CONSECUTIVE]:
        if _ph.get("pattern_id") == post.get("pattern_id"):
            _consecutive_same += 1
        else:
            break
    if _consecutive_same >= _MAX_CONSECUTIVE:
        print(f"⏭ 同パターン{_consecutive_same}連続({post.get('pattern_id')})→キュー末尾へ戻す")
        from core.state import load_queue, save_queue as _sq2
        _q2 = load_queue(); _q2.append(post); _sq2(_q2)
        post = dequeue_post()
    if not post:
        print("⏸ ポスター: 連続スキップ後にキューが空です")
        return {"posted": False, "reason": "Queue empty after consecutive skip"}

    # 直近14日以内に同一テキストを投稿済みならスキップ（git push 失敗による queue 未保存の重複投稿を防ぐ）
    # 重複が連続してもブロックされないよう最大5件まで次の投稿を試す
    _cutoff = (datetime.now(timezone.utc) - timedelta(days=14)).isoformat()
    _recent_texts = {h.get("text", "") for h in history if h.get("posted_at", "") >= _cutoff}
    _dup_skip = 0
    while post and post.get("text", "") in _recent_texts and _dup_skip < 5:
        print(f"⚠️ ポスター: 重複スキップ({_dup_skip+1}件目)→次へ {post.get('text','')[:40]}...")
        _dup_skip += 1
        post = dequeue_post()
    if not post:
        print("⏸ ポスター: 重複スキップ後にキューが空になりました")
        return {"posted": False, "reason": "duplicate_recent"}
    if post.get("text", "") in _recent_texts:
        print(f"⚠️ ポスター: 重複5件連続のためスキップ終了 {post.get('text','')[:40]}...")
        return {"posted": False, "reason": "duplicate_recent"}

    text = post.get("text", "")
    thread_posts = post.get("thread_posts")  # ツリー投稿用リスト
    affiliate_link = post.get("affiliate_link", "")

    try:
        # 画像URLを選択（存在しなければNone → テキストのみ）
        image_url = _select_image(post)
        if thread_posts and isinstance(thread_posts, list) and len(thread_posts) > 1:
            # ツリー投稿（1枚目のみ画像付き）
            result = _post_thread(thread_posts, lead_image_url=image_url)
            if not result["success"]:
                raise Exception("ツリー投稿失敗")
            post_id = result["post_ids"][0]
            img_mark = " 🖼" if result.get("has_image") else ""
            if result.get("partial"):
                posted_n = len(result["post_ids"])
                print(f"  ⚠️ ツリー一部失敗: {result.get('error')} ({posted_n}/{len(thread_posts)}件成功)")
                post["partial_thread_failure"] = True
            print(f"✅ ポスター: ツリー投稿成功{img_mark} [{post_id}] {len(thread_posts)}件 {text[:30]}...")
        else:
            # 通常投稿
            result = _post_to_threads(text, image_url=image_url)
            if not result["success"]:
                raise Exception("投稿失敗")
            post_id = result["post_id"]
            img_mark = " 🖼" if result.get("has_image") else ""
            print(f"✅ ポスター: 投稿成功{img_mark} [{post_id}] {text[:40]}...")

        # アフィリエイトリンクをコメント欄に投稿
        if affiliate_link:
            time.sleep(2)
            comment_text = f"▶️ 詳細・無料登録はこちら\n{affiliate_link}\n\n#PR"
            _post_comment(post_id, comment_text)

        # 履歴に記録
        post["threads_post_id"] = post_id
        post["posted_at"] = datetime.now(timezone.utc).isoformat()
        post["is_mock"] = result.get("mock", False)
        post["has_image"] = result.get("has_image", False)
        if post["has_image"] and image_url:
            post["image_url"] = image_url
        # スレッド形式フラグ（アナリストがパフォーマンス比較に使用）
        _tp = post.get("thread_posts", [])
        if len(_tp) > 1:
            post["is_thread"] = True
            post["thread_count"] = len(_tp)
            # ツリー全投稿IDを保存（fetcher が全IDのメトリクスをSUMするため）
            all_ids = result.get("post_ids", [])
            if len(all_ids) > 1:
                post["thread_post_ids"] = all_ids
        add_to_history(post)
        clear_errors("poster")

        # ① 自己リプライCTA（アルゴリズム評価向上：会話開始シグナル）
        patterns = load_json(POST_PATTERNS_FILE, default=[])
        pat_info = next((p for p in patterns if p.get("id") == post.get("pattern_id")), {})
        category = pat_info.get("category", "reach")
        time.sleep(3)
        replied = _add_self_reply_cta(post_id, category, post.get("text", ""), post.get("pattern_id", ""))
        if replied:
            print(f"  💬 自己リプライCTA送信済み [{category}]")

        return {"posted": True, "post_id": post_id, "reason": ""}

    except Exception as e:
        consecutive = log_error("poster", str(e))
        print(f"❌ ポスター: エラー ({consecutive}回連続) - {e}")

        if consecutive >= MAX_CONSECUTIVE_ERRORS:
            activate_kill_switch(f"ポスターエラー{consecutive}回連続: {e}")

        return {"posted": False, "reason": str(e)}


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=2))
