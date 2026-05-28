import os
import sys
from dotenv import load_dotenv

# Load existing environment variables
load_dotenv()

KEY_FILE = 'service-account.json'
ENV_FILE = '.env'

# Check if client ID and client secret are set
client_id = os.environ.get("GOOGLE_ADS_CLIENT_ID")
client_secret = os.environ.get("GOOGLE_ADS_CLIENT_SECRET")
developer_token = os.environ.get("GOOGLE_ADS_DEVELOPER_TOKEN")

print("=" * 60)
print("             GOOGLE ADS API AUTHENTICATION SETUP             ")
print("=" * 60)

if not developer_token:
    print("Error: GOOGLE_ADS_DEVELOPER_TOKEN is missing in your .env file!")
    sys.exit(1)

if not client_id or not client_secret:
    print("To authenticate Google Ads, you need an OAuth 2.0 Client ID and Client Secret.")
    print("Please follow these steps in your Google Cloud Console to get them:")
    print("\nStep 1: Configure OAuth Consent Screen")
    print("1. Go to: https://console.cloud.google.com/apis/credentials/consent?project=friendly-bazaar-327503")
    print("2. Set User Type to 'External'.")
    print("3. App Name: 'Ads Local App', Support Email: your email.")
    print("4. Skip Scopes (click Save & Continue).")
    print("5. IMPORTANT: Under 'Test Users', click 'ADD USERS' and add your email: ismaelbecerra46@gmail.com")
    print("6. Click Save & Continue, and then Back to Dashboard.")
    
    print("\nStep 2: Create OAuth Client ID")
    print("1. Go to: https://console.cloud.google.com/apis/credentials?project=friendly-bazaar-327503")
    print("2. Click '+ CREATE CREDENTIALS' at the top ➔ select 'OAuth client ID'.")
    print("3. Application type: Select 'Desktop app'.")
    print("4. Name: 'Ads Script Client'.")
    print("5. Click 'CREATE'.")
    
    print("\nStep 3: Run this script again")
    print("You can either paste them when prompted or save them directly in your .env file as:")
    print("GOOGLE_ADS_CLIENT_ID=\"your_client_id\"")
    print("GOOGLE_ADS_CLIENT_SECRET=\"your_client_secret\"")
    print("=" * 60)
    
    # Prompt the user for input
    client_id = input("\nEnter GOOGLE_ADS_CLIENT_ID: ").strip()
    client_secret = input("Enter GOOGLE_ADS_CLIENT_SECRET: ").strip()
    
    if not client_id or not client_secret:
        print("\nAuthentication aborted. Please run this script when you have your client credentials!")
        sys.exit(0)
        
    # Append to .env file
    with open(ENV_FILE, 'a') as f:
        f.write(f'\nGOOGLE_ADS_CLIENT_ID="{client_id}"\n')
        f.write(f'GOOGLE_ADS_CLIENT_SECRET="{client_secret}"\n')

# Now proceed with the OAuth flow to get the refresh token
try:
    from google_auth_oauthlib.flow import InstalledAppFlow
    
    print("\nStarting authentication flow...")
    
    # Configure OAuth client configuration dynamically
    client_config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs"
        }
    }
    
    # Google Ads scope
    scopes = ["https://www.googleapis.com/auth/adwords"]
    
    # Run local OAuth server flow
    flow = InstalledAppFlow.from_client_config(client_config, scopes=scopes)
    
    print("\nLaunching your browser for login...")
    credentials = flow.run_local_server(port=0)
    
    refresh_token = credentials.refresh_token
    
    if refresh_token:
        # Save refresh token to .env
        with open(ENV_FILE, 'a') as f:
            f.write(f'GOOGLE_ADS_REFRESH_TOKEN="{refresh_token}"\n')
            
        print("\n[SUCCESS] Successfully authenticated with Google Ads API!")
        print(f"Your Google Ads Refresh Token has been securely saved to {ENV_FILE}")
        print("\nReady to write scripts to manage or report on Google Ads!")
    else:
        print("\nError: Failed to obtain a refresh token. Make sure you accepted all scopes.")
        
except Exception as e:
    print(f"\n[ERROR] An error occurred during authentication: {e}")
