import datetime
import json
import os
import requests
import tweepy
from google import genai
from google.genai import types
from pydantic import BaseModel

DEALS_FILE = "docs/deals.json"
RANKING_FILE = "docs/ranking.json"
MAX_DEALS = 60
SITE_URL = os.environ.get("SITE_URL", "")

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
X_API_KEY = os.environ.get("X_API_KEY")
X_API_SECRET = os.environ.get("X_API_SECRET")
X_ACCESS_TOKEN = os.environ.get("X_ACCESS_TOKEN")
X_ACCESS_SECRET = os.environ.get("X_ACCESS_SECRET")


class GameCopy(BaseModel):
    site_summary: str
    x_post: str
    target_player: str


def load_deals() -> list[dict]:
    if not os.path.exists(DEALS_FILE):
        return []
    with open(DEALS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_deals(deals: list[dict]) -> None:
    with open(DEALS_FILE, "w", encoding="utf-8") as f:
        json.dump(deals[:MAX_DEALS], f, ensure_ascii=False, indent=2)


def update_steam_ranking() -> None:
    url = "https://store.steampowered.com/api/featuredcategories"
    params = {"cc": "jp", "l": "japanese"}
    res = requests.get(url, params=params, timeout=15)
    res.raise_for_status()
    top_sellers = res.json().get("top_sellers", {}).get("items", [])

    ranking = []
    seen = set()
    for item in top_sellers:
        app_id = item.get("id")
        if not app_id or app_id in seen:
            continue
        seen.add(app_id)

        final_yen = item.get("final_price", 0) // 100
        discount = item.get("discount_percent", 0)
        price_text = "無料プレイ" if final_yen == 0 else f"{final_yen:,}円"

        ranking.append({
            "rank": len(ranking) + 1,
            "title": item["name"],
            "price": price_text,
            "discount_percent": discount,
            "image": item.get("header_image", ""),
            "url": f"https://store.steampowered.com/app/{app_id}/",
        })
        if len(ranking) >= 10:
            break

    with open(RANKING_FILE, "w", encoding="utf-8") as f:
        json.dump(ranking, f, ensure_ascii=False, indent=2)
    print(f"人気ランキングTOP{len(ranking)}を更新しました。")


def fetch_epic_free_games(existing_ids: set[str]) -> list[dict]:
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

        game_id = f"epic_{el['id']}"
        if game_id in existing_ids:
            continue

        slug = el.get("productSlug") or (el.get("catalogNs", {}).get("mappings") or [{}])[0].get("pageSlug", "")
        store_url = f"https://store.epicgames.com/ja/p/{slug}" if slug else "https://store.epicgames.com/ja/free-games"
        img = next((i["url"] for i in el.get("keyImages", []) if i.get("type") in ("OfferImageWide", "Thumbnail")), "")

        found.append({
            "id": game_id,
            "store": "Epic Games",
            "title": el["title"],
            "original_price": "有料",
            "final_price": "無料（0円）",
            "discount_percent": 100,
            "url": store_url,
            "image": img,
            "description": el.get("description", ""),
        })
    return found


def fetch_steam_specials(existing_ids: set[str]) -> list[dict]:
    url = "https://store.steampowered.com/api/featuredcategories"
    params = {"cc": "jp", "l": "japanese"}
    res = requests.get(url, params=params, timeout=15)
    res.raise_for_status()
    items = res.json().get("specials", {}).get("items", [])

    found = []
    for item in items:
        discount = item.get("discount_percent", 0)
        if discount < 50:
            continue
        game_id = f"steam_{item['id']}"
        if game_id in existing_ids:
            continue

        orig_yen = item.get("original_price", 0) // 100
        final_yen = item.get("final_price", 0) // 100
        if final_yen <= 0:
            continue

        found.append({
            "id": game_id,
            "store": "Steam",
            "title": item["name"],
            "original_price": f"{orig_yen:,}円",
            "final_price": f"{final_yen:,}円",
            "discount_percent": discount,
            "url": f"https://store.steampowered.com/app/{item['id']}/",
            "image": item.get("header_image", ""),
            "description": "",
        })
    return found


def generate_game_copy(game: dict) -> GameCopy:
    client = genai.Client(api_key=GEMINI_API_KEY)
    prompt = f"""
以下のPCゲームセール情報について、サイト掲載用の解説とX（旧Twitter）の速報投稿文をJSONで生成してください。

【ルール】
- タイトルや割引率など与えられた事実のみを使い、存在しない特典や評価を捏造しない
- x_postは全角80文字以内で「お得感・ゲームの魅力」が伝わる自然な文にする（URLやハッシュタグは含めない）
- site_summaryは100〜140字で、どんなゲームかと今回のセールのお得度を分かりやすくまとめる

【ゲーム情報】
ストア: {game['store']}
タイトル: {game['title']}
通常価格: {game['original_price']} → セール価格: {game['final_price']}（{game['discount_percent']}%OFF）
補足: {game['description'][:200]}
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
    return response.parsed


def post_to_x(game: dict, copy: GameCopy) -> None:
    if not all([X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_SECRET]):
        print("X APIキーが未設定のためSNS投稿をスキップします。")
        return

    tag = "#無料配布" if game["discount_percent"] == 100 else f"#{game['discount_percent']}パーセントOFF"
    link = SITE_URL if SITE_URL else game["url"]
    text = (
        f"【{game['store']}】{game['title']}\n"
        f"{game['original_price']} → {game['final_price']}\n\n"
        f"{copy.x_post}\n"
        f"#Steam #PCゲーム {tag}\n"
        f"{link}"
    )

    client = tweepy.Client(
        consumer_key=X_API_KEY,
        consumer_secret=X_API_SECRET,
        access_token=X_ACCESS_TOKEN,
        access_token_secret=X_ACCESS_SECRET,
    )
    client.create_tweet(text=text)
    print("Xへの投稿が完了しました。")


def main() -> None:
    update_steam_ranking()

    deals = load_deals()
    existing_ids = {d["id"] for d in deals}

    candidates = fetch_epic_free_games(existing_ids) or fetch_steam_specials(existing_ids)
    if not candidates:
        print("新しく紹介できるセール・無料配布はありませんでした。")
        return

    target = candidates[0]
    copy = generate_game_copy(target)

    new_entry = {
        "id": target["id"],
        "store": target["store"],
        "title": target["title"],
        "original_price": target["original_price"],
        "final_price": target["final_price"],
        "discount_percent": target["discount_percent"],
        "url": target["url"],
        "image": target["image"],
        "summary": copy.site_summary,
        "target_player": copy.target_player,
        "updated_at": datetime.date.today().isoformat(),
    }

    deals.insert(0, new_entry)
    save_deals(deals)
    print(f"サイトデータを更新しました: {target['title']}")

    post_to_x(target, copy)


if __name__ == "__main__":
    main()
