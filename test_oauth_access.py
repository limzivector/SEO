import os
import requests
from dotenv import load_dotenv
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials

load_dotenv()

client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")

if not (client_id and client_secret and refresh_token):
    print("OAuth credentials not found in env!")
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

# Test Search Console using OAuth
try:
    print("\n--- Listing Search Console Sites via OAuth ---")
    gsc_service = build('searchconsole', 'v1', credentials=creds)
    site_list = gsc_service.sites().list().execute()
    sites = site_list.get('siteEntry', [])
    if not sites:
        print("No Search Console sites found.")
    else:
        print(f"Found {len(sites)} sites:")
        for site in sites:
            print(f"- {site['siteUrl']} (Permission: {site['permissionLevel']})")
except Exception as e:
    print(f"GSC failed: {e}")

# Test Analytics Admin API via OAuth
try:
    print("\n--- Listing GA4 Accounts & Properties via OAuth ---")
    admin_service = build('analyticsadmin', 'v1beta', credentials=creds)
    accounts_response = admin_service.accounts().list().execute()
    accounts = accounts_response.get('accounts', [])
    print(f"Found {len(accounts)} accounts.")
    for account in accounts:
        account_name = account['name']
        print(f"Account: {account['displayName']} ({account_name})")
        
        properties_response = admin_service.properties().list(filter=f"parent:{account_name}").execute()
        properties = properties_response.get('properties', [])
        print(f"  Properties:")
        for prop in properties:
            prop_id = prop['name'].split('/')[-1]
            print(f"  - {prop['displayName']}: {prop['name']} (ID: {prop_id})")
except Exception as e:
    print(f"Analytics Admin failed: {e}")
