
import os, requests
from dotenv import load_dotenv
load_dotenv()
token = os.getenv('LINKEDIN_ACCESS_TOKEN')
r = requests.get(
    'https://api.linkedin.com/v2/me',
    headers={'Authorization': f'Bearer {token}'}
)
print(r.json())
