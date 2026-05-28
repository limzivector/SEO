import os
import requests
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from dotenv import load_dotenv

load_dotenv()

client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")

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

creds = Credentials(
    token=access_token,
    refresh_token=refresh_token,
    token_uri=url,
    client_id=client_id,
    client_secret=client_secret
)

# Properties mapping
properties = {
    "Stucco Champions": "424504211",
    "vectorinstallations.com": "354127339",
    "Business Moving Group - GA4": "496703739"
}

try:
    admin_service = build('analyticsadmin', 'v1beta', credentials=creds)
    
    for name, pid in properties.items():
        print(f"\nProperty: {name} (ID: {pid})")
        # List data streams under this property
        streams_response = admin_service.properties().dataStreams().list(parent=f"properties/{pid}").execute()
        streams = streams_response.get('dataStreams', [])
        print(f"  Found {len(streams)} data streams:")
        for stream in streams:
            print(f"  - Stream Name: {stream.get('displayName')}")
            print(f"    Type: {stream.get('type')}")
            # Get GA4 measurement ID for web data streams
            if 'webStreamData' in stream:
                web_data = stream['webStreamData']
                print(f"    Measurement ID: {web_data.get('measurementId')}")
                print(f"    Default URI: {web_data.get('defaultUri')}")
            print(f"    Stream ID: {stream.get('name').split('/')[-1]}")
except Exception as e:
    print(f"Error: {e}")
