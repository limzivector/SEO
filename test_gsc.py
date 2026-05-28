import os
from google.oauth2 import service_account
from googleapiclient.discovery import build

KEY_FILE = 'service-account.json'

if not os.path.exists(KEY_FILE):
    print(f"Error: {KEY_FILE} not found!")
    exit(1)

try:
    # Set up credentials with Search Console read-only scope
    credentials = service_account.Credentials.from_service_account_file(
        KEY_FILE,
        scopes=['https://www.googleapis.com/auth/webmasters.readonly']
    )
    
    # Build search console service
    service = build('searchconsole', 'v1', credentials=credentials)
    
    # List sites that this service account has access to
    print("Fetching Search Console sites...")
    site_list = service.sites().list().execute()
    
    sites = site_list.get('siteEntry', [])
    if not sites:
        print("\n[SUCCESS] Authenticated successfully.")
        print("[WARNING] No Search Console sites are shared with this service account yet.")
        print(f"Please copy the service account email from your key and add it to your Search Console properties.")
    else:
        print("\n[SUCCESS] Successfully fetched Search Console sites:")
        for site in sites:
            print(f"- Site URL: {site['siteUrl']} (Permission: {site['permissionLevel']})")

except Exception as e:
    print(f"\n[ERROR] An error occurred: {e}")
