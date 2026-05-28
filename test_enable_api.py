import os
from google.oauth2 import service_account
from googleapiclient.discovery import build
from dotenv import load_dotenv

load_dotenv()

KEY_FILE = 'service-account.json'

if not os.path.exists(KEY_FILE):
    print("service-account.json not found!")
    exit(1)

try:
    print("Attempting to enable analyticsadmin.googleapis.com using Service Account...")
    credentials = service_account.Credentials.from_service_account_file(
        KEY_FILE,
        scopes=['https://www.googleapis.com/auth/cloud-platform']
    )
    
    service_usage = build('serviceusage', 'v1', credentials=credentials)
    
    project_id = 'friendly-bazaar-327503' # From project number 39797054865 or email domain
    service_name = f'projects/{project_id}/services/analyticsadmin.googleapis.com'
    
    print(f"Enabling service: {service_name}...")
    op = service_usage.services().enable(name=service_name).execute()
    print("Enable API operation response:")
    print(op)
    
except Exception as e:
    print(f"Failed to enable using service account: {e}")

try:
    print("\nAttempting to enable analyticsadmin.googleapis.com using OAuth Credentials...")
    # Load from env
    from google.oauth2.credentials import Credentials
    import requests
    
    client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
    refresh_token = os.environ.get("GOOGLE_ADS_REFRESH_TOKEN")
    
    if client_id and client_secret and refresh_token:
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
        
        if access_token:
            creds = Credentials(
                token=access_token,
                refresh_token=refresh_token,
                token_uri=url,
                client_id=client_id,
                client_secret=client_secret
            )
            service_usage = build('serviceusage', 'v1', credentials=creds)
            project_id = 'friendly-bazaar-327503'
            service_name = f'projects/{project_id}/services/analyticsadmin.googleapis.com'
            
            print(f"Enabling service via OAuth: {service_name}...")
            op = service_usage.services().enable(name=service_name).execute()
            print("Enable API operation response:")
            print(op)
        else:
            print("Could not refresh token.")
    else:
        print("OAuth credentials not found in env.")
except Exception as e:
    print(f"Failed to enable using OAuth: {e}")
