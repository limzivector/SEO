import os
import requests
from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

load_dotenv()

client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")
site_url = os.environ.get("GSC_SITE_URL")

if not (client_id and client_secret and refresh_token and site_url):
    print("Missing credentials in env!")
    exit(1)

# Refresh access token
url = "https://oauth2.googleapis.com/token"
data = {
    "client_id": client_id,
    "client_secret": client_secret,
    "refresh_token": refresh_token,
    "grant_type": "refresh_token"
}
res = requests.post(url, data=data).json()
access_token = res.get("access_token")

if not access_token:
    print(f"Could not refresh token: {res}")
    exit(1)

creds = Credentials(
    token=access_token,
    refresh_token=refresh_token,
    token_uri=url,
    client_id=client_id,
    client_secret=client_secret
)

try:
    print(f"Connecting to live GSC Site: {site_url}...")
    service = build('searchconsole', 'v1', credentials=creds)
    
    from datetime import datetime, timedelta
    end_date = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d')
    start_date = (datetime.now() - timedelta(days=31)).strftime('%Y-%m-%d')
    
    # Query last 30 days top keywords
    request_body = {
        'startDate': start_date,
        'endDate': end_date,
        'dimensions': ['query'],
        'rowLimit': 5
    }
    
    response = service.searchanalytics().query(siteUrl=site_url, body=request_body).execute()
    rows = response.get('rows', [])
    
    print("\n[SUCCESS] Successfully fetched Search Console report!")
    print("\nTop 5 Keywords (Last 30 Days):")
    print("-" * 50)
    
    if not rows:
        print("No search impressions found for this site in the last 30 days.")
    else:
        for row in rows:
            query = row['keys'][0]
            clicks = row.get('clicks', 0)
            impressions = row.get('impressions', 0)
            position = row.get('position', 0)
            print(f"Keyword: {query:<30} Clicks: {clicks:<5} Imp: {impressions:<5} Pos: {position:.1f}")
except Exception as e:
    print(f"\n[ERROR] Failed to query GSC: {e}")
