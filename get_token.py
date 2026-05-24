from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import requests, os, webbrowser
from dotenv import load_dotenv

load_dotenv()

CLIENT_ID     = "863m3kdufsa4wz"
CLIENT_SECRET = "WPL_AP1.isJz2Ffj8b1AZtKG.p38oeQ=="
REDIRECT_URI  = "http://localhost:8000/callback"

AUTH_URL = (
    f"https://www.linkedin.com/oauth/v2/authorization"
    f"?response_type=code"
    f"&client_id={CLIENT_ID}"
    f"&redirect_uri={REDIRECT_URI}"
    f"&scope=openid%20profile%20w_member_social%20email"
)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        code = parse_qs(urlparse(self.path).query).get("code", [None])[0]
        if code:
            # Exchange code for token
            res = requests.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type":    "authorization_code",
                    "code":          code,
                    "client_id":     CLIENT_ID,
                    "client_secret": CLIENT_SECRET,
                    "redirect_uri":  REDIRECT_URI,
                }
            )
            token = res.json().get("access_token")

            # Get URN
            urn_res = requests.get(
                "https://api.linkedin.com/v2/userinfo",
                headers={"Authorization": f"Bearer {token}"}
            )
            urn = f"urn:li:member:{urn_res.json()['sub']}"

            

            print("\n✅ Copy these into your .env:\n")
            print(f"LINKEDIN_ACCESS_TOKEN={token}")
            print(f"LINKEDIN_URN={urn}")

            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"Done! Check your terminal. You can close this tab.")
        else:
            self.send_response(400)
            self.end_headers()

    def log_message(self, *args): pass  # silence server logs

print("Opening LinkedIn login in browser...")
webbrowser.open(AUTH_URL)
print("Waiting for callback...\n")
HTTPServer(("localhost", 8000), Handler).handle_request()