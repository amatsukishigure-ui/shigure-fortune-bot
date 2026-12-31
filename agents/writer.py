"""
ライターエージェント（時雨 / 龍脈命術）

リサーチデータとアナリストのフィードバックを元に投稿を生成する。
品質スコア・類似度チェックを経て、Threads/X 両方のキューに追加する。
"""

import json
import re
import anthropic
from datetime import datetime, timezone, timedelta, date
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from core.claims import has_experience_claim
from config import (
    new_year_campaign, sign_direction, ZODIAC_NAMES,
    ANTHROPIC_API_KEY, MODEL_HEAVY,
    MAX_QUALITY_RETRIES, MAX_SAME_PATTERN_CONSECUTIVE, MAX_SAME_THEME_CONSECUTIVE,
    ACCOUNT_PROFILE_FILE, POST_PATTERNS_FILE, THEME_TREE_FILE, HOOK_EXAMPLES_FILE,
    PERSONAS_FILE, HARM_FILE, HOOK_PATTERNS_FILE, CONTENT_SCHEDULE, DATA_DIR,
    HARM_REVELATION_COUNT_FILE,
)
from core.state import (
    load_json, save_json, load_history, load_research, enqueue_post, enqueue_pending,
)
from core.similarity import SimilarityChecker
from core.quality import score_with_retry
from core.formatter import format_for_x, format_for_threads, get_x_hashtags_for_theme
from agents.x_poster import enqueue_x_post


def _load_knowledge() -> dict:
    personas_data = load_json(PERSONAS_FILE, default={})
    return {
        "profile": load_json(ACCOUNT_PROFILE_FILE, default={}),
        "patterns": load_json(POST_PATTERNS_FILE, default=[]),
        "theme_tree": load_json(THEME_TREE_FILE, default={}),
        "hook_examples": load_json(HOOK_EXAMPLES_FILE, default=[]),
        "personas": personas_data.get("personas", []),
        "harm": load_json(HARM_FILE, default={}),
        "hook_patterns": load_json(HOOK_PATTERNS_FILE, default={}),
    }


def _get_recent_patterns(history: list, n: int = MAX_SAME_PATTERN_CONSECUTIVE) -> list:
    return [h.get("pattern_id") for h in history[-n:] if h.get("pattern_id")]


def _get_recent_themes(history: list, n: int = MAX_SAME_THEME_CONSECUTIVE) -> list:
    return [h.get("theme") for h in history[-n:] if h.get("theme")]


def _get_todays_schedule() -> list:
    """今日の曜日に対応するコンテンツスケジュールを返す"""
    day = datetime.now(JST).strftime("%A")  # JST基準で曜日判定
    return CONTENT_SCHEDULE.get(day, CONTENT_SCHEDULE["Monday"])


ZODIAC_SIGNS = [
    "♈牡羊座", "♉牡牛座", "♊双子座", "♋蟹座",
    "♌獅子座", "♍乙女座", "♎天秤座", "♏蠍座",
    "♐射手座", "♑山羊座", "♒水瓶座", "♓魚座",
]

# 星座記号→名前のマップ（置換に使用）
_ZODIAC_MARK_TO_NAME = {z[0]: z[1:] for z in ZODIAC_SIGNS}
_ZODIAC_NAME_TO_MARK = {z[1:]: z[0] for z in ZODIAC_SIGNS}
_ZODIAC_MARKS_STR = "♈♉♊♋♌♍♎♏♐♑♒♓"
# モデルがひらがな表記を使った場合の正規化マップ（漢字表記に統一）
_ZODIAC_HIRA_TO_KANJI: dict[str, str] = {
    "おひつじ座": "牡羊座",
    "おうし座": "牡牛座",
    "ふたご座": "双子座",
    "かに座": "蟹座",
    "しし座": "獅子座",
    "おとめ座": "乙女座",
    "てんびん座": "天秤座",
    "さそり座": "蠍座",
    "いて座": "射手座",
    "やぎ座": "山羊座",
    "みずがめ座": "水瓶座",
    "うお座": "魚座",
}

# zodiac_boost が指定されても星座を自己管理するパターン（保証ロジック対象外）
_ZODIAC_SELF_MANAGED_PIDS = frozenset({
    "zodiac_target", "caligula", "zodiac_deep",
    "kotodama_rank", "lucky_combo", "zodiac_ranking",
    "daily_energy", "caution_rank", "theme_luck",
})


def _ensure_zodiac(text: str, zodiac_boost: str) -> str:
    """星座記号が本文にひとつもなければ冒頭行として追加する（zodiac_boost必須パターン用）"""
    if not zodiac_boost or not text:
        return text
    if any(c in text for c in _ZODIAC_MARKS_STR):
        return text
    return f"{zodiac_boost}の方へ。\n\n{text}"


def _fix_zodiac(text: str, target_zodiac: str) -> str:
    """
    生成テキスト内の星座記号・名前を target_zodiac に統一する。
    モデルが指定外の星座を使った場合の事後補正。
    target_zodiac 例: "♍乙女座"
    """
    if not target_zodiac or not text:
        return text
    target_mark = target_zodiac[0] if target_zodiac[0] in _ZODIAC_MARK_TO_NAME else ""
    target_name = _ZODIAC_MARK_TO_NAME.get(target_mark, target_zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓"))
    if not target_mark or not target_name:
        return text

    import re
    # ひらがな表記を漢字表記に正規化（例: 「うお座」→「魚座」）してから記号置換に入る
    for _hira, _kanji in _ZODIAC_HIRA_TO_KANJI.items():
        text = text.replace(_hira, _kanji)
    # 他の星座記号をターゲット記号に置換
    wrong_marks = [m for m in _ZODIAC_MARK_TO_NAME if m != target_mark]
    for wm in wrong_marks:
        wn = _ZODIAC_MARK_TO_NAME[wm]
        # 「♊双子座」→「♍乙女座」
        text = text.replace(f"{wm}{wn}", f"{target_mark}{target_name}")
        # 記号だけ残っている場合: 「♊」→「♍」
        text = re.sub(re.escape(wm) + r"(?!" + "|".join(re.escape(n) for n in _ZODIAC_MARK_TO_NAME.values()) + ")", target_mark, text)
        # 名前だけ残っている場合: 「双子座」→「乙女座」
        text = text.replace(wn, target_name)
    # フォールバック: ターゲット記号が本文にないが名前はある → 「天秤座」→「♎天秤座」に補完
    if target_mark and target_name and target_mark not in text and target_name in text:
        text = text.replace(target_name, f"{target_mark}{target_name}", 1)
    return text


# GitHub Actionsのスケジュール（JST） — config.POST_SLOTS と必ず一致させること
from config import POST_SLOTS as SCHEDULED_HOURS_JST  # noqa: E402
JST = timezone(timedelta(hours=9))
WEEKDAY_JP = ["月", "火", "水", "木", "金", "土", "日"]


def _get_jst_hour() -> int:
    return datetime.now(JST).hour


def _estimate_post_time(queue_length: int, batch_position: int) -> datetime:
    """
    現在のキュー長とバッチ内の位置から投稿予定時刻を推定する。
    スケジュールは SCHEDULED_HOURS_JST（JST）の順で1投稿/1スロット消費。

    queue_length には post_queue + pending_posts の合計を渡すこと。
    """
    now = datetime.now(JST)

    # 今後5日分のスケジュールスロットを生成（現在時刻より後のみ）
    # 3日だと夜遅い daily 実行時にスロット不足になるケースがあるため5日に拡張
    # ※ h=0（深夜0時）は「その日の00:00」ではなく「翌日の00:00」として扱う
    #   SCHEDULED_HOURS_JST = [..., 23, 0] の「0」は翌日深夜を意味するため
    upcoming_slots = []
    for delta_days in range(5):
        day = now.date() + timedelta(days=delta_days)
        for h in SCHEDULED_HOURS_JST:
            if h == 0:
                # 深夜0時スロット = 翌日 00:00（当日の0:00は00:00ではなく翌日扱い）
                slot_day = day + timedelta(days=1)
                slot = datetime(slot_day.year, slot_day.month, slot_day.day, 0, 0, tzinfo=JST)
            else:
                slot = datetime(day.year, day.month, day.day, h, 0, tzinfo=JST)
            if slot > now:
                upcoming_slots.append(slot)

    # h=0が先頭に処理される関係で時刻が前後するため昇順に並べ直す
    upcoming_slots.sort()

    # キュー＋承認待ちの既存投稿を先に消費し、その後のスロットにこの投稿が来る
    idx = queue_length + batch_position
    if idx < len(upcoming_slots):
        return upcoming_slots[idx]
    return upcoming_slots[-1] if upcoming_slots else now


def _format_datetime_jp(dt: datetime) -> str:
    """datetime を「M月D日（曜）HH:MM」形式に変換"""
    wd = WEEKDAY_JP[dt.weekday()]
    return f"{dt.month}月{dt.day}日（{wd}）{dt.strftime('%H:%M')}"


def _get_season_context(dt: datetime) -> str:
    """推定投稿日から季節・節気コンテキストを生成する（季節ズレ防止）"""
    m, d = dt.month, dt.day
    if m == 1:
        season = "冬（1月）"
        sekki = "小寒（1/5頃）→ 大寒（1/20頃）"
        notes = "年明け・寒の入り・受験シーズン"
        ng = "秋分・春分・夏至・立春はまだ先"
    elif m == 2:
        season = "冬〜早春（2月）"
        sekki = "立春（2/4頃）→ 雨水（2/19頃）"
        notes = "節分・立春・梅の季節"
        ng = "秋・夏の節気は使わないこと"
    elif m == 3:
        season = "春（3月）"
        sekki = "啓蟄（3/6頃）→ 春分（3/20頃）"
        notes = "春分・お彼岸・桜の季節"
        ng = "秋分・夏至・冬至は使わないこと"
    elif m == 4:
        season = "春（4月）"
        sekki = "清明（4/5頃）→ 穀雨（4/20頃）"
        notes = "桜・花見・新年度スタート"
        ng = "秋分・夏至・冬至は使わないこと"
    elif m == 5:
        season = "初夏（5月）"
        sekki = "立夏（5/5頃）→ 小満（5/21頃）" if d <= 21 else "小満（5/21）過ぎ → 芒種（6/6頃）へ"
        notes = "ゴールデンウィーク・初夏・梅雨前・新緑"
        ng = "秋分・春分・夏至・冬至は使わないこと（夏至は6月下旬）"
    elif m == 6:
        season = "初夏〜梅雨（6月）"
        sekki = "芒種（6/6頃）→ 夏至（6/21頃）"
        notes = "梅雨入り・夏至・紫陽花の季節"
        ng = "秋分・春分・冬至は使わないこと"
    elif m == 7:
        season = "夏・梅雨明け（7月）"
        sekki = "小暑（7/7頃）→ 大暑（7/23頃）"
        notes = "梅雨明け・七夕・盛夏"
        ng = "秋分・春分・冬至は使わないこと"
    elif m == 8:
        season = "真夏〜晩夏（8月）"
        sekki = "立秋（8/7頃）→ 処暑（8/23頃）"
        notes = "お盆・立秋・夏の終わり"
        ng = "春分・冬至は使わないこと（秋分は9月末）"
    elif m == 9:
        season = "初秋（9月）"
        sekki = "白露（9/8頃）→ 秋分（9/23頃）"
        notes = "敬老の日・秋分・お彼岸・夜長"
        ng = "春分・夏至・冬至は使わないこと"
    elif m == 10:
        season = "秋（10月）"
        sekki = "寒露（10/8頃）→ 霜降（10/23頃）"
        notes = "紅葉・秋の行楽・ハロウィン"
        ng = "春分・夏至は使わないこと"
    elif m == 11:
        season = "晩秋（11月）"
        sekki = "立冬（11/7頃）→ 小雪（11/22頃）"
        notes = "七五三・立冬・紅葉の見頃"
        ng = "春分・夏至・秋分は使わないこと"
    else:  # m == 12
        season = "冬（12月）"
        sekki = "大雪（12/7頃）→ 冬至（12/22頃）"
        notes = "冬至・クリスマス・年末・大掃除"
        ng = "春分・夏至・秋分は使わないこと"

    return (
        f"現在の季節: {season}\n"
        f"近い節気: {sekki}\n"
        f"季節メモ: {notes}\n"
        f"⚠️ NG節気（この時期に使ってはいけない節気・季節語）: {ng}"
    )


def _get_recent_zodiac_deep_signs(history: list, days: int = 14) -> list:
    """直近N日のzodiac_deep投稿で使われた星座のリストを返す"""
    import re
    cutoff = (datetime.now(JST) - timedelta(days=days)).isoformat()
    marks = "♈♉♊♋♌♍♎♏♐♑♒♓"
    used = []
    for h in history:
        if h.get("pattern_id") != "zodiac_deep":
            continue
        if h.get("posted_at", "") < cutoff:
            continue
        thread_posts = h.get("thread_posts", [])
        text = thread_posts[0] if thread_posts else h.get("text", "")
        m = re.search(f"([{marks}])", text)
        if m:
            for z in ZODIAC_SIGNS:
                if z[0] == m.group(1):
                    used.append(z)
                    break
    return used


def _get_recent_caligula_signs(history: list, days: int = 14) -> list:
    """直近N日のcaligula投稿で使われた星座の一覧を返す（ローテーション強制用）"""
    import re
    cutoff = (datetime.now(JST) - timedelta(days=days)).isoformat()
    marks = "♈♉♊♋♌♍♎♏♐♑♒♓"
    used = []
    for h in history:
        if h.get("pattern_id") != "caligula":
            continue
        if h.get("posted_at", "") < cutoff:
            continue
        text = h.get("text", "")
        m = re.search(f"([{marks}])", text)
        if m:
            for z in ZODIAC_SIGNS:
                if z[0] == m.group(1) and z not in used:
                    used.append(z)
                    break
    return used


def _get_recent_caligula_sign(history: list, days: int = 5) -> str | None:
    """直近N日のcaligula投稿で最後に使われた星座を返す（zodiac_deepコンボ用）"""
    import re
    cutoff = (datetime.now(JST) - timedelta(days=days)).isoformat()
    marks = "♈♉♊♋♌♍♎♏♐♑♒♓"
    for h in reversed(history):
        if h.get("pattern_id") != "caligula":
            continue
        if h.get("posted_at", "") < cutoff:
            break
        text = h.get("text", "")
        m = re.search(f"([{marks}])", text)
        if m:
            for z in ZODIAC_SIGNS:
                if z[0] == m.group(1):
                    return z
    return None


def _get_recent_zodiac_signs_any(history: list, hours: int = 24) -> list:
    """直近N時間に zodiac 系パターンで使われた星座を返す（同日の重複投稿防止用）"""
    import re
    cutoff = (datetime.now(JST) - timedelta(hours=hours)).isoformat()
    marks = "♈♉♊♋♌♍♎♏♐♑♒♓"
    zodiac_patterns = {"zodiac_deep", "caligula", "zodiac_target"}
    used = []
    for h in history:
        if h.get("pattern_id") not in zodiac_patterns:
            continue
        posted = h.get("posted_at") or h.get("queued_at", "")
        if posted < cutoff:
            continue
        thread_posts = h.get("thread_posts", [])
        text = thread_posts[0] if thread_posts else h.get("text", "")
        m = re.search(f"([{marks}])", text)
        if m:
            for z in ZODIAC_SIGNS:
                if z[0] == m.group(1):
                    used.append(z)
                    break
    return used


def _get_queue_zodiac_signs(queue: list, pattern_id: str) -> list:
    """キュー内の指定パターンで使用済みの星座を返す（重複生成防止）"""
    marks = "♈♉♊♋♌♍♎♏♐♑♒♓"
    import re
    used = []
    for item in queue:
        if item.get("pattern_id") != pattern_id:
            continue
        zb = item.get("zodiac_boost", "")
        if zb:
            for z in ZODIAC_SIGNS:
                if zb == z or zb.startswith(z[0]):
                    if z not in used:
                        used.append(z)
                    break
        else:
            # posts リスト（スレッド形式）と text キーの両方を検索
            posts = item.get("posts", [])
            text = posts[0] if posts else item.get("text", "")
            m = re.search(f"([{marks}])", text)
            if m:
                for z in ZODIAC_SIGNS:
                    if z[0] == m.group(1) and z not in used:
                        used.append(z)
                        break
    return used


def _pick_zodiac(exclude: list | None = None) -> str:
    import random
    available = [z for z in ZODIAC_SIGNS if z not in (exclude or [])]
    return random.choice(available if available else ZODIAC_SIGNS)


def _pick_persona(personas: list, recent_persona_ids: list = None) -> dict | None:
    """ペルソナリストからランダムに1件選ぶ（直近使用済みは避ける）"""
    import random
    if not personas:
        return None
    recent_ids = set(recent_persona_ids or [])
    fresh = [p for p in personas if p.get("id") not in recent_ids]
    pool = fresh if fresh else personas
    return random.choice(pool)


def _load_weight_adjustments() -> dict:
    """analyst が生成したパターン重み補正係数を読み込む（なければ空dict）"""
    from config import DATA_DIR
    import json
    adj_file = DATA_DIR / "pattern_weight_adjustments.json"
    try:
        if adj_file.exists():
            data = json.loads(adj_file.read_text(encoding="utf-8"))
            return data.get("adjustments", {})
    except Exception:
        pass
    return {}


def _select_pattern(
    patterns: list,
    recent_patterns: list,
    platform_hint: str = "threads",
    hour: int = 12,
    excluded_patterns: set = None,
    long_history_patterns: list = None,
    recent_triggers: dict = None,
) -> dict:
    """
    投稿パターンを重み付きランダムで選択する。

    pattern_id + daily_limit の仕組み:
        各パターンはバッチ内で daily_limit 回まで。
        run() が excluded_patterns を管理し、上限に達したパターンIDを渡す。

    long_history_patterns: 直近30件のpattern_idリスト。
        未出現パターンに starvation boost（2.0x）を掛けて偏りを補正する。

    recent_triggers: {pattern_id: posted_at_iso} — 直近N日に投稿されたパターンの最終投稿日時。
        combo_boost の発動判定に使用（龍脈弧システム）。

    format の種類（参考）:
        short  … 1〜4行、120字以内のひとこと投稿（ici_gon / emoji_comment 等）
        medium … 120〜280字の通常投稿（ほとんどのパターン）
        long   … 280字超 or 箇条書き一覧型（list / menu_guide 等）
        tree   … 複数投稿ツリー（empathy_thread）
    """
    import random
    excluded_pids = excluded_patterns or set()
    blocked = set(recent_patterns)
    recent30 = set(long_history_patterns or [])

    _today_weekday = datetime.now(JST).weekday()  # 月=0, 日=6

    def _day_allowed(p: dict) -> bool:
        """preferred_days が設定されている場合、今日の曜日が含まれるときのみ許可"""
        pdays = p.get("preferred_days")
        if pdays is None:
            return True
        return _today_weekday in pdays

    # プラットフォーム対応 & daily_limit 制限を除外 & hold除外 & preferred_days
    available = [
        p for p in patterns
        if p.get("status", "active") == "active"
        and p.get("id") not in blocked
        and platform_hint in p.get("platforms", ["threads"])
        and p.get("id", "") not in excluded_pids
        and _day_allowed(p)
    ]
    if not available:
        # recent_patterns ブロックを解除して再試行（全件消費ガード）
        available = [
            p for p in patterns
            if p.get("status", "active") == "active"
            and platform_hint in p.get("platforms", ["threads"])
            and p.get("id", "") not in excluded_pids
            and _day_allowed(p)
        ]
    if not available:
        # preferred_days 制限も解除（フォールバック）
        available = [
            p for p in patterns
            if p.get("status", "active") == "active"
            and platform_hint in p.get("platforms", ["threads"])
        ]

    # パフォーマンスフィードバックによる動的補正係数を取得
    perf_adjustments = _load_weight_adjustments()
    _triggers = recent_triggers or {}

    # 時間帯・曜日による weight ブースト（JST基準で判定 — UTC判定だと7/9時スロットが前日になる）
    weights = []
    for p in available:
        w = p.get("weight", 1.0)
        pid = p.get("id", "")

        # 過去30日パフォーマンスによる動的補正（0.5〜2.0x）
        w *= perf_adjustments.get(pid, 1.0)

        # 直近30件に未登場のパターンに starvation boost（2.0x）
        # 重みが低いパターンを自然に底上げし、長期的な偏りを補正する
        if recent30 and pid not in recent30:
            w *= 2.0

        # preferred_hours ブースト: 最優先時間帯は 2.5x
        if hour in p.get("preferred_hours", []):
            w *= 2.5

        # ── 龍脈弧 combo_boost ──────────────────────────────────────────
        # トリガーパターンが window_days 以内に投稿されていたら multiplier を乗算する
        for _cb in p.get("combo_boost", []):
            _trig = _cb.get("trigger", "")
            _win  = _cb.get("window_days", 3)
            _mul  = _cb.get("multiplier", 1.0)
            if _trig in _triggers:
                _trig_ts = _triggers[_trig]
                try:
                    _elapsed = (datetime.now(JST) - datetime.fromisoformat(_trig_ts)).days
                    if _elapsed <= _win:
                        w *= _mul
                        # デバッグログ（選択時に弧の名前を出力）
                        _arc = _cb.get("arc", "combo")
                        print(f"  ✦ 龍脈弧発動 [{_arc}] {_trig}→{pid} ({_elapsed}日前) x{_mul}")
                except Exception:
                    pass
        # ────────────────────────────────────────────────────────────────

        weights.append(w)

    return random.choices(available, weights=weights, k=1)[0]


def _select_theme(theme_tree: dict, recent_themes: list, schedule_hint: str = "") -> str:
    import random

    def flatten(node, prefix=""):
        items = []
        for k, v in node.items():
            label = f"{prefix}/{k}" if prefix else k
            if isinstance(v, dict):
                items.extend(flatten(v, label))
            else:
                items.append(label)
        return items

    all_themes = flatten(theme_tree)

    # スケジュールヒントに近いテーマを優先
    if schedule_hint:
        hint_themes = [t for t in all_themes if any(
            keyword in t for keyword in schedule_hint.replace("・", "/").split("/")
        )]
        if hint_themes:
            return random.choice(hint_themes)

    recent_set = set(recent_themes)
    fresh = [t for t in all_themes if t not in recent_set]
    return random.choice(fresh if fresh else all_themes)


def _honesty_rules(month: int) -> str:
    table = "、".join(f"{name}座={sign_direction(i, month)}" for i, name in enumerate(ZODIAC_NAMES))
    return (
        "\n\n## 最優先ルール（上の指示や例と食い違う場合も、こちらに従う）\n"
        "⛔ 鑑定した経験・体験談・お客様の声・人数の実績は、実在を確認できないので書かない。"
        "「鑑定した方」「鑑定の場で」「見てきた」「何人も」「1000人以上」「Aさん」「30代の女性」などは使わない。\n"
        "代わりに「龍脈命術ではこう見る」という見立てとして書く。\n"
        f"⛔ 星座の吉方位を書くときは次の表の方角だけを使い、他の方角は書かない: {table}\n⛔ 行動を2つ以上挙げるときも方角は1つだけ。「もう一つの方位」「避けるべき方位」は話題にしない。「気をつけること」は方角ではなく行動や心がけを書く。\n"
    )


def _build_prompt(
    pattern: dict,
    theme: str,
    knowledge: dict,
    research_topics: list,
    analyst_feedback: str,
    feedback_for_rewrite: str = "",
    extra_hint: dict = None,
) -> tuple[str, str]:
    """投稿生成プロンプトを構築する。

    Returns:
        (static_prompt, dynamic_prompt) — static_prompt はcache_control付きsystemとして
        使い回すための固定指示、dynamic_prompt は呼び出しごとに変わるuserメッセージ。
    """
    profile = knowledge["profile"]
    _bv = profile.get("brand_voice", {})
    _tone_rules = "\n".join(f"  - {r}" for r in _bv.get("tone_rules", []))
    _sig_phrases = "\n".join(f"  「{p}」" for p in _bv.get("signature_phrases", []))
    _diff = _bv.get("brand_differentiation", {})
    profile_summary = (
        f"占術家名: {profile.get('name')}\n"
        f"肩書き: {profile.get('title')}\n"
        f"独自メソッド: {profile.get('original_method')}\n"
        f"コアコンセプト: {profile.get('core_concept')}\n"
        f"口調: {profile.get('tone')}\n"
        f"NGワード: {', '.join(profile.get('ng_words', []))}\n"
        f"シグネチャ: 占術家 時雨（投稿の最後、世界観投稿・長め投稿のみ使用）\n"
        f"\n## 龍脈命術ブランドボイス（全投稿で必ず意識すること）\n"
        f"コアメッセージ: {_bv.get('core_message', '')}\n"
        f"必須ルール: {_bv.get('required_per_post', '')}\n"
        f"トーンルール:\n{_tone_rules}\n"
        f"龍脈命術ならではのシグネチャフレーズ（自然に使えるものを選んで埋め込む）:\n{_sig_phrases}\n"
        f"差別化ポイント:\n"
        f"  - 西洋占星術との違い: {_diff.get('vs_seiza', '')}\n"
        f"  - 一般風水との違い: {_diff.get('vs_fuusui', '')}\n"
        f"  - 核心: {_diff.get('core', '')}"
    )
    profile_summary += (
        "\n\n## 保存・シェア誘導（全パターン共通・任意追加）\n"
        "Threadsは「保存数」が内部的にリーチに影響する（Repostと同様に機能）。\n"
        "以下のルールで自然な保存・シェア誘導を各投稿に組み込んでよい（強制ではなく文脈に合う場合のみ）。\n\n"
        "【保存誘導フレーズ例】\n"
        "  ◆ 「保存しておくといい。」（断言形式・最も自然）\n"
        "  ◆ 「今週使える情報なので、保存しておいて。」\n"
        "  ◆ 「保存版 ｜ 〜〜〜」（タイトル冒頭につける・ランキング系に有効）\n"
        "  ◆ 「流れてほしくない人はメモしておいて。」\n"
        "【シェア誘導フレーズ例】\n"
        "  ◆ 「当てはまりそうな人に届けてあげて。」\n"
        "  ◆ 「同じ星座の人に教えてあげて。」（星座系パターンのみ）\n"
        "  ◆ 「同じループにいる人、周りにいない？」\n"
        "【使い方ルール】\n"
        "  ◆ 1投稿に最大1回。末尾か締めの前に置く\n"
        "  ◆ ランキング系（kotodama_rank / zodiac_ranking）には「保存版｜」接頭辞または「保存しておいて」を必ず入れる\n"
        "  ◆ 星座深掘り系（zodiac_deep / zodiac_target）には「同じ星座の人に教えてあげて」を自然に入れてよい\n"
        "  ◆ 強制的・商業的に聞こえる言い方は禁止（「いいね＆フォローお願いします」系はNG）\n"
    )
    profile_summary += (
        "\n\n## 視覚フォーマット（全投稿必須）\n"
        "Threadsはプレーンテキストのみ。**太字** や # 見出し は使えない。以下のルールで視覚的メリハリをつけること。\n\n"
        "【区切り線】セクションが大きく変わる場所に「──────────」（半角ハイフン10本）を1行だけ挟む。"
        "1投稿に最大1〜2回まで。ランキング系・短文系（130字以下）には使わない。\n"
        "【箇条書き記号】「・」は使わない。箇条書きは「◆」を使う。サブ項目・補足説明は「└ 」で。"
        "ランキングは🥇🥈🥉🏅を継続使用。\n"
        "【冒頭の引き込み】フック1行目のあとに1行空けてから本文を続ける（空行が読者を引き込む）。"
        "気づきを促す転換フレーズの直前に「⚡ 」を1回だけ置いてよい。\n"
        "【絵文字ルール】\n"
        "  ◆ 段落冒頭に1つだけ置く（文中に複数散りばめない）\n"
        "  ◆ 🔮はCTA・締めの近くに1回のみ\n"
        "  ◆ ⚡は気づきを促す転換フレーズの前に1回のみ\n"
        "  ◆ ✦は重要な一言フレーズの行頭に使ってよい\n"
        "  ◆ 合計3〜5個以内。多用すると投稿が軽くなるので乱用禁止\n"
        "【末尾処理】ハッシュタグの直前は必ず1行空ける。「問いかけ → 空行 → ハッシュタグ」の順番を守ること。\n"
    )
    profile_summary += (
        "\n\n## 自分事化・HARM法則・心理効果（全投稿必須）\n"
        "【バーナム効果】「頑張っているのに変わらない」「同じパターンを繰り返す」「やる気はあるのに体が動かない」など"
        "多くの人の深層心理に刺さる普遍的な真実を冒頭または本文に入れること。読者が『まさに自分のことだ』と感じる言葉を選ぶ。\n"
        "【外在化フレーム（最重要）】「意志・才能・努力の問題ではなく、向き・気の流れの問題だ」"
        "— これが龍脈命術の最強の自分事化装置。ほぼ全投稿に入れること。読者の自己責任感を解放することで信頼を得る。\n"
        "【感情先出し】冒頭で感情名詞を先出しする（「もどかしさ」「根拠のない焦り」「じわじわ続く停滞感」「悔しさ」「空回りする感覚」）。"
        "読者が自分の感情を認識した瞬間に引き込まれる。\n"
        "【HARM悩みの精度】1投稿に1つだけ: H=健康（体の重さ・気力枯渇）/ A=野心（評価されない・変われない）"
        "/ R=人間関係（縁が続かない・孤独感）/ M=お金（頑張っても増えない）の痛みを身体感覚レベルで描写する。\n"
        "【問いかけ終止】「心当たりない？」「これ、今の自分に当てはまる？」「最近こんなこと感じてない？」で締めると"
        "読者が頭の中で返事して自分事化が完結する。"
    )

    import random as _rnd
    _hooks = [h for h in knowledge["hook_examples"] if not has_experience_claim(str(h))]
    _rnd.shuffle(_hooks)
    hooks_sample = "\n".join(f"- {h}" for h in _hooks[:10])

    def _fmt_topic(t: dict) -> str:
        parts = [f"- {t.get('title', '')}: {t.get('summary', '')}"]
        if t.get("cultural_angle"):
            parts.append(f"  （文化的視点: {t['cultural_angle']}）")
        if t.get("season_note"):
            parts.append(f"  （季節・天文: {t['season_note']}）")
        if t.get("hook_idea"):
            parts.append(f"  （フックアイデア: {t['hook_idea']}）")
        return "\n".join(parts)

    matched = [
        t for t in research_topics
        if any(k in t.get("theme", "") for k in theme.split("/"))
    ][:5]
    research_text = "\n".join(_fmt_topic(t) for t in matched) or "（関連リサーチなし）"

    if extra_hint is None:
        extra_hint = {}

    # 鑑定ページURL（メニュー誘導・ソフト誘導パターンで使用）
    service_url = knowledge.get("profile", {}).get("service_url", "https://coconala.com/services/4292937?ref=threads")

    # ── 推定投稿時刻ブロック（季節コンテキストのみ。具体的日付は注入しない） ──
    # 注意: キューが変動するため「今日=○月○日」の日付注入は日付ズレを招く。
    # 季節・節気の正確さだけ維持し、日付は相対表現（今日/明日）のみを許可する。
    est_dt: datetime | None = extra_hint.get("estimated_post_time")
    if est_dt and isinstance(est_dt, datetime):
        est_date_str = est_dt.date().isoformat()
        season_ctx = _get_season_context(est_dt)
    else:
        now_jst = datetime.now(JST)
        est_date_str = now_jst.date().isoformat()
        season_ctx = _get_season_context(now_jst)
    post_time_block = (
        f"## 季節コンテキスト（必ず守ること）\n"
        f"### 実際の季節情報\n"
        f"{season_ctx}\n\n"
        f"⛔ 上記NG節気・季節語は絶対に使わないこと。\n"
        f"   正しい節気・季節のみを使い、季節と内容が一致しない投稿を生成しないこと。\n\n"
        f"⛔ **日付の数字書き禁止（最重要）**: 「今日（7/11）」「明日（7月12日）」「7月13日は」のように\n"
        f"   具体的な月日を投稿に書かないこと。\n"
        f"   「今日」「明日」「今週」「今夜」などの相対表現のみを使うこと。\n"
        f"   キューに溜まると実際の投稿日と必ずズレるため、日付の数字は絶対禁止。\n"
    )
    # ─────────────────────────────────────────────────────────────

    # 年明け企画: 同じ話題が続かないよう約4割の投稿だけに入れる
    import random as _rnd_ny
    _ny_year = new_year_campaign(est_dt or datetime.now(JST))
    if _ny_year and _rnd_ny.random() < 0.4:
        _ny_theme = _rnd_ny.choice([
            f"{_ny_year}年の吉方位を先に知っておく",
            "年の初めに整えておきたい向きと習慣",
            "立春を境に気の流れが切り替わる",
            f"{_ny_year}年に動き出すための最初の一歩",
        ])
        post_time_block += (
            f"\n## 年明け企画（今回の投稿に組み込む）\n"
            f"テーマ: 「{_ny_theme}」\n"
            f"上のパターンの型と文字数は守り、題材としてこのテーマを使う。書き出しは毎回変える。\n"
            f"「必ず」「絶対」などの断定はしない。\n"
        )

    rewrite_block = ""
    if feedback_for_rewrite:
        rewrite_block = f"\n## 前回の添削フィードバック（必ず反映）\n{feedback_for_rewrite}\n"

    # パターン固有の追加ルール
    pattern_id = pattern.get("id", "")
    pattern_extra = ""
    if pattern_id == "pop_short":
        import random as _rnd_pop
        _pop_mode = _rnd_pop.choice(["question", "question", "tip"])  # question 2/3確率（実績最強）
        pattern_extra = f"""
## ポップ短文型の追加ルール

### 今回のモード: {"質問型+具体アクション（最強）" if _pop_mode == "question" else "ヒント型（シンプル情報提供）"}

### 実績から見た強い投稿 vs 弱い投稿（n=5件）
強い（eng=26）:
- 「クローゼットぎゅうぎゅうにしてない？気が詰まってると、チャンスの流れが入ってこない。週1だけでいい、一枚出してみて。」
→ 質問フック + 具体的な生活場面 + 「〜するだけでいい」アクション + カジュアル語尾

弱い（eng=3〜8）:
- 一般理論・哲学系（「吉方位とは何か」系）
- 「気の流れを理解することで〜」という解説系

### {"質問型+具体アクション の構成（必須）" if _pop_mode == "question" else "ヒント型 の構成"}
{"1. 質問フック（1行）: 生活の具体的な場面を質問形式で「〜してない？」「〜になってない？」で始める\\n2. 理由（1行）: 「気が〜」「方位的に〜」で短く根拠を添える\\n3. アクション（1行）: 「〜するだけでいい」「今日〜してみて」で具体的なひとつの行動" if _pop_mode == "question" else "1. 発見（1行）: 「〜は〜だよ」「〜をすると〜」という情報提供\\n2. 理由（1行）: 龍脈命術/気の観点で短く根拠\\n3. アクション（1行）: 「〜してみて」"}

### 生活場面トピック例（毎回違うトピックを選ぶ）
- クローゼット・収納 → 「ぎゅうぎゅうにしてない？」
- 財布・お金 → 「床に置いてない？」
- 玄関・靴 → 「靴がばらばらになってない？」
- 寝室・枕の向き → 「頭をどっちに向けて寝てる？」
- デスク・仕事スペース → 「机の上、物だらけになってない？」
- 冷蔵庫 → 「期限切れのもの入れっぱなしにしてない？」

### 文字数・語尾
- 80〜130文字（コンパクト、最後まで読ませる）
- 語尾: カジュアルに（「〜してみて」「〜してない？」「〜だよ」）
- 絵文字1〜2個使ってOK
"""
    elif pattern_id == "zodiac_target":
        zodiac = extra_hint.get("zodiac", "♈牡羊座")
        # 絵文字マークを抽出（例: "♐射手座" → "♐"）
        _zm = zodiac[0] if zodiac and not zodiac[0].isalpha() and not '぀' <= zodiac[0] <= '鿿' else ""
        _zn = zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip()
        _pg = (extra_hint or {}).get("pain_genre", "")
        _pain_ctx = f"""
### 今回の悩みジャンル: {_pg}
「{zodiac}で{_pg}に悩んでいる人」に特に刺さる内容にすること。
冒頭1行例: 「{_zm} {_zn}で今、{_pg}が気になっている人へ。」
吉方位・今の運気をこのジャンルと紐づけて具体的に伝える。
このジャンルで検索する人がヒットしやすいよう、本文中に自然にキーワードを入れる。
""" if _pg else ""
        import random as _rnd_zt
        # 高engテーマを40%確率で強制指定（停滞×仕事・金運 eng=92-162 実績）
        # 直近で縁テーマが連続して低eng → 高engテーマへの強制誘導
        _zt_force_theme = _rnd_zt.random() < 0.4
        if _zt_force_theme and not _pg:
            _pg = _rnd_zt.choice(["仕事・キャリア", "金運・収入", "停滞×仕事運"])
        _zt_cta_mode = _rnd_zt.choice(["save", "emoji", "emoji"])  # 1/3 save, 2/3 emoji
        _zt_emoji_ctas = [
            f"当たってた？ 🌟 をコメントに置いてみて。",
            f"自分の星座だった人、🌟 をひとつコメントで。",
            f"「そうそう」と思った人は 🌟 を置いてって。",
            f"読んだ {_zm} さん、🌟 でいいから置いてみて。",
            f"「🌟」置いた方に、今の{_zn}座の流れをひとりずつ返していきます。",
            f"当たってた？「🌟」置いた {_zm} さんに、今の状態を返していきます。",
        ]
        _zt_text_ctas = [
            f"{_zn}座さん、今これ当てはまってる？コメントで教えて",
            f"心当たりある？コメントで教えて",
            f"{_zn}座さん、「動きたい」か「待ちたい」か、コメントで教えて",
        ]
        _zt_cta = _rnd_zt.choice(_zt_emoji_ctas) if _zt_cta_mode == "emoji" else _rnd_zt.choice(_zt_text_ctas)
        pattern_extra = f"""
## 星座ターゲット型の追加ルール
- この投稿は「{zodiac}」の人向け
- **必須**: 冒頭1行目を「{_zm} {_zn}さんへ。」の形で始める（星座マーク {_zm} を必ず含める）
- その星座に合った吉方位・今週の運気・アドバイスを1〜2点伝える
- **文字数**: 100〜250字（スイートスポット: 250-299字でavg_eng=18.4 → 上限を活かすこと）
  - 250字前後を狙う場合: フック1行 + 気の状態描写2〜3行 + 具体アドバイス1〜2行 + CTA
  - 300字超は厳禁（300-399字はavg_eng=1.5の死亡ゾーン）
- 語尾はやや親しみやすく（「〜してみてね」「〜がいいよ」など）
- **必須**: 末尾は以下のCTAで締める → {_zt_cta}
{_pain_ctx}
### 悩みテーマ強度ガイド（実績データより）
✅ **高eng（優先使用）**:
- **★最高実績（eng=162）「停滞×仕事・金運」**: 3段構造で書く → ①「努力は間違えていない。でも今、○○が動いていない。」②「何かが足りないはずなのに、何が足りないかわからない」③「そのモヤモヤ、意志の弱さでも、やり方の問題でもない。⚡ 向きが、ズレているだけだ。」→ 仕事・金運・停滞テーマで積極採用。
- 「金運・収入」: eng=58「努力は正しいのに、数字が動かない。そのモヤモヤ、意志の弱さじゃないよ。」
- 「停滞・変化の気配」: eng=41「「このままでいいのかな」が口癖になっていない？」
- 「判断ができない・迷い」: eng=25「最近、誰かに合わせすぎて自分の判断がぼやけてない？」

❌ **低eng（11月実績確認済み — 使用禁止）**:
- 「恋愛・縁」汎用（「好きになるのは早いのに長続きしない」eng=11、「このままでいいのかな」縁単独 eng=10）→ 縁テーマを使う場合は必ず「仕事×縁」「金運×縁の詰まり」など他テーマと掛け合わせること
- 「頑張ってるのに変わらない」汎用フック単独 → 必ず「何が動いていないか」を数字・仕事・収入で具体化
- 「このままでいいのかな」が口癖になっている単独 → eng=38止まり。「何年も」「何回目か数えるのもやめた」の深掘りが必要

★ **テーマ選択の原則（11月データより確定）**:
強いテーマ: 仕事×数字が動かない(eng=162/92)、金運×収入(eng=64/47)、停滞×数字・評価(eng=38)
弱いテーマ: 縁単独(eng=10-11)、漠然「このままでいいのかな」単独(eng=10)
→ 縁テーマは **仕事・金運・評価との掛け合わせ** でのみ使うこと

### 星座別フック強化ヒント
- **牡羊座**: 「先頭にいたいのに、なぜか評価されない」「決断が早すぎて空回りしてる」 → 競争心・先頭意識を使う
- **蠍座**: 金運/仕事×「数字が動かない」「信頼が裏切られた」 → 深い感情を揺さぶる
- **魚座**: 「感覚が戻らない」「感情が閉じている」 → 繊細な感情描写
- **天秤座**: 「判断が遅い」「他人の顔色を見すぎた」 → 迷いの具体的描写

### 心理効果
- **スポットライト効果**: 「{zodiac}さんへ。」の呼びかけが「自分だけに話しかけられている」感覚を作る
- **バーナム効果**: 運気・アドバイスは星座らしさを保ちながら「まさに今の自分だ」と感じる言葉選びにする
- **絵文字1文字CTA**: 🌟1文字だけでいいという最小行動原理でコメント摩擦を極限まで下げる
"""
    elif pattern_id == "fuusui_tip":
        zodiac = extra_hint.get("zodiac", "") or extra_hint.get("zodiac_boost", "")
        _zm_ft = zodiac[0] if zodiac and not zodiac[0].isalpha() and not '぀' <= zodiac[0] <= '鿿' else ""
        _zn_ft = zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip() if zodiac else ""
        import random as _rnd_ft
        # 高ENGパターン（eng=75）から学んだフックタイプ選択
        _ft_hook_type = _rnd_ft.choice(["mujun", "mujun", "joutai", "episode"])
        _ft_hook_guide = {
            "mujun": f"★ 矛盾感フック型（ENG=75 最高実績）: 「{_zm_ft}{_zn_ft}さん、最近こんな感覚ない？」→「頑張ってるのに、なぜか報われない」「疲れてるのにまだ足りない気がする」の矛盾感を具体的に描写。zodiac_targetの高ENGパターンと同じ構造を使う。",
            "joutai": f"状態指名型: 「{_zm_ft}{_zn_ft}さん、聞いてほしい。」→ 「○年、同じ場所にいる感覚、ない？」「何かを変えたいのに最初の一歩がわからない感じ、ない？」（eng=25実績）",
            "episode": f"エピソード引き型: 「引っ越しを迷っている{_zm_ft}{_zn_ft}の方へ。」→ 向きを変えると何が変わりうるかを、見立てとして具体的に示す",
        }[_ft_hook_type]
        pattern_extra = f"""
## 風水・吉方位tips型の追加ルール

対象星座: {zodiac if zodiac else "（星座指定なし）"}
今回のフックタイプ: {_ft_hook_type}

{_ft_hook_guide}

### ★ 最高実績パターン（ENG=75）から学ぶ必須構造
「{_zm_ft}{_zn_ft}さん、最近こんな感覚ない？」
↓
「頑張ってるのに、なぜか報われない」「疲れてるのにまだ足りない気がする」
（2つの矛盾感を引用符で並べる）
↓
「それ、努力の問題じゃない。気の向きの問題だ。」
↓
龍脈命術の具体アドバイス（方位・行動1点）
↓
絵文字CTA or コメント誘導

### 文字数
- 130〜220字（200字前後が実績上最もいい帯）
- zodiac_target と同じ感情フック構造 × 吉方位の具体アクションの組み合わせ

### 禁止
- 「風水では〜がいい」という教科書的tips → ENGが低い
- 星座なしの汎用型 → 星座名を必ず冒頭に入れる（eng差が大きい）
- 「○○方向に窓を開けると気が整います」の解説口調 → 感情フックを先に入れること

### 低ENGを避けるチェック
- フックに感情・矛盾感・身体感覚が含まれているか？（なければ強くない）
- 「努力の問題じゃない、向きの問題だ」の外在化フレームが入っているか？
- 末尾の問いかけが1行で答えられる形か？
"""
    elif pattern_id == "zodiac_deep":
        zodiac = extra_hint.get("zodiac", "♈牡羊座")
        _zm_d = zodiac[0] if zodiac and not zodiac[0].isalpha() and not '぀' <= zodiac[0] <= '鿿' else ""
        _zn_d = zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip()
        import random as _rnd_zd
        from datetime import date as _date_zd
        _zd_theme = _rnd_zd.choice([
            "今の気の流れ×吉方位行動",
            "転機ポイントとNG行動",
            "大きな流れ×動き方のコツ",
            "吉方位×お金・仕事・人間関係",
        ])
        # 冬至フック（12/22 ±3日以内）
        _today_zd = _date_zd.today()
        _zd_sekki_hint = ""
        try:
            _toji_dt = _date_zd(_today_zd.year, 12, 22)
            _diff_toji = (_toji_dt - _today_zd).days
            if -3 <= _diff_toji <= 3:
                if _diff_toji > 0:
                    _zd_sekki_hint = f"\n★ 冬至（12/22）まであと{_diff_toji}日: 1投稿目の冒頭またはテーマに「冬至を前に」「冬至を前にした{_zn_d}」を自然に組み込むこと（zodiac_rankingと同じ節気urgency効果を狙う）"
                elif _diff_toji == 0:
                    _zd_sekki_hint = f"\n★ 今日は冬至（12/22）: 1投稿目の冒頭に「冬至の今日だから、{_zn_d}に伝えたいことがある。」を使うこと（節気urgencyが最大になる）"
                else:
                    _zd_sekki_hint = f"\n★ 冬至（12/22）を過ぎたばかり: 1投稿目で「冬至を過ぎた今の{_zn_d}には〜」という節気後urgencyを使うこと"
        except (ValueError, OverflowError):
            pass
        pattern_extra = f"""
## 星座週間深掘り型ツリー（2投稿）の追加ルール

対象星座: {zodiac}（絵文字: {_zm_d}　名称: {_zn_d}）
今回のテーマ軸: {_zd_theme}{_zd_sekki_hint}

### 重要：出力形式
以下の形式で2つの投稿テキストをJSON配列として出力すること：
["1投稿目", "2投稿目"]

### 各投稿の構成

**1投稿目（160〜210字）— フック×気の傾向×吉方位1点**
目的: 「自分専用の情報だ」という引力を作り、2投稿目への期待を作る
1. 冒頭（1行）: 以下からランダムに選ぶ（urgency・HARM・禁止系を混ぜると飽きられにくい）:
   【urgency系】
   - 「{_zm_d}{_zn_d}さん、今週だけ読んでほしい。」← 実績ENG=154 / ENG=118 の最強フォーマット
   - 「{_zm_d}{_zn_d}さん、今週の話をする。」
   【HARM回避系（新）】
   - 「{_zm_d}{_zn_d}さん、今週やってはいけないことが1つある。」← 禁止情報は開封率が上がる
   【静かな書き出し系】
   - 「今の{_zm_d}{_zn_d}さんへ。」
   - 「{_zm_d}{_zn_d}さん、今週1つだけ確認してほしいことがある。」
2. 今の気の傾向（2〜3行）: 龍脈命術で読む{_zn_d}の現在の特徴。「〜の気が強まっている」「〜のタイミングにある」
3. 吉方位×行動（1点）: 「・○方向 → 具体的にやること（理由）」
4. 引き（1行・必ず謎や制限を含めて切る）: 続きへの強い引力を作る
   【強い引き例（どれかを選ぶ）】
   - 「ただし、今週の{_zn_d}だけ絶対に避けてほしい方位がある。」← 星座限定×禁止
   - 「使える方位はもう1つある。ただし"使える人"と"使えない人"がいて——」← 分断
   - 「もう一点。今週動くなら知っておかないと逆効果になることがある。」← 損失回避
   - 「避けてほしい方位がある。しかも今の{_zn_d}には特に影響が出やすい。」
   禁止: 「続けます。」「次に書きます。」「次で残りを話します。」
5. いいね誘導（任意・引きの直後、40%の確率で追加）: 「続きはいいね🩷してもらえると届きます」「いいね🩷で次が受け取れます」
   ※ 固定化するとスパム感が出るので毎回ではなく自然に

**2投稿目（190〜230字）— 吉方位2点目×NG×保存CTA**
目的: 情報を使い切ってもらい保存と絵文字コメントを促す
1. 吉方位×行動（1点）: 「・○方向 → 具体的にやること（理由）」（1投稿目と違う方位）
2. NG・注意点（1点）: 「・避けたい方位・行動 → なぜか（龍脈的理由）」
3. 締め（3行）: 「保存して参考にして。」＋ バイナリー問いかけ（必須・以下から選ぶ） ＋ ハッシュタグ
   バイナリー問いかけの例（1語・絵文字で答えられる形式に固定）:
   - 「今週動けそう → 🔮 / まだ迷ってる → ✨ コメントで教えて」
   - 「当てはまった → いいね🩷 / 全然違う → ✨ コメントで」
   - 「「そうそう」か「全然違う」か、コメントで教えて。」
   - 「今の自分と近い？🔮かコメントで教えて。」
   ※ 「気になること ✨ をコメントで」は曖昧で返答しにくいので禁止。
   ※ YES/NO・A/Bの二択か、絵文字1つで答えられる問いに限定する。
   + ハッシュタグ（2投稿目末尾）: #占い #方位 #龍脈命術 の中から2〜3個（#方位 は必須・実績avg ENG=48.5最高）

### 書き方ルール
- 冒頭1行目を必ず「{_zm_d}{_zn_d}さん、〜」で始める
- 「吉方位×行動」は抽象的NG。「東向きの席を選ぶ」「南口から出てみる」レベルの具体性
- 2投稿合計で元の400〜480字を維持し、情報密度は落とさない
- zodiac_targetとの差別化: zodiac_targetは100〜250字単発、zodiac_deepは2投稿で深掘り

### 実績TOP投稿の勝ちパターン（必ず参考にすること）

**★ 12月新実績（高views期）**
eng=124 v=6442: 「♏蠍座さん、今の気の流れ、知らないままにしない方がいい。今の蠍座には「潜在力が表に出てくる気」が流れている。ずっと我慢して、頑張って、それでも報われない感覚があった人ほど、今がその転換点だ。」
→ **「潜在力が表に出てくる気」** × ずっと頑張ってきた人への共鳴 → V=6442

eng=89 v=6599: 「♎天秤座さん、今の気の流れ、知らないままにしない方がいい。今の天秤座には「転機の気」が集まってきている。動きたいのに動けない、決断しようとすると何かが止まる——その感覚の正体は〜」
→ **「転機の気が集まってきている」** × 「動けない・止まる感覚の正体」 → V=6599

**→ ただし「知らないままにしない方がいい」は12月に使いすぎた（10日で30本超、直近は表示が急減）。この言い回しは使用禁止。上の例は「気の名詞化 × 共鳴」の型だけを参考にする**

**過去実績**
eng=158 v=4605: 「今の魚座には「感覚が戻ってくる気」が流れている。ずっと麻痺していたものが、少しずつ溶け始めるタイミング。頑張りすぎて感情ごと閉じてしまっていた人ほど、この流れを使ってほしい。」
→ 引き:「ただし、今週だけ避けてほしい方位がある。」

eng=122 v=3020: 「今の天秤座には「判断の気」が集まってきている。天秤座が陥りやすいのは「もう少し情報を集めてから」と先送りすること。」
→ 引き:「もう一点、避けてほしい方位がある──」

✅ 勝ちパターン（実績から確認）:
1. 気の状態を「名詞で引用符化」する: 「「潜在力が表に出てくる気」」「「転機の気」」「「感覚が戻ってくる気」」「「突破の気」」
2. 書き出しは毎回変える（「知らないままにしない方がいい」は使用禁止）
3. 星座特有の傾向を明示: 「{_zn_d}が陥りやすいのは〜」「{_zn_d}らしいのは〜」→ バーナム効果
4. 感情的共鳴: 「頑張りすぎて感情ごと閉じてしまっていた人ほど」「ずっと我慢して、頑張って」
5. 行動は最小具体: 「カーテンを開けるだけ」「窓を開けて10分」
6. 引きは「方位ワード+語尾カット」: 「避けてほしい方位がある──」
"""
    elif pattern_id == "card_pick":
        zodiac = extra_hint.get("zodiac_boost", "")
        _zm_cp = zodiac[0] if zodiac and not zodiac[0].isalpha() and not '぀' <= zodiac[0] <= '鿿' else ""
        _zn_cp = zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip() if zodiac else ""
        import random as _rnd_cp
        _cp_mode = _rnd_cp.choice(["abc_quiz", "abc_quiz", "card_draw"])
        _cp_zodiac_hook = (
            f"- **必須**: 冒頭1行目を「{_zm_cp}{_zn_cp}の方に特によく当てはまるパターン。今の自分、どれに一番近い？」または"
            f"「{_zm_cp}{_zn_cp}さんへ聞いてほしい。今の自分、どれ？」の形で始める（実績 eng=54 の最強フック）"
        ) if zodiac else "- 冒頭1行目を「今の自分、どれに一番近い？」で始める"
        if _cp_mode == "abc_quiz":
            pattern_extra = f"""
## 気のカード3択型（A/B/C クイズモード）の追加ルール

{_cp_zodiac_hook}

### 【最強フォーマット（必須）】実績 eng=54 の構成をそのまま使う
```
{_zm_cp}{_zn_cp}の方に特によく当てはまるパターン。今の自分、どれに一番近い？

🌊 A — [状態の描写（1行）]
🔥 B — [状態の描写（1行）]
🌿 C — [状態の描写（1行）]

A・B・Cをコメントで教えて。
今の気の流れと吉方位、返信するよ 🔮
```

### ルール
- 選択肢は **感情・状態の描写**（行動選択肢ではない）: 「なんか動きたいけど、一歩が踏み出せない」「勢いはある、でも空回りしている」
- テーマ毎回変える: 気の状態 / 今の決断タイミング / 受け取り準備 / 変化の前兆 / 転機への構え
- **「返信するよ 🔮」必須**（約束がコメント率を上げる）
- **文字数: 90〜130字**（短すぎず、全部読ませる長さ）
- NG: 鑑定URL / 長い説明 / 星座なしの汎用型

### 弱いフォーマット（禁止）
- 「3枚から直感で1枚引いて」（カードドローは低eng、ABCクイズに統一）
- zodiac_targetスタイルの語り形式（「頑張ってるのに〜」→ caligula/zodiac_targetに任せる）
"""
        else:  # card_draw
            pattern_extra = f"""
## 気のカード3択型（カードドローモード）の追加ルール

{_cp_zodiac_hook}

### 構成（100〜140字）
1. **冒頭**: 「{_zm_cp}{_zn_cp}の今の流れを知りたい方へ。3枚から直感で1枚引いて。」
2. **3択**: 🌊 A / 🔥 B / 🌿 C — 各カードに龍脈方位キーワードを1行
3. **CTA**: 「選んだ絵文字をコメントで教えて、そのカードのメッセージを返信するよ 🔮」

### NG
- 鑑定URL / 長い説明 / 星座なしの汎用型
"""

    elif pattern_id == "caligula":
        zodiac = extra_hint.get("zodiac", "")
        zodiac_name = zodiac.lstrip("♈♉♊♋♌♍♎♏♐♑♒♓").strip() if zodiac else ""
        zodiac_mark = zodiac[0] if zodiac and not zodiac[0].isalpha() and not '぀' <= zodiac[0] <= '鿿' else ""
        # 星座は必ず割り当てられる（writer.run側で _pick_zodiac() を毎回呼ぶ）
        _zodiac_required = (
            f"⚠️ 【星座必須】冒頭1行目に必ず「{zodiac_mark} {zodiac_name}さん〜」または「{zodiac_mark}{zodiac_name}で〜」の形で星座マークを入れること。"
            f"星座指定なしの汎用型はエンゲージ6.4（星座型104.8の1/16）なので絶対禁止。"
        ) if zodiac else "⚠️ 星座が未指定だが、できるだけ星座を推定して冒頭に入れること"

        import random as _rnd_cali
        _now_month = datetime.now(JST).month
        # seasonal型は全期間avg=13.6 vs deny型avg=26.3 → 20%に削減（50%は過剰だった）
        # seasonal型でも矛盾感があればeng=39まで上がる → プロンプトで矛盾感必須化
        if _now_month in (10, 11, 12) and _rnd_cali.random() < 0.2:
            _cali_hook_type = "seasonal"
        else:
            # deny=3/5確率: 実績データで否定制限型が上位を独占
            _cali_hook_type = _rnd_cali.choice(["deny","deny","deny","state","skeptic"])
        _hook_guide = {
            "deny":    f"否定制限型（最強）: 「{zodiac_mark}{zodiac_name}で〜な人以外は、読まなくていい。」「{zodiac_mark}{zodiac_name}さん、〜な人はこの先読まないほうがいい。」\n  感情・状態を具体的に指定する（「お金の不安がない人」「このままでいいのかが頭にある人」「運気の波が気になり始めた人」）",
            "state":   f"状態指名型: 「{zodiac_mark}{zodiac_name}で、〜という感覚がある人だけ読んで。」「{zodiac_mark}{zodiac_name}さん、今〜な人のための話をする。」\n  「感覚」「状態」「悩み」を読者が今まさに感じているレベルで具体化する",
            "skeptic": f"懐疑層向け（新規獲得型）: 「{zodiac_mark}{zodiac_name}さん、占いに興味ない人にこそ一度だけ聞いてほしいことがある。」\n  「信じなくていい」「試したくなければそれでいい」という姿勢で書く",
            "seasonal": f"季節urgency型（10-12月限定）: 年末urgency × **矛盾感**の組み合わせが必須。\n  ★ 実績データより: 矛盾感あり eng=39「頑張ってるのにこの秋も何も変わらない気がする」/ 矛盾感なし avg=10「動きたいのに動けない」「独立したいけど今じゃない」\n  → **「〜はずなのに〜ない」「〜してきたのに〜ない」の矛盾構造を必ず入れること**\n  強いフック例: 「{zodiac_mark}{zodiac_name}で、「頑張ってきたはずなのにこの秋も何も変わらない気がする」人以外は読まなくていい。」「{zodiac_mark}{zodiac_name}さん、今年もこのまま終わる気がしている人だけ読んで。」\n  NG: 「動きたいのに動けない」「独立したいけど今じゃない」（矛盾感がなく弱い）\n  ≤50字厳守。",
        }[_cali_hook_type]

        # HARMシード: フックの感情・状態描写の精度を向上させる
        _cali_harm_data = knowledge.get("harm", {})
        _cali_harm_keys = [k for k in _cali_harm_data if not k.startswith("_")]
        if _cali_harm_keys:
            _cali_harm_cat = _rnd_cali.choice(_cali_harm_keys)
            _cali_harm_info = _cali_harm_data.get(_cali_harm_cat, {})
            _cali_harm_pains = _cali_harm_info.get("pains", [])
            _cali_harm_seed = _rnd_cali.choice(_cali_harm_pains) if _cali_harm_pains else ""
            _cali_harm_label = _cali_harm_info.get("label", "")
        else:
            _cali_harm_seed = ""
            _cali_harm_label = ""

        pattern_extra = f"""
## カリギュラ型の必須構造（2投稿ツリー）

{_zodiac_required}

### 重要：出力形式
以下の形式で2つの投稿テキストをJSON配列として出力すること：
["1投稿目（フック）", "2投稿目（本文）"]

### 今回のhook型: {_cali_hook_type}
{_hook_guide}

### 今回のHARMシード（フックの感情精度向上・必須）
読者の痛みカテゴリ: {_cali_harm_label}
具体的な痛み: 「{_cali_harm_seed}」
→ フック1行目（状態・感情の描写）をこの痛みを持つ人に刺さるよう設計すること。
→ 2投稿目（本文）で「この痛みの原因は意志・能力の問題ではなく、向き・気の流れの問題だ」という外在化フレームを1行入れること。

### 実績TOP投稿と弱い投稿の比較（n=140件 全期間データ）

★ 最強パターン「心理状態の指名 × 否定制限」の組み合わせが爆発する:
- 「♒水瓶座で「運気の波」が気になり始めた人以外は、読まなくていい。」→ eng=356, v=6385 ★最高eng
  → 「心理状態（気になり始めた）× 状態名詞の引用符 × 否定制限」= 最強の3要素
- 「♎天秤座さん、来週についてまだ何も決めていないなら読まないほうがいい。」→ eng=120, v=10669 ★最多views
  → 「近未来（来週）× 決断未完の状態 × 読まないほうがいい」= views爆発形
- 「♏蠍座さん、今お金の不安がない人はこの先読まなくていい。」→ 感情状態の対比型
  → 「現在（今）× 感情状態（安心/不安の対比）× 読まなくていい」

★ deny型の最強テンプレート:
「{zodiac_mark}{zodiac_name}で、「【状態の名詞表現】」が【気になり始めた/ある】人以外は読まなくていい。」
または
「{zodiac_mark}{zodiac_name}さん、【時期・タイミング】についてまだ【行動未完】なら読まないほうがいい。」

★★ 「気になり始めた型」全星座バリアント（ENG=64-334の神フォーマット・積極的に使う）:
♒水瓶座「運気の波が気になり始めた人」→ ENG=334実績
♐射手座「このまま続けていても変わらないが気になり始めた人」→ ENG=177実績
以下テンプレートを各星座に応用:
「{zodiac_mark}{zodiac_name}で、「【その星座特有の意識変化や問い】」が気になり始めた人以外は読まなくていい。」
- ♈牡羊座: 「次の一手が気になり始めた人」「もっと先に進めるはずという感覚が気になり始めた人」
- ♉牡牛座: 「このままでいいのかが気になり始めた人」「動くべき時期が来た気がし始めた人」
- ♊双子座: 「やりたいことが定まってきた気がし始めた人」「情報を集めるより動く段階な気がし始めた人」
- ♋蟹座: 「外に出るタイミングが気になり始めた人」「守ることより変えることが気になり始めた人」
- ♌獅子座: 「本当に輝ける場所が気になり始めた人」「今の立ち位置でいいのかが気になり始めた人」
- ♍乙女座: 「整えた先に何があるのかが気になり始めた人」「完璧にしなくていい気がし始めた人」
- ♎天秤座: 「どちらを選ぶかがそろそろ気になり始めた人」「来週のことがまだ決まっていない人」
- ♏蠍座: 「手放すべきものが気になり始めた人」「深いところで変化が始まった気がし始めた人」
- ♐射手座: 「次の目標が気になり始めた人」「このまま続けていても変わらない気がし始めた人」
- ♑山羊座: 「積み上げたものが報われるタイミングが気になり始めた人」「今年の後半が気になり始めた人」
- ♒水瓶座: 「運気の波が気になり始めた人」「独自の方向性が見えてきた気がし始めた人」
- ♓魚座: 「感覚が戻ってきた気がし始めた人」「流れに乗るタイミングが近い気がし始めた人」

✅ 2投稿の本文でengが上がる要素（実績確認済み）:
- 「なぜ今の{zodiac_name}の龍脈が〜」という原因の説明（読者が「自分のことだ」と確認する）
- 方位 × 具体的な1行動（「北東へ向くだけで」など最小行動）
- 時間urgency: 「今週中に」「今の時期だけ」「このタイミングで」
- 末尾の2択質問: 「当てはまる → 🔮 / 初めて聞いた → ✨ コメントで」

★ 高ENGフックの共通パターン（ENG50+の実績データより）:
- 身体感覚型: 「体が重い」「回復が遅い」「頭が止まれない」→ ENG=54-96（読者が今感じていることを直撃）
- 気になり始めた型: 「「運気の波」が気になり始めた人」→ ENG=334（意識が変わった瞬間を捉える）
- 矛盾感型: 「頑張っているのになぜか変わらない」「ちゃんと感謝してるはずなのに運が動かない」→ ENG=47-92
- 継続停滞型: 「3年動けていない」「ずっと同じ場所にいる」「年齢だけ重ねていく」→ ENG=41-177
- 近未来決断型: 「来週についてまだ何も決めていない」→ ENG=119（時間urgency+行動未完）
- 季節感型（10〜12月・年末urgency）: 「この秋も何も変わらない気がする」→ ENG=177、「今年もこのまま終わる気がする」「年末が近づいてきたのに動けていない」→ 時間urgencyとの相乗効果（10〜12月は積極的に使う）

★ 直近高ENG実績テーマ（積極採用 — 1投稿目のフックに組み込む）:
- 金運×ギリギリ感: 「収入は増えたはずなのに、なぜかいつもギリギリ」→ ENG=107（金運テーマ×矛盾感の組み合わせが刺さる）
- 感謝×運が動かない: 「ちゃんと感謝してるはずなのに、なぜか運が動かない」→ ENG=75（スピリチュアル層の矛盾感に直撃）
- 体調×疲れ感: 「毎朝起きた瞬間から気が重い」「体が重い・回復が遅い」→ ENG=47-54（今感じている状態を直撃）
- 諦めかけ×継続葛藤: 「諦めたくないけど、諦めた方が楽かもしれない」→ ENG=73（決断保留状態の読者を捕捉）
→ これらのテーマは否定型（「〜なのに〜ない」「〜だけど〜かも」）と組み合わせると特に効果的。deny/skeptic型フックと相性がいい。

弱い冒頭（ENG=0-5）:
- 「♌ 獅子座さんへ。」→ ENG低（zodiac_targetの呼びかけ型は弱い・混同禁止）
- 「正直に言う。」→ ENG=1（冒頭に星座・感情指定なし）
- 「寝室の照明が「真っ白」な人は〜」→ ENG=1（星座なし・モノ系）
- 「このままじゃない気がする」のみ → ENG=5（感情あるが漠然・具体性ゼロ）
- 「今の部屋の色、なんとなく選んでない？」→ ENG=0（環境設定・人称が弱い）
→ 共通した失敗: 星座なし OR 場所/モノ系 OR 呼びかけ型 OR 感情が漠然としすぎ

### ★ 直近7日の使用済みフレーズ（同一・類似表現を禁止）
{chr(10).join(f"- 「{p}」" for p in extra_hint.get("caligula_avoid_phrases", [])) or "（なし）"}
→ 上記と同じフックフレーズ・同一テーマの繰り返しは禁止。別の角度・状態・テーマで書くこと。

### 禁止（実績から確認済み）
- 星座マークなしで始める（汎用型 ENG=1 vs 星座型 avg=30+ → 差大）
- 「♌ 獅子座さんへ。」のような単純な呼びかけ型（zodiac_targetとの混同）
- 場所系・モノ系hook（「財布に〜」「書斎が〜」「寝室の照明が〜」） ← 感情がない
- 「正直に言う。」だけで冒頭にする（星座・感情指定がなければ機能しない）
- 「なんとなく〜な気がする」のような漠然フック（具体的な状態・感覚に落とすこと）

### ★ 追加禁止（11月実績分析 n=32件より — これを使うとENG=2-9止まり）
以下は「カリギュラ型」に見えても実際には刺さらない弱いフック。禁止。
- 漠然継続停滞型: 「このまま続けていても変わらない気がする」→ ENG=2-7（感情がなく誰でも当てはまりすぎる）
- 漠然停滞型: 「このままでいいのかが〜」単独 → ENG=2-10（具体的な状態を伴わない「停滞感」だけは弱い）
- 決断保留単独: 「動くタイミング、今じゃない気がする」→ ENG=8（タイミング待ちだけでは引力が弱い）
- 漠然縁テーマ: 「手放すべきものが気になり始めた」→ ENG=8（縁テーマ単独は弱い）
- ポジティブな「気づいた感覚」: 「お金の動かしどきがわかる感覚がある」→ ENG=2（ポジティブな確信系は引力ゼロ）
→ 共通した失敗要因: 「誰でも当てはまる漠然感情」「具体的な痛みがない」「矛盾感がない」
→ 強いフックとの差: 「収入増えたのにギリギリ(矛盾感)」「感謝してるのに運が動かない(矛盾感)」「毎朝起きた瞬間から気が重い(身体感覚の具体性)」

### 各投稿の構成（必須）

**1投稿目（フック・ハッシュタグなし）**
- {_hook_guide.split(chr(10))[0]}
- カリギュラ型の制限・指名フレーズだけで完結させる。本文の説明は入れない。
- 「続きを読みたい」と思わせる短さが最重要。
- ⚠️ **deny型は原則≤50字**（「♒水瓶座で「運気の波」が気になり始めた人以外は、読まなくていい。」=35字 → ENG=334）
- state/skeptic型も60字以内を強く推奨。70字超は絶対禁止。

**2投稿目（本文・120〜220字）**
- 龍脈命術的な根拠・核心情報。「なぜ今の{zodiac_name}座にこれが起きるのか」を時期感を伴って具体的に
- 読者が1行で答えられる問いかけで終える。**「今週中に」「今夜」など時間urgencyを添えると反応率↑**
- ハッシュタグ2〜3個（例: #占い #龍脈命術 #方位）※#方位 は実績avg ENG=48.5（最高タグ）なので必ず含める

### 文字数（実績: ≤60字 avg=35.3 vs >60字 avg=25.9 → 短いほど高ENG）
- 1投稿目: 30〜60字（deny型は≤50字を最優先・フレーズ1文で完結）
- 2投稿目: 120〜220字（実績の250〜290字帯の密度を本文に集約）
"""
    elif pattern_id == "follow_cta":
        # follow_cta は削除済み（出現した場合のフォールバック）
        pattern_extra = ""
    elif pattern_id == "before_sleep":
        import random as _rnd_bs
        _bs_themes = [
            "足先の向き（北・東）",
            "枕の向き（北または東）",
            "寝室の換気方向",
            "布団に入る向き",
            "寝室の鏡の位置確認",
            "寝前の感謝・気の整え",
            "寝室の窓を少し開ける方向",
        ]
        _bs_theme = _rnd_bs.choice(_bs_themes)
        pattern_extra = f"""
## 就寝前1行tips型の追加ルール

### 基本設計
- **対象時間帯**: 22時投稿専用。布団に入る前・歯磨き後の「就寝前5分」に届ける
- **文字数**: 70〜110字（短さが最重要。長いと寝る前に読まれない）
- **今回のテーマ候補**: {_bs_theme}（毎回変えること）

### ★ 最強フォーマット: 感情フック先行 → 行動指示型（ENG=30 all-time best）
**先に感情を引いてから行動指示を出す構成が最強**:
「今夜、布団に入ったら足先を東に向けて眠ってみて。\n体の向き1つで、朝の気の流れが変わる。」
→ 行動指示（「足先を東に向けて」）を先行させ、理由を短く添える
→ 抽象的な「気を整えて」より「○方向に向ける」「○をする」の具体行動が刺さる

### 構成（必須）
1. **就寝前行動フック（1行）**: 「今夜、布団に入ったら[具体的な行動]。」
   - 「今夜、枕を北向きに直して眠ってみて。」
   - 「今夜、布団に入ったら足先を東に向けて。」
2. **理由1行**: なぜその行動が気に影響するか（「龍脈命術では〜」を1文で）
3. **締め問いかけ（必須）**: 夜→朝の変化を聞く問いかけで終える

### 禁止（11月実績分析 n=18件より）
- **スマホ系フック禁止**: 「スマホを遠ざけて」「スマホを充電器に置く場所を変えて」→ ENG=5-6（最低水準）
  理由: 「スマホ=寝る前にやめられないもの」という罪悪感を刺激するため拒否反応が起きやすい
- 「〜らしい」「〜かもしれない」などの曖昧語尾（断言形式で書くこと）
- 100字超（就寝前は特に短さが優先）
- 「枕の向きは〜が良いとされています」などの解説口調

### 末尾問いかけ例（1つ選ぶ）
- 「今夜試してみた？明日の朝の気分、教えてね 🌙」
- 「やってみて、明日どうだったか教えてね。」
- 「明日の朝、違いを感じたらコメントで教えて 🌙」
"""
    elif pattern_id == "coconala_monitor":
        import random as _rnd_cm
        _now_month_cm = datetime.now(JST).month
        # Aモード: 躊躇・ハードル解消型 / Bモード(30%): 価格アンカー型（日常消費 or 機会コスト対比）
        _cm_hooks_base = [
            # 価格・ハードル型
            "「鑑定、気になってるけど8,000円は高い」と思っている人だけ読んで。",
            "「占いって高いんでしょ」と思ってる人に、1回だけ聞いてほしい話がある。",
            "1,000円なら失敗しても後悔しない。そう思える人だけ読んで。",
            # 躊躇・迷い型
            "龍脈命術の鑑定に興味はあるけど、いきなり申し込むのは…という人だけ読んで。",
            "「まず試してみたい」と思いながら動けていない人へ。",
            "何から聞けばいいかわからなくて動けていない人だけ読んで。",
            # 悩み別ターゲット型
            "仕事か恋愛、どちらかで「なんかうまくいかない」が続いてる人だけ読んで。",
            "「このままでいいのかな」という感覚が頭から離れない人へ。",
        ]
        _cm_hooks_anchor = [
            # 日常消費アンカー型（カフェ・ランチとの対比）
            "カフェラテ1杯分で、3ヶ月の方向感がわかる。それが1,000円モニターの話。",
            "ランチ1回より安い値段で、今の気の流れが読める選択肢がある。",
            "コンビニで1,000円使うより確実に残るものがある、という話をする。",
            # 機会コスト型（払わないことの損失）
            "向きを間違えたまま半年続けるコストと、1,000円。どちらが高いかは明白だと思う。",
            "「1,000円か…」と迷って動かなかった1年間のほうが、ずっと高くつく。",
            "1,000円を惜しんで、何年も同じ場所にいるのはもったいない。その話をする。",
        ]
        # 10-12月: seasonal urgency フックを30%確率で追加
        if _now_month_cm in (10, 11, 12) and _rnd_cm.random() < 0.3:
            _cm_hook = _rnd_cm.choice([
                "今年もこのまま終わりそうだな、と感じている人だけ読んで。",
                "年末が近づいてきたのに何も変わっていない気がする人へ。",
                "この秋、1つだけ動いてみたい人に伝えたいことがある。",
            ])
            _cm_mode = "A"
        elif _rnd_cm.random() < 0.3:
            # Bモード: 価格アンカー型
            _cm_hook = _rnd_cm.choice(_cm_hooks_anchor)
            _cm_mode = "B"
        else:
            _cm_hook = _rnd_cm.choice(_cm_hooks_base)
            _cm_mode = "A"

        if _cm_mode == "B":
            _cm_body_guide = """
### 構成（Bモード: 価格アンカー型）
1. 上記フックで始める（変更不可）
2. 価値の明示（1〜2行）: 「吉方位と気の流れのリーディング。どの方向が開いていて、どこに詰まりがあるか。方向感をつかむための1,000円。」
3. アンカーの補強（1行）: フックが日常消費比較なら「その値段で得られる見通しの話をする」、機会コスト型なら「1,000円払わない選択が、実は一番コストが高い」の方向で1文
4. 特別感（1行）: 「試してから本鑑定を考えればいい。それだけの価格に設定した。」
5. CTA（最終行）: 「▷ 1,000円モニターで試す {service_url}」"""
        else:
            _cm_body_guide = """
### 構成（Aモード: ハードル解消型）
1. 上記フックで始める（カリギュラ型・変更不可）
2. 不安の先出し解消（1行）: 「高い鑑定の前に、1,000円で試す入口がある。」
3. モニターの中身を1点に絞って明示（1〜2行）:
   「今の吉方位と気の流れをリーディングします。どの方向が開いていて、どこに詰まりがあるか。それだけ知るための価格です。」
4. 特別感のフレーミング（1行）: 「本鑑定の前にまず感触だけ確かめたい人のために作った価格。」
5. CTA（最終行）: 「▷ 1,000円モニターで試す {service_url}」"""

        pattern_extra = f"""
## ココナラモニター誘導型の追加ルール（140〜200字）

### フック（1行目・必須）
「{_cm_hook}」
{_cm_body_guide}

### 禁止
- セール感・「今だけ」「期間限定」などの虚偽urgency
- 高額鑑定との具体的な金額比較（「8,000円のところ」等）を本文で繰り返す
- 2投稿ツリーにする（単発1投稿で完結）
- 「吉方位リーディング（モニター）」の価格は1,000円。他の価格を書かない
"""

    elif pattern_id == "free_reading":
        pattern_extra = f"""
## 無料鑑定誘導型の追加ルール
- 鑑定ページURL（無料メニューあり）: {service_url}
- 構成: ① 読者の「気になるけど一歩踏み出せない」心理に共感する冒頭 → ② 無料メニューの存在と内容（生年月日だけで分かること）→ ③ 低コスト行動への誘導
- 「まずは無料から」「感触だけでも」「試してみて」など心理的ハードルを下げる言葉を使う
- 有料の押しつけは一切しない。「気になったら」スタンスを保つ
- 最後は「▷ 鑑定ページ（無料メニューあり）{service_url}」の形で添える
- 150〜250文字程度。1行目は「〜な人へ」「〜のままにしていない？」など共感型フックで始める

### 心理効果
- **フット・イン・ザ・ドア**: 「無料」という最小コストの行動から始め、鑑定体験を通じて有料サービスへ自然につなげる
- **損失回避**: 「無料なのにやらないのは損」という感覚が背中を押す
- **決断の単純化**: 「生年月日だけでOK」という具体的な簡単さが行動ハードルを下げる
"""
    elif pattern_id == "reply_magnet":
        import random as _rnd_rm
        _rm_mode = _rnd_rm.choice(["C", "C", "N", "A"])  # C=悩みを聞く型を多めに（12/28・12/30に大きく伸びた形。n=4と少ないので様子を見る）; Bモード廃止（低パフォーム）
        _rm_closing_variants = [
            f"できる限り全員に返信する。気軽に書いてみて 🔮",
            f"できる限り全員に返信するよ。コメント待ってる 🐉",
            f"全員に返信する。気になってたこと、ここで聞いてみて 🌙",
        ]
        _rm_closing = _rnd_rm.choice(_rm_closing_variants)
        _rm_upsell = _rnd_rm.random() < 0.3  # 30%確率でコメント後の誘導ヒント
        _rm_upsell_text = (
            "\n- 【任意・30%確率】返信の最後に「もっと詳しく知りたい方はプロフのリンクから」を自然に1行添えてもよい（押しつけNG。返信内容を丁寧に届けた後のみ）"
            if _rm_upsell else ""
        )
        pattern_extra = f"""
## 全員返信キャンペーン型の追加ルール（80〜120字）

### モード: {"A（吉方位返信型）" if _rm_mode == "A" else "B（気の状態診断型）" if _rm_mode == "B" else "C（お悩み受付型）"}

{"**Aモード（最強 ENG=51 R=15実績）**: 「星座か生年月日をコメントに書いてくれたら、今の吉方位を返信するよ」。低ハードルで参加しやすい。冒頭は「今の吉方位、知りたい人いる？」など軽い問いかけで始める。\n  ★ 禁止: 「恋愛の吉方位」テーマ（ENG=2 R=0 最低実績）。通常の吉方位・仕事運・金運テーマで書くこと。" if _rm_mode == "A" else "**Cモード（ENG=23 R=7実績）**: 「今悩んでいることをひとことコメントしてくれたら、龍脈命術の視点から返信するよ」。仕事・お金・タイミングなど何でもOK。冒頭は「今、気になってることある？」など広いフックで始める。\n  ★ 禁止: 恋愛特化の問いかけ（恋愛テーマはranking系との相性が良く、reply_magnetでは弱い）。"}

### 末尾CTA（必須）
「{_rm_closing}」

### 必須ルール
- 「できる限り全員に返信するよ」という言葉を必ず入れる（約束が参加率を上げる）
- URLは不要（コメント誘導に集中）
- 80〜120字。短く明快に
- コメントへのハードルを可能な限り下げる言葉を使う（「気軽に」「1行でOK」「絵文字だけでもいい」）{_rm_upsell_text}
"""
        if _rm_mode == "N":
            pattern_extra = f"""
## 全員返信キャンペーン型（番号で答える）の追加ルール（80〜120字）
- 冒頭は「今いちばん気になるのはどれ？」のような軽い問いかけ
- 選択肢は必ずこの3行: 「1 仕事」「2 恋愛」「3 お金」
- 「番号だけコメントしてくれたら、できる限り全員に返信するよ」を必ず入れる
- 末尾は「{_rm_closing}」、URLは入れない
"""
    elif pattern_id in ("emoji_comment", "type_quiz"):
        import random as _rnd_ec
        # type_quizはemoji_commentの3〜4択submode（パターン統合）
        # type_quizが指定された場合は必ず multi モード
        if pattern_id == "type_quiz":
            _ec_mode = "multi"
        else:
            # emoji_comment: 2択(binary)を高確率で選ぶ（実績R=7の最強フォーマット）
            _ec_mode = _rnd_ec.choice(["binary", "binary", "binary", "multi"])

        if _ec_mode == "binary":
            pattern_extra = """
## 絵文字コメント誘導型の追加ルール（2択モード）

### 設計原則
コメントへの障壁を限りなくゼロにする。絵文字1文字を置くだけでいい、という設計。

### 【最強公式】実績R=7の投稿はこれ一択
```
今、[感情A]の気持ちと、[感情B]の気持ち、どっちに近い？

[感情A・体感の描写] → [絵文字]
[感情B・体感の描写] → [絵文字]
```
実績最高例: 「今、動きたい気持ちと、なんか重い気持ち、どっちに近い？\n流れが来てる気がする → ✨\n梅雨みたいに気が重い → 🌧️」→ R=7（他は全てR=0）

**なぜこれが強いか**: 「今この瞬間の自分の感情・体感」を問うから。
NG例（R=0）: 「動く方位がある / 何から始めればいいか分からない」→ 行動選択肢は効果低い。

### 構成（60〜90字）
1. **問いかけ（1行）**: 「今、〇〇の気持ちと、〇〇の気持ち、どっちに近い？」— 必ず「今」を先頭に
2. **選択肢（2択）**: 各選択肢を「感情・体感の描写 → 絵文字」の形式で（行動ではなく感覚）
3. **余韻の締め（1行・省略可）**: 「どっちかな。」など穏やかな問いかけ

### 末尾の書き方（重要）
- OK: 「どっちかな。」「あなたはどっち？」「どちらに近い？」
- OK: 選択肢で終わらせて何も添えない（余白が自然にコメントを引き出す）
- NG: 「コメントして」「絵文字を置いて」などの直接的な行動指示

### 2択フォーマット（必須）
選択肢が3つ以上になるとコメント率が落ちる。必ず2択にする。

### 選択肢のテーマ例（毎回違うテーマを使うこと）
- 気の状態: 「整ってきた → 🔮」vs「詰まってる → 🌀」
- 行動意欲: 「動きたい → ✨」vs「止まってる → 🌙」
- 悩みの種類: 「仕事・キャリア → 🔥」vs「恋愛・人間関係 → 💧」
- 転機の感覚: 「転機が近い気がする → ⭐」vs「まだ底にいる気がする → 🌿」
- 季節×気の流れ: 「流れが変わってきた → 🌱」vs「なんか重い → 🌧️」
- 朝の調子: 「なんか今日いい感じ → ☀️」vs「エネルギー切れ → 💤」
- 決断のタイミング: 「もう決めた → 🔥」vs「もう少し待ちたい → 🌙」
- 今の住まい×気: 「今の場所が合ってる → 🌿」vs「なんかここじゃない感 → 🌀」
- 恋愛運の感覚: 「縁が来そうな予感 → 🌸」vs「縁が遠い感じ → 🌧️」
- 金運×行動: 「動いてお金を動かしたい → ✨」vs「まず整えてから → 🌿」

### 絵文字の選び方
絵文字は「その状態・感情を視覚的に翻訳したもの」を選ぶ。
2つの選択肢の絵文字は対になっていること（✨vs🌿、🔮vs🌀など）。
NG: 🔮 vs 🐉（どちらもブランドシンボルで対になっていない）

### 禁止
- 3択以上（コメント率が下がる）
- 鑑定URL・「コメントして」などの直接的な行動指示
"""
        else:  # multi モード（3〜4択・タイプ診断型）
            pattern_extra = """
## 絵文字コメント誘導型の追加ルール（タイプ診断モード・3〜4択）

### 設計原則
読者が自分のタイプを選ぶだけで参加できる自己診断型。
3〜4択で「自分はどのカテゴリか」を確認させることで自己分類欲求を刺激する。

### 構成（50〜100字）
1. **問いかけ（1行）**: 「今の自分、どのタイプ？」「あなたはどっちタイプ？」
2. **選択肢（3〜4択）**: 「A: 状況・感情 → 絵文字」の形式
3. **余韻の締め（1行）**: 「どれかな。」「どれに近い？」（省略可）

### テーマのバリエーション（毎回違うテーマを使う）
- 今の運気×行動パターン: A動く→🔥 / B整える→🌿 / C待つ→🌙 / D迷中→🌀
- 気の詰まり方: A仕事詰まり→📦 / B恋愛詰まり→💧 / C全部詰まり→🌀 / D意外と動いてる→✨
- 転機への姿勢: A絶対変える→🔥 / Bゆっくり→🌿 / Cサインを待つ→⭐ / Dまだ準備中→🌙
- 龍脈タイプ: A北の気（冷静判断）→🌙 / B南の気（直感行動）→🔥 / C東（新しい流れ）→✨ / D西（実りの時）→🌟
- 最近の自分: A上向き感→✨ / B変化の予感→⭐ / C停滞中→🌿 / D底打ち感→🌀

### 末尾の書き方
- OK: 「どれかな。」「どれに近い？」「あなたはどれ？」
- OK: 選択肢だけで終わらせて余白を作る
- NG: 「コメントして」などの直接的な行動指示

### 禁止
- 5択以上・鑑定URL・長い説明
"""

    elif pattern_id == "harm_revelation":
        import random as _rnd_hr
        # フック実績: 「普段は書かないことにしている」型 eng=56/39（高）、「今夜だけここに出す」型 eng=0×2（低 → 差し替え）
        _hr_hooks = [
            # 高実績: 「いつも書かない」宣言型（eng=56）
            "普段は投稿に書かないことにしている。でも今週だけ書く。",
            # 高実績: 「有料でしか話していない」型（eng=39）
            "本来は書くつもりがなかった龍脈命術の話を、今週だけ書く。",
            # 新規: 同じ秘密性を「週」単位で制度化
            "いつもは書かない龍脈命術の見方を、この週だけここに出す。",
            "普段は投稿しない話をする。今週だけここに書く。",
        ]
        _hr_topics = [
            ("停滞の本当の原因", "頑張り方じゃなく、向いている方向の問題。その見極め方。"),
            ("動けないときに知ってほしいこと", "動けない理由は意志ではなく環境の気の停滞だということ。"),
            ("運気が下がる前に出るサイン", "龍脈命術で注意して見る、停滞の前に現れる小さな変化。"),
            ("転機を見逃す人の共通点", "気の流れが変わる瞬間に気づけない理由と、気づく方法。"),
        ]
        _hr_hook = _rnd_hr.choice(_hr_hooks)
        _hr_topic, _hr_angle = _rnd_hr.choice(_hr_topics)
        # HARMシード: 読者の痛みを具体的に設定（外在化テーマと連動）
        _hr_harm_data = knowledge.get("harm", {})
        _hr_harm_keys = [k for k in _hr_harm_data if not k.startswith("_")]
        if _hr_harm_keys:
            _hr_harm_cat = _rnd_hr.choice(_hr_harm_keys)
            _hr_harm_info = _hr_harm_data.get(_hr_harm_cat, {})
            _hr_harm_pains = _hr_harm_info.get("pains", [])
            _hr_harm_seed = _rnd_hr.choice(_hr_harm_pains) if _hr_harm_pains else ""
            _hr_harm_label = _hr_harm_info.get("label", "")
            _hr_pain_theme_hint = _hr_harm_info.get("theme_hint", "")
        else:
            _hr_harm_seed = ""
            _hr_harm_label = ""
            _hr_pain_theme_hint = ""
        # Coconala 2 : LINE 1 の比率でCTAを切り替え（ococナラメイン戦略）
        _hr_count_data = load_json(HARM_REVELATION_COUNT_FILE, default={"count": 0})
        _hr_count = _hr_count_data.get("count", 0)
        _line_url_hr = knowledge.get("profile", {}).get("line_url", "https://lin.ee/TJg5dru")
        if _hr_count % 3 == 0:
            # 3回に1回 → LINE
            _hr_ctas = [
                f"まず話したい方はLINEへ（無料）。\n▷ {_line_url_hr}",
                f"続きが気になる方、LINEで話しましょう。\n▷ {_line_url_hr}",
                f"自分の状況を確かめたい方 → {_line_url_hr}",
            ]
        else:
            # 3回に2回 → Coconala（モニター1,000円を入口として明示）
            _hr_ctas = [
                f"まず1,000円モニターで試してほしい。\n▷ {service_url}",
                f"「試してみたい」という方は、1,000円のモニターがある。\n▷ {service_url}",
                f"自分の方位を確かめたい方、まずモニター（1,000円）から → {service_url}",
            ]
        _hr_cta = _rnd_hr.choice(_hr_ctas)
        save_json(HARM_REVELATION_COUNT_FILE, {"count": _hr_count + 1})
        pattern_extra = f"""
## プレミアム開示型ツリー（3投稿）の追加ルール（有料内容の限定公開）

### 重要：出力形式
以下の形式で3つの投稿テキストをJSON配列として出力すること：
["1投稿目", "2投稿目", "3投稿目"]

### 今回の設定
- 開示フック: {_hr_hook}
- トピック: {_hr_topic}
- 展開の角度: {_hr_angle}
- CTA: {_hr_cta}

### 今回のHARMシード（外在化の方向性・必須）
読者の痛みカテゴリ: {_hr_harm_label}（{_hr_pain_theme_hint}）
具体的な痛み: 「{_hr_harm_seed}」
→ 1投稿目のフックでこの痛みを間接的に刺すこと（「頑張っているのに変わらない」「同じパターンを繰り返す」など身体感覚レベルで）。
→ 2投稿目の核心開示で「この痛みの原因は意志・才能の問題ではなく、向き・気の流れにある」という外在化フレームを必ず入れること。

### 各投稿の構成

**1投稿目（宣言＋テーマ投下）90〜120字**
目的: 「これは普通の投稿じゃない」と伝え、次への期待を作る

★ 最高実績構造（ENG=64）:
「♑山羊座の方へ、今夜だけ書く。龍脈命術で大事にしている見方がある。普段の投稿には書いてこなかった話だ。テーマは「なぜ動けないのか」。意志の問題じゃない。止まっている理由は──気の向きにある。」

この構造を必ず守る:
1. 開示フック: {_hr_hook}（冒頭・限定感が命）
2. 「龍脈命術で大事にしている見方がある。」または類似の限定感
3. テーマを「」で囲んで明示: 「テーマは「{_hr_topic}」。」
4. 一般的な誤解への反論1行: 「意志の問題じゃない。」「努力が足りないわけじゃない。」「才能の問題じゃない。」
5. em dash引きで締め: 「止まっている理由は──気の向きにある。」「転機を見逃す理由は──方位にある。」

禁止: 「続けます。」「次に話します。」「次で説明します。」

**2投稿目（核心の開示）130〜180字**
目的: 「ここまで書くのか」と感じさせる密度
- 「前置きなしに即、核心を書く」スタンスで
- {_hr_angle}
- 「龍脈命術ではこう見る」という形で具体性を出す（実績や人数は書かない）
- 方位・気・空間の問題として具体的に語る（「どの方向」「どの場所」レベル）
- 締めは余韻を残す: 「これを知ってしまうと、止まっていた理由がわかる。」など

**3投稿目（余韻＋CTA）80〜110字**
目的: 「自分の状況を確かめたい」という行動意欲を生む
- 「知ってしまった以上、気づかなかったふりはできない。」などの余韻1行
- {_hr_cta}

### 禁止事項
- 投稿1・2で答えを出しきらない（引きの緊張感を保つ）
- 「続けます。」「次で話します。」などの内容ヒントのない移行文
- 表面的・抽象的な話（「心が大事」「前向きに」レベルは禁止）

### 心理効果
- 内部情報の解放: 「本来は非公開」という前提が情報の価値を2〜3倍に高める
- ツァイガルニク効果: 3投稿に渡って「未完」が続くことで読了衝動が増す
- 互恵性: 有料で話す内容を無料で出すことへの申し訳なさがCTAクリックを生む
"""

    elif pattern_id == "ichi_gon":
        import random as _rnd_ichigon
        # inner_conflict ENG=120(最高実績), story_hook ENG=85 → 高ENGモードを優先
        _ichigon_mode = _rnd_ichigon.choice([
            "inner_conflict", "inner_conflict", "inner_conflict",
            "story_hook", "story_hook",
            "standard"
        ])

        if _ichigon_mode == "inner_conflict":
            pattern_extra = """
## 一言型（内部葛藤型・最高実績モード）の追加ルール

### 目的: エンゲージメント最大化（ENG=120 全ichi_gonモード中1位）
実績TOP: 「仕事を辞めたい。でも「ここで辞めたら負け」という声がある。どっちが自分の本当の気持ちなんだろう、と思い始めたとき——それが、転機のサインだ。」 → eng=120
実績2位: 「3年間、頑張り方は正しかった。でも、向きが少しだけズレていた。」→ eng=103（具体的な年数で「自分のことだ」と感じさせる）

### 構成（120〜180字）
1. **冒頭（1〜2行）**: 2つの相反する内なる声を「〜したい」「でも〜」で対比させる
   - 「仕事を辞めたい。でも「ここで辞めたら負け」という声がある。」
   - 「このままじゃいけない。でも「変えたら後悔するかも」という声がある。」
   - 「動きたい。でも「また失敗するかも」という声がある。」
2. **問いかけ1行**: 「どっちが自分の本当の気持ちなんだろう、と思い始めたとき——」（em dash「——」で引っ張る）
3. **転換・断言1行**: 「それが、転機のサインだ。」「そのとき、龍脈命術で方位を整えると気が動き始める。」
4. **任意（星座言及）**: zodiac_boostで指定された星座を自然に埋め込む（「♏蠍座のあなたが今それを感じているなら——」など）

### 内部葛藤テーマ（毎回変える）
- 仕事・キャリア: 「辞めたい vs ここで辞めたら負け」「頑張りたい vs もう限界かも」「3年も4年も続けてきた vs これで正しいのかわからない」
- 変化・行動: 「動きたい vs また失敗するかも」「変えたい vs 今は動くタイミングじゃない」
- 人間関係: 「離れたい vs 捨てたら後悔するかも」「伝えたい vs 言っても変わらない」
- 場所・移動: 「引っ越したい vs 今の場所に縛られている」
- 時間・焦り（10〜12月向け）: 「今年中に動きたい vs もう時間がない」「今年もこのままで終わるのか vs 来年こそ変わる」

**具体的な年数・期間を必ず含める（説得力が大幅に上がる）**
悪い例: 「頑張ってきた。でも変わらない。」
良い例: 「3年間、頑張り方は正しかった。でも、向きが少しだけズレていた。」→ ENG=103（最高実績）
→ 「〇年間」「〇ヶ月」という具体数字が「自分のことだ」という認識を生む

### 禁止
- 3つ以上の葛藤を列挙する（二項対立の鋭さが命）
- 「龍脈命術とは〜」という説明から入る
- 問いかけなしで断言だけで終わる

### 心理効果
- **ミラー効果**: 読者の内なる声を代弁することで「自分のことを言われている」感覚が生まれる
- **共鳴→転換**: 葛藤の共鳴から転機の断言へ、感情の流れが完結する
- **保存・シェア**: 「自分の気持ちを言語化してくれた」と感じると引用RTやスクショが起きやすい
"""
        elif _ichigon_mode == "ultra_short":
            pattern_extra = """
## 一言型（超短文・発見特化モード）の追加ルール

### 目的: views の最大化（Threadsアルゴリズムの発見タブへの露出）
実績: 30字投稿で1167 views（全パターン中トップクラス）

### ルール（厳守）
- **20〜40文字のみ**（1〜2行・絶対超えない）
- 末尾の問いかけ・CTAは一切不要。余白こそが力。
- 説明・理由・補足を一切入れない。1つの断言だけで完結させる。

### 高パフォーマンスの構造
「[場所/もの] は、[本質的な定義]。\n[短い結論]。」

高実績例:
- 「寝室は、運気の充電器。\n枕の向きひとつで、朝の流れが変わる。」（30字・1167 views）
- 「今週の運気、星座じゃなくて「流れ」で見てほしい。\n向かい風の週こそ、方位を整えるだけで景色が変わるよ。」（52字・545 views）

### テーマ（毎回変えること）
- 場所・空間の気（寝室・玄関・窓・方位）
- 時間・タイミング（今週・転機・波）
- 感覚・直感（違和感・止まった感覚）
- 縁・人間関係

### 心理効果
- **完結効果**: 短文ほどスクロールなしに完読される → アルゴリズム的に「完読率」が高い
- **余白効果**: 短いほど読者の解釈空間が広がり「自分への言葉」になる
"""
        elif _ichigon_mode == "story_hook":
            pattern_extra = """
## 一言型（見立てフックモード）の追加ルール

### 構成（150〜220字）
1. **冒頭（1行）**: zodiac_boost で指定された星座を必ず使い「[星座マーク][星座名]の方へ。」
2. **フック1行**: 「方位がずれていると、努力は空回りしやすい。」のような龍脈命術の見立て
3. **見立て（3〜5行）**: その星座が陥りやすい状況を「〜しやすい」「〜かもしれない」の形で描く。
   「龍脈命術で見ると〜」と原因を示し、続きが気になる形で止める
4. **末尾（任意・60%確率）**: 「当てはまる人、いる？」などの自然な問いかけ

### 禁止
- 体験談・鑑定エピソード・人数の実績
- 知識説明型（「龍脈命術とは〜」）、星座なしの汎用文
- 「今週」「今夜」などの時事表現
"""
        else:  # standard mode
            pattern_extra = """
## 一言型（標準モード）の追加ルール
- 1〜3行の断言型短文（60〜100文字）
- **必須**: zodiac_boostで指定された星座を冒頭に入れること（星座なしはeng 5.5 → 星座ありの38%）
- pop_shortと異なり、**占術的・抽象的な断言・名言風**にする（具体的な生活ヒントではない）
- 1行目だけで「何かが変わる気がする」と思わせる言葉の密度にする
- 説明しすぎない。余白が読者の想像力を引き出す
- **必ず最後の1行**に「うなずいた人、いる？」「わかる？」「これ、あなたのこと？」など自然な問いかけを添える（命令形NG）
- **禁止**: 知識説明型（「方位の吉凶とは」「龍脈命術の仕組み」）→ avg_eng 2以下

### テーマを毎回ローテーションすること（同じテーマを連続使用しない）
- 停滞・空回り（「動いているのに前に進まない感覚」）
- 転機・動き出し（「変わる前の静けさ」「動けるタイミング」）
- 方位・場所の気（「いる場所が変わると、自分も変わる」）
- 判断・タイミング（「今じゃない感覚は当たっていることが多い」）
- 仕事・キャリア（「停滞を実力のせいにしない」）
- 変化の前兆（「違和感はサインだ」）

### 心理効果
- **アンカリング**: 断言口調（「〜だ」「〜に動く」）が「真実」として脳に刻まれやすい
- **余白効果**: 短いほど読者が自分なりの解釈で補完し「自分に向けられた言葉」に変換される
- **完結効果**: 1〜3行で完結した文は記憶に残りやすく、スクショ・保存されやすい
"""
    elif pattern_id == "shigure_voice":
        import random as _rnd_sv
        # discovery型が最強（ENG=13 V=817 vs confession/question avg=7-11）
        # 「普段は外に出さない話をする」「鑑定でしか話していないことを、今週だけここに書く」が強い
        _sv_mode = _rnd_sv.choice(["discovery", "discovery", "discovery", "confession"])
        _sv_guide = {
            "discovery":  "「普段は投稿しない話をする。」「ここだけの話。」のように始める開示型。龍脈命術の考え方（向き・気の流れ）を、時雨の視点で1つ深く語る。鑑定経験・人数の実績は書かない。",
            "confession": "「正直に言うと」「ずっと言いたかったけど」から始まる本音告白型。占い師として感じていること・信じてもらえない時の本音・龍脈命術に出会った経緯・懐疑的な人に向けて伝えたいこと。時雨のキャラクターへの信頼感を作る。弱さや迷いも正直に書いていい。",
        }[_sv_mode]
        pattern_extra = f"""
## 占術家の正直語り型の追加ルール

### 今回のモード: {_sv_mode}
{_sv_guide}

### 共通設計原則
- 「時雨」としての一人称視点を徹底する（「私は〜」「龍脈命術では〜」「正直に言うと〜」）
- アドバイスでも教育でもなく「観察と本音の共有」スタンス
- 龍脈命術の名前を必ず入れる
- 押しつけ・強制・脅迫的表現は禁止

### 構成（150〜220字）
1. **個人的な出だし（1〜2行）**: 「正直に言うと。」「1000人以上鑑定してわかったこと。」「一つ聞いてもいい？」
2. **核心（3〜4行）**: 発見・本音・問い。具体的で地に足のついた内容。抽象論は避ける
3. **締め（1行）**: 「これ、しっくりきた？」「当てはまる人いる？」「どっちに近い？コメントで教えて」

### 禁止
- 鑑定URLを入れる（信頼醸成目的なのでCTAは不要。つけるとしてもほのめかす程度）
- 根拠のない断言（「必ず変わる」「100%」）
- 「みなさん」「皆様」などの書き言葉（時雨の語りはカジュアルな一人称）
"""

    elif pattern_id == "harm_cta":
        import random as _rnd_harm
        harm_data = knowledge.get("harm", {})
        cta_action = f"▷ まず無料鑑定から {service_url}"

        # カテゴリ選択
        harm_cat = (extra_hint or {}).get("harm_category")
        harm_keys = [k for k in harm_data if not k.startswith("_")]
        if not harm_cat or harm_cat not in harm_data:
            harm_cat = _rnd_harm.choice(harm_keys) if harm_keys else ""
        cat = harm_data.get(harm_cat, {})
        cat_label = cat.get("label", harm_cat)
        pains = cat.get("pains", [])
        sample_pains = _rnd_harm.sample(pains, min(3, len(pains))) if pains else []
        pains_text = "\n".join(f"  - 「{p}」" for p in sample_pains) if sample_pains else "（ペインデータなし）"

        # ペルソナ取得
        persona_tags = cat.get("persona_tags", [])
        all_personas = knowledge.get("personas", [])
        matched = [p for p in all_personas if any(t in p.get("tags", []) for t in persona_tags)]
        persona = (extra_hint or {}).get("persona")
        if not persona and matched:
            persona = _rnd_harm.choice(matched)
        if persona:
            persona_block = (
                f"年齢・職業: {persona.get('age')}歳・{persona.get('occupation')}\n"
                f"悩み: {persona.get('struggle', '')[:120]}\n"
                f"龍脈的原因: {persona.get('revelation', '')[:120]}\n"
                "（これは想定の読者像。実在の客や実例として書かない）"
            )
        else:
            persona_block = "（ペルソナなし：よくある悩みとして書く）"

        # サブパターンをランダム選択: A=HARM法則型 / B=年数刺し型 / C=比較痛み型 / D=ペルソナ実録型
        _sub = _rnd_harm.choice(["A", "B", "C", "D"])
        _years_opts = ["1年以上", "2年近く", "3年以上", "4〜5年", "5年近く", "何年も"]
        _years = _rnd_harm.choice(_years_opts)

        # ── 共通: ツリー出力フォーマット ──
        _tree_header = f"""
### 重要：出力形式
以下の形式で2つの投稿テキストをJSON配列として出力すること：
["1投稿目", "2投稿目"]

【リンク配置ルール】1投稿目にURLを絶対に含めない。URLは2投稿目のみ。
1投稿目はリンクなしで拡散→2投稿目でCTA。これが最大のインプレッション戦略。

**2投稿目（共通・100〜130字）**
1. 希望の断言（1行）: 「向きがわかれば、動ける。」「あなたにも合う方位がある。」など
2. CTA（1〜2行）: {cta_action}

**1投稿目の末尾（引き・言いかけて止める型）**:
内容をほぼ言い切った上で、行動への橋渡しとなる一文で締める
例: 「方位でこれは変わる。」「向きが変われば、流れも変わる。」
例: 「意志の問題じゃなかった。」「気の流れが変われば──動ける。」
禁止: 「続けます。」「次に話します。」
"""

        if _sub == "A":
            pattern_extra = f"""
## 痛みCTA型ツリー — Aパターン（HARM法則型）
{_tree_header}
### 今回のHARMカテゴリ: {cat_label}
読者が抱えている痛みの例：
{pains_text}

### 参照ペルソナ
{persona_block}

### 1投稿目の構成（180〜230字・URLなし）
1. スクロール停止フック（1行）: 「〜の人へ」「正直に言う。〜」「ぶっちゃけ〜」から選ぶ
2. 痛みの受け止め（1行）: 「意志が弱いんじゃない」「あなたのせいじゃないかもしれない」
3. 龍脈命術的原因（2〜3行）: 方位・気の流れで具体的に。ペルソナの revelation を参考に
4. 引き（1行）: 「向きが変われば、流れも変わる。」

### 禁止
- 1投稿目にURLを含める / 根拠のない励まし / 4行超の一段落
"""
        elif _sub == "B":
            pattern_extra = f"""
## 痛みCTA型ツリー — Bパターン（年数刺し型）
{_tree_header}
### 今回の年数指定: {_years}
冒頭は「同じ悩みを{_years}繰り返している人に、正直に言う。」で始めること。

### 参照ペルソナ（{_years}繰り返している読者像として参考にする）
{persona_block}

### 1投稿目の構成（190〜240字・URLなし）
1. 年数フック（1行）: 「同じ悩みを{_years}繰り返している人に、正直に言う。」
2. 否定（1行）: 「努力が足りないじゃない。運が悪いでもない。」
3. よくある状況の描写（1〜2行）: 読者の悩みと原因の見立て（実例として語らない）
4. 龍脈命術的原因（1〜2行）: 「動いている方向が気の流れと逆だった。」
5. 引き（1行）: 「向きが変われば、流れも変わる。」

### 禁止
- 1投稿目にURLを含める / ペルソナの個人情報を特定できる形で記載
"""
        elif _sub == "C":
            pattern_extra = f"""
## 痛みCTA型ツリー — Cパターン（比較痛み型）
{_tree_header}
### 比較シチュエーション（毎回変える）
「仕事・昇進」「恋愛・結婚」「収入・お金」「転職成功」「起業・副業」など

### 今回のHARMカテゴリ参考
{pains_text}

### 1投稿目の構成（180〜230字・URLなし）
1. フック（1行）: 「「なんであの人だけ〇〇なんだろう」」（読者の内言カギカッコ）
2. 受け止め（1〜2行）: 「その感覚を持ったことある人へ。嫉妬の後の自己嫌悪、よくわかる。」
3. 外在化（2〜3行）: 「差は才能じゃなく、気の流れに乗れているかどうか」
4. 引き（1行）: 「あなたにも、合う流れがある。」「方位でこれは変わる。」

### 禁止
- 1投稿目にURLを含める / 嫉妬を煽る / 自己嫌悪を悪化させる表現
"""
        else:  # D: ペルソナ実録型
            _d_emotion_hooks = [
                "最終面接だけ、なぜか通らない。",
                "仕事を変えても、同じ壁にぶつかる。",
                "3年付き合って、また別れた。",
                "頑張っているのに、なぜか止まっている。",
                "引越したのに、状況が変わらなかった。",
            ]
            _d_hook = _rnd_harm.choice(_d_emotion_hooks)
            pattern_extra = f"""
## 痛みCTA型ツリー — Dパターン（ペルソナ実録型）
{_tree_header}
### 今回のHARMカテゴリ: {cat_label}
### 参照ペルソナ
{persona_block}

### 冒頭感情フレーズ（1行目に使う）
{_d_hook}

### 1投稿目の構成（200〜270字・URLなし）
1. 感情フック（1行）: {_d_hook}
2. 鑑定導入（1行）: 「先日、〜の方を鑑定しました」（ペルソナを匿名で紹介）
3. 悩みの描写（1〜2行）: 参照ペルソナの具体的な苦しさ。名前・個人情報は出さない
4. 鑑定の発見（1行）: 「原因は〇〇でした」（龍脈命術的な原因を一言で）
5. 変化（1行）: ペルソナの行動と変化を一文で
6. 引き（1行）: 「〇〇のせいじゃなかった。〇〇だっただけ。」

### 禁止
- 1投稿目にURLを含める / 個人特定できる情報 / 「人生が変わった」「奇跡」などの大げさな言葉
"""

    elif pattern_id == "kotodama_rank":
        import random as _rnd_kr
        _kr_emoji_set = ["🌟", "🔮", "🐉", "⭐", "🌙"]
        _kr_emoji = _rnd_kr.choice(_kr_emoji_set)
        _kr_cta_variants = [
            f"刺さった人だけ受け取って。\n自分の星座の言霊、届いた人は「{_kr_emoji}」置いてって。",
            f"気づいた人、「{_kr_emoji}」置いてって。\n同じ星座の人にも送ってみて。",
            f"自分の星座に刺さったら、「{_kr_emoji}」そっと置いてって。",
            f"自分の星座の言葉が来た人、「{_kr_emoji}」置いてみて。同じ星座の人に送ってもいい。",
            f"刺さった人は「{_kr_emoji}」を。気になった人に転送してみて。",
        ]
        _kr_cta = _rnd_kr.choice(_kr_cta_variants)
        # ランキングのテーマを毎回変える（最高実績テーマを重点的に）
        _kr_theme_candidates = [
            "方位が開く言葉",             # avg=192.6 全テーマ中ダントツ1位 → 5枠
            "方位が開く言葉",
            "方位が開く言葉",
            "方位が開く言葉",
            "方位が開く言葉",
            "方位の吉凶が決まる仕組み",   # avg=126.9 2位 → 2枠
            "方位の吉凶が決まる仕組み",
            "転換の言霊",                 # avg=56.5 実績 → 2枠
            "転換の言霊",
            "転機のサイン｜同じ場所でループする人への言霊",  # ENG=151実績 pain-point
            "同じ悩みを繰り返す人への言霊",
        ]
        _kr_rank_theme = _rnd_kr.choice(_kr_theme_candidates)
        # 1〜3位星座をランダム化（同じ顔ぶれが上位に固定されるのを防ぐ）
        # ※ eng=526実績「向きを変えた瞬間、気の扉が開く」を3枠に増やして重点活用
        _kr_top_candidates = [
            ("いて座",   "「向きを変えた瞬間、気の扉が開く」"),      # eng=526 歴代最高 × 3枠
            ("いて座",   "「向きを変えた瞬間、気の扉が開く」"),
            ("いて座",   "「向きを変えた瞬間、気の扉が開く」"),
            ("いて座",   "「宿命の向きが整ったとき、気が一気に動く」"),
            ("いて座",   "「遠くへ向かう気が、今の流れを一変させる」"),
            ("みずがめ座","「流れに乗る前に、方位を整える」"),        # eng=311実績
            ("みずがめ座","「独自の向きに気を整えると、流れが変わる」"),
            ("みずがめ座","「鏡の向きを整えると、気の反射が変わる」"),
            ("てんびん座","「気の流れが、私の背中を押している」"),    # eng=311実績
            ("てんびん座","「受け取る準備が整ったとき、気が動き始める」"),
            ("てんびん座","「バランスの向きが合った瞬間、気が安定する」"),
            ("さそり座", "「深く潜った分だけ、気の力が強まる」"),
            ("さそり座", "「本質に向かうとき、方位の力が最大化する」"),
            ("うお座",   "「流れに逆らわず、向きだけを整える」"),
            ("おひつじ座","「踏み出す向きを変えたとき、道が開く」"),
            ("しし座",   "「輝こうとする方向に、気は集まる」"),
            ("やぎ座",   "「積み上げた先に向きを整えると、気が実る」"),
            ("ふたご座", "「情報の向きを整えると、縁が動き出す」"),
            ("かに座",   "「守る場所の気が整ったとき、縁が流れ込む」"),
            ("おうし座", "「根を張る方向が合うと、気が安定して動く」"),
        ]
        _kr_pool = list(_kr_top_candidates)
        _rnd_kr.shuffle(_kr_pool)
        _kr_top1_zodiac, _kr_top1_phrase = _kr_pool[0]
        _kr_top2_zodiac, _kr_top2_phrase = _kr_pool[1]
        _kr_top3_zodiac, _kr_top3_phrase = _kr_pool[2]
        # HARMシード: 言霊フレーズの自分事化精度を向上させる
        _kr_harm_data = knowledge.get("harm", {})
        _kr_harm_keys = [k for k in _kr_harm_data if not k.startswith("_")]
        if _kr_harm_keys:
            _kr_harm_cat = _rnd_kr.choice(_kr_harm_keys)
            _kr_harm_info = _kr_harm_data.get(_kr_harm_cat, {})
            _kr_harm_pains = _kr_harm_info.get("pains", [])
            _kr_harm_seed = _rnd_kr.choice(_kr_harm_pains) if _kr_harm_pains else ""
            _kr_harm_label = _kr_harm_info.get("label", "")
        else:
            _kr_harm_seed = ""
            _kr_harm_label = ""
        pattern_extra = f"""
## 龍脈言霊ランキング型の追加ルール

### 構成（必須）
1. 冒頭フック（1行）: 「♈♉♊♋♌♍♎♏♐♑♒♓ 気づいた方だけ受け取ってください。」の形式で始める。**先頭に12星座の記号を並べること（必須）。**
2. ランキングタイトル（1行）: 「【保存版｜今週の龍脈言霊ランキング｜{_kr_rank_theme}】」または「【今週の龍脈言霊ランキング｜{_kr_rank_theme}】」のどちらか（「保存版｜」は50%の確率で付ける）
   ⚠️ **「今週の」は絶対に変えない。「今月の」「今日の」「今旬の」などへの変更禁止。必ず「今週の」を使うこと。**
   ※ 土曜・日曜の投稿のみ例外として「今週末の」も可（eng=311実績あり）。平日は「今週の」を使うこと。
3. ランキング本体（全12星座を必ず全部含める）: 🥇🥈🥉🏅を1〜4位に使い、以下は「第◯位」
   - 各星座に「向き・方位・気の流れ」を使った15〜25文字の言霊フレーズ
   - **今回の1位**: {_kr_top1_zodiac} → 🥇第1位　{_kr_top1_zodiac}{_kr_top1_phrase}
   - **今回の2位**: {_kr_top2_zodiac} → 🥈第2位　{_kr_top2_zodiac}{_kr_top2_phrase}
   - **今回の3位**: {_kr_top3_zodiac} → 🥉第3位　{_kr_top3_zodiac}{_kr_top3_phrase}
   - 4〜12位は残り9星座を龍脈命術的根拠でランク付けする
4. 締めemoji CTA（2〜3行）:
{_kr_cta}

### テーマ「{_kr_rank_theme}」で書く際の指針
- 「方位の吉凶が決まる仕組み」: 各星座がなぜその位置になるか、龍脈命術の「気の向き」で説明する。専門性が高いほど保存・シェアが増える。
- 「方位が開く言葉」: 実際に方位を動かした人が発した・受け取った言葉。臨場感を出す。
- その他のテーマ: 各星座の特性と「気の流れ・方位」を結びつけた言霊フレーズ。

### 言霊フレーズの作り方（必須）
- 「方位」「向き」「気」「流れ」「扉」「動き」「受け取る」「届く」などの龍脈命術ワードを使う
- 各星座の特性に合った言葉選び（牡羊=スタート、天秤=バランス、魚=受容など）
- 抽象的すぎず、「読んだ瞬間にうなずける」具体感
- 12星座すべてに違うフレーズ。同じ言葉の使いまわしNG

### 実績TOP投稿のフレーズ例（参考）
- いて座「宿命の向きが整ったとき、気が一気に動く」(eng=107, 歴代最高)
- いて座「遠くへ向かう気が、今の流れを一変させる」(eng=86, 2位)
- みずがめ座「鏡の向きを整えると、気の反射が変わる」(eng=57)
- てんびん座「住む場所の気が、私の流れを決めている」
- ふたご座「手放す方向を変えると、入ってくるものが変わる」

### HARMシード（言霊の自分事化精度・必須）
今回の読者の深層痛み: {_kr_harm_label}「{_kr_harm_seed}」
→ この痛みを持つ人が「自分の星座のフレーズが刺さる」と感じるよう、複数の言霊フレーズにこの痛みの解決・外在化・希望の視点を込めること。
→ 特にTOP3フレーズに「頑張り・意志の問題ではなく、向きの問題」という外在化の視点を含めること。

### 文字数
全体で350〜450字（ランキング数で調整）

### 禁止
- URLを入れない（reach→engage系）
- 「必ず変わる」「保証します」などの断言
- 星座フレーズの重複・コピー
- 「今週」「今夜」など時事表現をCTAに入れない（投稿が古くなっても機能するように）
"""

    elif pattern_id == "lucky_combo":
        import random as _rnd_combo
        # 手放しテーマは実績eng=102（最高）→ 3倍の出現確率で重点投入
        _combo_themes = {
            "手放し_a": {
                "intro": "重荷を下ろした人から、順番が巡ってきます。",
                "rank_label": "手放しの流れが今月最も強く届く",
                "closing": "欠けていく月が、あなたの余分を削ぎ落とす頃。「軽くなった器に、次が入る」。",
                "cta_emoji": "⭐",
                "cta_text": "を置いた人から、抱えてきた重さが少しずつ抜けてくといいな🌌",
            },
            "手放し_b": {
                "intro": "手放せた分だけ、気の流れが変わり始める。",
                "rank_label": "今、手放しの気が最も届きやすい",
                "closing": "龍脈命術では、手放しは「空間を作ること」——器が空いた人から、次が流れ込む。",
                "cta_emoji": "🌿",
                "cta_text": "を置いた人から、溜まってた重さ、少しずつ流れてくといいな",
            },
            "手放し_c": {
                "intro": "止まっている気は、手放しで動き始める。",
                "rank_label": "手放しで流れが変わる気が最も強まる",
                "closing": "方位の気は「詰まった場所」には流れない。手放した瞬間から、新しい流れが入ってくる。",
                "cta_emoji": "🌙",
                "cta_text": "を置いた人から、つかえてたもの、静かに溶けてくといいな🌌",
            },
            "金運": {
                "intro": "豊かさの流れが、あなたの方向へ動き始める組み合わせ。",
                "rank_label": "金運の気が今月最も強く集まる",
                "closing": "龍脈命術では、生まれた月と星座の気が重なるとき方位の力が2倍になる。",
                "cta_emoji": "💰",
                "cta_text": "を置いた人から、止まってた豊かさの流れが動き始めるといいな",
            },
            "縁・恋愛": {
                "intro": "止まっていたご縁が、動き始める組み合わせ。",
                "rank_label": "ご縁の気が今月最も強く流れ込む",
                "closing": "龍脈命術で見ると、生まれ月と星座の気が重なる配置に縁の流れが集まりやすい。",
                "cta_emoji": "🌙",
                "cta_text": "を置いた人から、止まってたご縁に新しい流れが入るといいな",
            },
            "天職": {
                "intro": "天職の気配が最も強く引き寄せられる組み合わせ。",
                "rank_label": "天職・仕事運の気が今月最も集まる",
                "closing": "龍脈命術では「仕事が合わない」は能力ではなく気の向きの問題。生まれ月×星座でその向きが読める。",
                "cta_emoji": "🐉",
                "cta_text": "を置いた人から、今の仕事に新しい展開が入ってくるといいな",
            },
        }
        # 手放し3テーマに3倍の重みをかけた選択
        _combo_keys_weighted = (
            ["手放し_a", "手放し_a", "手放し_b", "手放し_b", "手放し_c", "手放し_c",
             "金運", "縁・恋愛", "天職"]
        )
        _theme_key = _rnd_combo.choice(_combo_keys_weighted)
        _th = _combo_themes[_theme_key]
        _theme_display = _theme_key.split("_")[0]  # "手放し_a" → "手放し"

        # テーマ別感情フック（全テーマに設定 → ENG底上げ）
        _theme_hooks = {
            "手放し": [
                "今、何かを溜め込んでいませんか。",
                "最近、気の流れが滞っていると感じていませんか。",
                "「頑張っているのに動けない」——それは気の詰まりかもしれません。",
                "秋が深まるとき、余分なものが自然と剥がれ落ちていく。",
                "重くなったな、と気づいたら——手放しの季節かもしれない。",
                "",  # hookなし（20%の確率）
            ],
            "金運": [
                "努力が数字に変わらない、と感じていませんか。",
                "「こんなに動いているのに、なぜ増えないのか」——気の向きの問題かもしれない。",
                "豊かさは、方向が整った人のところに流れていく。",
                "",
            ],
            "縁・恋愛": [
                "ご縁というのは、向かう方向が整ったとき、向こうから来る。",
                "出会いが止まっていると感じる季節、それは気の詰まりのサインかもしれない。",
                "止まっていたものが、秋分を境に動き始める人がいる。",
                "",
            ],
            "天職": [
                "「仕事が合わない気がする」——それは能力の問題じゃない、向きの問題だ。",
                "やりがいが見えなくなってきた、と感じているなら——気の向きを変える時期かもしれない。",
                "天職は探すものじゃなく、気が整ったとき引き寄せられるもの。",
                "",
            ],
        }
        _hook_candidates = _theme_hooks.get(_theme_display, [""])
        _hook = _rnd_combo.choice(_hook_candidates)
        _hook_line = f"\n{_hook}\n" if _hook else "\n"

        pattern_extra = f"""
## 生まれ月×星座ランキング型の必須構造

### テーマ: {_theme_display}
### 感情フック（冒頭任意追加）: {_hook if _hook else "なし（introから直接始める）"}

### 構成（厳守）
1. 感情フック（任意1行）: {_hook if _hook else "省略してintroから始める"}
2. テーマ導入（1行）: 「{_th['intro']}」の形式で書く。**先頭または2行目までに「星座」または「♈〜♓」などの星座記号を必ず含めること。**
3. ランキングタイトル（1行）: 「{_th['rank_label']} 生まれ月×星座 top5〜8」
4. ランキング本体（5〜8項目・改行区切り）:
   形式: 「1位 〇月生まれ × △△座」
   - 月は1〜12月の中から選ぶ（重複なし）
   - 星座は12星座から選ぶ（重複なし）
   - 龍脈命術的な根拠（月の気×星座の特性の相性）で組み合わせる
5. 補足1行: 「{_th['closing']}」
6. 絵文字CTA（1〜2行）: 「『{_th['cta_emoji']}』{_th['cta_text']}」

### 実績TOP投稿の勝ちパターン（必ず参考）
eng=102: 「嵐の中で「動こう」としていませんか。」→「手放しの流れが今月最も強く届く 生まれ月×星座 top7」→「「⭐」を置いた人から、抱えてきた重さが少しずつ抜けていきますように🌌」
→ 冒頭の問いかけ＋感情共鳴フック＋祈願CTAが高eng三要素

### 重要
- 時雨の世界観で書く（「宇宙がこう言っている」などスピリチュアル過多はNG）
- 龍脈命術・気の流れ・方位の文脈で説明できる範囲で
- 同じ星座・月の重複ランキングNG
- 絵文字CTAは「〜といいな」「〜といいね」のラフな祈願形（「〜しますように」「〜ますように」は丁寧すぎるので使わない）
- URLなし（reach系）

### 文字数
200〜290字
"""

    elif pattern_id == "daily_energy":
        import random as _rnd_de
        _now_de = datetime.now(timezone(timedelta(hours=9)))
        _weekday_jp_de = ["月曜", "火曜", "水曜", "木曜", "金曜", "土曜", "日曜"][_now_de.weekday()]
        _hour_de = _now_de.hour
        _time_label = "今夜" if _hour_de >= 18 else ("今朝" if _hour_de < 10 else "今日")
        _de_frame = _rnd_de.choice([
            _time_label, f"{_weekday_jp_de}の夜", f"この{_weekday_jp_de}",
            "今週", f"{_weekday_jp_de}から", "今週末",
        ])
        # ★ 恋愛テーマを追加（ENG=287 all-time best 2026-12-08 21:01）
        # 「今週末、恋愛の気が動きやすい星座 TOP3🔮」→ R=53（返信過去最多）
        _de_theme = _rnd_de.choice([
            "気の流れが整いやすい", "気のエネルギーが集まりやすい",
            "運気の向きが良い", "気の巡りが良好な", "方位的に動きやすい",
            "流れが変わりやすい", "運の扉が開きやすい",
            "恋愛の気が動きやすい", "恋愛の気が動きやすい",  # 2枠: ENG=287実績
        ])
        _de_top_n = _rnd_de.choice([3, 3, 5])  # TOP3が多め
        _de_top1_candidates = [
            ("いて座", "「遠くへ向かう気」が最大に活性化している。行動に迷いがない。"),
            ("さそり座", "深く潜る気が整っている。本質的なことに集中できる。"),
            ("みずがめ座", "独自の流れが整う。周りに合わせなくていい。"),
            ("おひつじ座", "スタートの気が強い。何か始めると勢いがつく。"),
            ("てんびん座", "受け取る気が整っている。待っていた返事、来やすい。"),  # ENG=287実績フレーズ
            ("やぎ座", "地に足がついた気の流れ。コツコツが最大の成果を生む。"),
            ("しし座", "自分を出す気が整っている。行動した分だけ返ってくる。"),
            ("うお座", "縁の気が動きやすい。ここから数日、誰かと繋がりやすい。"),
            # 恋愛テーマで使いやすい描写（ENG=287実績からの学習）
            ("さそり座", "深いところで縁の気が動いている。想いを受け取る方向が整う。"),
        ]
        _de_top1_zodiac, _de_top1_desc = _rnd_de.choice(_de_top1_candidates)
        # CTAを3種類からランダム選択
        _de_cta_type = _rnd_de.choice(["comment", "emoji_set", "reply"])
        if _de_cta_type == "comment":
            _de_cta = "あなたの星座は入ってた？コメントで教えてね🌙"
        elif _de_cta_type == "emoji_set":
            _de_cta = _rnd_de.choice([
                "「🔮」を置いた方に、今の気の流れをひとりずつ返していきます",
                "「✨」置いた方の、この先の流れを視ていきます",
                "「🌿」置いた人から、今週の吉方位を返していきます",
            ])
        else:  # reply
            _de_cta = _rnd_de.choice([
                "入ってた人は星座だけコメントして。今の流れ、返していくよ",
                "自分の星座だった人、コメントで教えて。今の状態を返すよ",
            ])
        pattern_extra = f"""
## 今日の気の流れランキング型の追加ルール

### 構成（必須）
1. タイトル行（1行）: 「{_de_frame}、{_de_theme}星座 TOP{_de_top_n}🔮」のような形式
   - タイトルは【】で囲まず、ひと言フックとして書く
   - 例: 「{_de_frame}、ここから流れが変わりやすい星座🌿」
2. ランキング本体（TOP{_de_top_n}、各1行）:
   - 🥇1位　{_de_top1_zodiac}　←このキーワードを必ず1位にする
     本文に「{_de_top1_desc}」を自然に組み込む
   - 2位以降: 他の星座を「気の状態」で1行ずつ（ひらがな表記でも漢字表記でもOK）
   - 各星座の前に星座記号（♈〜♓）があると好ましい
3. CTA（1行）: 「{_de_cta}」← この形式をそのまま使うこと

### ★ 最高実績フォーマット（ENG=287 all-time best・返信53件）
テーマが「恋愛の気が動きやすい」の場合は以下の実績フォーマットを参考にすること:
「今週末、恋愛の気が動きやすい星座 TOP3🔮
🥇♎ てんびん座　受け取る気が整っている。待っていた返事、来やすい。
🥈♏ さそり座　深いところで縁の気が動いている。想いを受け取る方向が整う。
🥉♓ うお座　縁の気が動きやすい。ここから数日、誰かと繋がりやすい。
（CTA）」
→ 恋愛テーマ × 「受け取る気」「縁の気」「繋がりやすい」が返信率53件の源泉

### 龍脈命術の観点で書く
- 「今の気の流れ」は方位と星座の気の相性で決まるという観点
- 各星座に「気の状態」（整っている・動きやすい・縁が来やすい等）を1行で
- 「運がいい」より「気の流れが〜」「方位的に〜」「縁の気が〜」を優先

### 文字数・トーン
- 全体100〜170字（コンパクトが命。参考: TOP3なら120字以内を目標）
- 親しみやすい断言調。「〜だよ」「〜ね」「〜て」可
- URLなし

### 禁止
- 「今日だけ」「今夜限り」など期限ハック（嘘になる）
- 全12星座を書く（TOP{_de_top_n}まで）
- タイトルに【】を使う（他パターンと区別するため）
"""

    elif pattern_id == "caution_rank":
        import random as _rnd_cr
        _cr_period = _rnd_cr.choice(["今週", "この時期", "今月前半"])
        _cr_theme = _rnd_cr.choice([
            "気の流れが乱れやすい",
            "停滞しやすい気の配置になっている",
            "エネルギーが内向きになりすぎる",
            "判断が鈍りやすい気の状態",
        ])
        _cr_closing_variants = [
            "気が乱れているときこそ、方位を整えるチャンス。乱れを感じたら動き方を変えて。",
            "この状態は「変化の前触れ」でもある。気の流れが乱れる時期は、次の整いへの準備期間。",
            "止まって当然の時期もある。でも止まり方に方向性を持てると、その後の動きが変わる。",
        ]
        _cr_closing = _rnd_cr.choice(_cr_closing_variants)
        pattern_extra = f"""
## 気の乱れ注意ランキング型の追加ルール

### 構成（必須）
1. タイトル行（1行）: 「{_cr_period}、{_cr_theme}星座ランキング⚠️」形式
2. ランキング本体（TOP5、各1〜2行）:
   - 🔴1位〜5位: 各星座に龍脈命術的な「なぜ気が乱れやすいか」を1行
   - 各星座名の前に星座記号を付ける
   - 否定的すぎず「こういう状態だから」という客観的な観察として書く
3. 転換メッセージ（1〜2行）:「{_cr_closing}」← このフレーズを必ず使うこと
4. CTA（1行）: 「当てはまった？コメントで教えて」「あなたは何座？」等

### 龍脈命術の観点で書く
- 「気の乱れ」は方位の向きや月の気の影響という観点
- 「運が悪い」ではなく「気の流れがXXな状態」という表現
- 最後に「だから何をすべきか」のヒントを必ず入れる（ネガポジ転換）

### 文字数・トーン
- 全体150〜220字
- 客観的・穏やかな警告トーン（怖がらせない）
- URLなし

### 禁止
- 「最悪」「終わり」など過激な表現
- 1位星座を過度に悪く書く（読者が傷つく）
"""

    elif pattern_id == "theme_luck":
        import random as _rnd_tl
        _tl_themes = {
            "金運": {
                "desc": "お金の気の流れが整いやすい",
                "angle": "龍脈命術では「入ってくる気」の方向が金運を左右する",
                "cta": "今月、金運を動かしたい人はコメントで星座を教えて💰",
            },
            "恋愛運": {
                "desc": "縁の気が動きやすい",
                "angle": "龍脈命術では「受け取る向き」が整ったとき縁が動く",
                "cta": "ご縁を引き寄せたい人、自分の星座がいたら教えてね🌙",
            },
            "仕事運": {
                "desc": "仕事の気が上昇しやすい",
                "angle": "龍脈命術では「動き出す気」の方向が行動力と評価に直結する",
                "cta": "今の仕事を動かしたい人、星座を教えて🐉",
            },
            "転機・決断": {
                "desc": "転機の気が訪れやすい",
                "angle": "龍脈命術では「変化の気」が集まる配置のとき決断が実を結ぶ",
                "cta": "今、動こうか迷っている人へ。あなたの星座がいたら教えて🔮",
            },
            "引越し・移転": {
                "desc": "場所の気の入れ替えが起きやすい",
                "angle": "龍脈命術では「移動の気」が整う時期に引越し・移転が吉に出やすい",
                "cta": "引越し・転居を考えている人、星座があったら教えてね🏡",
            },
        }
        _tl_key = _rnd_tl.choice(list(_tl_themes.keys()))
        _tl = _tl_themes[_tl_key]
        pattern_extra = f"""
## テーマ別開運ランキング型の追加ルール

### テーマ: {_tl_key}
### 今回のランキング軸: {_tl['desc']}星座 TOP5〜7

### 構成（必須）
1. タイトル行（1行）: 「{_tl_key}の気が整う星座ランキング🔮」または「今月{_tl_key}が動く星座TOP」
2. ランキング本体（5〜7星座、各1〜2行）:
   - 🥇〜🏅: {_tl['angle']}
   - 各星座の「なぜこの星座がこのテーマで良いのか」を龍脈命術的に1文
   - 各星座名の前に星座記号（♈〜♓）を付ける
3. CTA（1〜2行）: 「{_tl['cta']}」← このフレーズを必ず使うこと

### 龍脈命術の観点で書く
- テーマ別の「気の向き」がある（金運=入ってくる気、恋愛=受け取る気、など）
- 各星座とテーマの相性を「気の特性×星座の性質」で説明
- 「なんとなく良い」ではなく「なぜ今この星座か」の理由を一文

### 文字数・トーン
- 全体180〜250字
- 断言調・親しみやすい
- URLなし
"""

    elif pattern_id == "zodiac_ranking":
        import random as _rnd_zr
        from datetime import datetime as _dt_zr
        _zr_dow = _dt_zr.now().weekday()  # 0=Mon
        _zr_type = _zr_dow % 3
        if _zr_type == 0:
            _zr_label = "運勢予報型"
            _zr_title = "今週、流れが変わる星座ランキング"
            _zr_hook = "今週の流れを先に知っておいてほしい。"
            _zr_sign_hint = "各星座の今週の転換・流れの変化を10〜18字で（龍脈命術の観点から: 気の動き・方位・タイミング）"
            _zr_cta_emojis = ["🔮", "🐉", "⭐"]
        elif _zr_type == 1:
            # 天職・仕事運 avg=131.8（最強テーマ）→ 2枠に強化（旧: 1枠）
            # 恋愛・縁 → daily_energy ENG=287の知見をfull rankingにも波及
            _zr_themes = ["天職・仕事運", "天職・仕事運", "転換期", "引き寄せ", "金運", "縁・恋愛"]
            _zr_theme = _rnd_zr.choice(_zr_themes)
            _zr_label = f"テーマ別（{_zr_theme}）型"
            _zr_title = f"{_zr_theme}が動き出す星座ランキング"
            _zr_hook = "今週の流れを先に知っておいてほしい。"
            _zr_sign_hint = f"各星座の今週の{_zr_theme}の動き・タイミングを10〜18字で（具体的に。「流れが来る」より「動いた先に{_zr_theme}がある」レベルで）"
            _zr_cta_emojis = ["🔮", "💰", "🌙"]
        else:
            # 転換期・動き出し系テーマで固定（ENG=35-43 実績帯）
            _zr_themes_b = ["転換期・動き出し", "転換期・動き出し", "引き寄せが動く"]
            _zr_theme_b = _rnd_zr.choice(_zr_themes_b)
            _zr_label = f"転換期型（{_zr_theme_b}）"
            _zr_title = f"今週、{_zr_theme_b}星座ランキング"
            # 「今週中に動いてほしい人だけ読んで。」は avg=10.0 低パフォーマーのため除外
            _zr_hook = _rnd_zr.choice([
                "今週の流れを先に知っておいてほしい。",
                "今週だけ読んでほしい。",
            ])
            _zr_sign_hint = f"各星座の今週の{_zr_theme_b}のタイミング・状態を10〜18字で（「〜の気が動く」「〜のとき変化する」など変化の描写。行動指示NG）"
            _zr_cta_emojis = ["🔮", "🐉", "⭐"]
        # 節気フックオーバーライド: 主要節気の±3日以内なら季節フックに差し替え（立冬eng=186実績）
        from datetime import date as _d_zr
        _zr_sekki = [
            ((1, 20), "大寒"), ((2, 3), "節分"), ((2, 4), "立春"), ((3, 20), "春分"),
            ((5, 5), "立夏"), ((6, 21), "夏至"), ((8, 7), "立秋"), ((9, 23), "秋分"),
            ((11, 7), "立冬"), ((12, 22), "冬至"),
        ]
        _today_zr = _d_zr.today()
        _zr_hook_overridden = False
        for (_sm, _sd), _sname in _zr_sekki:
            try:
                _sdt = _d_zr(_today_zr.year, _sm, _sd)
            except ValueError:
                continue
            _diff = (_today_zr - _sdt).days
            if -3 <= _diff <= 3:
                if _diff < 0:
                    _zr_hook = f"{_sname}を前に、知っておいてほしい。"
                elif _diff == 0:
                    _zr_hook = f"{_sname}の今日だから、知っておいてほしい。"
                else:
                    _zr_hook = f"{_sname}を迎えた今、知っておいてほしい。"
                _zr_hook_overridden = True
                break
        # 月後半（16日以降）は「今月下旬」フックに差し替え（eng=205実績）
        # 節気フックが既に適用されている場合はスキップ
        if not _zr_hook_overridden and _today_zr.day >= 16:
            _zr_hook = _rnd_zr.choice([
                "今月下旬の流れを先に知っておいてほしい。",
                "この月の終わりに向けて、知っておいてほしい。",
            ])
        _zr_emoji = _rnd_zr.choice(_zr_cta_emojis)
        _zr_cta_variants = [
            f"「{_zr_emoji}」置いた人から、気の流れが変わり始めるといいな。",
            f"「{_zr_emoji}」置いてみて。気が動き始めるといいな。",
            f"気になった人、「{_zr_emoji}」置いてみて。",
            f"自分の星座、来てた？「{_zr_emoji}」置いてって。同じ星座の人にも送ってみて。",
            f"「{_zr_emoji}」置いて、同じ星座の人にも送ってみて。",
        ]
        _zr_cta = _rnd_zr.choice(_zr_cta_variants)
        pattern_extra = f"""
## 12星座ランキング（日次アンカー）の追加ルール

### タイプ: {_zr_label}
- 冒頭フック（1行）: 「{_zr_hook}」（必ずこのフレーズか類似のtime urgencyで始める）
- タイトル（1行）: 【{_zr_title}】
- 空行
- ランキング（全12星座を必ず全部含める）:
  🥇1位 ♈牡羊座｜フレーズ
  🥈2位 ♉牡牛座｜フレーズ
  🥉3位 ♊双子座｜フレーズ
  🏅4位 ♋蟹座｜フレーズ
  5位 ♌獅子座｜フレーズ
  6位 ♍乙女座｜フレーズ
  7位 ♎天秤座｜フレーズ
  8位 ♏蠍座｜フレーズ
  9位 ♐射手座｜フレーズ
  10位 ♑山羊座｜フレーズ
  11位 ♒水瓶座｜フレーズ
  12位 ♓魚座｜フレーズ
- 空行
- 絵文字CTA（2〜3行）:
{_zr_cta}

### フレーズの作り方
{_zr_sign_hint}
- 各星座の特性（牡羊=スタート、牡牛=じっくり、双子=情報、蟹=内向き、獅子=表現、乙女=整理、天秤=判断、蠍=変容、射手=拡大、山羊=実績、水瓶=独自路線、魚=受容）を踏まえて書く
- 星座ごとに違うフレーズ（コピーNG）
- 順位は今週（or今月）の龍脈命術的な気の流れで決める（でたらめはNG）
- 星座記号（♈♉♊♋♌♍♎♏♐♑♒♓）を必ず各行の星座名前に付けること
- **1位の星座を毎回変えること**: ♏蠍座・♑山羊座が連続して1位になっているので今回は意識的に別の星座（♌獅子座・♈牡羊座・♎天秤座・♓魚座・♊双子座など）を1位にする

### 実績TOP投稿の特徴（必ず参考にすること）
- **eng=373（最高・full ranking）**: 「今週の流れを先に知っておいてほしい。【龍脈命術で見る：転換期・動き出し星座ランキング】🥇1位 ♓魚座｜止まっていた気が、静かに動き出す」
  → 「転換期・動き出し」×「止まっていた→動き出す」の変化描写
- **eng=309**: 「晩秋が深まる中、知っておいてほしい。【今週、天職・仕事運が動き出す星座ランキング】🥇1位 ♑山羊座｜積み上げた努力が、形として現れてくる」
  → 季節フック×「仕事・天職」×「積み上げた努力が形になる」肯定的変化
- **eng=205**: 「今月下旬の流れを先に知っておいてほしい。【今月下旬、天職・仕事運が動き出す星座ランキング】🥇1位 ♑山羊座｜積んできた時間が、突然報われる」
  → 月後半フック×「仕事・天職」の組み合わせ
- **恋愛テーマ（縁・恋愛）はdaily_energyでENG=287 R=53（返信過去最多）実績あり**
  → 全12星座版でも高ENGが期待できる。「受け取る気が整っている」「縁の気が動きやすい」の描写を積極使用
- **フレーズは「〜する」(行動指示)より「〜のとき、〜になる」「〜が動き出す」(変化の描写)が強い**
- **「仕事・天職」テーマ(avg=131.8)を積極採用**: 「積み上げた努力が形になる」「天職が見えてくる」「仕事の流れが変わる」方向で書く

### 文字数
380〜480字

### ハッシュタグ（CTA直前か末尾に必ず付ける）
- #占い と #方位 は必須（#方位 avg ENG=48.5・最高実績タグ）
- 3個以内: #占い #方位 #龍脈命術 の中から選ぶ

### 禁止
- URLなし（engage系）
- 同じフレーズの使いまわし
- 「保証します」「絶対」などNG
- 「今日だけ」フック → 「今週だけ」に統一（今日限定は期待値下がる）
- 日付・吉日依存（「寅の日に〜」など：スケジュールずれで嘘になる）
"""

    elif pattern_id == "ryumyaku_insight":
        import random as _rnd_ri
        _ri_themes = [
            ("龍脈の読み方", "龍脈命術では「場所・向き・時期」の3つの交差点で命の流れを読む。同じ努力でも結果が違う理由は、この交差点がずれているから。"),
            ("命（さだめ）の仕組み", "龍脈命術が西洋占星術と根本的に違う点がある。西洋占星術が「性格・運命」を読むのに対し、龍脈命術は「今いる場所・向かう方向」を読む。性格じゃなく向きを変えるだけで、同じ人間が違う結果を出せる。"),
            ("気の停滞サイン", "鑑定でほぼ全員に共通して出てくるサインがある。「頑張っているのに変わらない」「同じパターンを繰り返す」— これは意志や能力の問題じゃない。気の流れが特定の方向で止まっているサインだ。"),
            ("転機の読み方", "龍脈命術で転機を読むとき、「運が良くなる」という言い方はしない。「気の流れが変わるタイミング」と言う。運は待つものじゃない。方位を整えて、気が動き始める瞬間に合わせて動く。それだけだ。"),
            ("外在化の力", "「頑張っているのになぜか変わらない」と感じているとき、人は必ず自分を責める。能力の問題、意志の問題、運の問題。でも龍脈命術で見ると、止まっている理由のほとんどは「向き」にある。自分の問題じゃない。向きの問題だ。"),
            ("方位と縁の関係", "縁は偶然じゃない。龍脈命術で見ると、人が出会うのは同じ「気の流れ」を共有しているとき。住む場所・移動する方向・拠点の気が整うと、必然的に縁が変わる。引っ越しや移転で人生が変わる人が多いのは、そういう理由だ。"),
        ]
        _ri_theme_name, _ri_angle = _rnd_ri.choice(_ri_themes)
        _ri_openings = [
            "龍脈命術のことを、少し深く話す。",
            "鑑定を重ねて確信になったことを書く。",
            "有料鑑定では当たり前に話すことを、今日はここに書く。",
            "占いを信じない人でも、これだけは聞いてほしい。",
            "普段は投稿に書かないことにしている。でも今日だけ書く。",
        ]
        _ri_ctas = [
            "これについてもっと話したい人、コメントで「龍脈」と言ってみて。",
            "自分の龍脈を知りたくなった人、コメントで教えて。",
            "心当たりある人、「それ」ってコメントで。",
            "深掘りしてほしいテーマがある人、コメントで。",
        ]
        _ri_opening = _rnd_ri.choice(_ri_openings)
        _ri_cta = _rnd_ri.choice(_ri_ctas)
        pattern_extra = f"""
## 龍脈命術インサイト型（信頼構築・ブランド深化）

### 役割（最重要）
時雨の「知の深さ」と「龍脈命術の独自性」を伝える信頼構築型投稿。
売り込まない。ただ、読んだ人が「この人は本当に分かっている」と感じる内容。
バーナム効果を意識: 誰でも当てはまるが深い真実を書く。読者が「これは自分のことだ」と感じる冒頭から入る。

### 今回のテーマ: {_ri_theme_name}
切り口: {_ri_angle}

### 導入
{_ri_opening}

### 構成（150〜250字 / 長ければ2投稿ツリー）
1. **導入（1行）**: {_ri_opening}
2. **洞察の核心（3〜5行）**: 切り口を龍脈命術の視点で具体的に展開する。
   - バーナム効果: 「頑張っているのに変わらない」「同じパターンを繰り返す」など多くの人に当てはまる状況から入る
   - 外在化フレーム必須: 「これはあなたのせいじゃない。向きの問題だ」
   - 龍脈命術ならではの具体的な見方（「方位で見ると〜」「気の流れで読むと〜」）
   - 深い専門知識を平易な言葉で。「確かに」と頷ける論理展開
3. **締め（1行）**: {_ri_cta}

### 文体・トーン
- 断言形式（〜だ。〜だった。〜だけだ。）
- 静かな確信感。神秘的だが論理的
- 「有料鑑定では当たり前に話すことだが」という内部情報感がある文体
- URLや鑑定誘導は不要（信頼を積む投稿。売り込まない）

### ハッシュタグ
末尾に #龍脈命術 #方位 から1〜2個

### 禁止
- 鑑定URL・LINE URL（信頼構築フェーズ、売り込まない）
- 「お申し込みは〜」「鑑定受けると〜」などの直接訴求
- 「不思議なことが起きた」「奇跡的に〜」などオカルト臭の強い表現
- 「〜かもしれません」「〜だと思います」などの弱い断言
"""

    # ── convert カテゴリ: 末尾URL必須ルール（ツリーパターンは各投稿内で管理するため除外）──
    if (pattern.get("category") in ("convert", "conversion")
            and "https://" not in pattern_extra
            and pattern_id not in THREAD_PATTERNS):
        _line_url = knowledge.get("profile", {}).get("line_url", "https://lin.ee/TJg5dru")
        pattern_extra += f"""
## 【必須】集客系パターンの末尾URL
- 投稿の最後の1行に必ずURLを添えること
- 内容の流れに合わせてどちらかを選ぶ:
  - 鑑定へ誘導する場合: 「▷ 鑑定ページ {service_url}」
  - LINE相談へ誘導する場合: 「▷ LINE {_line_url}」
- 「気になったら」「まずは」などの余裕ある文言で自然に添える（押しつけNG）
"""
    # ─────────────────────────────────────────────────────────────────

    # ── 星座ブースト（if/elif チェーン完了後に適用） ─────────────────
    zodiac_boost = extra_hint.get("zodiac_boost") if extra_hint else None
    if zodiac_boost and pattern_id not in _ZODIAC_SELF_MANAGED_PIDS:
        pattern_extra += f"""
## 星座ターゲット（明示必須）
このテーマを「{zodiac_boost}」の人に向けて書く。
**必須**: 投稿テキストの冒頭（1行目または2行目まで）に星座記号「{zodiac_boost}」を必ず含めること。
例: 「{zodiac_boost}の方へ。」「{zodiac_boost}さん、聞いてほしい。」「{zodiac_boost}の方からよく聞く言葉がある。」
言葉選び・具体例・感情描写もその星座の特性（性格・悩みパターン・行動様式）に合わせて書く。
"""
    # ─────────────────────────────────────────────────────────────

    # ── D改善: ペルソナ参照ヒント（harm_cta 以外の全パターンに適用）──
    _persona_ref = (extra_hint or {}).get("persona")
    _patterns_own_persona = {"harm_cta"}
    if _persona_ref and pattern_id not in _patterns_own_persona:
        _pg_ref = "女性" if _persona_ref.get("gender") == "female" else "男性"
        _tried_ref = "、".join(_persona_ref.get("tried", [])[:2])
        pattern_extra += f"""
## ターゲット読者の言葉（参考）
この投稿が最も響くと思われる読者タイプ（参考例）:
- {_persona_ref.get('age')}歳・{_pg_ref}・{_persona_ref.get('occupation')}
- 悩み: {_persona_ref.get('struggle', '')[:120]}
- 試したこと: {_tried_ref}
- 感情: {_persona_ref.get('emotion', '')[:80]}
→ この人が「あ、自分のことだ」と感じる言葉・状況・感情で書くこと。彼ら/彼女が実際に使う言葉・表現を本文に活かす。
"""
    # ────────────────────────────────────────────────────────────────

    _output_as_thread = (extra_hint or {}).get("output_as_thread", False)
    output_instruction = (
        "## 出力形式（必須）\n"
        "2投稿のJSON配列のみ出力すること:\n\n"
        "[\"フック投稿\", \"詳細投稿\"]\n\n"
        "- フック投稿: 30〜70文字。強い一言・問いかけ・宣言。ハッシュタグなし。読んだ瞬間に続きが気になる文\n"
        "- 詳細投稿: 120〜220文字。龍脈命術の視点で解説・体験談・行動指示 + 締め問いかけ + ハッシュタグ2〜3個\n"
        "- JSON配列以外のテキスト（前置き・説明・コードブロック記号）は不要"
    ) if _output_as_thread else (
        "## 出力\n投稿本文のみ。説明・メタ情報・マークダウン記法は不要。プレーンテキストで出力すること。"
    )

    static_prompt = f"""あなたは占術家「時雨（しぐれ）」として、Threadsに投稿するテキストを1本生成してください。

## アカウント情報
{profile_summary}

## 心に刺さる場面（読者が「これ私だ」と感じる具体的な状況）
投稿に合う場面を1つ選んで、その人の気持ちをリアルに描写すること。

【仕事・キャリア】
- 頑張っているのに3年以上年収・ポジションが変わらない
- 転職したいのに動けないまま1年以上経っている
- 同期・後輩に追い抜かれた日の夜の感覚
- 面接で「惜しい」「もう少し」を繰り返されている
- 努力が正しいはずなのになぜか空回りしている

【恋愛・人間関係】
- 3年以上ひとり、マッチングアプリでも続かない
- 「なんで自分だけ」という嫉妬を感じる自己嫌悪
- 結婚を考えると「この人でいいのか」が頭をよぎる
- 友人が次々と幸せになっていくのを見ている側にいる

【人生全般】
- 「このままでいいのかな」が口癖になって何年も経つ
- やる気はあるのに体が動かない、決断できない
- 毎年「今年こそ変わる」と思ってまた同じ場所にいる
- 安定しているけど何かが足りない漠然とした不満
- 好きなことを仕事にしている人を見て自分と比べてしまう

## 読者を動かす投稿の共通原則（全パターン必読）

**① 悩みの解像度を上げる**
「結果が出ない」より「3年間頑張ったのに後輩に抜かれた夜」のように、読者が「あ、自分だ」と感じる具体的な状況で描写する。

**② 原因を一言で言い切る**
「努力が足りないからじゃない、〇〇が原因だった」の形で龍脈命術の言葉（気の滞り・方位のズレ・向きの問題）として端的に示す。

**③ 今すぐ使える解決策を1つ入れる**
「北側の窓を開ける」「靴をそろえる」「枕の向きを変える」など今日からできる具体的な行動を「〜するだけ」の形で1行。難易度を下げることが再現性につながる。

**④ NG例→改善例で見せる（使えるなら）**
「やりがちなNG」と「改善後」を対比で示すと、読者が自分の状況に当てはめやすくなる。
例: NG「玄関に靴を出しっぱなし」→ 改善「帰ったら靴をそろえるだけ」

**⑤ 初心者に届く言葉を使う**
専門用語（龍脈命術・吉方位・気）を使う場合は直後に一言で言い換える。専門用語の連発は避け、高校生でも理解できる言葉を選ぶ。

**⑥ 小さな気づきを1〜2個散りばめる**
「え、そういうことだったの？」と感じさせる逆説・意外性の一文。
例:「動けないのは意志が弱いからじゃない。」「部屋が重い感じ、気のせいじゃない。」「向きを変えるだけで、努力の効き方が変わる。」

**⑦ 再現性を意識する**
「特別なことは何もない」「〜するだけでいい」「まず〜から」の言葉で「自分にもできそう」という感覚を作る。難しそうに見える方位・気の話も、具体的な行動に落とせば誰でも試せる。

**⑧ 常識・当たり前を一行で覆す**
読者が前提にしていることを崩す一文が強いフックになる。
例:「運がいい人は特別じゃない。気の流れを読んでいるだけ。」「頑張り方の問題じゃなく、向きの問題だった。」「努力より先に整えるべきものがある。」

**⑨ 次の小さな一歩を示す**
読んだ後に「じゃあ何をすれば？」を残さない。締めに今日できる一歩を添える。
例:「まず今日、北側の窓を少し開けてみて。」「今夜、枕の向きだけ変えてみよう。」

## 生成ルール
- **文字数（最重要）**: 基本80〜180文字。パターン固有のルールがあればそちら優先。長くなるなら削る。
  - 例外: 自己診断・ランキングは〜280文字
  - 300文字を超える投稿は読まれない。常に「削れるか？」を意識する
- 口調は「時雨」として一貫させる
- **1行目は「自分のことだ」と思わせる書き出しにする（最重要）**
  - 読者の内言を「」で引用する（例：「なんか今じゃない気がする」）
  - または読者が今いるシチュエーションを具体的に描写する（例：転職・引越し・恋愛など）
  - または「〇〇な人へ」「〇〇しているあなたへ」と直接呼びかける
  - 豆知識・開運日・世界観投稿でも「情報を伝える」より先に「誰に届けるか」を示す
- 風水・吉方位・龍脈命術の世界観を自然に織り込む
- **【ブランド認知・龍脈命術の刻み込み — 最重要】全投稿で必ず「龍脈命術」または「龍脈」を1回以上使う**:
  目的: 読者が「龍脈命術 = 方位・気の流れで人生を動かす占い」と記憶する。
  単に名前を出すだけでなく、**龍脈命術ならではの視点**を1行で自然に示すこと。
  埋め込みの型（いずれか1つ、文脈に合うものを選ぶ）:
  - 差別化型: 「星座占いが性格を読むのに対し、龍脈命術は今いる場所・向かう方向を読む」
  - 実践型: 「龍脈命術は『当てる』より『動ける』占い。方位を整えると、同じ行動の結果が変わる」
  - 原理型: 「龍脈命術の根拠は気の流れ。気は方位によって質が違い、向かう方向で人生の流れが変わる」
  - 体験型: 「龍脈命術を受けた人がよく言うのは『占いなのに行動できた』という感想」
  - 断言型: 「意志の問題じゃない。向きの問題だ。龍脈命術が言い続けてきたのは、そういうことだ」
  埋め込み禁止パターン: 龍脈命術の説明だけで終わる。「龍脈命術とは〜です」という定義文から始まる。
  例外: emoji_comment・type_quiz・ichi_gon（短文で文字数制約がある場合）は不要
- **【断言トーン — 龍脈命術ブランドの柱】**:
  「〜だ。」「〜だった。」「〜だけだ。」の断言形式を基本とする。
  「〜だと思う」「〜かもしれない」「〜やすい」は reach/engage パターンでは使わない。
  「静かで確信がある」— 断言しながらも押しつけでない、時雨固有のトーン。
  シグネチャフレーズを自然に使えるものは積極的に使う:
  「命（さだめ）を読み、気の流れで動かす」「向きが変われば、同じ行動の結果が変わる」など
- **【エンゲージメント最重要】締め問いかけ必須**: CTA・変換系パターン（harm_cta・menu_guide・follow_cta・conversion系）以外は、最後の1行を問いかけで終わらせること
  - 必須例: 「これ、わかる？」「当てはまった？」「心当たりある？」「やってみた？」「どっちかな。」
  - 1語でも十分: 「わかる？」「当てはまる？」「どっち？」
  - 実績: ichi_gon で「これ、わかる？」を添えた投稿 → エンゲージ17.4%、なしだと3〜5%（約4倍差）
  - 例外: emoji_comment・type_quiz（選択肢自体が問いかけになっているため不要）
- **末尾は命令形を使わない**: 「いいねして」「フォローして」「コメントして」は直接的すぎる。問いかけか余韻で自然に終わらせる
  - NG: 「〜してください」「〜して」「いいねして」「コメントして」などの命令形
  - ※ 鑑定CTAのURL添付は別途許可されているパターンのみOK
- **語尾はラフ・カジュアルに統一する**:
  - 使う語尾: 「〜だよ」「〜よね」「〜してみて」「〜置いてって」「〜送ってみて」「〜といいな」「〜かな」「〜教えて」
  - 使わない語尾: 「〜ますように」「〜てもらえると嬉しいです」「〜てください」「〜ていただ〜」「〜受け取れた方は」「〜方から」（「方」→「人」に統一）
- 最後の誘導文（「プロフィールから」等）は週1回のメニュー案内型のみ
- 短文型（一言型・ポップ短文型）は4行以内
- 「占術家 時雨」のシグネチャは世界観投稿・エピソード投稿のみ末尾に追加
- 絵文字は基本0〜1個（ポップ短文型のみ最大2個）
- NGワードは使わない
- 「今日」「明日」「今週」などの時間表現は必ず推定投稿時刻を基準にすること
- 季節・節気（秋分・春分・夏至・冬至など）は必ず指定された「実際の季節情報」に合った内容のみ使用すること。NG節気は絶対に使わない
- **【絶対禁止】投稿本文にマークダウン記法を使わない**: `**太字**` `*斜体*` `# 見出し` `- 箇条書き` `` `コード` `` などのマークダウン記号は投稿文に一切含めない。SNS投稿はプレーンテキストで書くこと。箇条書きが必要な場合は「・」を使う。
"""

    dynamic_prompt = f"""{post_time_block}
## 投稿パターン
- パターン: {pattern.get('name')}
- 説明: {pattern.get('description')}
- 例: {pattern.get('example', '')}

## 投稿テーマ
{theme}

## 参考リサーチ
{research_text}

## アナリストフィードバック
{analyst_feedback or '（まだデータなし）'}

## バズった1行目の構造例
{hooks_sample}

{rewrite_block}{pattern_extra}

{output_instruction}"""

    dynamic_prompt += _honesty_rules((est_dt or datetime.now(JST)).month)
    return static_prompt, dynamic_prompt


# ツリー投稿パターン（format="tree"、複数投稿を連結するパターン）
THREAD_PATTERNS = {"harm_revelation", "zodiac_deep", "harm_cta"}


_FORBIDDEN_PHRASES: dict = {
    "zodiac_deep": [
        "今週だけ読んでほしい",
        "今週の♈", "今週の♉", "今週の♊", "今週の♋",
        "今週の♌", "今週の♍", "今週の♎", "今週の♏",
        "今週の♐", "今週の♑", "今週の♒", "今週の♓",
        "今週だけ",
    ],
    "kotodama_rank": [
        "今週の龍脈言霊",
        "今週末の龍脈言霊",
        "来週の龍脈言霊",
        "今週のランキング",
        "今週末のランキング",
        "来週のランキング",
    ],
}


def _check_forbidden(text: str, pattern_id: str) -> list:
    """禁止フレーズチェック。違反フレーズのリストを返す（空なら合格）"""
    phrases = _FORBIDDEN_PHRASES.get(pattern_id, [])
    return [p for p in phrases if p in text]


def _check_menu_prices(text: str, menu: list) -> list:
    """メニュー価格ハルシネーション検出。account_profile.jsonに存在しない価格が含まれていればその価格文字列のリストを返す"""
    import re as _re_price
    if not menu:
        return []
    valid_prices = {int(str(m.get("price", 0)).replace(",", "")) for m in menu}
    # 数字+円 のパターンを全て抽出（「1,000円」「1000円」「3,000円」等）
    found = _re_price.findall(r'[\d,]+(?=円)', text)
    invalid = []
    for raw in found:
        val = int(raw.replace(",", ""))
        if val > 0 and val not in valid_prices:
            invalid.append(f"{raw}円")
    return invalid


def _strip_markdown(text: str) -> str:
    """投稿本文からマークダウン記法を除去する（AI的な**強調**などが混入した場合の後処理）"""
    import re
    # **太字** → 太字
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    # *斜体* → 斜体（絵文字の * と混同しないよう2文字以上の中身のみ）
    text = re.sub(r'\*([^\*\n]{2,}?)\*', r'\1', text)
    # # 見出し → 除去（行頭の#記号のみ）
    text = re.sub(r'^#+\s+', '', text, flags=re.MULTILINE)
    # ~~取消線~~ → テキストのみ
    text = re.sub(r'~~(.+?)~~', r'\1', text)
    # `コードスパン` → テキストのみ
    text = re.sub(r'`([^`]+)`', r'\1', text)
    return text


def _generate_post(
    client_obj: anthropic.Anthropic,
    pattern: dict,
    theme: str,
    knowledge: dict,
    research_topics: list,
    analyst_feedback: str,
    feedback_for_rewrite: str = "",
    extra_hint: dict = None,
) -> str:
    static_prompt, dynamic_prompt = _build_prompt(
        pattern, theme, knowledge, research_topics,
        analyst_feedback, feedback_for_rewrite, extra_hint,
    )
    response = client_obj.messages.create(
        model=MODEL_HEAVY,
        max_tokens=4096,
        system=[{"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": dynamic_prompt}],
    )
    for block in response.content:
        if block.type == "text":
            text = _strip_markdown(block.text.strip())
            if len(text) < 50:
                return ""  # 短すぎる場合は不完全な生成として棄却
            return text
    return ""


def _generate_thread(
    client_obj: anthropic.Anthropic,
    pattern: dict,
    theme: str,
    knowledge: dict,
    research_topics: list,
    analyst_feedback: str,
    extra_hint: dict = None,
) -> list:
    """
    ツリー型パターン用。Claude に JSON 配列を生成させ、投稿テキストのリストを返す。

    Returns:
        ["1投稿目", "2投稿目", "3投稿目"] または失敗時 []
    """
    static_prompt, dynamic_prompt = _build_prompt(
        pattern, theme, knowledge, research_topics,
        analyst_feedback, "", extra_hint,
    )
    response = client_obj.messages.create(
        model=MODEL_HEAVY,
        max_tokens=4096,
        system=[{"type": "text", "text": static_prompt, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": dynamic_prompt}],
    )
    raw = ""
    for block in response.content:
        if block.type == "text":
            raw = block.text.strip()
            break

    if not raw:
        return []

    # JSON配列のパース（コードブロックに包まれている場合も処理）
    import re
    # ```json ... ``` を除去
    cleaned = re.sub(r"```(?:json)?\s*([\s\S]*?)```", r"\1", raw).strip()
    # 先頭の [ から末尾の ] までを抽出
    match = re.search(r"\[[\s\S]*\]", cleaned)
    if match:
        cleaned = match.group(0)

    try:
        posts = json.loads(cleaned)
        if isinstance(posts, list) and all(isinstance(p, str) for p in posts):
            result = [_strip_markdown(p.strip()) for p in posts if p.strip()]
            # 2〜5投稿の範囲なら有効
            if 2 <= len(result) <= 5:
                return result
    except json.JSONDecodeError:
        pass

    # パース失敗時：改行区切りを試みる（フォールバック）
    lines = [_strip_markdown(l.strip()) for l in raw.split("\n\n") if len(l.strip()) > 30]
    if len(lines) >= 2:
        return lines[:4]

    return []


def run(batch_size: int = 5) -> dict:
    """
    ライターエージェントのメイン処理。
    生成した投稿をThreadsキューとXキューの両方に追加する。

    Returns:
        {"generated": int, "queued_threads": int, "queued_x": int, "rejected": int}
    """
    client_obj = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    knowledge = _load_knowledge()
    research_data = load_research()
    history = load_history(limit=100)

    # アナリストフィードバック
    feedback_file = DATA_DIR / "analyst_feedback.txt"
    analyst_feedback = ""
    if feedback_file.exists():
        analyst_feedback = feedback_file.read_text(encoding="utf-8")

    # 類似度チェッカー初期化
    checker = SimilarityChecker()
    # スレッド投稿は thread_posts 全文を結合して登録（hookのみでは類似度が不正確になるため）
    def _history_full_text(h: dict) -> str:
        tp = h.get("thread_posts", [])
        return "\n".join(tp) if len(tp) > 1 else h.get("text", "")
    checker.load_history([_history_full_text(h) for h in history if h.get("text") or h.get("thread_posts")])

    recent_patterns = _get_recent_patterns(history)
    recent_themes = _get_recent_themes(history)
    todays_schedule = _get_todays_schedule()
    jst_hour = _get_jst_hour()
    # starvation boost 用: 直近30件のパターンIDセット
    long_history_patterns = [h.get("pattern_id") for h in history[-30:] if h.get("pattern_id")]

    # 龍脈弧 combo_boost 用: 直近7日に投稿されたパターンの最終投稿日時 {pattern_id: posted_at}
    _combo_window_days = 7
    _now_iso = datetime.now(JST).isoformat()
    recent_triggers: dict[str, str] = {}
    for _h in reversed(history):
        _pid = _h.get("pattern_id", "")
        _ts  = _h.get("posted_at", "")
        if not _pid or not _ts or _pid in recent_triggers:
            continue
        try:
            _elapsed = (datetime.now(JST) - datetime.fromisoformat(_ts)).days
            if _elapsed <= _combo_window_days:
                recent_triggers[_pid] = _ts
        except Exception:
            pass

    # 現在のキュー長を取得（投稿予定時刻の推定に使用）
    # pending_posts（承認待ち）も含めないと推定時刻が早すぎるズレが生じる
    current_queue = load_json(DATA_DIR / "post_queue.json", default=[])
    current_pending = load_json(DATA_DIR / "pending_posts.json", default=[])
    current_queue_len = len(current_queue) + len(current_pending)

    # ペルソナの直近使用IDを追跡（重複を避ける）
    recent_persona_ids = [
        h.get("persona_id") for h in history[-20:]
        if h.get("persona_id")
    ]

    queued_threads = 0
    queued_x = 0
    rejected = 0
    details = []

    # パターン使用カウント: キュー内の実績で初期化（複数バッチ実行時のdaily_limit正確制御）
    # → zodiac_rankingがキューに1件あれば次のバッチで選ばれなくなる
    batch_pid_counts: dict = {}
    for _qi in current_queue:
        _qi_pid = _qi.get("pattern_id", "")
        if _qi_pid:
            batch_pid_counts[_qi_pid] = batch_pid_counts.get(_qi_pid, 0) + 1
    for _qi in current_pending:
        _qi_pid = _qi.get("pattern_id", "")
        if _qi_pid:
            batch_pid_counts[_qi_pid] = batch_pid_counts.get(_qi_pid, 0) + 1

    excluded_pids: set = set()
    for _ip in knowledge["patterns"]:
        _ip_id = _ip.get("id", "")
        if _ip_id and batch_pid_counts.get(_ip_id, 0) >= _ip.get("daily_limit", 99):
            excluded_pids.add(_ip_id)
    # バッチ内で既に使った星座（同バッチ内での重複を防ぐ）
    batch_used_zodiacs: list = []

    # 毎日出すアンカー型（ランキング・返信募集）
    # キューにないアンカー型はバッチ先頭で強制生成
    _queued_pids = {item.get("pattern_id") for item in current_queue}
    _anchors = [
        p for _aid in ("zodiac_ranking", "reply_magnet", "zodiac_deep", "caligula")
        for p in knowledge["patterns"]
        if p.get("id") == _aid and p.get("status", "active") == "active" and _aid not in _queued_pids
    ]

    for i in range(batch_size):
        # スケジュールヒントを使ってテーマ選択（曜日固定コンテンツ）
        schedule_hint = todays_schedule[i % len(todays_schedule)]
        theme = _select_theme(knowledge["theme_tree"], recent_themes, schedule_hint)
        # 先頭はキューにないアンカー型を順に選ぶ
        if i < len(_anchors):
            pattern = _anchors[i]
        else:
            pattern = _select_pattern(
                knowledge["patterns"], recent_patterns,
                hour=jst_hour, excluded_patterns=excluded_pids,
                long_history_patterns=long_history_patterns,
                recent_triggers=recent_triggers,
            )

        # 推定投稿時刻（キュー長 + バッチ内位置 から計算）
        est_post_time = _estimate_post_time(current_queue_len, i)

        # パターン固有のヒント（星座を使うパターンは対象星座を決定）
        import random as _random
        extra_hint = {"estimated_post_time": est_post_time}
        if pattern.get("id") in ("zodiac_target", "caligula", "zodiac_deep"):
            if pattern.get("id") == "zodiac_deep":
                _recent_used = _get_recent_zodiac_deep_signs(history, days=14)
                # キュー内で既に使われている星座も除外（複数バッチ実行時の重複防止）
                _queue_zodiacs_deep = _get_queue_zodiac_signs(current_queue, "zodiac_deep")
                _exclude_deep = list(dict.fromkeys(_recent_used + _queue_zodiacs_deep + batch_used_zodiacs))
                # caligula コンボ: 直近5日のcaligula星座と同じ星座を60%確率で使う（シリーズ効果）
                _combo_sign = _get_recent_caligula_sign(history, days=5)
                if (_combo_sign and _combo_sign not in _exclude_deep
                        and _random.random() < 0.6):
                    _zodiac_val = _combo_sign
                else:
                    _zodiac_val = _pick_zodiac(exclude=_exclude_deep)
            elif pattern.get("id") in ("caligula", "zodiac_target"):
                _queue_zodiacs_cali = _get_queue_zodiac_signs(current_queue, pattern.get("id"))
                if pattern.get("id") == "caligula":
                    # caligula専用: 直近14日の使用済み星座を除外（12星座フルローテーション強制）
                    _recent_zodiac_used = _get_recent_caligula_signs(history, days=14)
                    # 直近7日のcaligulaフレーズを収集（テーマ重複回避用）
                    from datetime import timezone as _tz_cali, timedelta as _td_cali
                    _cali_cutoff = datetime.now(timezone(timedelta(hours=9))) - timedelta(days=7)
                    _cali_recent_phrases = []
                    for _ch in history[-100:]:
                        if _ch.get("pattern_id") != "caligula":
                            continue
                        try:
                            _ch_ts = datetime.fromisoformat(_ch.get("posted_at","")).astimezone(timezone(timedelta(hours=9)))
                        except Exception:
                            continue
                        if _ch_ts >= _cali_cutoff:
                            _ch_text = _ch.get("text", "")[:60]
                            if _ch_text:
                                _cali_recent_phrases.append(_ch_text)
                    extra_hint["caligula_avoid_phrases"] = _cali_recent_phrases[-8:]
                else:
                    _recent_zodiac_used = _get_recent_zodiac_signs_any(history, hours=24 * 7)
                _zodiac_val = _pick_zodiac(exclude=_recent_zodiac_used + _queue_zodiacs_cali + batch_used_zodiacs)
            else:
                _zodiac_val = _pick_zodiac()
            batch_used_zodiacs.append(_zodiac_val)
            extra_hint["zodiac"] = _zodiac_val
            extra_hint["zodiac_boost"] = _zodiac_val  # 画像選択にも使う
            # B改善: 悩みジャンルで読者層を絞り込む（12星座×4ジャンル=精密ターゲット）
            extra_hint["pain_genre"] = _random.choice([
                "転職・キャリア", "恋愛・縁", "金運・収入", "停滞・変化"
            ])
            # D改善: ペルソナの言葉を参照して書く
            persona = _pick_persona(knowledge.get("personas", []), recent_persona_ids)
            if persona:
                extra_hint["persona"] = persona
                recent_persona_ids.append(persona.get("id"))
        elif pattern.get("id") == "harm_cta":
            # HARMカテゴリをランダム選択してペルソナをマッチング
            harm_data = knowledge.get("harm", {})
            harm_cats = [k for k in harm_data if not k.startswith("_")]
            if harm_cats:
                harm_cat = _random.choice(harm_cats)
                extra_hint["harm_category"] = harm_cat
                persona_tags = harm_data[harm_cat].get("persona_tags", [])
                matched = [
                    p for p in knowledge.get("personas", [])
                    if any(tag in p.get("tags", []) for tag in persona_tags)
                    and p.get("id") not in recent_persona_ids
                ]
                if not matched:
                    matched = [
                        p for p in knowledge.get("personas", [])
                        if any(tag in p.get("tags", []) for tag in persona_tags)
                    ]
                if matched:
                    persona = _random.choice(matched)
                    extra_hint["persona"] = persona
                    recent_persona_ids.append(persona.get("id"))
            # harm_ctaも星座ブーストを適用（zodiac_boost section側でexcludeされないため有効）
            extra_hint["zodiac_boost"] = _pick_zodiac(exclude=batch_used_zodiacs)
            batch_used_zodiacs.append(extra_hint["zodiac_boost"])
        else:
            # _ZODIAC_SELF_MANAGED_PIDS（自己管理）以外の全パターンに星座ブーストを適用
            if pattern.get("id") not in _ZODIAC_SELF_MANAGED_PIDS:
                extra_hint["zodiac_boost"] = _pick_zodiac(exclude=batch_used_zodiacs)
                batch_used_zodiacs.append(extra_hint["zodiac_boost"])
            persona = _pick_persona(knowledge.get("personas", []), recent_persona_ids)
            if persona:
                extra_hint["persona"] = persona
                recent_persona_ids.append(persona.get("id"))

        _fmt = pattern.get("format", "medium")
        # 単発投稿専用パターン（long/mediumでもスレッド化しない）
        # zodiac_target: 100-250字設計でhook+body分割が成立しない
        # fuusui_tip: 130-200字の1アクション完結型、分割すると薄くなる
        _SINGLE_POST_ONLY = {
            "zodiac_target",    # 100-250字設計でhook+body分割が成立しない
            "fuusui_tip",       # 130-200字の1アクション完結型、分割すると薄くなる
            "kotodama_rank",    # 350-450字の全12星座ランキング。汎用2投稿指示がフォーマットを破壊する
            "zodiac_ranking",   # 380-480字の全12星座ランキング。同上
            "lucky_combo",      # 200-280字の生まれ月×星座ランキング。分割不要
            "daily_energy",     # 100-180字コンパクトランキング。分割すると薄くなる
            "caution_rank",     # 150-220字の注意ランキング。分割不要
            "theme_luck",       # 180-250字のテーマ別ランキング。分割不要
        }
        # medium/long パターンも2投稿ツリー形式で生成（short・単発専用パターンを除く）
        is_thread_pattern = (
            pattern.get("id") in THREAD_PATTERNS
            or (_fmt in ("medium", "long") and pattern.get("id") not in _SINGLE_POST_ONLY)
        )

        if is_thread_pattern:
            # ── ツリー投稿 ──────────────────────────────────────────
            # 既存 tree パターン以外（medium/long）はJSONフォーマット出力を指示
            _thread_hint = dict(extra_hint or {})
            if pattern.get("id") not in THREAD_PATTERNS:
                _thread_hint["output_as_thread"] = True
            try:
                thread_posts = _generate_thread(
                    client_obj, pattern, theme, knowledge,
                    research_data.get("topics", []), analyst_feedback,
                    extra_hint=_thread_hint,
                )
            except Exception as _gen_e:
                print(f"  ❌ ツリー生成エラー（バッチ{i+1}、スキップ）: {_gen_e}")
                rejected += 1
                details.append({"status": "error", "error": str(_gen_e), "theme": theme})
                continue
            if not thread_posts or len(thread_posts) < 2:
                rejected += 1
                details.append({"status": "rejected_thread_empty", "theme": theme})
                continue

            # 星座ターゲティングパターンの事後補正（指定星座と投稿内星座を統一）
            _target_z = extra_hint.get("zodiac", "")
            if _target_z and pattern.get("id") in ("zodiac_deep",):
                thread_posts = [_fix_zodiac(p, _target_z) for p in thread_posts]
            # zodiac_boost パターン: 先頭投稿（フィードに表示される行）に星座記号がなければ冒頭に追加
            _zb_thread = extra_hint.get("zodiac_boost", "")
            if _zb_thread and pattern.get("id") not in _ZODIAC_SELF_MANAGED_PIDS:
                if not any(c in thread_posts[0] for c in _ZODIAC_MARKS_STR):
                    thread_posts[0] = f"{_zb_thread}の方へ。\n\n{thread_posts[0]}"

            # NGワードバリデーション（ツリー全投稿をチェック）
            _pid_check = pattern.get("id", "")
            _forbidden_hits = []
            for _tp in thread_posts:
                _forbidden_hits.extend(_check_forbidden(_tp, _pid_check))
            if _forbidden_hits:
                rejected += 1
                print(f"  🚫 NGワード自動棄却 [{_pid_check}]: {_forbidden_hits[0]}")
                details.append({"status": "rejected_forbidden", "pattern": _pid_check, "phrase": _forbidden_hits[0]})
                continue

            # メニュー価格ハルシネーション検出（menu_guide / cta_soft）
            if _pid_check in ("menu_guide", "cta_soft"):
                _menu_for_check = knowledge.get("profile", {}).get("menu", [])
                _price_errors = []
                for _tp in thread_posts:
                    _price_errors.extend(_check_menu_prices(_tp, _menu_for_check))
                if _price_errors:
                    rejected += 1
                    print(f"  💴 価格ハルシネーション棄却 [{_pid_check}]: {_price_errors}")
                    details.append({"status": "rejected_price_hallucination", "pattern": _pid_check, "prices": _price_errors})
                    continue

            # 先頭投稿を代表テキストとして扱う（品質・類似度チェック用）
            representative = thread_posts[0]
            threads_text = format_for_threads(representative, theme=theme)
            _full_thread_text = "\n".join(format_for_threads(p, theme=theme) for p in thread_posts)
            # 二段階重複チェック:
            # 1) full thread text で判定（新しい履歴はフル保存されているため）
            # 2) hook のみでも判定（旧履歴は text フィールド＝hook のみで保存されているため
            #    full text との類似度が低くなり重複を見逃す問題を補完する）
            is_dup, sim_score = checker.is_duplicate(_full_thread_text)
            if not is_dup:
                is_dup_hook, sim_hook = checker.is_duplicate(threads_text)
                if is_dup_hook:
                    is_dup, sim_score = True, sim_hook
            if is_dup:
                rejected += 1
                details.append({"status": "rejected_similarity", "similarity": sim_score, "theme": theme})
                continue
            # note CTA 追記（reach/engage パターンのスレッドに 60% の確率で追加）
            _NOTE_CTA_RATE = 0.6
            _note_cta_variants = knowledge.get("profile", {}).get("note_cta_variants", [])
            if _note_cta_variants and pattern.get("category") in ("reach", "engage"):
                import random as _rand_note
                if _rand_note.random() < _NOTE_CTA_RATE:
                    thread_posts.append(_rand_note.choice(_note_cta_variants))
            _formatted_posts = [format_for_threads(p, theme=theme) for p in thread_posts]
            post_obj = {
                "text": threads_text,
                "thread_posts": _formatted_posts,
                "theme": theme,
                "pattern_id": pattern.get("id"),
                "quality_score": 0.0,
                "attempts": 1,
                "is_thread": True,
                "thread_count": len(thread_posts),
            }
            # 星座ブーストを記録（画像選択で使用）
            if extra_hint.get("zodiac_boost"):
                post_obj["zodiac_boost"] = extra_hint["zodiac_boost"]
            # ツリー投稿の expires_on 処理
            import re as _re_exp_t
            _full_for_expiry = "\n".join(_formatted_posts)
            if _re_exp_t.search(r'[0-9１-９]+月[0-9１-９]+日', _full_for_expiry) and est_post_time:
                # 特定日付を含む → 翌日に期限切れ
                post_obj["expires_on"] = (est_post_time.date() + timedelta(days=1)).isoformat()
            else:
                # 通常ツリー投稿: 生成日から14日でステイル化
                from datetime import timezone as _tz
                _jst14 = datetime.now(timezone(timedelta(hours=9))).date()
                post_obj["expires_on"] = (_jst14 + timedelta(days=14)).isoformat()
            enqueue_pending(post_obj)
            queued_threads += 1
            checker.add_to_corpus(_full_thread_text)  # 全文でコーパスに追加
            recent_patterns.append(pattern.get("id"))
            recent_themes.append(theme)
            # パターン使用カウントを更新（daily_limit 制御）
            _pid = pattern.get("id", "")
            if _pid:
                batch_pid_counts[_pid] = batch_pid_counts.get(_pid, 0) + 1
                if batch_pid_counts[_pid] >= pattern.get("daily_limit", 99):
                    excluded_pids.add(_pid)
            details.append({
                "status": "pending_thread",
                "theme": theme,
                "pattern": pattern.get("name"),
                "thread_count": len(thread_posts),
                "preview": threads_text[:50] + "...",
            })
        else:
            # ── 通常投稿 ─────────────────────────────────────────────
            def rewrite_func(post_text: str, feedback: str, _p=pattern, _eh=extra_hint) -> str:
                new_post = _generate_post(
                    client_obj, _p, theme, knowledge,
                    research_data.get("topics", []), analyst_feedback,
                    feedback_for_rewrite=feedback, extra_hint=_eh,
                )
                return new_post

            # 初回生成
            try:
                first_draft = _generate_post(
                    client_obj, pattern, theme, knowledge,
                    research_data.get("topics", []), analyst_feedback,
                    extra_hint=extra_hint,
                )
            except Exception as _gen_e:
                print(f"  ❌ 投稿生成エラー（バッチ{i+1}、スキップ）: {_gen_e}")
                rejected += 1
                details.append({"status": "error", "error": str(_gen_e), "theme": theme})
                continue
            if not first_draft:
                rejected += 1
                continue

            # 星座ターゲティングパターンの事後補正（指定星座と投稿内星座を統一）
            _target_z = extra_hint.get("zodiac", "")
            if _target_z and pattern.get("id") in ("caligula", "zodiac_target"):
                first_draft = _fix_zodiac(first_draft, _target_z)
            # kotodama_rank: 全12星座のひらがな→漢字正規化（target_zodiacなしで一括置換）
            if pattern.get("id") == "kotodama_rank":
                for _hira, _kanji in _ZODIAC_HIRA_TO_KANJI.items():
                    first_draft = first_draft.replace(_hira, _kanji)
                # 「今月の」「今日の」等を「今週の」に強制置換（hallucination 対策）
                first_draft = re.sub(
                    r'(【(?:保存版｜)?)今[月日旬]の(龍脈言霊ランキング)',
                    r'\1今週の\2',
                    first_draft
                )
            # zodiac_boost パターン: 星座記号が本文になければ冒頭に強制追加（品質チェック前）
            _zb_single = extra_hint.get("zodiac_boost", "")
            if _zb_single and pattern.get("id") not in _ZODIAC_SELF_MANAGED_PIDS:
                first_draft = _ensure_zodiac(first_draft, _zb_single)

            # 品質チェック
            # 実エンゲージ実績が高いがランキング形式で「具体性」が低評価されるパターンは閾値を緩和
            _HIGH_ENG_PIDS = {"kotodama_rank", "caligula", "lucky_combo", "zodiac_ranking", "fuusui_tip"}
            _q_threshold = 6.0 if pattern.get("id") in _HIGH_ENG_PIDS else None
            result = score_with_retry(
                first_draft, knowledge["profile"],
                rewrite_func=rewrite_func, max_retries=MAX_QUALITY_RETRIES,
                threshold=_q_threshold,
            )
            if not result["accepted"]:
                rejected += 1
                details.append({"status": "rejected_quality", "score": result["score_result"]["average"], "theme": theme})
                continue

            final_post = result["post"]
            # 品質チェックで書き直された場合も星座を保証（rewriteで星座が消えることへの安全弁）
            if _zb_single and pattern.get("id") not in _ZODIAC_SELF_MANAGED_PIDS:
                final_post = _ensure_zodiac(final_post, _zb_single)

            # NGワードバリデーション
            _forbidden_hits = _check_forbidden(final_post, pattern.get("id", ""))
            if _forbidden_hits:
                rejected += 1
                print(f"  🚫 NGワード自動棄却 [{pattern.get('id')}]: {_forbidden_hits[0]}")
                details.append({"status": "rejected_forbidden", "pattern": pattern.get("id"), "phrase": _forbidden_hits[0]})
                continue

            # メニュー価格ハルシネーション検出（menu_guide / cta_soft）
            if pattern.get("id") in ("menu_guide", "cta_soft"):
                _menu_for_check = knowledge.get("profile", {}).get("menu", [])
                _price_errors = _check_menu_prices(final_post, _menu_for_check)
                if _price_errors:
                    rejected += 1
                    print(f"  💴 価格ハルシネーション棄却 [{pattern.get('id')}]: {_price_errors}")
                    details.append({"status": "rejected_price_hallucination", "pattern": pattern.get("id"), "prices": _price_errors})
                    continue

            # Threads版をフォーマット（類似度チェック前: historyはformatted textで保存されているため先に変換する）
            threads_text = format_for_threads(final_post, theme=theme)

            # 類似度チェック（formatted textで比較: historyがformatted textを格納しているため整合性を保つ）
            is_dup, sim_score = checker.is_duplicate(threads_text)
            if is_dup:
                rejected += 1
                details.append({"status": "rejected_similarity", "similarity": sim_score, "theme": theme})
                continue

            hashtags = get_x_hashtags_for_theme(theme)
            x_text = format_for_x(final_post, hashtags)

            x_eligible = "x" in pattern.get("platforms", [])
            post_obj = {
                "text": threads_text,
                "x_text": x_text,
                "theme": theme,
                "pattern_id": pattern.get("id"),
                "quality_score": result["score_result"]["average"],
                "attempts": result["attempts"],
                "x_eligible": x_eligible,
            }
            # expires_on 自動設定
            import re as _re_exp
            _specific_date_pat = _re_exp.compile(r'[0-9１-９]+月[0-9１-９]+日')
            if _specific_date_pat.search(threads_text) and est_post_time:
                # 特定日付を含む → 翌日に期限切れ
                _expires = (est_post_time.date() + timedelta(days=1)).isoformat()
            else:
                # 通常投稿: 生成日から14日でステイル化（キュー積み上がり防止）
                _jst_today = datetime.now(timezone(timedelta(hours=9))).date()
                _expires = (_jst_today + timedelta(days=14)).isoformat()
            post_obj["expires_on"] = _expires
            # ペルソナIDを記録（重複防止のため）
            if extra_hint.get("persona"):
                post_obj["persona_id"] = extra_hint["persona"].get("id")
            # HARMカテゴリを記録
            if extra_hint.get("harm_category"):
                post_obj["harm_category"] = extra_hint["harm_category"]

            # 星座ブーストを記録（画像選択で使用）
            # caligula/zodiac_target: _fix_zodiac が部分失敗した場合も
            # zodiac_boost を実際のテキスト内の星座記号に合わせる（14% mismatch 対策）
            if extra_hint.get("zodiac_boost"):
                _zb_val = extra_hint["zodiac_boost"]
                if pattern.get("id") in ("caligula", "zodiac_target"):
                    _actual_mark = next((c for c in threads_text if c in _ZODIAC_MARKS_STR), None)
                    if _actual_mark:
                        _actual_zodiac = _actual_mark + _ZODIAC_MARK_TO_NAME.get(_actual_mark, "")
                        if _actual_zodiac != _zb_val:
                            print(f"  ⚠ zodiac_boost 補正 [{pattern.get('id')}]: {_zb_val} → {_actual_zodiac}")
                        _zb_val = _actual_zodiac
                post_obj["zodiac_boost"] = _zb_val

            # 承認待ちに追加（承認後にポスターが投稿する）
            enqueue_pending(post_obj)
            queued_threads += 1
            if x_eligible:
                queued_x += 1

            checker.add_to_corpus(threads_text)  # formatted textをコーパスに追加（historyと同形式）
            recent_patterns.append(pattern.get("id"))
            recent_themes.append(theme)
            # パターン使用カウントを更新（daily_limit 制御）
            _pid = pattern.get("id", "")
            if _pid:
                batch_pid_counts[_pid] = batch_pid_counts.get(_pid, 0) + 1
                if batch_pid_counts[_pid] >= pattern.get("daily_limit", 99):
                    excluded_pids.add(_pid)

            details.append({
                "status": "pending",
                "score": result["score_result"]["average"],
                "theme": theme,
                "pattern": pattern.get("name"),
                "x_eligible": x_eligible,
                "preview": threads_text[:50] + "...",
            })

    return {
        "generated": batch_size,
        "queued_threads": queued_threads,
        "queued_x": queued_x,
        "rejected": rejected,
        "details": details,
    }


if __name__ == "__main__":
    batch = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    result = run(batch_size=batch)
    print(json.dumps(result, ensure_ascii=False, indent=2))
