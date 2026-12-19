from datetime import datetime as dt_cls, timedelta, timezone
import json
import os
import re
import requests
from google import genai
from google.genai import types
from pydantic import BaseModel

DEALS_FILE = "docs/deals.json"
RANKING_FILE = "docs/ranking.json"
MAX_DEALS = 60
SITE_URL = os.environ.get("SITE_URL", "")

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
BLUESKY_HANDLE = os.environ.get("BLUESKY_HANDLE", "").strip()
BLUESKY_APP_PASSWORD = os.environ.get("BLUESKY_APP_PASSWORD", "").strip()

JST = timezone(timedelta(hours=9))
BSKY_API_BASE = "https://bsky.social/xrpc"


class GameCopy(BaseModel):
    site_summary: str
    sns_post: str
    target_player: str


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def build_bsky_facets(text: str) -> list[dict]:
    """URLとハッシュタグをBluesky上でクリック可能にするfacetsをUTF-8バイト位置で生成"""
    text_bytes = text.encode("utf-8")
    facets = []

    # URLリンク
    for m in re.finditer(rb"https?://[^\s]+", text_bytes):
        url = m.group(0).decode("utf-8")
        facets.append({
            "index": {"byteStart": m.start(), "byteEnd": m.end()},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })

    # ハッシュタグ（日本語対応）
    for m in re.finditer(r"#([^\s#]+)".encode("utf-8"), text_bytes):
        tag = m.group(1).decode("utf-8")
        facets.append({
            "index": {"byteStart": m.start(), "byteEnd": m.end()},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}],
        })

    return facets


def post_to_bluesky(text: str) -> None:
    if not BLUESKY_HANDLE or not BLUESKY_APP_PASSWORD:
        print("Blueskyの認証情報が未設定のためSNS投稿をスキップします。")
        return

    # 1. セッション作成
    auth_res = requests.post(
        f"{BSKY_API_BASE}/com.atproto.server.createSession",
        json={"identifier": BLUESKY_HANDLE, "password": BLUESKY_APP_PASSWORD},
        timeout=15,
    )
    auth_res.raise_for_status()
    session = auth_res.json()

    # 2. 投稿レコード作成
    created_at = getattr(dt_cls, "now")(timezone.utc).isoformat().replace("+00:00", "Z")
    record = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "createdAt": created_at,
    }
    facets = build_bsky_facets(text)
    if facets:
        record["facets"] = facets

    post_res = requests.post(
        f"{BSKY_API_BASE}/com.atproto.repo.createRecord",
        headers={"Authorization": f"Bearer {session['accessJwt']}"},
        json={
            "repo": session["did"],
            "collection": "app.bsky.feed.post",
            "record": record,
        },
        timeout=15,
    )
    post_res.raise_for_status()
    print("Blueskyへの投稿が完了しました。")


def fetch_epic_free_games_all() -> list[dict]:
    url = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
    params = {"locale": "ja", "country": "JP", "allowCountries": "JP"}
    res = requests.get(url, params=params, timeout=15)
    res.raise_for_status()
    elements = res.json()["data"]["Catalog"]["searchStore"]["elements"]

    found = []
    for el in elements:
        promos = (el.get("promotions") or {}).get("promotionalOffers") or []
        if not promos:
            continue
        offers = promos[0].get("promotionalOffers", [])
        is_free = any(
            o.get("discountSetting", {}).get("discountPercentage") == 0
            for o in offers
        )
        if not is_free:
            continue

        slug = el.get("productSlug") or (el.get("catalogNs", {}).get("mappings") or [{}])[0].get("pageSlug", "")
        store_url = f"https://store.epicgames.com/ja/p/{slug}" if slug else "https://store.epicgames.com/ja/free-games"
        img = next((i["url"] for i in el.get("keyImages", []) if i.get("type") in ("OfferImageWide", "Thumbnail")), "")

        found.append({
            "id": f"epic_{el['id']}",
            "store": "Epic Games",
            "title": el["title"],
            "original_price_num": 0,
            "final_price_num": 0,
            "original_price": "有料",
            "final_price": "無料（0円）",
            "discount_percent": 100,
            "url": store_url,
            "image": img,
            "description": el.get("description", ""),
        })
    return found


def fetch_steam_categories() -> tuple[list[dict], list[dict]]:
    url = "https://store.steampowered.com/api/featuredcategories"
    params = {"cc": "jp", "l": "japanese"}
    res = requests.get(url, params=params, timeout=15)
    res.raise_for_status()
    data = res.json()

    def normalize(items: list[dict]) -> list[dict]:
        result = []
        seen = set()
        for item in items:
            app_id = item.get("id")
            if not app_id or app_id in seen:
                continue
            seen.add(app_id)
            orig_yen = item.get("original_price", 0) // 100
            final_yen = item.get("final_price", 0) // 100
            discount = item.get("discount_percent", 0)
            result.append({
                "id": f"steam_{app_id}",
                "store": "Steam",
                "title": item["name"],
                "original_price_num": orig_yen,
                "final_price_num": final_yen,
                "original_price": f"¥{orig_yen:,}" if orig_yen > 0 else "",
                "final_price": "無料" if final_yen == 0 else f"¥{final_yen:,}",
                "discount_percent": discount,
                "image": item.get("header_image", ""),
                "url": f"https://store.steampowered.com/app/{app_id}/",
                "description": "",
            })
        return result

    top_sellers = normalize(data.get("top_sellers", {}).get("items", []))
    specials = normalize(data.get("specials", {}).get("items", []))
    return top_sellers, specials


def build_all_rankings(today_str: str, top_sellers: list[dict], specials: list[dict], epic_free: list[dict]) -> tuple[dict, bool]:
    old_data = load_json(RANKING_FILE, {})
    already_posted = isinstance(old_data, dict) and old_data.get("updated_at") == today_str

    merged_sales = {g["id"]: g for g in (specials + top_sellers) if g["discount_percent"] > 0}
    sales_list = list(merged_sales.values())

    top_10 = [{**g, "rank": i + 1} for i, g in enumerate(top_sellers[:10])]

    by_discount = sorted(
        [g for g in sales_list if g["discount_percent"] < 100],
        key=lambda x: (-x["discount_percent"], x["final_price_num"])
    )[:10]
    discount_10 = [{**g, "rank": i + 1} for i, g in enumerate(by_discount)]

    by_price = sorted(
        [g for g in sales_list if g["final_price_num"] > 0],
        key=lambda x: (x["final_price_num"], -x["discount_percent"])
    )[:10]
    price_10 = [{**g, "rank": i + 1} for i, g in enumerate(by_price)]

    steam_free = [g for g in sales_list if g["discount_percent"] == 100]
    free_list = [{**g, "rank": i + 1} for i, g in enumerate(epic_free + steam_free)]

    ranking_data = {
        "updated_at": today_str,
        "top_sellers": top_10,
        "discount_ranking": discount_10,
        "price_ranking": price_10,
        "free_games": free_list,
    }
    save_json(RANKING_FILE, ranking_data)
    print("各種ランキングデータを更新しました。")
    return ranking_data, (not already_posted)


def post_ranking_to_bsky(ranking_data: dict) -> None:
    top = ranking_data.get("top_sellers", [])
    if len(top) < 3:
        return

    lines = ["【今日のSteam人気ランキング TOP3】\n"]
    for i in range(3):
        r = top[i]
        off = f" (-{r['discount_percent']}%)" if r["discount_percent"] > 0 else ""
        title = r["title"][:26] + ("…" if len(r["title"]) > 26 else "")
        lines.append(f"{i+1}位 {title}｜{r['final_price']}{off}")

    lines.append("\n割引率・最安値ランキング＆無料配布まとめ↓")
    if SITE_URL:
        lines.append(SITE_URL)
    lines.append("#Steam #PCゲーム #ゲームセール")

    post_to_bluesky("\n".join(lines))


def generate_game_copy(game: dict) -> dict:
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
以下のPCゲームセール情報について、サイト掲載用の解説とSNS（Bluesky）用の速報投稿文をJSONで生成してください。

【ルール】
- タイトルや割引率など与えられた事実のみを使い、存在しない特典や評価を捏造しない
- sns_postは全角100文字以内で「お得感・ゲームの魅力」が伝わる自然な文にする（URLやハッシュタグは含めない）
- site_summaryは100〜140字で、どんなゲームかと今回のセールのお得度を分かりやすくまとめる

【ゲーム情報】
ストア: {game['store']}
タイトル: {game['title']}
通常価格: {game['original_price']} → セール価格: {game['final_price']}（{game['discount_percent']}%OFF）
補足: {game.get('description', '')[:200]}
"""
    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=GameCopy,
            temperature=0.6,
        ),
    )
    return response.parsed.model_dump()


def post_deal_to_bsky(game: dict, copy_dict: dict) -> None:
    tag = "#無料配布" if game["discount_percent"] == 100 else f"#{game['discount_percent']}パーセントOFF"
    link = SITE_URL if SITE_URL else game["url"]
    text = (
        f"【{game['store']}】{game['title']}\n"
        f"{game['original_price']} → {game['final_price']}\n\n"
        f"{copy_dict['sns_post']}\n"
        f"#Steam #PCゲーム {tag}\n"
        f"{link}"
    )
    post_to_bluesky(text)


def main() -> None:
    today_str = getattr(dt_cls, "now")(JST).date().isoformat()
    top_sellers, specials = fetch_steam_categories()
    epic_free = fetch_epic_free_games_all()

    ranking_data, should_post_ranking = build_all_rankings(today_str, top_sellers, specials, epic_free)
    if should_post_ranking:
        post_ranking_to_bsky(ranking_data)

    deals = load_json(DEALS_FILE, [])
    existing_ids = {d["id"] for d in deals}

    steam_picks = [g for g in specials if g["discount_percent"] >= 50 and g["final_price_num"] > 0]
    candidates = [g for g in (epic_free + steam_picks) if g["id"] not in existing_ids]
    if not candidates:
        print("新しく紹介できるセール・無料配布はありませんでした。")
        return

    target = candidates[0]
    copy_dict = generate_game_copy(target)

    new_entry = {
        "id": target["id"],
        "store": target["store"],
        "title": target["title"],
        "original_price": target["original_price"],
        "final_price": target["final_price"],
        "discount_percent": target["discount_percent"],
        "url": target["url"],
        "image": target["image"],
        "summary": copy_dict["site_summary"],
        "target_player": copy_dict["target_player"],
        "updated_at": today_str,
    }

    deals.insert(0, new_entry)
    save_json(DEALS_FILE, deals[:MAX_DEALS])
    print(f"ピックアップを更新しました: {target['title']}")

    post_deal_to_bsky(target, copy_dict)


if __name__ == "__main__":
    main()
