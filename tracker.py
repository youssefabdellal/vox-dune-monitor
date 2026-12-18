import os
import json
import time
import requests
from playwright.sync_api import sync_playwright

BASE_URL = "https://egy.voxcinemas.com"
START_URL = BASE_URL + "/showtimes/city-centre-almaza"
MOVIE_SLUG = "dune-part-three"
CINEMA = "City Centre Almaza"
TARGET_FORMATS = {"IMAX", "4DX"}
MAX_RETRIES = 3
STATE_FILE = "state.json"

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
PROXY_URL = os.getenv("PROXY_URL")  # optional, e.g. http://user:pass@host:port

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def open_page(page, url, retries=MAX_RETRIES):
    for attempt in range(1, retries + 1):
        try:
            print(f"Opening page (attempt {attempt}/{retries}): {url}")
            response = page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=45000
            )
            if response and response.status == 200:
                # Make sure the showtimes markup is actually rendered
                page.wait_for_selector(
                    "nav.date-filter, article.movie-compare",
                    state="attached",
                    timeout=30000
                )
                return response
            status = response.status if response else "No response"
            print(f"Invalid response: {status}")
        except Exception as error:
            print(f"Navigation failed: {error}")

        if attempt < retries:
            print("Retrying in 5 seconds...")
            page.wait_for_timeout(5000)

    raise RuntimeError(f"Could not open page after {retries} attempts: {url}")


def extract_showtimes(page):
    return page.evaluate("""
        () => {
            const article = document.querySelector(
                'article.movie-compare[data-slug="dune-part-three"]'
            );

            if (!article) {
                return { found: false, screenings: [] };
            }

            const date = document.querySelector('input[name="d"]')?.value || "unknown";
            const screenings = [];

            for (const section of article.querySelectorAll(".dates")) {
                const cinema = section.querySelector("h3")?.innerText.trim();
                if (cinema !== "City Centre Almaza") continue;

                for (const row of section.querySelectorAll("ol.showtimes > li")) {
                    const format = row.querySelector(":scope > strong")?.innerText.trim();
                    if (!["IMAX", "4DX"].includes(format)) continue;

                    for (const session of row.querySelectorAll("li[data-id]")) {
                        const element = session.querySelector(".showtime");
                        if (!element) continue;

                        const available =
                            element.tagName === "A" &&
                            !element.classList.contains("unavailable");

                        screenings.push({
                            date: date,
                            format: format,
                            time: element.innerText.trim(),
                            screening_id: session.dataset.id,
                            available: available
                        });
                    }
                }
            }

            return { found: true, screenings: screenings };
        }
    """)


def scan_vox():
    print("\nStarting Dune showtime scan...")
    all_screenings = []
    found_movie_pages = 0

    with sync_playwright() as p:
        launch_options = {
            "headless": True,
            "args": ["--disable-http2", "--no-sandbox"],
        }
        if PROXY_URL:
            launch_options["proxy"] = {"server": PROXY_URL}
            print("Using proxy from PROXY_URL.")
        browser = p.chromium.launch(**launch_options)
        context = browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            timezone_id="Africa/Cairo",
        )
        try:
            page = context.new_page()
            print("Opening VOX...")
            open_page(page, START_URL)

            date_links = page.locator(
                'nav.date-filter a[href*="d="]'
            ).evaluate_all("(links) => links.map(link => link.href)")

            pages_to_check = [START_URL]
            for link in date_links:
                if link not in pages_to_check:
                    pages_to_check.append(link)

            if len(pages_to_check) < 2:
                raise RuntimeError("Not enough date pages found.")

            print(f"Found {len(pages_to_check)} date pages.")

            result = extract_showtimes(page)
            if result["found"]:
                found_movie_pages += 1
                all_screenings.extend(result["screenings"])
            page.close()

            for index, url in enumerate(pages_to_check[1:], start=2):
                print(f"\nChecking date page {index}/{len(pages_to_check)}")
                time.sleep(2)
                date_page = context.new_page()
                try:
                    open_page(date_page, url)
                    result = extract_showtimes(date_page)
                    if not result["found"]:
                        print("Dune not listed on this date.")
                        continue
                    found_movie_pages += 1
                    all_screenings.extend(result["screenings"])
                finally:
                    date_page.close()

            if found_movie_pages == 0:
                raise RuntimeError("Dune was not found on any date page.")

            for screening in all_screenings:
                status = "BOOKABLE" if screening["available"] else "NOT AVAILABLE"
                print(
                    f'{screening["date"]} | {screening["format"]} | '
                    f'{screening["time"]} | {status}'
                )

            print("\nAll date pages scanned successfully.")
            return all_screenings
        finally:
            browser.close()


def screening_key(screening):
    return f'{screening["date"]}|{screening["format"]}|{screening["time"]}'


def load_state():
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as file:
            return json.load(file)
    except (json.JSONDecodeError, OSError) as error:
        raise RuntimeError(f"Could not read previous state: {error}") from error


def save_state(state):
    temporary_file = STATE_FILE + ".tmp"
    with open(temporary_file, "w", encoding="utf-8") as file:
        json.dump(state, file, indent=4)
    os.replace(temporary_file, STATE_FILE)


def detect_changes(old_state, new_screenings):
    current_state = {
        screening_key(screening): screening
        for screening in new_screenings
    }

    if old_state is None:
        return current_state, [], True

    events = []
    for key, screening in current_state.items():
        old_screening = old_state.get(key)

        if old_screening is None:
            if screening["available"]:
                events.append(("NEW SHOWTIME", screening))
        elif not old_screening["available"] and screening["available"]:
            events.append(("NOW BOOKABLE", screening))

    return current_state, events, False


def send_telegram(events):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError(
            "Telegram credentials are missing. Configure GitHub Secrets."
        )

    if not events:
        return

    message = "DUNE SHOWTIME ALERT\n"
    message += "VOX Cinemas - City Centre Almaza\n\n"

    for event_type, screening in events:
        message += f'{event_type}\n'
        message += f'Date: {screening["date"]}\n'
        message += f'Format: {screening["format"]}\n'
        message += f'Time: {screening["time"]}\n'
        message += "Status: BOOKABLE\n\n"

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        data={"chat_id": TELEGRAM_CHAT_ID, "text": message},
        timeout=20
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram API error: {result}")

    print("Telegram notification sent successfully.")


def main():
    print("=" * 45)
    print("VOX DUNE SHOWTIME MONITOR")
    print(f"Cinema: {CINEMA}")
    print("Formats: IMAX and 4DX")
    print("Mode: one scan per GitHub Actions run")
    print("=" * 45)

    old_state = load_state()
    new_screenings = scan_vox()
    print(f"\nTotal screenings found: {len(new_screenings)}")

    current_state, events, first_scan = detect_changes(
        old_state, new_screenings
    )

    if first_scan:
        save_state(current_state)
        print("\nInitial baseline saved. No notifications sent.")
    elif events:
        print("\n========== NEW EVENTS ==========")
        for event_type, screening in events:
            print(
                f'{event_type}: {screening["date"]} | '
                f'{screening["format"]} | {screening["time"]}'
            )

        # Save state only after Telegram confirms successful delivery.
        send_telegram(events)
        save_state(current_state)
        print("\nState updated successfully.")
    else:
        save_state(current_state)
        print("\nNo new showtimes or availability changes.")

    print("\nScan completed.")


if __name__ == "__main__":
    main()
