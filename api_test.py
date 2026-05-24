# test_post.py
import os, requests
from dotenv import load_dotenv
load_dotenv()

token = os.getenv("LINKEDIN_ACCESS_TOKEN")
urn   = os.getenv("LINKEDIN_URN")

print(f"Token: {token[:20]}...")
print(f"URN: {urn}")

# Test 1: ugcPosts with person URN
r = requests.post(
    "https://api.linkedin.com/v2/ugcPosts",
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "X-Restli-Protocol-Version": "2.0.0"
    },
    json={
        "author": urn,
        "lifecycleState": "PUBLISHED",
        "specificContent": {
            "com.linkedin.ugc.ShareContent": {
                "shareCommentary": {"text": "Test post"},
                "shareMediaCategory": "NONE"
            }
        },
        "visibility": {
            "com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"
        }
    }
)
print(f"\nStatus: {r.status_code}")
print(f"Response: {r.text}")