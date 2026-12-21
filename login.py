# login.py
import os
from urllib.parse import parse_qs, urlparse
import config
from kiteconnect import KiteConnect
from playwright.sync_api import sync_playwright

USER_ID = ""
PASSWORD = ""
PIN = ""


def get_access_token():
    kite = KiteConnect(api_key=config.API_KEY)
    login_url = kite.login_url()
    captured_token = {"request_token": None}

    run_headless = os.name != "nt"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=run_headless)
        page = browser.new_page()

        def handle_request(request):
            if (
                "request_token=" in request.url
                and not captured_token["request_token"]
            ):
                parsed = urlparse(request.url)
                params = parse_qs(parsed.query)
                token = params.get("request_token", [None])[0]
                if token:
                    captured_token["request_token"] = token

        page.on("request", handle_request)

        print("Kite Connect ലോഗിൻ പേജിലേക്ക് പോകുന്നു...")
        page.goto(login_url)

        try:
            page.wait_for_selector("#userid", timeout=5000)
            print("ലോഗിൻ ചെയ്യുന്നു...")
            page.fill("#userid", USER_ID)
            page.fill("#password", PASSWORD)
            page.click('button[type="submit"]')

            page.wait_for_selector("#pin", timeout=60000)
            print("PIN / 2FA നൽകുന്നു...")
            page.fill("#pin", PIN)
            page.click('button[type="submit"]')
        except Exception:
            print("ലോഗിൻ ഘട്ടം ഒഴിവാക്കി തുടരുന്നു...")

        print("Request Token-നായി കാത്തിരിക്കുന്നു...")
        for _ in range(60):
            if captured_token["request_token"]:
                break
            if "request_token=" in page.url:
                parsed = urlparse(page.url)
                captured_token["request_token"] = parse_qs(parsed.query).get(
                    "request_token", [None]
                )[0]
                break
            page.wait_for_timeout(1000)

        request_token = captured_token["request_token"]

        if request_token:
            print(f"Request Token ലഭിച്ചു: {request_token}")
            try:
                data = kite.generate_session(
                    request_token, api_secret=config.API_SECRET
                )
                access_token = data["access_token"]
                print(f"Access Token ജനറേറ്റ് ചെയ്തു: {access_token}")

                token_path = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)), "access_token.txt"
                )
                with open(token_path, "w", encoding="utf-8") as f:
                    f.write(access_token)
                print("Access token 'access_token.txt' ൽ സേവ് ചെയ്തു.")
            except Exception as e:
                print(f"Token generation error: {e}")
        else:
            print(
                "Request Token ലഭിച്ചില്ല. TOTP/2FA മാനുവലായി നൽകേണ്ടതുണ്ടോ എന്ന്"
                " പരിശോധിക്കുക."
            )

        browser.close()


if __name__ == "__main__":
    get_access_token()
