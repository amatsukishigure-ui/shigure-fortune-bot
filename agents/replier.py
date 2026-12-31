"""
リプライエージェント（時雨 / 龍脈命術）

直近の投稿に届いたコメントを取得し、時雨として返信する。
自分の返信に届いた再コメントにも soft closing 返信する。
返信済みコメントIDを記録して二重返信を防ぐ。
1日1回 daily 実行から呼ばれる。
"""

import json
import random
from pathlib import Path
import time
import requests
from datetime import datetime, timedelta
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import anthropic
from config import (
    coconala_url, sign_direction, ZODIAC_NAMES, DIRECTIONS,
    ANTHROPIC_API_KEY, MODEL_LIGHT,
    THREADS_ACCESS_TOKEN, THREADS_USER_ID,
    ACCOUNT_PROFILE_FILE,
)
from core.state import (
    load_history, load_json, load_replied_comments, mark_comment_replied,
    load_our_reply_ids, save_our_reply_id,
)


THREADS_API_BASE = "https://graph.threads.net/v1.0"

# 1回の実行で返信する最大件数（スパム防止）
MAX_REPLIES_PER_RUN = 10
# 何日以内の投稿のコメントを対象にするか
REPLY_TARGET_DAYS = 14

# 悩みキーワード（これを含むコメントは鑑定への自然な誘導を追加する）
_CONSULT_KEYWORDS = {
    "転職", "仕事", "引越", "引っ越", "恋愛", "停滞", "金運", "お金",
    "独立", "副業", "人間関係", "離婚", "結婚", "昇進", "辞め", "変えた",
}


# 命に関わる訴え: 自動返信せず本人が返せるように知らせる
_CRISIS_KEYWORDS = ("死にたい", "しにたい", "消えたい", "死のう", "自殺", "自傷", "リストカット",
                    "生きていたくない", "生きるのがつら", "生きるのが辛", "生きてる意味")
# つらさの訴え: 有料サービスは出さずLINEの無料相談へ案内する
_DISTRESS_KEYWORDS = ("辛い", "辛く", "つらい", "つらく", "苦しい", "苦しく", "限界", "絶望",
                      "鬱", "うつ病", "眠れない", "泣い", "泣き", "生活できない", "借金")

# コミットしないファイル。あれば check_token.py が実行を失敗にして通知する
_CRISIS_FLAG_FILE = Path(__file__).parent.parent / "crisis_flag.txt"


def _is_crisis(text: str) -> bool:
    return any(kw in text for kw in _CRISIS_KEYWORDS)


def _is_distressed(text: str) -> bool:
    return _is_crisis(text) or any(kw in text for kw in _DISTRESS_KEYWORDS)


def _hold_if_crisis(comment_id: str, text: str, username: str) -> bool:
    if not _is_crisis(text):
        return False
    with open(_CRISIS_FLAG_FILE, "a", encoding="utf-8") as f:
        f.write(f"@{username} のコメント（ID {comment_id}）\n")
    mark_comment_replied(comment_id)
    return True


def _pick_direction(comment_text: str, post_text: str) -> str:
    """同じ月の同じ星座には同じ方位を返す。星座が分からなければコメント内容で決める"""
    for source in (comment_text, post_text):
        for i, sign in enumerate(ZODIAC_NAMES):
            if f"{sign}座" in source:
                return sign_direction(i, datetime.now().month)
    return DIRECTIONS[sum(map(ord, comment_text)) % len(DIRECTIONS)]


def _has_consult_signal(text: str) -> bool:
    return any(kw in text for kw in _CONSULT_KEYWORDS)


_QUESTION_ENDINGS = ("？", "?", "ですか", "でしょうか", "ますか", "ません か",
                     "いいんですか", "いいですか", "でいい", "なんですか",
                     "ますか", "てもいい", "くれますか", "えますか")
_QUESTION_WORDS = ("どうすれば", "どうやって", "どう思", "どうしたら", "なぜ",
                   "なんで", "何から", "何が", "どこから", "いつから",
                   "教えて", "知りたい", "気になる", "聞いていい", "聞いてもいい")

def _is_question(text: str) -> bool:
    """コメントが質問かどうかを判定する"""
    t = text.strip()
    if t.endswith("？") or t.endswith("?"):
        return True
    return any(w in t for w in _QUESTION_ENDINGS + _QUESTION_WORDS)


def _get_replies(thread_id: str) -> list:
    """スレッドIDへの返信一覧を取得する（投稿にもコメントにも使える）"""
    if not THREADS_ACCESS_TOKEN:
        return []
    url = f"{THREADS_API_BASE}/{thread_id}/replies"
    params = {
        "fields": "id,text,username,timestamp",
        "access_token": THREADS_ACCESS_TOKEN,
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        if not resp.ok:
            body = resp.json() if resp.content else {}
            err = body.get("error", {})
            print(f"  返信取得失敗 [{thread_id}] HTTP{resp.status_code}: "
                  f"{err.get('message', resp.text[:120])}")
            if err.get("code") in (200, 10) or err.get("type") == "OAuthException":
                print("  ⚠️  アクセストークンに threads_read_replies 権限が必要です")
                return []
            return []
        body = resp.json()
        replies = body.get("data", [])
        next_url = body.get("paging", {}).get("next")
        while next_url:  # 2ページ目以降も読まないと返信漏れが出る
            page = requests.get(next_url, timeout=10)
            if not page.ok:
                break
            body = page.json()
            replies += body.get("data", [])
            next_url = body.get("paging", {}).get("next")
        return replies
    except Exception as e:
        print(f"  返信取得エラー [{thread_id}]: {e}")
        return []


def _post_reply(comment_id: str, text: str) -> str | None:
    """
    コメントへの返信を投稿する。
    成功したら投稿されたスレッドID（str）を返す。失敗したら None。
    """
    if not THREADS_ACCESS_TOKEN or not THREADS_USER_ID:
        print(f"  [MOCKリプライ] → {text[:50]}...")
        return "mock_reply_id"

    container_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads"
    try:
        resp = requests.post(container_url, data={
            "media_type": "TEXT",
            "text": text,
            "reply_to_id": comment_id,
            "access_token": THREADS_ACCESS_TOKEN,
        }, timeout=10)
        resp.raise_for_status()
        container_id = resp.json().get("id")

        publish_url = f"{THREADS_API_BASE}/{THREADS_USER_ID}/threads_publish"
        # 作成直後は公開に失敗しやすいので、待ってから最大3回試す
        for attempt in range(3):
            time.sleep(5)
            resp = requests.post(publish_url, data={
                "creation_id": container_id,
                "access_token": THREADS_ACCESS_TOKEN,
            }, timeout=10)
            if resp.ok:
                return resp.json().get("id")
            print(f"  公開失敗({attempt + 1}/3) HTTP{resp.status_code}: {resp.text[:150]}")
        return None
    except Exception as e:
        print(f"  リプライ投稿エラー: {e}")
        return None


_CARD_PICK_CONTEXT = {
    "A":  ("🌊", "流れに乗りたいが踏み出せていない状態",   "北東〜東（流れの気）"),
    "B":  ("🔥", "動き始めた・加速したい状態",             "南〜東南（躍動の気）"),
    "C":  ("🌿", "いったん整えてじっくり動きたい状態",     "西〜北西（受け取りの気）"),
    "🌊": ("🌊", "流れに乗りたいが踏み出せていない状態",   "北東〜東（流れの気）"),
    "🔥": ("🔥", "動き始めた・加速したい状態",             "南〜東南（躍動の気）"),
    "🌿": ("🌿", "いったん整えてじっくり動きたい状態",     "西〜北西（受け取りの気）"),
}

# 返信スタイルのバリエーション（毎回ランダムに選ぶ）
_REPLY_STYLES_CARD = [
    "相手の状態を受け止め→方位と今日できる1アクション→軽い問いかけ",
    "その選択肢を選んだ理由を想像して共感→龍脈的な見立て1行→続きを促す",
    "「その感覚、わかるな」という共鳴から入り→方位アドバイスを短く→何か変化があったら聞かせてという締め",
    "状態を一言で言い当てる（「ちょうど転換点にいる感じ」など）→龍脈的理由1行→問いかけ",
]


def _is_card_pick_comment(text: str) -> str | None:
    """A/B/C または 🌊🔥🌿 のカード回答か判定。該当キーを返す、なければ None"""
    t = text.strip().upper()
    for key in ("A", "B", "C", "🌊", "🔥", "🌿"):
        if t == key or t == key.upper():
            return key
    for key in ("A", "B", "C", "🌊", "🔥", "🌿"):
        if t.startswith(key) and len(t) <= len(key) + 5:
            return key
    return None


def _generate_card_pick_reply(choice_key: str, comment_text: str, profile: dict) -> str:
    ctx = _CARD_PICK_CONTEXT.get(choice_key, ("🔮", "気の流れを確認したい状態", "東〜南東"))
    emoji, state_desc, direction = ctx
    style = random.choice(_REPLY_STYLES_CARD)

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = f"""あなたは占術家「時雨（しぐれ）」です。
カード選択の投稿に「{comment_text}」というコメントが届きました。

【選ばれたカード】
絵文字: {emoji}
選んだ人の状態: {state_desc}
龍脈的な吉方位: {direction}

【今回の返信スタイル】
{style}

【ルール】
- 60〜110字で完結させる
- 「ありがとうございます」は使わない
- {emoji} の絵文字を冒頭1文字で使う（それ以外の絵文字は使わない）
- コメント内容に何か具体的な言葉があれば1語拾って受け止める（なければ状態を受け止める）
- 龍脈命術・方位・気の流れの視点を必ず含める（でも説明口調にしない）
- 末尾に「何か変化あったら教えてね」「どんな感じだった？」など軽い問いかけを入れる
- LINEへの誘導は不要（この返信では入れない）
- 語尾は「〜だよ」「〜ね」「〜かも」「〜かな」など柔らかく

返信文のみ出力してください。"""

    resp = client.messages.create(
        model=MODEL_LIGHT,
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip().replace("**", "")


_HESITATION_CONTEXT = {
    "A": ("💰", "お金・料金の心配", "LINE相談は無料であること、申込み不要で気軽に話せること"),
    "B": ("🔮", "本当に変わるか・効果への不安", "結果は約束できないこと、合わないと感じたら正直に言うという誠実さ（体験談や実績は語らない）"),
    "C": ("💬", "何を話せばいいかわからない", "生年月日だけでいい・何も準備しなくていい・話しながら一緒に見えてくる"),
}

_REPLY_STYLES_HESITATION = [
    "不安を受け止め→その不安の解消を1行→LINEへの自然な誘い",
    "「その気持ち、わかる」から始め→ハードルを下げる具体的な一言→最後に誘導",
    "相手の不安を一言で言い当てる→「だから〇〇で大丈夫」という安心の根拠→LINE案内",
    "共感から入り→逆転の視点1行（不安な人ほど向いてる、など）→誘導",
]


def _is_hesitation_comment(text: str) -> str | None:
    """hesitation_break の A/B/C 回答コメントを検出。該当キーを返す、なければ None"""
    t = text.strip().upper()
    for key in ("A", "B", "C"):
        if t == key:
            return key
    for key in ("A", "B", "C"):
        if t.startswith(key) and len(t) <= len(key) + 5:
            return key
    # キーワード補完（より長い自然語コメント向け）
    if any(kw in text for kw in ("値段", "料金", "費用", "いくら")):
        return "A"
    if any(kw in text for kw in ("本当に変わる", "効果あるか", "変わるか不安")):
        return "B"
    if any(kw in text for kw in ("何を話", "話せばいい", "何を言")):
        return "C"
    return None


def _generate_hesitation_reply(choice_key: str, profile: dict) -> str:
    ctx = _HESITATION_CONTEXT.get(choice_key, ("🔮", "何となく踏み出せない気持ち", "話しながら一緒に見えてくることを伝える"))
    emoji, concern_desc, resolution_hint = ctx
    style = random.choice(_REPLY_STYLES_HESITATION)
    line_url = profile.get("line_url", "https://lin.ee/TJg5dru")

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = f"""あなたは占術家「時雨（しぐれ）」です。
「{concern_desc}」という不安を持つ人が選択肢を選びました。LINEへの相談に背中を押す返信を書いてください。

【今回の返信スタイル】
{style}

【伝えたいこと（自然に含める）】
{resolution_hint}

【ルール】
- 70〜120字で完結させる
- {emoji} の絵文字を冒頭1文字で使う
- 押しつけがましくなく、温かく、迷っている人に寄り添う
- 最後に「LINE {line_url}」へ自然に誘導する（URL丸出しでも可）
- 「ありがとうございます」は使わない
- 語尾は「〜だよ」「〜ね」「〜から」「〜していい」など柔らかく

返信文のみ出力してください。"""

    resp = client.messages.create(
        model=MODEL_LIGHT,
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip().replace("**", "")


def _generate_reply(comment_text: str, post_text: str, profile: dict, pattern_id: str = "") -> str:
    """
    コメントへの時雨らしい返信を生成する。
    短く（60〜130字）、押しつけがましくなく、温かく。
    悩みキーワードがあれば自然に鑑定へ誘導する。
    """
    distressed = _is_distressed(comment_text)

    # card_pick: A/B/C コメントには専用返信
    if pattern_id == "card_pick":
        choice = _is_card_pick_comment(comment_text)
        if choice:
            return _generate_card_pick_reply(choice, comment_text, profile)

    # hesitation_break: 踏み切れない理由 A/B/C には専用返信
    if pattern_id == "hesitation_break" and not distressed:
        choice = _is_hesitation_comment(comment_text)
        if choice:
            return _generate_hesitation_reply(choice, profile)

    has_signal = _has_consult_signal(comment_text)
    is_q = _is_question(comment_text)
    line_url = profile.get("line_url", "https://lin.ee/TJg5dru")

    cta_rule = (
        f"- 返信の最後の1行に「もし詳しく話したい時はプロフィールのリンクから相談できるよ」"
        f"または「気になることがあれば LINE {line_url} でも聞けるよ」を自然に1行添える"
        f"（コメントの流れを壊さない程度にさりげなく）"
        if has_signal
        else "- 鑑定への直接誘導は不要（自然な会話の中で信頼を積む）"
    )

    # 返信募集のコメントには3〜4回に1回、モニターを一言添える（つらいコメントは除く）
    if pattern_id == "reply_magnet" and not has_signal and not distressed and random.random() < 0.28:
        cta_rule = (
            f"- 返信の最後に1行「もっと詳しく今の吉方位を見たいなら、1,000円のモニターでリーディングしてるよ {coconala_url('threads_reply')}」"
            "の形で、押しつけず自然に添える"
        )
    if distressed:
        cta_rule = (
            f"- 相手はつらさを訴えている。最後に「よかったらLINEで話を聞かせてね（相談は無料） {line_url}」のように、やさしくLINEへ案内する\n"
            "- 鑑定の料金・有料サービス・Coconalaの案内は入れない\n"
            "- 運気や方位の話で原因を決めつけず、まず気持ちを受け止める。不安をあおらない"
        )
    if pattern_id == "reply_magnet":
        if not distressed:
            # 返信募集は全員にリンクを付けず、4回に1回だけモニターを添える
            cta_rule = (
                f"- 返信の最後に1行「もっと詳しく見たいなら、1,000円のモニターでリーディングしてるよ {coconala_url('threads_reply')}」の形で自然に添える"
                if random.random() < 0.25
                else "- URL・LINE・鑑定サービスの案内は一切入れない"
            )
        cta_rule += f"\n- 投稿で約束した内容に答える。吉方位は「{_pick_direction(comment_text, post_text)}」と具体的に伝え（他の方角は出さない）、今日できる行動を1つ添える"
        cta_rule += "\n- コメントが番号だけなら、元の投稿のその番号の選択肢を選んだものとして返す"

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    if is_q:
        # 質問コメント: まず答える → 龍脈の視点で補足 → 問いかけ
        _Q_STYLES = [
            "質問に直接答える（Yes/Noを明確に）→龍脈命術の視点で補足1行→興味を引く問いかけ",
            "「いい質問だね」などで受け取る→答えを龍脈の言葉で1〜2行→「試してみたらどうだった？」",
            "答えを先に断言する→なぜそうかを気の流れで一言説明→軽い問いかけ",
        ]
        style = random.choice(_Q_STYLES)
        prompt = f"""あなたは占術家「時雨（しぐれ）」です。
Threadsへの投稿に質問コメントが届きました。時雨として返信してください。

【元の投稿】
{post_text[:200]}

【届いた質問コメント】
{comment_text}

【今回の返信スタイル（これに従う）】
{style}

【返信ルール — 質問なので必ずこれを守る】
- 60〜130字で返す
- 🚨 最重要: 質問に対して「答え」を最初に返すこと。感情の反射・言い換え・共感だけで終わるのは不合格
  × 不合格例: 「「物から」って感じてるんだね」→ これは答えじゃない
  ○ 合格例: 「物から始めるのは全然アリだよ。龍脈命術でも〜」
- 「ありがとうございます」は使わない
- 相手が書いていないこと（生年月日・年齢・性別・家族など）を推測して事実のように書かない
- 龍脈命術・気の流れの視点を自然に1行添える（説明口調は禁止）
- 返信の末尾に軽い問いかけを入れてスレッドを続かせる
{cta_rule}
- 語尾は「〜だよ」「〜ね」「〜かも」など柔らかく
- 絵文字は0〜1個

返信文のみ出力してください。"""
    else:
        # 感想・共感・反応コメント: 受け止め → 龍脈の視点 → 問いかけ
        _REPLY_STYLES = [
            "受け止め共感→龍脈の視点で状況を一言→短い問いかけ",
            "コメントの1語を引用して受け止め→方位・気の流れ解釈1行→余韻のある締め",
            "驚きや嬉しさを最初に→その人の状況に合った気の流れ解釈→「何か変化あったら教えてね」",
            "相手の状況を1行で言い当てる→龍脈命術的な読み→背中を押す一言",
            "シンプルな共感1行→吉方位ヒントを自然に→軽い問いかけ",
        ]
        style = random.choice(_REPLY_STYLES)
        prompt = f"""あなたは占術家「時雨（しぐれ）」です。
Threadsへの投稿にコメントが届きました。時雨として返信してください。

【元の投稿】
{post_text[:200]}

【届いたコメント】
{comment_text}

【今回の返信スタイル（これに従う）】
{style}

【返信ルール】
- 60〜130字で返す
- 相手が書いていないこと（生年月日・年齢・性別・家族など）を推測して事実のように書かない
- 「ありがとうございます」は使わない（代わりに「嬉しい」「届いてよかった」など）
- コメントの具体的な言葉を1つ拾って受け止める（「〜って感じてるんだね」など）
- 龍脈命術・吉方位・気の流れの視点を必ず含める（説明口調は禁止）
- 龍脈命術の説明は文脈に合う場合のみ1行で自然に入れる（無理に入れない）
- 返信の末尾に軽い問いかけを入れてスレッドを続かせる
{cta_rule}
- 語尾は「〜だよ」「〜ね」「〜かも」など柔らかく
- 絵文字は0〜1個

返信文のみ出力してください。"""

    resp = client.messages.create(
        model=MODEL_LIGHT,
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip().replace("**", "")


def _classify_nested_comment(text: str) -> str:
    """ネストコメントの種別を判定：high_interest / question / casual"""
    question_words = ["どうすれ", "どうやって", "なぜ", "なんで", "教えて", "知りたい", "気になる", "具体的", "詳しく", "相談"]
    casual_words = ["ありがとう", "感謝", "笑", "w", "🙏", "😊", "なるほど", "そうなんだ", "へえ"]
    high_words = ["やってみたい", "試してみたい", "お願い", "お願いしたい", "鑑定", "申し込み", "LINE"]

    text_lower = text.lower()
    if any(w in text for w in high_words):
        return "high_interest"
    if (any(w in text for w in question_words) and "？" in text) or text.endswith("？") or text.endswith("?"):
        return "question"
    if any(w in text_lower for w in casual_words) and len(text) < 30:
        return "casual"
    if "？" in text or "?" in text:
        return "question"
    if len(text) < 20:
        return "casual"
    return "high_interest"


_CLOSING_CV_COUNT_FILE = "state/closing_cv_count.json"

def _get_closing_cv_destination(profile: dict) -> tuple[str, str]:
    """
    2往復目以降は Coconala モニターへ固定誘導する。
    Returns: (destination_label, url)
    """
    return "Coconala", coconala_url("threads_reply")


def _generate_closing_reply(
    nested_comment: str,
    original_comment: str,
    post_text: str,
    profile: dict,
) -> str:
    """
    自分の返信に届いた再コメントへの返信を生成する（2往復目以降）。
    コメントタイプに関わらず常にCVCTAを含める。
    LINE / Coconala を交互に誘導し、どちらの経路のCVが高いか計測する。
    """
    if _is_distressed(nested_comment) or _is_distressed(original_comment):
        # 有料誘導なしの返信にする（過去のコメントのつらさも引き継ぐ）
        return _generate_reply(f"{original_comment}\n{nested_comment}", post_text, profile)

    comment_type = _classify_nested_comment(nested_comment)
    dest_label, dest_url = _get_closing_cv_destination(profile)

    if comment_type == "casual":
        length_rule = "- 40〜80字で完結させる"
        # お礼や短い一言にはリンクを付けない
        cta_instruction = (
            "- 会話を温かく受け止める。URLや鑑定の案内は入れない\n"
            "- 相手が星座や生年月日を伝えてきた場合は、吉方位を1つ具体的に答える"
        )
    elif comment_type == "question":
        length_rule = "- 60〜100字で完結させる"
        cta_instruction = (
            f"- 質問に1行で答えたあと、「もっと詳しく知りたければ1,000円モニターで試してみて」と添える\n"
            f"- URL: {dest_url}（文末に自然に置く）"
        )
    else:  # high_interest
        length_rule = "- 50〜90字で完結させる"
        cta_instruction = (
            f"- 「気になるなら1,000円のモニターから試してみて」という自然なひと押しを添える\n"
            f"- URL: {dest_url}（文末に置く）"
        )

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = f"""あなたは占術家「時雨（しぐれ）」です。
Threadsでの会話が2往復続いています。相手がまた返信してくれました。
下のルールに従って返信を書いてください。

【元の投稿】
{post_text[:150]}

【相手の最初のコメント】
{original_comment[:100]}

【相手の返信（今回届いたもの）】
{nested_comment}

【ルール】
{length_rule}
- 押しつけがましくなく、温かく、会話の自然な続きとして書く
- 相手が書いていないこと（生年月日・年齢・性別・家族など）を推測して事実のように書かない
{cta_instruction}
- 「ありがとうございます」は使わない
- 語尾は「〜だよ」「〜ね」「〜かも」など柔らかく
- 絵文字は0〜1個

返信文のみ出力してください。"""

    resp = client.messages.create(
        model=MODEL_LIGHT,
        max_tokens=200,
        messages=[{"role": "user", "content": prompt}],
    )
    return resp.content[0].text.strip().replace("**", "")


def run() -> dict:
    """
    Returns:
        {"replied": int, "nested_replied": int, "skipped": int, "errors": int}
    """
    profile = load_json(ACCOUNT_PROFILE_FILE, default={})
    history = load_history(limit=200)
    replied_ids = load_replied_comments()

    # 対象投稿：直近 REPLY_TARGET_DAYS 日以内に投稿されたもの
    cutoff = (datetime.now() - timedelta(days=REPLY_TARGET_DAYS)).isoformat()
    target_posts = [
        h for h in history
        if h.get("threads_post_id")
        and h.get("posted_at", "") >= cutoff
        and not h.get("is_mock")
    ]
    # reply_magnet を先頭に移動（返信約束を最優先で処理する）
    target_posts.sort(key=lambda p: (0 if p.get("pattern_id") == "reply_magnet" else 1, p.get("posted_at", "")))

    replied = 0
    nested_replied = 0
    skipped = 0
    errors = 0

    # 直近3日に reply_magnet があれば上限を拡大する（コメントが翌日以降も届くため）
    recent_cutoff = (datetime.now() - timedelta(days=3)).isoformat()
    has_recent_reply_magnet = any(
        p.get("pattern_id") == "reply_magnet" and p.get("posted_at", "") >= recent_cutoff
        for p in target_posts
    )
    effective_max = 30 if has_recent_reply_magnet else MAX_REPLIES_PER_RUN

    own_username = profile.get("accounts", {}).get("threads", "").lstrip("@").lower()

    # ── フェーズ1: 投稿への新規コメントに返信 ────────────────

    for post in target_posts:
        if replied + nested_replied >= effective_max:
            break

        post_id = post["threads_post_id"]
        post_text = post.get("text", "")
        post_pattern_id = post.get("pattern_id", "")
        comments = _get_replies(post_id)

        for comment in comments:
            if replied + nested_replied >= effective_max:
                break

            cid = comment.get("id", "")
            comment_text = comment.get("text", "").strip()

            # 自分自身のコメント = ツリー2投稿目。そのIDへのユーザーコメントも返信対象にする
            commenter = comment.get("username", "").lstrip("@").lower()
            if own_username and commenter == own_username:
                sub_post_id = cid
                sub_post_text = comment_text
                sub_comments = _get_replies(sub_post_id)
                for sc in sub_comments:
                    if replied + nested_replied >= effective_max:
                        break
                    sc_id = sc.get("id", "")
                    sc_text = sc.get("text", "").strip()
                    sc_user = sc.get("username", "").lstrip("@").lower()
                    if own_username and sc_user == own_username:
                        continue
                    if sc_id in replied_ids or not sc_text:
                        continue
                    if _hold_if_crisis(sc_id, sc_text, sc_user):
                        continue
                    try:
                        reply_text = _generate_reply(sc_text, sub_post_text, profile, post_pattern_id)
                        reply_id = _post_reply(sc_id, reply_text)
                        if reply_id:
                            mark_comment_replied(sc_id)
                            save_our_reply_id(reply_id, sub_post_text, sc_text)
                            replied += 1
                            print(f"  💬 ツリー返信: 「{sc_text[:30]}」→ 「{reply_text[:40]}」")
                            time.sleep(3)
                        else:
                            errors += 1
                    except Exception as e:
                        print(f"  ツリーリプライ生成エラー: {e}")
                        errors += 1
                skipped += 1
                continue

            # 返信済みはスキップ
            if cid in replied_ids:
                skipped += 1
                continue

            # 空コメントはスキップ
            if not comment_text:
                skipped += 1
                continue

            if _hold_if_crisis(cid, comment_text, commenter):
                continue

            try:
                reply_text = _generate_reply(comment_text, post_text, profile, post_pattern_id)
                reply_id = _post_reply(cid, reply_text)
                if reply_id:
                    mark_comment_replied(cid)
                    # 自分の返信IDを記録（ネスト返信検出用）
                    save_our_reply_id(reply_id, post_text, comment_text)
                    replied += 1
                    print(f"  💬 返信: 「{comment_text[:30]}」→ 「{reply_text[:40]}」")
                    time.sleep(3)
                else:
                    errors += 1
            except Exception as e:
                print(f"  リプライ生成エラー: {e}")
                errors += 1

    # ── フェーズ2: 自分の返信に届いたネストコメントへのクロージング ──

    our_reply_ids = load_our_reply_ids()
    replied_ids = load_replied_comments()  # フェーズ1後に再読み込み

    for our_reply_id, ctx in our_reply_ids.items():
        if replied + nested_replied >= effective_max:
            break

        nested_comments = _get_replies(our_reply_id)
        for nc in nested_comments:
            if replied + nested_replied >= effective_max:
                break

            nid = nc.get("id", "")
            nested_text = nc.get("text", "").strip()
            commenter = nc.get("username", "").lstrip("@").lower()

            # 自分自身のコメントはスキップ
            if own_username and commenter == own_username:
                skipped += 1
                continue

            # 返信済みはスキップ
            if nid in replied_ids:
                skipped += 1
                continue

            # 空コメントはスキップ
            if not nested_text:
                skipped += 1
                continue

            if _hold_if_crisis(nid, nested_text, commenter):
                continue

            try:
                closing_text = _generate_closing_reply(
                    nested_text,
                    ctx.get("comment_text", ""),
                    ctx.get("post_text", ""),
                    profile,
                )
                reply_id = _post_reply(nid, closing_text)
                if reply_id:
                    mark_comment_replied(nid)
                    # クロージング返信のIDも記録して3往復目も捕捉できるようにする
                    save_our_reply_id(reply_id, ctx.get("post_text", ""), nested_text)
                    nested_replied += 1
                    print(f"  🔁 ネスト返信: 「{nested_text[:30]}」→ 「{closing_text[:40]}」")
                    time.sleep(3)
                else:
                    errors += 1
            except Exception as e:
                print(f"  ネストリプライ生成エラー: {e}")
                errors += 1

    return {
        "replied": replied,
        "nested_replied": nested_replied,
        "skipped": skipped,
        "errors": errors,
    }


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=2))
