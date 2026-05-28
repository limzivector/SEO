import os
import sys
from dotenv import load_dotenv

# Load existing environment variables
load_dotenv()

ENV_FILE = '.env'

client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")

print("=" * 70)
print("             UNIFIED GOOGLE MARKETING API AUTHENTICATION            ")
print("=" * 70)
print("This script will authenticate your Google Ads, Google Analytics 4,")
print("and Google Search Console profiles simultaneously using your Google account.")
print("=" * 70)

if not client_id or not client_secret:
    print("Error: Missing GOOGLE_ADS_CLIENT_ID or GOOGLE_ADS_CLIENT_SECRET in .env!")
    print("Please make sure your OAuth client credentials are saved in your .env file.")
    sys.exit(1)

try:
    from google_auth_oauthlib.flow import InstalledAppFlow
    
    print("\nInitializing OAuth flow with multi-service scopes...")
    
    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs"
        }
    }
    
    # Combined scopes for Ads, Analytics, and Search Console
    scopes = [
        "https://www.googleapis.com/auth/adwords",
        "https://www.googleapis.com/auth/analytics.readonly",
        "https://www.googleapis.com/auth/webmasters.readonly"
    ]
    
    # Run local OAuth server flow
    flow = InstalledAppFlow.from_client_config(client_config, scopes=scopes)
    
    print("\nLaunching your web browser for Google Account authentication...")
    print("Please select the Google Account that has access to your Google Ads, GA4, and GSC.")
    print("Ensure you check the boxes to allow access to Analytics and Search Console!")
    
    credentials = flow.run_local_server(port=0)
    
    refresh_token = credentials.refresh_token
    
    if refresh_token:
        # Overwrite or append refresh token in .env
        with open(ENV_FILE, 'r') as f:
            lines = f.readlines()
            
        new_lines = []
        updated = False
        for line in lines:
            if line.strip().startswith("GOOGLE_ADS_REFRESH_TOKEN="):
                new_lines.append(f'GOOGLE_ADS_REFRESH_TOKEN="{refresh_token}"\n')
                updated = True
            else:
                new_lines.append(line)
                
        if not updated:
            new_lines.append(f'GOOGLE_ADS_REFRESH_TOKEN="{refresh_token}"\n')
            
        with open(ENV_FILE, 'w') as f:
            f.writelines(new_lines)
            
        print("\n[SUCCESS] Successfully authenticated all Google services!")
        print(f"Your new unified Refresh Token has been saved to your local {ENV_FILE} file.")
        print("\nNow updating your Flask backend to pull GA4 & GSC directly via OAuth...")
        
    else:
        print("\nError: Failed to obtain a refresh token. Make sure you accepted all scopes on the consent screen.")
        
except Exception as e:
    print(f"\n[ERROR] An error occurred during authentication: {e}")
